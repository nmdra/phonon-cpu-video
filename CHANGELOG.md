# Changelog

This file records notable changes to this project.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/2.0.0/),
and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.0] - 2026-12-07

### Added

- Add a folder batch script that writes WebVTT through the HTTP API
- Add a bounded request queue for concurrent HTTP clients
- Add multi-file selection and a per-file result list to the web UI
- Add an embedded local web UI for drag-and-drop transcription with TXT, SRT, and VTT download
- Add TXT, SRT, and WebVTT export through the CLI and HTTP adapter
- Add target-duration output grouping without changing recognition or native segment metadata
- Add bounded CLI output capture and atomic no-clobber transcript file publication
- Add CPU-only video and audio normalization inside the upstream Phonon container
- Add a CLI adapter that retains upstream model arguments, output, and exit status
- Add local multipart HTTP transcription for one model, with optional authentication and readiness checks
- License the adapter code under Apache-2.0
- Add resource limits, private scratch files, decoder protocol restrictions, and worker recovery
- Add CI on native amd64/arm64 and verify candidate images before release promotion

### Changed

- Default to the English-only `phonon-2.5-en` model; pass `phonon-2.5` for 25 languages
- Raise the default media duration to 1 hour and the upload limit to 1 GiB

[Unreleased]: https://github.com/nmdra/phonon-cpu-video/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/nmdra/phonon-cpu-video/releases/tag/v0.3.0
