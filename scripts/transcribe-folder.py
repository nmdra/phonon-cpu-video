#!/usr/bin/env python3
"""Request WebVTT for every media file in one folder from a running adapter."""

from __future__ import annotations

import http.client
import json
import mimetypes
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.parse
import urllib.request

EXTENSIONS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".wav", ".mp3", ".flac", ".ogg"}
NAME_WIDTH = 36
READ_TIMEOUT = 1800.0
COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class BatchError(Exception):
    """A fatal setup error or a failed upload."""


def paint(code: str, text: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m" if COLOR else text


def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


def shorten(text: str, limit: int = NAME_WIDTH) -> str:
    return text if len(text) <= limit else f"{text[: limit - 3]}..."


def natural_key(path: str) -> str:
    parts = re.split(r"(\d+)", os.path.basename(path).casefold())
    return "".join(f"{int(part):020d}" if part.isdigit() else part for part in parts)


def discover(folder: str) -> list[str]:
    with os.scandir(folder) as entries:
        paths = [
            entry.path
            for entry in entries
            if entry.is_file() and os.path.splitext(entry.name)[1].casefold() in EXTENSIONS
        ]
    return sorted(paths, key=natural_key)


def get_json(base: str, path: str, timeout: float = 10.0) -> dict:
    try:
        with OPENER.open(base + path, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError) as error:
        raise BatchError(f"cannot read {base}{path}") from error


def upload(base: str, key: str | None, model: str, media: str, target: str) -> int:
    parts = urllib.parse.urlsplit(base)
    host = parts.hostname
    if parts.scheme not in {"http", "https"} or not host:
        raise BatchError(f"invalid server URL: {base}")
    prefix = parts.path.rstrip("/")
    connection_class = (
        http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    )
    connection = connection_class(host, parts.port, timeout=READ_TIMEOUT)
    boundary = secrets.token_hex(16)
    fields = [("model", model), ("response_format", "vtt")]
    field_parts = [
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n"
        ).encode()
        for name, value in fields
    ]
    safe_name = (
        os.path.basename(media).replace('"', "%22").replace("\r", " ").replace("\n", " ")
    )
    content_type = mimetypes.guess_type(media)[0] or "application/octet-stream"
    file_header = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
        f'filename="{safe_name}"\r\nContent-Type: {content_type}\r\n\r\n'
    ).encode()
    closing = f"--{boundary}--\r\n".encode()
    length = (
        sum(len(part) for part in field_parts)
        + len(file_header)
        + os.path.getsize(media)
        + 2
        + len(closing)
    )

    started = time.monotonic()
    try:
        connection.putrequest("POST", f"{prefix}/v1/audio/transcriptions")
        connection.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        connection.putheader("Content-Length", str(length))
        if key:
            connection.putheader("Authorization", f"Bearer {key}")
        connection.endheaders()
        for part in field_parts:
            connection.send(part)
        connection.send(file_header)
        with open(media, "rb") as stream:
            while chunk := stream.read(1 << 20):
                connection.send(chunk)
        connection.send(b"\r\n" + closing)
        response = connection.getresponse()
        if response.status >= 400:
            detail = response.read(200).decode("utf-8", "replace").strip()
            raise BatchError(f"HTTP {response.status}" + (f": {detail}" if detail else ""))
        descriptor, temporary = tempfile.mkstemp(prefix=".vtt.", dir=os.path.dirname(target))
        try:
            with os.fdopen(descriptor, "wb") as stream:
                while chunk := response.read(1 << 20):
                    stream.write(chunk)
            os.chmod(temporary, 0o644)
            os.replace(temporary, target)
        except BaseException:
            try:
                os.unlink(temporary)
            except OSError:
                pass
            raise
    finally:
        connection.close()
    return int(time.monotonic() - started)


def row(level: str, status: str, elapsed: str, label: str, name: str, target: str) -> None:
    print(
        f"{paint('2', f'{label:<9}')} {name:<{NAME_WIDTH}} "
        f"{paint(level, f'{status:<7}')} {elapsed:>6}  {target}"
    )


def run(source: str, output: str) -> int:
    base = os.environ.get("PHONON_URL", "http://127.0.0.1:8000").rstrip("/")
    key = os.environ.get("PHONON_VIDEO_API_KEY") or None

    try:
        get_json(base, "/health", timeout=10.0)
    except BatchError:
        raise BatchError(f"adapter is not ready at {base}") from None
    try:
        config = get_json(base, "/ui-config")
        model = config["model"]
    except (BatchError, KeyError, TypeError):
        raise BatchError(f"cannot read {base}/ui-config") from None
    if config.get("auth_required") and not key:
        raise BatchError("server requires an API key: set PHONON_VIDEO_API_KEY")

    try:
        os.makedirs(output, exist_ok=True)
    except OSError as error:
        raise BatchError(f"cannot create {output}: {error}") from None
    files = discover(source)
    total = len(files)

    print()
    print(paint("1", "Phonon batch transcription"))
    for label, value in (
        ("server", base),
        ("model", str(model)),
        ("input", source),
        ("output", output),
    ):
        print(f"  {paint('2', f'{label:<7}')} {value}")
    print(f"  {paint('2', 'files  ')} {total}")
    print()

    if total == 0:
        print(paint("33", "no media files found"))
        return 0

    started = time.monotonic()
    done = skipped = failed = 0
    for index, media in enumerate(files, 1):
        base_name = os.path.basename(media)
        target = os.path.join(output, f"{os.path.splitext(base_name)[0]}.vtt")
        label = f"[{index}/{total}]"
        display = shorten(base_name)

        if os.path.exists(target) and os.path.getsize(target) > 0:
            skipped += 1
            row("33", "skip", "-", label, display, os.path.basename(target))
            continue

        if COLOR:
            print(
                f"{paint('2', f'{label:<9}')} {display:<{NAME_WIDTH}} "
                f"{paint('2', 'working')}",
                end="",
                flush=True,
            )
        try:
            elapsed = upload(base, key, str(model), media, target)
        except (OSError, BatchError) as error:
            failed += 1
            if COLOR:
                print("\r\x1b[K", end="")
            row("31", "fail", "-", label, display, os.path.basename(target))
            print(f"{' ' * 10}{paint('31', 'error')}: {error}")
        else:
            done += 1
            if COLOR:
                print("\r\x1b[K", end="")
            row("32", "ok", clock(elapsed), label, display, os.path.basename(target))

    print()
    elapsed = int(time.monotonic() - started)
    failure = paint("31", f"{failed} failed") if failed else "0 failed"
    print(
        f"{paint('1', 'Done:')} {done} transcribed, {skipped} skipped, "
        f"{failure} in {clock(elapsed)}"
    )
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if len(argv) not in {1, 2}:
        name = argv[0] if argv else "transcribe-folder.py"
        print(f"usage: {name} FOLDER [OUTPUT_FOLDER]", file=sys.stderr)
        return 2
    source = argv[0]
    output = argv[1] if len(argv) == 2 else source
    if not os.path.isdir(source):
        print(f"not a directory: {source}", file=sys.stderr)
        return 2
    try:
        return run(source, output)
    except BatchError as error:
        print(paint("31", str(error)), file=sys.stderr)
        return 1
    except OSError as error:
        print(paint("31", str(error)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        sys.exit(130)
