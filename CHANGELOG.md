# Changelog

All notable changes to TakeMerge are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versions follow [Semantic Versioning](https://semver.org/).

## [0.1.1] - 2026-12-22

### Fixed
- Leftover long pauses in the master (Issue #1). The per-part pass detects
  silence in the raw parts, so a pause filled with room tone above the
  detection threshold could survive tightening — then the voice-clean
  denoise pushed that room tone below the threshold and the pause became
  audible dead air in the finished file. TakeMerge now runs a second
  dead-air pass on the mastered audio at the same threshold QC uses,
  shortening only detected silence to the target pause (kept centred, so
  soft word endings keep their pad), then re-masters so the loudness and
  true-peak targets still hold. Verified on a real 8-part voiceover:
  pauses >= 0.5s went from 3 (longest 0.68s) to 0, final loudness
  unchanged at the -14 LUFS target. Spoken content is still never cut.

## [0.1.0] - 2026-12-22

### Added
- `takemerge merge` — natural-sorted joining of multi-part recordings
  (folder or explicit list, plus `--order` manifest support and `--dry-run`).
- Per-part loudness measurement and gain-matching to the median part
  **before** joining, so quiet parts are not buried.
- Gentle tightening of over-long silences to a target pause
  (default 0.33s) without cutting spoken content.
- Optional voice-clean presets (`--clean gentle|strong|off`, `--no-clean`):
  high-pass, light FFT denoise, de-essing, soft compression.
- Two-pass EBU R128 loudness mastering with presets:
  `youtube` (-14 LUFS), `podcast` (-16), `shorts` (-14), `broadcast` (-23),
  each with a true-peak ceiling. WAV master plus MP3 (`--no-mp3` to skip).
- QC report in JSON + Markdown: per-part duration/LUFS/gain/silences,
  warnings, final LUFS/true peak/duration, PASS/FAIL vs target.
- `takemerge analyze` — measure parts and preview gains without merging.
- `takemerge doctor` — check Python, ffmpeg/ffprobe and required filters.
- Friendly errors when ffmpeg is missing, with install commands per OS.
- Zero Python dependencies (stdlib + system ffmpeg/ffprobe).
