# Security Policy

TakeMerge runs entirely locally: it reads audio files you point it at and
invokes your system `ffmpeg`/`ffprobe`. It makes no network calls, has no
accounts, and collects no telemetry.

## Supported versions

The latest release on the `main` branch is supported with security fixes.

## Reporting a vulnerability

Please do not open a public issue for a security problem. Instead, use
GitHub's private vulnerability reporting on this repository
(**Security tab → Report a vulnerability**) if available, or open an issue
asking for a private contact channel without including exploit details.

Reports are acknowledged as promptly as a solo maintainer can manage,
usually within a few days. Please include the TakeMerge version
(`takemerge --version` / release tag), your OS, Python and ffmpeg versions,
and the smallest input that reproduces the issue.

## Scope notes

- Filenames and order-manifest contents are passed to ffmpeg as arguments,
  never through a shell.
- Treat audio files from untrusted sources with the same caution as with
  any ffmpeg-based tool; keep ffmpeg itself up to date.
