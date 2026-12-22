#!/usr/bin/env python3
"""Generate synthetic demo parts so you can try TakeMerge without recordings.

Creates ``demo-parts/part1.wav`` … ``part10.wav`` style files: short tones
standing in for speech, at deliberately different volumes, each with an
over-long silence in the middle. Then merge them:

    python examples/generate_demo.py
    takemerge analyze demo-parts
    takemerge merge demo-parts -o merged.wav --preset youtube
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

# (file name, tone Hz, volume dB) — volumes differ on purpose.
DEMO_PARTS = [
    ("part1.wav", 220, -6),
    ("part2.wav", 262, -18),   # the quiet one — gain-matching should lift it
    ("part10.wav", 330, -12),  # proves natural sort: after part2, not after part1
]


def main() -> int:
    if not shutil.which("ffmpeg"):
        print("ffmpeg not found. Install it first, then re-run. "
              "See the README, or run: takemerge doctor")
        return 1
    out_dir = Path("demo-parts")
    out_dir.mkdir(exist_ok=True)
    for name, freq, volume_db in DEMO_PARTS:
        # 1.5s tone + 2s silence + 1.5s tone.
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1.5:sample_rate=48000",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1.5:sample_rate=48000",
            "-filter_complex",
            f"[0:a][1:a][2:a]concat=n=3:v=0:a=1,volume={volume_db}dB[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(out_dir / name),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        print(f"wrote {out_dir / name} (tone {freq} Hz at {volume_db} dB, 2s silence inside)")
    print("\nNow try:\n  takemerge analyze demo-parts\n"
          "  takemerge merge demo-parts -o merged.wav --preset youtube")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
