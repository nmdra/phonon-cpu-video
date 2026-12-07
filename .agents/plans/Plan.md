# Plan: Silence-aware chunking for long audio and video

Status: superseded. The 1-hour blocker was removed by raising the adapter limits, so this plan is not implemented.

## Goal

Accept media up to 1 hour within the configured upload limit and return one merged
transcript with correct timestamps, split at pauses near a 10-minute target. Apply to the
CLI `transcribe` command and the HTTP `/v1/audio/transcriptions` endpoint. Inputs at or
below the chunk target keep the current single-pass behavior and output.

## Current State

- `Settings.max_duration` defaults to 600 s and caps probe duration (`app/settings.py:12`,
  `app/conversion.py:204`). `required_scratch_bytes` reserves two upload copies plus one
  decoded WAV (`app/settings.py:48-55`).
- Conversion decodes the whole input to a mono 16 kHz WAV and yields it from
  `prepared_audio` (`app/conversion.py:178-272`). The decoded byte cap is
  `ceil(max_duration * 32000)`.
- CLI converts, then runs the upstream entrypoint once per invocation
  (`app/cli.py:164`, `app/cli.py:204-205`). Managed exports capture stdout and render
  locally (`app/cli.py:212-247`).
- HTTP converts, sends one upstream request (`app/api.py:316`), and renders exports with
  `render_transcript` (`app/api.py:330`). Request/format mapping lives in
  `_output_request` (`app/api.py:55`).
- `Worker.transcribe` posts one file and refuses a body over 4 MiB
  (`app/lifecycle.py:124-140`). `transcript.py` holds the 4 MiB merged/rendered limit and
  validates segment order (`app/transcript.py:75`, `app/transcript.py:86`, `app/transcript.py:157`).
