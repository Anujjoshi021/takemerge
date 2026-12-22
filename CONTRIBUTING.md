# Contributing to TakeMerge

Thanks for helping creators who record in parts. Small, focused pull
requests are very welcome.

## Setup

```bash
git clone https://github.com/Anujjoshi021/takemerge.git
cd takemerge
pip install -e .
takemerge doctor   # checks Python + ffmpeg
```

You need Python 3.10+ and ffmpeg/ffprobe on your PATH
(macOS: `brew install ffmpeg`, Ubuntu: `sudo apt install ffmpeg`,
Windows: `winget install Gyan.FFmpeg`).

## Run the tests

```bash
python -m unittest discover -s tests -v
```

The integration test generates synthetic audio with ffmpeg and merges it
end to end; it skips itself if ffmpeg is missing.

Try the demo:

```bash
python examples/generate_demo.py
takemerge merge demo-parts -o merged.wav
```

## Ground rules

- **Zero Python dependencies.** Standard library + ffmpeg only. This is a
  feature: creators should be able to install TakeMerge anywhere.
- **Never cut spoken content.** Silence tightening may only shorten
  detected silence. Anything that could delete speech needs a very good
  reason and a flag that defaults to off.
- **Honest QC.** If the output misses its loudness/peak target, the report
  must say FAIL. No silent "close enough".
- Add or update tests for behaviour changes, and a CHANGELOG entry under
  "Unreleased".

## Reporting bugs

Use the bug template and include `takemerge doctor` output plus your
`merged.qc.md` if you have one. Please don't upload private recordings;
describe the parts instead, or reproduce with the demo generator.
