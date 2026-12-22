# Examples

## Demo parts

```bash
python examples/generate_demo.py
takemerge merge demo-parts -o merged.wav --preset youtube
```

`generate_demo.py` creates three synthetic parts (`part1`, `part2`,
`part10`) at deliberately different volumes, each with a 2-second silence
inside, so you can see natural-sort ordering, gain-matching and silence
tightening in one run. Expected result: ~9.99s output at about
-14 LUFS with a QC PASS report (`merged.qc.md`).

Requires `ffmpeg` on your PATH, same as TakeMerge itself.
