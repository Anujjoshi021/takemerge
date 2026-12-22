"""Core logic for TakeMerge.

TakeMerge joins voiceover/podcast parts that were recorded in pieces.
It gain-matches the parts to each other *before* joining, gently tightens
over-long silences (never touching spoken content), optionally applies a
gentle voice-clean preset, and masters the result with two-pass EBU R128
loudness normalisation.

Zero Python dependencies: standard library plus system ``ffmpeg``/``ffprobe``.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import statistics
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

__version__ = "0.1.1"

AUDIO_EXTENSIONS = {
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff", ".aif",
}

MAX_GAIN_DB = 12.0
EDGE_KEEP_SECONDS = 0.10  # silence kept at the very start/end of a part


class TakeMergeError(Exception):
    """User-facing error with a friendly message."""


@dataclass(frozen=True)
class Preset:
    name: str
    target_lufs: float
    true_peak_dbtp: float
    description: str


PRESETS: dict[str, Preset] = {
    "youtube": Preset("youtube", -14.0, -1.5, "YouTube long-form video"),
    "podcast": Preset("podcast", -16.0, -1.5, "Podcast platforms (Apple/Spotify spoken word)"),
    "shorts": Preset("shorts", -14.0, -1.5, "Shorts / Reels / TikTok"),
    "broadcast": Preset("broadcast", -23.0, -1.0, "EBU R128 broadcast"),
}


# --------------------------------------------------------------------------
# Ordering
# --------------------------------------------------------------------------

def natural_sort_key(name: str) -> list:
    """Sort key so ``part2`` comes before ``part10``."""
    parts = re.split(r"(\d+)", name.lower())
    return [int(p) if p.isdigit() else p for p in parts]


def collect_parts(inputs: Sequence[str | Path]) -> list[Path]:
    """Expand files/folders into a naturally sorted list of audio parts."""
    found: list[Path] = []
    for raw in inputs:
        path = Path(raw).expanduser()
        if not path.exists():
            raise TakeMergeError(f"Not found: {path}")
        if path.is_dir():
            in_dir = [p for p in path.iterdir()
                      if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS]
            if not in_dir:
                raise TakeMergeError(f"No audio files found in folder: {path}")
            found.extend(in_dir)
        else:
            if path.suffix.lower() not in AUDIO_EXTENSIONS:
                raise TakeMergeError(
                    f"Unsupported file type: {path} "
                    f"(supported: {', '.join(sorted(AUDIO_EXTENSIONS))})"
                )
            found.append(path)
    # De-duplicate while keeping it simple, then natural-sort by file name.
    unique = list(dict.fromkeys(p.resolve() for p in found))
    unique.sort(key=lambda p: natural_sort_key(p.name))
    return unique


def load_order_file(order_file: str | Path, base_inputs: Sequence[str | Path]) -> list[Path]:
    """Read an explicit order/manifest file.

    Format: one file name or path per line (``#`` comments allowed),
    or a JSON list of strings. Names are resolved relative to the
    manifest's folder first, then the current directory, then any
    folder passed on the command line.
    """
    manifest = Path(order_file).expanduser()
    if not manifest.is_file():
        raise TakeMergeError(f"Order file not found: {manifest}")
    text = manifest.read_text(encoding="utf-8").strip()
    entries: list[str]
    if text.startswith("["):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TakeMergeError(f"Order file is not valid JSON: {manifest} ({exc})") from exc
        entries = [str(item) for item in data]
    else:
        entries = [line.strip() for line in text.splitlines()
                   if line.strip() and not line.strip().startswith("#")]
    if not entries:
        raise TakeMergeError(f"Order file is empty: {manifest}")

    search_dirs = [manifest.parent, Path.cwd()]
    search_dirs += [Path(p) for p in base_inputs if Path(p).is_dir()]

    resolved: list[Path] = []
    for entry in entries:
        candidate = Path(entry).expanduser()
        if candidate.is_file():
            resolved.append(candidate.resolve())
            continue
        for directory in search_dirs:
            trial = directory / entry
            if trial.is_file():
                resolved.append(trial.resolve())
                break
        else:
            raise TakeMergeError(f"Order file lists a file that does not exist: {entry}")
    return resolved


# --------------------------------------------------------------------------
# ffmpeg helpers
# --------------------------------------------------------------------------

def require_ffmpeg() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        missing = " and ".join(
            name for name, found in (("ffmpeg", ffmpeg), ("ffprobe", ffprobe)) if not found
        )
        raise TakeMergeError(
            f"{missing} not found on PATH. TakeMerge needs ffmpeg installed:\n"
            "  macOS:   brew install ffmpeg\n"
            "  Ubuntu:  sudo apt install ffmpeg\n"
            "  Windows: winget install Gyan.FFmpeg  (then reopen your terminal)\n"
            "Run `takemerge doctor` to check your setup."
        )
    return ffmpeg, ffprobe


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _run_checked(cmd: Sequence[str], what: str) -> subprocess.CompletedProcess:
    proc = _run(cmd)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-8:])
        raise TakeMergeError(f"{what} failed.\n{tail}")
    return proc


def probe_duration(path: Path) -> float:
    _, ffprobe = require_ffmpeg()
    proc = _run_checked(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "json", str(path)],
        f"Probing {path.name}",
    )
    try:
        return float(json.loads(proc.stdout)["format"]["duration"])
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        raise TakeMergeError(f"Could not read duration of {path}") from exc


@dataclass
class Loudness:
    integrated_lufs: float
    true_peak_dbtp: float
    loudness_range: float
    threshold: float
    target_offset: float = 0.0


def parse_loudnorm_json(stderr: str) -> Loudness:
    """Extract the loudnorm measurement JSON from ffmpeg stderr."""
    blocks = re.findall(r"\{[^{}]*\}", stderr, flags=re.DOTALL)
    for block in reversed(blocks):
        try:
            data = json.loads(block)
        except json.JSONDecodeError:
            continue
        if "input_i" in data:
            def num(key: str) -> float:
                value = str(data.get(key, "nan")).strip()
                if value in ("-inf", "inf", "nan"):
                    return float(value.replace("inf", "inf")) if value != "nan" else math.nan
                return float(value)
            return Loudness(
                integrated_lufs=num("input_i"),
                true_peak_dbtp=num("input_tp"),
                loudness_range=num("input_lra"),
                threshold=num("input_thresh"),
                target_offset=num("target_offset") if "target_offset" in data else 0.0,
            )
    raise TakeMergeError("Could not parse loudness measurement from ffmpeg output.")


def measure_loudness(path: Path, target_lufs: float = -14.0,
                     true_peak: float = -1.5) -> Loudness:
    ffmpeg, _ = require_ffmpeg()
    proc = _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-vn",
         "-af", f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=11:print_format=json",
         "-f", "null", "-"],
        f"Measuring loudness of {path.name}",
    )
    return parse_loudnorm_json(proc.stderr)


@dataclass(frozen=True)
class SilenceSpan:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)


_SILENCE_START = re.compile(r"silence_start:\s*([\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*([\d.]+)")


def parse_silence_spans(stderr: str, total_duration: float) -> list[SilenceSpan]:
    spans: list[SilenceSpan] = []
    pending_start: Optional[float] = None
    for line in stderr.splitlines():
        start_match = _SILENCE_START.search(line)
        end_match = _SILENCE_END.search(line)
        if start_match:
            pending_start = float(start_match.group(1))
        elif end_match and pending_start is not None:
            spans.append(SilenceSpan(pending_start, float(end_match.group(1))))
            pending_start = None
    if pending_start is not None:
        spans.append(SilenceSpan(pending_start, total_duration))
    return spans


def detect_silences(path: Path, duration: float, threshold_db: float = -45.0,
                    min_duration: float = 0.25) -> list[SilenceSpan]:
    ffmpeg, _ = require_ffmpeg()
    proc = _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path), "-vn",
         "-af", f"silencedetect=noise={threshold_db}dB:d={min_duration}",
         "-f", "null", "-"],
        f"Detecting silences in {path.name}",
    )
    return parse_silence_spans(proc.stderr, duration)


def compute_keep_segments(duration: float, silences: Sequence[SilenceSpan],
                          target_pause: float) -> list[tuple[float, float]]:
    """Segments of audio to keep after tightening over-long silences.

    Internal silences longer than ``target_pause`` are shortened to exactly
    ``target_pause``. Leading/trailing silence is shortened to a small edge
    keep. Spoken content is never removed: only detected silence is trimmed.
    """
    if duration <= 0:
        return []
    removals: list[tuple[float, float]] = []
    for span in silences:
        start, end = max(0.0, span.start), min(duration, span.end)
        if end - start <= 0:
            continue
        is_leading = start <= 0.01
        is_trailing = end >= duration - 0.01
        if is_leading and is_trailing:
            continue  # whole part is silence; keep it, QC will flag it
        if is_leading:
            keep_until = min(end, EDGE_KEEP_SECONDS)
            if end > keep_until:
                removals.append((keep_until, end))
        elif is_trailing:
            keep_from = max(start, duration - EDGE_KEEP_SECONDS)
            if keep_from > start:
                removals.append((start, keep_from))
        elif end - start > target_pause:
            # Keep target_pause centred in the gap.
            # Remove the excess from the middle, keeping target_pause total.
            removals.append((start + target_pause / 2, end - target_pause / 2))

    removals.sort()
    segments: list[tuple[float, float]] = []
    cursor = 0.0
    for rem_start, rem_end in removals:
        if rem_start > cursor:
            segments.append((cursor, rem_start))
        cursor = max(cursor, rem_end)
    if cursor < duration:
        segments.append((cursor, duration))
    # Drop slivers that would only cause clicks.
    segments = [(s, e) for s, e in segments if e - s > 0.02]
    return segments or [(0.0, duration)]


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------

@dataclass
class PartAnalysis:
    path: str
    name: str
    duration_seconds: float
    integrated_lufs: Optional[float]
    true_peak_dbtp: Optional[float]
    long_silences: list[dict] = field(default_factory=list)
    gain_applied_db: float = 0.0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def analyze_part(path: Path, target_pause: float = 0.33,
                 silence_threshold_db: float = -45.0) -> tuple[PartAnalysis, list[SilenceSpan]]:
    duration = probe_duration(path)
    loud = measure_loudness(path)
    silences = detect_silences(path, duration, silence_threshold_db)
    long_silences = [s for s in silences if s.duration > target_pause]

    warnings: list[str] = []
    lufs = loud.integrated_lufs if math.isfinite(loud.integrated_lufs) else None
    peak = loud.true_peak_dbtp if math.isfinite(loud.true_peak_dbtp) else None
    if lufs is None:
        warnings.append("Part appears silent or near-silent (no measurable loudness).")
    if peak is not None and peak > -1.0:
        warnings.append(f"True peak {peak:.1f} dBTP is close to clipping.")
    if duration < 1.0:
        warnings.append("Part is shorter than 1 second — check it is not a stray file.")

    analysis = PartAnalysis(
        path=str(path),
        name=path.name,
        duration_seconds=round(duration, 3),
        integrated_lufs=round(lufs, 2) if lufs is not None else None,
        true_peak_dbtp=round(peak, 2) if peak is not None else None,
        long_silences=[
            {"start": round(s.start, 3), "end": round(s.end, 3),
             "duration": round(s.duration, 3)}
            for s in long_silences
        ],
        warnings=warnings,
    )
    return analysis, silences


def compute_gains(analyses: Sequence[PartAnalysis]) -> float:
    """Gain-match parts to their median loudness. Returns the median LUFS."""
    measurable = [a.integrated_lufs for a in analyses if a.integrated_lufs is not None]
    if not measurable:
        raise TakeMergeError("None of the parts has measurable loudness — are they silent?")
    median = statistics.median(measurable)
    for analysis in analyses:
        if analysis.integrated_lufs is None:
            analysis.gain_applied_db = 0.0
            continue
        wanted = median - analysis.integrated_lufs
        applied = max(-MAX_GAIN_DB, min(MAX_GAIN_DB, wanted))
        analysis.gain_applied_db = round(applied, 2)
        if abs(wanted) > MAX_GAIN_DB:
            analysis.warnings.append(
                f"Gain match wanted {wanted:+.1f} dB but was clamped to "
                f"{applied:+.1f} dB; re-record this part closer to the others if you can."
            )
    return median


# --------------------------------------------------------------------------
# Processing
# --------------------------------------------------------------------------

CLEAN_PRESETS: dict[str, str] = {
    "off": "",
    # Gentle, generic voice cleanup: rumble cut, light FFT denoise,
    # mild de-essing, soft compression. Tunable via --clean.
    "gentle": (
        "highpass=f=70,"
        "afftdn=nf=-25,"
        "deesser=i=0.35,"
        "acompressor=threshold=-18dB:ratio=2.5:attack=10:release=200:makeup=1"
    ),
    "strong": (
        "highpass=f=85,"
        "afftdn=nf=-20,"
        "deesser=i=0.5,"
        "acompressor=threshold=-20dB:ratio=3.5:attack=8:release=180:makeup=1.5"
    ),
}


def _process_part(path: Path, out: Path, gain_db: float,
                  segments: Sequence[tuple[float, float]], clean: str) -> None:
    ffmpeg, _ = require_ffmpeg()
    chain = []
    if CLEAN_PRESETS.get(clean):
        chain.append(CLEAN_PRESETS[clean])
    if abs(gain_db) > 0.01:
        chain.append(f"volume={gain_db:.2f}dB")
    chain.append("aresample=48000")
    base = ",".join(chain)

    if len(segments) <= 1:
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(path),
               "-vn", "-af", base, "-ac", "2", "-c:a", "pcm_s16le", str(out)]
    else:
        labels = "".join(f"[s{i}]" for i in range(len(segments)))
        graph = [f"[0:a]{base},asplit={len(segments)}{labels}"]
        trimmed = []
        for i, (start, end) in enumerate(segments):
            graph.append(f"[s{i}]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[t{i}]")
            trimmed.append(f"[t{i}]")
        graph.append(f"{''.join(trimmed)}concat=n={len(segments)}:v=0:a=1[out]")
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(path),
               "-vn", "-filter_complex", ";".join(graph), "-map", "[out]",
               "-ac", "2", "-c:a", "pcm_s16le", str(out)]
    _run_checked(cmd, f"Processing {path.name}")


def _concat_wavs(parts: Sequence[Path], out: Path, workdir: Path) -> None:
    ffmpeg, _ = require_ffmpeg()
    list_file = workdir / "concat.txt"
    list_file.write_text(
        "".join(f"file '{p.as_posix()}'\n" for p in parts), encoding="utf-8"
    )
    _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0",
         "-i", str(list_file), "-c:a", "pcm_s16le", str(out)],
        "Joining parts",
    )


def _trim_to_segments(path: Path, out: Path,
                      segments: Sequence[tuple[float, float]]) -> None:
    """Write only ``segments`` of ``path`` to ``out``, concatenated."""
    ffmpeg, _ = require_ffmpeg()
    if len(segments) <= 1:
        start, end = segments[0] if segments else (0.0, probe_duration(path))
        _run_checked(
            [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(path), "-vn",
             "-af", f"atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS,aresample=48000",
             "-ac", "2", "-c:a", "pcm_s16le", str(out)],
            "Trimming audio",
        )
        return
    labels = "".join(f"[s{i}]" for i in range(len(segments)))
    graph = [f"[0:a]aresample=48000,asplit={len(segments)}{labels}"]
    trimmed = []
    for i, (start, end) in enumerate(segments):
        graph.append(f"[s{i}]atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS[t{i}]")
        trimmed.append(f"[t{i}]")
    graph.append(f"{''.join(trimmed)}concat=n={len(segments)}:v=0:a=1[out]")
    _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(path), "-vn",
         "-filter_complex", ";".join(graph), "-map", "[out]",
         "-ac", "2", "-c:a", "pcm_s16le", str(out)],
        "Trimming audio",
    )


def tighten_silences_in_file(path: Path, out: Path, target_pause: float = 0.33,
                             silence_threshold_db: float = -45.0) -> float:
    """Second dead-air pass on an already-joined/mastered file.

    Why this exists (Issue #1): the per-part pass detects silence in the
    *raw* parts. Pauses filled with room tone above the threshold are not
    detected there, but the voice-clean denoise then pushes that room tone
    below the threshold — so a long pause can survive into the master even
    though every raw part was tightened. Re-detecting on the mastered audio
    (the exact signal listeners hear, at the exact threshold QC uses) and
    shortening only detected silence closes that gap. The target pause is
    kept centred in each gap, so soft word endings keep ~target/2 of pad
    on each side and spoken content is never removed.

    Returns seconds of silence removed (0.0 if nothing needed tightening,
    in which case ``out`` is not written).
    """
    duration = probe_duration(path)
    silences = detect_silences(path, duration, silence_threshold_db,
                               min_duration=min(0.25, target_pause))
    segments = compute_keep_segments(duration, silences, target_pause)
    kept = sum(end - start for start, end in segments)
    removed = max(0.0, duration - kept)
    if removed < 0.02:
        return 0.0
    _trim_to_segments(path, out, segments)
    return removed


def _master_loudnorm(joined: Path, out: Path, preset: Preset) -> Loudness:
    """Two-pass loudnorm: measure, then apply with measured values."""
    ffmpeg, _ = require_ffmpeg()
    measured = measure_loudness(joined, preset.target_lufs, preset.true_peak_dbtp)
    if not math.isfinite(measured.integrated_lufs):
        raise TakeMergeError("Joined audio has no measurable loudness — are the parts silent?")
    loudnorm = (
        f"loudnorm=I={preset.target_lufs}:TP={preset.true_peak_dbtp}:LRA=11:"
        f"measured_I={measured.integrated_lufs}:measured_TP={measured.true_peak_dbtp}:"
        f"measured_LRA={measured.loudness_range}:measured_thresh={measured.threshold}:"
        f"offset={measured.target_offset}:linear=true,aresample=48000"
    )
    _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(joined), "-vn",
         "-af", loudnorm, "-ac", "2", "-c:a", "pcm_s16le", str(out)],
        "Mastering loudness",
    )
    return measured


def _encode_mp3(wav: Path, mp3: Path) -> None:
    ffmpeg, _ = require_ffmpeg()
    _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(wav), "-vn",
         "-c:a", "libmp3lame", "-b:a", "192k", str(mp3)],
        "Encoding MP3",
    )


@dataclass
class MergeResult:
    output_wav: str
    output_mp3: Optional[str]
    preset: str
    target_lufs: float
    true_peak_ceiling_dbtp: float
    median_part_lufs: float
    final_integrated_lufs: Optional[float]
    final_true_peak_dbtp: Optional[float]
    final_duration_seconds: float
    input_total_duration_seconds: float
    silence_removed_seconds: float
    qc_pass: bool
    qc_notes: list[str]
    parts: list[dict]

    def to_dict(self) -> dict:
        return asdict(self)


def merge_parts(parts: Sequence[Path], output: Path, preset: Preset,
                target_pause: float = 0.33, clean: str = "gentle",
                make_mp3: bool = True, silence_threshold_db: float = -45.0) -> MergeResult:
    require_ffmpeg()
    if not parts:
        raise TakeMergeError("No parts to merge.")
    output = output.expanduser()
    if output.suffix.lower() != ".wav":
        output = output.with_suffix(".wav")
    output.parent.mkdir(parents=True, exist_ok=True)

    analyses: list[PartAnalysis] = []
    all_silences: list[list[SilenceSpan]] = []
    for part in parts:
        analysis, silences = analyze_part(part, target_pause, silence_threshold_db)
        analyses.append(analysis)
        all_silences.append(silences)
    median_lufs = compute_gains(analyses)

    input_total = sum(a.duration_seconds for a in analyses)
    with tempfile.TemporaryDirectory(prefix="takemerge-") as tmp:
        workdir = Path(tmp)
        processed: list[Path] = []
        kept_total = 0.0
        for i, (part, analysis, silences) in enumerate(zip(parts, analyses, all_silences)):
            segments = compute_keep_segments(analysis.duration_seconds, silences, target_pause)
            kept_total += sum(end - start for start, end in segments)
            processed_path = workdir / f"part-{i:04d}.wav"
            _process_part(part, processed_path, analysis.gain_applied_db, segments, clean)
            processed.append(processed_path)

        joined = workdir / "joined.wav"
        _concat_wavs(processed, joined, workdir)
        mastered = workdir / "mastered.wav"
        _master_loudnorm(joined, mastered, preset)
        # Second dead-air pass (Issue #1): denoise can reveal long pauses
        # that raw-part detection missed. Tighten on the mastered signal,
        # then re-master so loudness/peak targets still hold exactly.
        # Bounded loop: each pass only shortens detected silence.
        for pass_no in range(3):
            tightened = workdir / f"tightened-{pass_no}.wav"
            removed = tighten_silences_in_file(
                mastered, tightened, target_pause, silence_threshold_db)
            if removed < 0.02:
                break
            kept_total -= removed
            remastered = workdir / f"remastered-{pass_no}.wav"
            _master_loudnorm(tightened, remastered, preset)
            mastered = remastered
        shutil.copyfile(mastered, output)

    mp3_path: Optional[Path] = None
    if make_mp3:
        mp3_path = output.with_suffix(".mp3")
        _encode_mp3(output, mp3_path)

    final = measure_loudness(output, preset.target_lufs, preset.true_peak_dbtp)
    final_duration = probe_duration(output)
    final_lufs = final.integrated_lufs if math.isfinite(final.integrated_lufs) else None
    final_peak = final.true_peak_dbtp if math.isfinite(final.true_peak_dbtp) else None

    notes: list[str] = []
    qc_pass = True
    if final_lufs is None or abs(final_lufs - preset.target_lufs) > 0.5:
        qc_pass = False
        notes.append(
            f"Final loudness {final_lufs} LUFS is more than 0.5 LU from "
            f"the {preset.target_lufs} LUFS target."
        )
    else:
        notes.append(f"Final loudness within 0.5 LU of the {preset.target_lufs} LUFS target.")
    if final_peak is not None and final_peak > preset.true_peak_dbtp + 0.3:
        qc_pass = False
        notes.append(
            f"True peak {final_peak:.1f} dBTP exceeds the "
            f"{preset.true_peak_dbtp} dBTP ceiling."
        )
    else:
        notes.append(f"True peak at or below the {preset.true_peak_dbtp} dBTP ceiling.")

    return MergeResult(
        output_wav=str(output),
        output_mp3=str(mp3_path) if mp3_path else None,
        preset=preset.name,
        target_lufs=preset.target_lufs,
        true_peak_ceiling_dbtp=preset.true_peak_dbtp,
        median_part_lufs=round(median_lufs, 2),
        final_integrated_lufs=round(final_lufs, 2) if final_lufs is not None else None,
        final_true_peak_dbtp=round(final_peak, 2) if final_peak is not None else None,
        final_duration_seconds=round(final_duration, 3),
        input_total_duration_seconds=round(input_total, 3),
        silence_removed_seconds=round(max(0.0, input_total - kept_total), 3),
        qc_pass=qc_pass,
        qc_notes=notes,
        parts=[a.to_dict() for a in analyses],
    )


# --------------------------------------------------------------------------
# QC report
# --------------------------------------------------------------------------

def write_reports(result: MergeResult, report_prefix: Path) -> tuple[Path, Path]:
    """Write ``<prefix>.json`` and ``<prefix>.md`` QC reports."""
    json_path = Path(f"{report_prefix}.json")
    md_path = Path(f"{report_prefix}.md")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")

    status = "PASS ✅" if result.qc_pass else "FAIL ❌"
    lines = [
        "# TakeMerge QC report",
        "",
        f"- **Result:** {status}",
        f"- **Output:** `{result.output_wav}`"
        + (f" (+ `{result.output_mp3}`)" if result.output_mp3 else ""),
        f"- **Preset:** {result.preset} (target {result.target_lufs} LUFS, "
        f"true-peak ceiling {result.true_peak_ceiling_dbtp} dBTP)",
        f"- **Final loudness:** {result.final_integrated_lufs} LUFS",
        f"- **Final true peak:** {result.final_true_peak_dbtp} dBTP",
        f"- **Final duration:** {result.final_duration_seconds:.2f}s "
        f"(inputs totalled {result.input_total_duration_seconds:.2f}s; "
        f"{result.silence_removed_seconds:.2f}s of over-long silence tightened)",
        f"- **Median part loudness before gain-matching:** {result.median_part_lufs} LUFS",
        "",
        "## Parts",
        "",
        "| # | Part | Duration | Input LUFS | Gain applied | Long silences | Warnings |",
        "|---|------|----------|------------|--------------|---------------|----------|",
    ]
    for i, part in enumerate(result.parts, start=1):
        warnings = "; ".join(part["warnings"]) or "—"
        lines.append(
            f"| {i} | {part['name']} | {part['duration_seconds']:.2f}s | "
            f"{part['integrated_lufs']} | {part['gain_applied_db']:+.2f} dB | "
            f"{len(part['long_silences'])} | {warnings} |"
        )
    lines += ["", "## QC notes", ""]
    lines += [f"- {note}" for note in result.qc_notes]
    lines += [
        "",
        "_TakeMerge never cuts spoken content. Only detected silence longer "
        "than the target pause is tightened; repeated lines are left for you "
        "to decide on._",
        "",
    ]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


def doctor_report() -> list[tuple[str, bool, str]]:
    """(check, ok, detail) rows for `takemerge doctor`."""
    import platform
    import sys

    rows: list[tuple[str, bool, str]] = [
        ("Python", sys.version_info >= (3, 10),
         f"{platform.python_version()} (need 3.10+)"),
    ]
    for tool in ("ffmpeg", "ffprobe"):
        found = shutil.which(tool)
        if found:
            proc = _run([found, "-version"])
            first = proc.stdout.splitlines()[0] if proc.stdout else found
            rows.append((tool, True, first))
        else:
            rows.append((tool, False, "not found on PATH — see README install steps"))
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        proc = _run([ffmpeg, "-hide_banner", "-filters"])
        for filt in ("loudnorm", "silencedetect", "afftdn", "deesser", "acompressor"):
            rows.append((f"filter:{filt}", filt in proc.stdout,
                         "available" if filt in proc.stdout else "missing in this ffmpeg build"))
    return rows