- The upstream CPU engine already segments long recordings internally and stitches them
  (https://github.com/fermionresearch/phonon/blob/main/docs/cpu.md). Adapter chunking adds
  nothing to recognition accuracy. Its purpose is to keep each upstream call short, so
  per-call inference time and response size stay bounded as total duration grows. It does
  not reduce total scratch in this design, because the full converted WAV is still written.
- Measured locally in this deployment: 297 s of audio transcribed in 13 s wall time on
  2 threads, about 23x realtime. One hour is about 3 minutes of inference.

## Decisions

1. Split the converted WAV at detected silence, not at fixed offsets. Search backwards
   from the target boundary within a 30 s window, using 20 ms RMS windows, a -40 dBFS
   threshold, and a minimum pause of 0.3 s. Cut at the pause midpoint. When no pause is
   found, cut at the target. Rationale: no word is clipped, so the merge needs no overlap
   or de-duplication. Alternatives rejected: fixed cuts with overlap and dedupe add word
   reconciliation heuristics that can still drop or repeat words.
2. Keep the whole input as one converted WAV, then split it. This reuses the validated
   conversion path and gives sample-accurate cuts. Scratch cost is one upload copy, the
   full WAV, and one chunk WAV at a time. Chunking does not avoid the full WAV, so it is
   not a scratch optimization. Alternative rejected: decode each chunk from the source,
   which avoids the full WAV but repeats decoding and silence scanning.
3. Total limit is 3600 s (`max_duration`), chunk target is 600 s (`chunk_duration`).
   SRT, VTT, JSON, and TXT render from the merged verbose JSON, so exports stay consistent.
4. Chunking activates only when the converted WAV is longer than `chunk_duration`.
   Otherwise both paths are untouched.
5. Ask upstream for `verbose_json` (HTTP) or `--json` (CLI) only in chunked mode, then
   merge and render the client's requested format from the merged data.
6. Fail closed. A failed, disconnected, or timed-out chunk returns its status and no
   partial transcript. File publication stays atomic.
7. Add no dependency and do not parse `ffmpeg silencedetect` logs. RMS scanning of the
   WAV is deterministic and testable.
8. `inference_timeout` stays 900 s and applies per chunk. Upload and conversion timeouts
   are unchanged because input size and single-pass conversion time are still bounded.

## Scope

In scope:

- Chunk planning, splitting, and merging for both entry points.
- Settings and scratch accounting.
- Tests with synthetic audio and fake upstream responses.
- Docs and changelog.

Out of scope:

- Overlap de-duplication, parallel chunk inference, streaming partial results.
- More than 1 hour, and merged output above the existing 4 MiB limit.
- Language detection or model changes.
- Reusing one upstream server process for CLI chunks (see Open Questions).

## Tasks

- [ ] Task 1: Extend settings and scratch accounting.
  **Files:** `app/settings.py`, `tests/test_settings.py`, `tests/test_cli.py`.
  Add `chunk_duration: float = 600.0` and change `max_duration: float = 3600.0`.
  Add `chunk_output_bytes` as `ceil(chunk_duration * 32000) + 65536`, and include it in
  `required_scratch_bytes` after `max_output_bytes`. Change `scratch_budget_bytes` default
  to `384 * 1024**2` (2x100 MiB + 3600 s WAV + 600 s chunk WAV is about 329 MiB).
  `__post_init__` must reject a chunk duration above `max_duration`.
  **Seam:** `Settings(...)` construction and `Settings.from_env()`.
  **Verify:** update `tests/test_settings.py:12` (`3600`), `tests/test_settings.py:15`
  (`384 * 1024**2`), the required formula at `tests/test_settings.py:16-18` (add
  `chunk_output_bytes`), and `tests/test_settings.py:57` to
  `768 * 1024**2` because 2x329 MiB now exceeds 512 MiB. Update the
  `scratch_budget_bytes` in the CLI fixture at `tests/test_cli.py:48` to
  `512 * 1024**2`. Add environment and rejection cases for `chunk_duration`.

- [ ] Task 2: Add `app/chunking.py`.
  **Files:** `app/chunking.py`, `tests/test_chunking.py`.
  Constants: `SEARCH_SECONDS = 30.0`, `WINDOW_SECONDS = 0.02`, `SILENCE_DBFS = -40.0`,
  `SILENCE_SECONDS = 0.3`.
  Public functions:
  - `wav_duration(path: Path) -> float` returns `frames / rate`.
  - `plan_cuts(source: Path, target: float) -> list[tuple[int, int]]` streams 20 ms
    windows with `wave`, tracks silence runs, and returns contiguous sample ranges. For
    each chunk start, the boundary is `start + target`; the search window is
    `[boundary - 30 s, boundary]`, clipped to the chunk start. The cut is the midpoint of
    the latest silence run whose midpoint falls in that window, else the boundary. The
    final range ends at the last frame.
  - `split_wav(source: Path, directory: Path, target: float) -> Iterator[tuple[float, Path]]`
    writes `chunk-0001.wav` onward with `wave`, yields `(start_seconds, path)`, and deletes
    the chunk after the consumer resumes. Copy uses bounded `framerate * 60` blocks.
  - `merge_transcripts(parts: Sequence[tuple[float, dict]]) -> dict` offsets every
    segment and word `start`/`end` by the chunk start, renumbers segment ids from 0,
    concatenates `text` parts with one space after stripping, sets `text`, `duration`
    (`max(offset + chunk duration)`, falling back to the last segment end),
    `segment_count`, and updates `x_fermion.segment_count` when present. Keep other
    first-chunk metadata. Raise `TranscriptError` for missing or non-numeric times.
  Add the boundary comment: `shortcut: a hard cut is used when no 0.3 s pause exists in the 30 s search window; revisit if word clipping is reported.`
  **Seam:** direct unit tests with generated WAVs and literal upstream JSON.
  **Verify:** cuts land inside generated silences, every sample is covered once, hard cut
  fallback works for a continuous tone, offsets and ids merge correctly.

- [ ] Task 3: Wire HTTP chunking.
  **Files:** `app/api.py`, `tests/test_api.py`.
  After `audio` is prepared, compute `wav_duration(audio)`. When it is at most
  `settings.chunk_duration`, keep the current path. Otherwise, copy `upstream_fields`, set
  `response_format` to `verbose_json`, iterate `split_wav`, and for each chunk await
  `worker.transcribe` while watching `disconnect_task` as today. Stop and return the
  upstream status/body unchanged on the first non-success. Parse each body with
  `parse_transcript`, merge, then render with
  `render_transcript(json.dumps(merged).encode(), options, json_style=style)` using the
  `json_style` that `_output_request` returned. When `_output_request` returned no
  options, map the client format: `json` and `verbose_json` to `OutputOptions("json")`
  with native style, `text` and `txt` to `OutputOptions("txt")`.
  Keep the 4 MiB `ensure_limit` behavior. Set `managed_output = True` in the chunked
  branch so a merge or render overflow releases capacity without restarting the worker. A
  chunk timeout uses the existing `recover` path before returning 504.
  **Seam:** `create_app` with `FakeWorker` and the monkeypatched `converted` context
  (`tests/test_api.py:15-78`), with `settings.chunk_duration` set below the synthetic WAV
  duration.
  **Verify:** two fake chunks produce one merged JSON with offset segments, and one failed
  chunk returns its status with no merged body.

- [ ] Task 4: Wire CLI chunking.
  **Files:** `app/cli.py`, `tests/test_cli.py`.
  After entering `prepared_audio`, compute `wav_duration(audio)`. When it exceeds
  `settings.chunk_duration`, create a `chunks-` temporary directory beside the WAV, and for
  each yielded chunk run the upstream entrypoint with `--json` added when absent plus the
  user's forwarded options. Capture with `_capture`, check signals and deadlines per
  chunk, parse with `parse_transcript`, and merge. Render the merged JSON with the
  `_export_options` result. When no format was requested, use `OutputOptions("json")` if
  `--json` was passed, else `OutputOptions("txt")`. Write to stdout or publish with the
  existing `_publish`. Return the first failing chunk status and publish nothing.
  The signal handler already targets the current `child`, so reassigning it per chunk is
  safe.
  **Seam:** `cli.main` with the `fake_upstream` helper (`tests/test_cli.py:30-79`).
  **Verify:** an 11 s synthetic WAV with `chunk_duration` below its length yields two
  upstream calls and one merged text, SRT, and JSON result; a failing second call returns
  its status and publishes no file.

- [ ] Task 5: Update docs, changelog, and limits text.
  **Files:** `docs/guide.md`, `README.md`, `CHANGELOG.md`.
  Update the limits table rows for `MAX_DURATION` (3600), `SCRATCH_BUDGET_BYTES`
  (402653184), and add `CHUNK_DURATION` (600). Replace the required-scratch formula with
  `MAX_CONCURRENCY * (2 * MAX_UPLOAD_BYTES + decoded_output_limit + chunk_output_limit)`.
  Add a long-input paragraph: silence cuts near 10 minutes, 1 hour total, fail-closed
  behavior, 4 MiB merged transcript limit, per-chunk inference timeout, and one model load
  per chunk on the CLI. State that the 100 MiB upload default still applies: larger video
  needs `MAX_UPLOAD_BYTES` plus proportional scratch and tmpfs. Add one README sentence
  and one `CHANGELOG` Added entry.
  **Verify:** every claim matches the implemented behavior; the new limits table values
  match `Settings`; the long-input section is linked from `README.md`.

- [ ] Task 6: Verify end to end.
  **Files:** none.
  Run `.venv/bin/python -m pytest -q` and `.venv/bin/python -m ruff check app tests scripts`.
  Build the image and start the server with the cached model. Create an 11-minute WAV by
  looping a known speech clip, and confirm two chunks, merged TXT, and SRT with increasing
  timestamps. Repeat once with a 61-minute WAV to confirm seven chunks, unchanged total
  words, and no boundary loss. Confirm `/ui-config` now reports 3600 s.
  **Verify:** exact command output captured in the final report; no scratch files remain.

## Verification

- Unit tests cover cut planning, split coverage, merge offsets, HTTP multi-call merge, and
  CLI multi-call merge.
- Full suite and Ruff pass.
- Real 11-minute and 61-minute runs produce one transcript, with no missing or repeated
  boundary words and monotonic SRT times.
- Startup rejects inconsistent `chunk_duration` and scratch settings.

## Open Questions

- CLI chunking runs the upstream entrypoint once per chunk, so the model loads per chunk.
  If measurement shows this cost dominates, switch the chunked CLI path to one loopback
  `fermion serve` process and reuse it. Decide after Task 6 timing.
