"""Command-line interface for TakeMerge."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .core import (
    PRESETS,
    Preset,
    TakeMergeError,
    __version__,
    analyze_part,
    collect_parts,
    compute_gains,
    doctor_report,
    load_order_file,
    merge_parts,
    write_reports,
)


def _add_part_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "parts", nargs="+",
        help="Audio part files and/or a folder containing them "
             "(natural-sorted: part2 before part10).",
    )
    parser.add_argument(
        "--order", metavar="FILE",
        help="Order/manifest file: one file name per line, or a JSON list. "
             "Overrides natural sorting.",
    )
    parser.add_argument(
        "--pause", type=float, default=0.33, metavar="SECONDS",
        help="Target pause kept when tightening long silences (default: 0.33).",
    )
    parser.add_argument(
        "--silence-threshold", type=float, default=-45.0, metavar="DB",
        help="Silence detection threshold in dB (default: -45).",
    )


def _resolve_parts(args: argparse.Namespace) -> list[Path]:
    if getattr(args, "order", None):
        return load_order_file(args.order, args.parts)
    return collect_parts(args.parts)


def _print_order(parts: list[Path]) -> None:
    print(f"{len(parts)} part(s), in this order:")
    for i, part in enumerate(parts, start=1):
        print(f"  {i:>2}. {part.name}")


def cmd_doctor(_args: argparse.Namespace) -> int:
    print(f"TakeMerge {__version__} — environment check\n")
    all_ok = True
    for name, ok, detail in doctor_report():
        print(f"  {'✅' if ok else '❌'} {name}: {detail}")
        all_ok = all_ok and ok
    print("\nReady to merge." if all_ok else
          "\nSomething above needs fixing before TakeMerge can run.")
    return 0 if all_ok else 1


def cmd_analyze(args: argparse.Namespace) -> int:
    parts = _resolve_parts(args)
    _print_order(parts)
    if args.dry_run:
        print("\nDry run: order preview only, nothing analysed.")
        return 0
    analyses = []
    for part in parts:
        analysis, _ = analyze_part(part, args.pause, args.silence_threshold)
        analyses.append(analysis)
    median = compute_gains(analyses)
    print(f"\nMedian part loudness: {median:.1f} LUFS (parts are gain-matched to this)\n")
    print(f"{'#':>3}  {'Part':<40} {'Dur':>7} {'LUFS':>7} {'Peak':>7} {'Gain':>8}  Long silences")
    for i, a in enumerate(analyses, start=1):
        lufs = f"{a.integrated_lufs:.1f}" if a.integrated_lufs is not None else "  —"
        peak = f"{a.true_peak_dbtp:.1f}" if a.true_peak_dbtp is not None else "  —"
        print(f"{i:>3}  {a.name[:40]:<40} {a.duration_seconds:>6.2f}s {lufs:>7} "
              f"{peak:>7} {a.gain_applied_db:>+7.2f}dB  {len(a.long_silences)}")
        for warning in a.warnings:
            print(f"      ⚠ {warning}")
    return 0


def cmd_merge(args: argparse.Namespace) -> int:
    quiet = getattr(args, "quiet", False)
    parts = _resolve_parts(args)
    if not quiet:
        _print_order(parts)
    if args.dry_run:
        if not quiet:
            print("\nDry run: order preview only, nothing merged.")
        return 0

    base = PRESETS[args.preset]
    preset = Preset(
        name=base.name,
        target_lufs=args.target_lufs if args.target_lufs is not None else base.target_lufs,
        true_peak_dbtp=(args.true_peak if args.true_peak is not None
                        else base.true_peak_dbtp),
        description=base.description,
    )
    clean = "off" if args.no_clean else args.clean

    if not quiet:
        print(f"\nMerging with preset '{preset.name}' "
              f"({preset.target_lufs} LUFS, ceiling {preset.true_peak_dbtp} dBTP), "
              f"pause {args.pause}s, clean={clean}, "
              f"crossfade={args.crossfade_ms}ms, chapters={'on' if args.chapters else 'off'} …")
    result = merge_parts(
        parts,
        Path(args.output),
        preset,
        target_pause=args.pause,
        clean=clean,
        make_mp3=args.mp3,
        silence_threshold_db=args.silence_threshold,
        crossfade_ms=args.crossfade_ms,
        chapters=args.chapters,
    )

    report_paths: tuple[Path, Path] | None = None
    if not args.no_report:
        if args.report and args.report != "auto":
            prefix = Path(args.report).expanduser()
            if prefix.suffix in (".json", ".md"):
                prefix = prefix.with_suffix("")
        else:
            prefix = Path(result.output_wav).with_suffix(".qc")
        report_paths = write_reports(result, prefix)

    if quiet:
        print(f"{result.output_wav}  QC {'PASS' if result.qc_pass else 'FAIL'}")
        return 0 if result.qc_pass else 2

    print("\nParts:")
    for i, part in enumerate(result.parts, start=1):
        print(f"  {i:>2}. {part['name']} — {part['duration_seconds']:.2f}s, "
              f"{part['integrated_lufs']} LUFS in, gain {part['gain_applied_db']:+.2f} dB, "
              f"{len(part['long_silences'])} long silence(s)")
        for warning in part["warnings"]:
            print(f"      ⚠ {warning}")

    print(f"\nOutput: {result.output_wav}"
          + (f"\n        {result.output_mp3}" if result.output_mp3 else ""))
    print(f"Duration: {result.final_duration_seconds:.2f}s "
          f"(inputs {result.input_total_duration_seconds:.2f}s, "
          f"{result.silence_removed_seconds:.2f}s of long silence tightened)")
    print(f"Final loudness: {result.final_integrated_lufs} LUFS "
          f"(target {result.target_lufs}), true peak {result.final_true_peak_dbtp} dBTP")
    if result.chapters:
        print(f"Chapters: {len(result.chapters)} embedded in WAV/MP3 metadata")
        for chapter in result.chapters:
            print(f"  {chapter['index']:>2}. {chapter['start_seconds']:8.2f}s  {chapter['title']}")
        if result.chapters_txt:
            print(f"Chapter files: {result.chapters_txt}\n               {result.chapters_json}")
    print(f"QC: {'PASS ✅' if result.qc_pass else 'FAIL ❌'}")
    for note in result.qc_notes:
        print(f"  - {note}")

    if report_paths is not None:
        json_path, md_path = report_paths
        print(f"QC report: {md_path}\n           {json_path}")
    return 0 if result.qc_pass else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="takemerge",
        description="Record in parts. Publish as one. "
                    "Gain-matched joining + gentle silence tightening + "
                    "two-pass loudness mastering for multi-part voiceovers.",
    )
    parser.add_argument("--version", action="version", version=f"takemerge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check Python/ffmpeg setup.").set_defaults(func=cmd_doctor)

    analyze = sub.add_parser("analyze", help="Measure parts without merging.")
    _add_part_args(analyze)
    analyze.add_argument("--dry-run", action="store_true",
                         help="Only preview the part order.")
    analyze.set_defaults(func=cmd_analyze)

    merge = sub.add_parser("merge", help="Gain-match, tighten, join and master parts.")
    _add_part_args(merge)
    merge.add_argument("-o", "--output", default="merged.wav",
                       help="Output WAV path (default: merged.wav).")
    merge.add_argument("--preset", choices=sorted(PRESETS), default="youtube",
                       help="Loudness preset (default: youtube).")
    merge.add_argument("--target-lufs", type=float, default=None,
                       help="Override the preset loudness target.")
    merge.add_argument("--true-peak", type=float, default=None,
                       help="Override the preset true-peak ceiling (dBTP).")
    merge.add_argument("--clean", choices=["off", "gentle", "strong"], default="gentle",
                       help="Voice-clean strength (default: gentle).")
    merge.add_argument("--no-clean", action="store_true",
                       help="Disable voice cleaning entirely.")
    merge.add_argument("--mp3", action=argparse.BooleanOptionalAction, default=True,
                       help="Also write an MP3 next to the WAV (default: on; --no-mp3 to skip).")
    merge.add_argument("--crossfade-ms", type=int, default=40, metavar="MS",
                       help="Crossfade at each part join in milliseconds "
                            "(default: 40 — smooths clicks without overlapping "
                            "speech; 0 disables).")
    merge.add_argument("--chapters", action=argparse.BooleanOptionalAction,
                       default=True,
                       help="Embed part-boundary chapters in WAV/MP3 metadata "
                            "and export .chapters.txt/.json (default: on; "
                            "--no-chapters to skip).")
    merge.add_argument("--report", nargs="?", const="auto", default="auto", metavar="PREFIX",
                       help="QC report prefix (default: <output>.qc.json/.md).")
    merge.add_argument("--no-report", action="store_true", help="Skip the QC report.")
    merge.add_argument("--dry-run", action="store_true",
                       help="Only preview the part order.")
    merge.add_argument("-q", "--quiet", action="store_true",
                       help="Suppress progress and per-part output; print only "
                            "errors and the final one-line result.")
    merge.set_defaults(func=cmd_merge)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except TakeMergeError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
