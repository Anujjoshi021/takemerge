# TakeMerge

[![CI](https://github.com/Anujjoshi021/takemerge/actions/workflows/ci.yml/badge.svg)](https://github.com/Anujjoshi021/takemerge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![PyPI](https://img.shields.io/pypi/v/takemerge.svg)](https://pypi.org/project/takemerge/)

**Record in parts. Publish as one.**

![TakeMerge demo: pip install, one merge command, QC PASS](docs/demo.gif)

You record your voiceover in pieces — `part1`, `part2`, … `part12`, an intro,
an outro. One part is quiet because you leaned back. Another has a 4-second
gap while you found your place in the script. Joining them by hand in an
editor, matching volumes part by part, takes longer than recording did.

TakeMerge does that job in one command:

```bash
takemerge merge recordings/ -o voiceover.wav --preset youtube
```

It:

1. **Orders parts correctly** — natural sort, so `part2` comes before
   `part10`. Preview with `--dry-run`, or force an exact order with an
   `--order` manifest file.
2. **Gain-matches parts to each other before joining** — each part's
   loudness is measured and matched to the median part, so a quiet take
   isn't buried under a loud one. This is the step plain joiners skip.
3. **Gently tightens over-long silences** to a natural pause
   (default 0.33s), including a second dead-air pass on the mastered
   audio so room-tone pauses revealed by denoise cannot survive. It only ever shortens detected silence — **spoken
   content and repeated lines are never cut**. Those decisions stay yours.
4. **Optionally cleans the voice** — gentle high-pass, light denoise,
   de-essing and soft compression (`--clean gentle|strong|off`).
5. **Crossfades the joins** — a short 40 ms crossfade by default
   (`--crossfade-ms`, `0` disables) smooths clicks and room-tone steps
   between parts without overlapping speech.
6. **Masters loudness properly** — two-pass EBU R128 loudnorm to your
   platform's target with a true-peak ceiling. WAV master + MP3.
7. **Writes chapter markers** from part boundaries (`--chapters`,
   on by default): embedded in the MP3 (ID3 chapters) and WAV
   (RIFF cue points), plus `<name>.chapters.txt` for YouTube
   descriptions and `<name>.chapters.json` (Podcasting 2.0 style).
   Titles come from your file names — name parts `intro.wav`,
   `main_topic.wav`, `outro.wav` and the chapters name themselves.
8. **Writes a QC report** (Markdown + JSON): per-part duration, input LUFS,
   gain applied, long silences, chapters, warnings, and a final
   PASS/FAIL against the loudness/peak target.

Zero Python dependencies: Python 3.10+ standard library plus the system
`ffmpeg`/`ffprobe` you probably already have.

## Install

First install ffmpeg if you don't have it:

| OS | Command |
|----|---------|
| macOS | `brew install ffmpeg` |
| Ubuntu/Debian | `sudo apt install ffmpeg` |
| Windows | `winget install Gyan.FFmpeg` (then reopen your terminal) |

Then install TakeMerge from PyPI:

```bash
pip install takemerge
takemerge doctor   # verifies Python, ffmpeg and required filters
```

Prefer the latest development version? Install from source:

```bash
git clone https://github.com/Anujjoshi021/takemerge.git
cd takemerge
pip install -e .
```

## Quickstart

```bash
# 1. Preview the order and measure your parts (nothing is changed)
takemerge analyze recordings/

# 2. Merge + master for YouTube (-14 LUFS)
takemerge merge recordings/ -o voiceover.wav --preset youtube

# Podcast loudness, no voice cleaning, WAV only (chapters still embedded)
takemerge merge recordings/ -o episode.wav --preset podcast --no-clean --no-mp3

# No crossfade, no chapters — plain joins like v0.1
takemerge merge recordings/ -o voiceover.wav --crossfade-ms 0 --no-chapters

# Longer, gentler joins for music beds / ambience parts
takemerge merge recordings/ -o voiceover.wav --crossfade-ms 250

# Explicit files, custom pause, exact order from a manifest
takemerge merge intro.wav part1.wav part2.wav outro.wav -o final.wav --pause 0.4
takemerge merge recordings/ --order order.txt -o final.wav
```

`order.txt` is one file name per line (`#` comments allowed), or a JSON list.

### Example output

Real output from the bundled demo (`python examples/generate_demo.py`
creates three parts at deliberately different volumes, each with a 2-second
silence inside):

```text
$ takemerge merge demo-parts -o merged.wav --preset youtube
3 part(s), in this order:
   1. part1.wav
   2. part2.wav
   3. part10.wav

Merging with preset 'youtube' (-14.0 LUFS, ceiling -1.5 dBTP), pause 0.33s, clean=gentle, crossfade=40ms, chapters=on …

Parts:
   1. part1.wav — 5.00s, -28.63 LUFS in, gain -5.80 dB, 1 long silence(s)
   2. part2.wav — 5.00s, -40.53 LUFS in, gain +6.10 dB, 1 long silence(s)
   3. part10.wav — 5.00s, -34.43 LUFS in, gain +0.00 dB, 1 long silence(s)

Output: merged.wav
        merged.mp3
Duration: 9.91s (inputs 15.00s, 5.01s of long silence tightened)
Final loudness: -14.01 LUFS (target -14.0), true peak -11.91 dBTP
Chapters: 3 embedded in WAV/MP3 metadata
   1.     0.00s  Part 1
   2.     3.29s  Part 2
   3.     6.58s  Part 3
Chapter files: merged.chapters.txt
               merged.chapters.json
QC: PASS ✅
QC report: merged.qc.md
           merged.qc.json
```

Note `part2` — recorded ~12 LU quieter than `part1` — was lifted +6.10 dB
and `part1` pulled down −5.80 dB *before* joining, so the final master
doesn't have one buried section.

## Real-world test

TakeMerge is dogfooded on real multi-part YouTube voiceovers. On an
8-part, ~10-minute commentary voiceover recorded in separate takes
(597.99s of raw parts):

- Parts were ordered automatically; one part recorded ~2.7 dB louder
  than the rest (−20.47 LUFS vs ≈−23 LUFS) was gain-matched down
  **−2.66 dB** before joining.
- **31.30s** of over-long silence was tightened to natural pauses.
- Final master: **566.69s, −14.00 LUFS, −1.51 dBTP, QC PASS**, with
  **zero pauses ≥ 0.5s** remaining (ffmpeg `silencedetect` at −45 dB).
- Re-run with v0.2.0 (40 ms join crossfades + chapters): **566.45s,
  −14.00 LUFS, −1.51 dBTP, QC PASS, zero pauses ≥ 0.5s**, with
  **8 chapters** embedded in both the WAV (cue points) and MP3
  (ID3 chapters) at the true part boundaries
  (00:00, 01:08, 02:32, 04:12, 04:51, 05:42, 06:25, 08:45).
- That test also found a real bug — 3 leftover pauses in v0.1.0 —
  tracked publicly as
  [Issue #1](https://github.com/Anujjoshi021/takemerge/issues/1) and
  fixed in v0.1.1 with a second dead-air pass on the mastered audio.

## Presets

| Preset | Target | True-peak ceiling | For |
|--------|--------|-------------------|-----|
| `youtube` | −14 LUFS | −1.5 dBTP | YouTube long-form |
| `podcast` | −16 LUFS | −1.5 dBTP | Podcast platforms |
| `shorts` | −14 LUFS | −1.5 dBTP | Shorts / Reels / TikTok |
| `broadcast` | −23 LUFS | −1.0 dBTP | EBU R128 broadcast |

Override with `--target-lufs` and `--true-peak`.

## Commands

| Command | What it does |
|---------|--------------|
| `takemerge doctor` | Check Python, ffmpeg/ffprobe and filters |
| `takemerge analyze <parts…>` | Measure parts, preview order and gains, change nothing |
| `takemerge merge <parts…> -o out.wav` | Gain-match, tighten, clean, join, master, QC report |

Useful flags: `--preset`, `--pause SECONDS`, `--clean off|gentle|strong`,
`--no-clean`, `--mp3/--no-mp3`, `--crossfade-ms MS` (default 40, `0`
disables), `--chapters/--no-chapters`, `--report [PREFIX]`, `--no-report`,
`--order FILE`, `--dry-run`, `-q/--quiet`, `--silence-threshold DB`.
Run `takemerge merge --help` for the full list.

## How is this different?

- **Plain joiners / `ffmpeg concat`** just glue files together. If part 3
  was recorded quieter, it stays quieter — and the final loudnorm can't fix
  one buried section without making the rest too loud.
- **Single-file silence cutters** (e.g. auto-editor) are great at removing
  silence from one recording, but they don't know your video was recorded
  as twelve separate takes at twelve different volumes.
- **TakeMerge is built for the multi-part workflow**: order → measure →
  gain-match parts to *each other* → tighten only over-long pauses →
  master once → prove it with a QC report. And it never deletes speech:
  if you repeated a line, TakeMerge flags nothing and cuts nothing — you
  decide.

## FAQ

**Will it cut my words or repeated lines?**
No. Only detected silence longer than `--pause` is shortened, and the
target pause is always kept. Repeated takes are left exactly as recorded.

**What formats can parts be?**
WAV, MP3, M4A/AAC, FLAC, OGG/Opus, WMA, AIFF — mixed formats in one merge
are fine; everything is converted to a common 48 kHz WAV internally.

**Why is my gain clamped?**
Gain-matching is capped at ±12 dB so a near-silent or clipped part isn't
amplified into noise. The QC report warns when this happens.

**The QC says FAIL. Now what?**
Read `merged.qc.md` — it says whether loudness or true peak missed and by
how much. Usually re-running with a slightly lower `--true-peak` or
checking for a clipped part fixes it.

**Does it need an internet connection or an account?**
No. Everything runs locally with ffmpeg.

**Will the crossfade overlap my words?**
Not with the default. Parts keep a small silence pad at each edge, and
the 40 ms default crossfade sits inside that pad — it only smooths the
join. If your parts start mid-word with no pad, use `--crossfade-ms 0`.
Longer fades (100-500 ms) suit music/ambience parts.

**Where do chapters show up?**
In podcast apps that read ID3 chapters (from the MP3), in audio editors
that read WAV cue markers, and in the exported `.chapters.txt`
(paste into a YouTube description) / `.chapters.json` files. Chapter
starts are corrected for any silence tightening, so they point at the
real part boundaries in the finished file.

**Long merge fails / temp space errors?**
Processed WAV copies live in your temp directory. On machines with a
small `/tmp`, point `TMPDIR` at a larger disk:
`TMPDIR=/path/with/space takemerge merge ...`
`takemerge doctor` reports temp free space, and merges preflight-check
it before starting.

## Roadmap

- [x] Per-part crossfades at joins (`--crossfade-ms`, shipped in v0.2.0)
- [x] Chapter markers from part boundaries (shipped in v0.2.0)
- [x] PyPI release (`pip install takemerge`, shipped with v0.2.0)
- [ ] Loudness-range (LRA) reporting and optional gentle levelling
- [ ] `--watch` folder mode for record-and-drop workflows
- [ ] Windows/macOS packaged binaries for non-Python creators

Ideas and bug reports are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE) © Anuj Joshi
