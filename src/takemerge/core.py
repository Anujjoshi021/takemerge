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
import struct
import shutil
import statistics
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Optional, Sequence

__version__ = "0.2.0"

AUDIO_EXTENSIONS = {
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff", ".aif",
}

MAX_GAIN_DB = 12.0
EDGE_KEEP_SECONDS = 0.10  # silence kept at the very start/end of a part
DEFAULT_CROSSFADE_MS = 40
MAX_CROSSFADE_MS = 2000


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
# Chapters
# --------------------------------------------------------------------------

@dataclass
class Chapter:
    index: int
    title: str
    start_seconds: float
    end_seconds: float
    source_part: str

    def to_dict(self) -> dict:
        return asdict(self)


def chapter_title_for_part(path: Path, index: int) -> str:
    """Human title from a part file name (``big_1`` -> ``Part 1`` style
    names stay readable; descriptive names are kept)."""
    stem = re.sub(r"[_\-]+", " ", path.stem).strip()
    stem = re.sub(r"\s+", " ", stem)
    if not stem:
        return f"Part {index}"
    # Purely generic stems read better numbered than as raw file names.
    if re.fullmatch(r"(?i)(part|take|segment|chapter|audio|recording|big) ?\d+", stem):
        return f"Part {index}"
    return stem[:1].upper() + stem[1:]


def format_timestamp(seconds: float) -> str:
    """YouTube/podcast chapter timestamp: MM:SS, or HH:MM:SS past an hour."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def build_chapters(parts: Sequence[Path], starts: Sequence[float],
                   final_duration: float) -> list[Chapter]:
    chapters: list[Chapter] = []
    clamped: list[float] = []
    for i, start in enumerate(starts):
        value = 0.0 if i == 0 else min(max(start, clamped[-1] + 0.001),
                                        max(0.0, final_duration - 0.001))
        clamped.append(round(value, 3))
    for i, (part, start) in enumerate(zip(parts, clamped)):
        end = clamped[i + 1] if i + 1 < len(clamped) else round(final_duration, 3)
        chapters.append(Chapter(
            index=i + 1,
            title=chapter_title_for_part(part, i + 1),
            start_seconds=start,
            end_seconds=max(start, end),
            source_part=part.name,
        ))
    return chapters


def _ffmetadata_escape(text: str) -> str:
    return (text.replace("\\", "\\\\").replace("=", "\\=")
            .replace(";", "\\;").replace("#", "\\#")
            .replace("\n", " "))


def write_ffmetadata(chapters: Sequence[Chapter], path: Path) -> Path:
    lines = [";FFMETADATA1", "title=TakeMerge master", ""]
    for chapter in chapters:
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={int(round(chapter.start_seconds * 1000))}",
            f"END={int(round(chapter.end_seconds * 1000))}",
            f"title={_ffmetadata_escape(chapter.title)}",
            "",
        ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def write_wav_cue_chapters(wav: Path, chapters: Sequence[Chapter]) -> bool:
    """Embed chapters in a WAV as standard RIFF ``cue`` points with
    ``LIST/adtl`` labels (ffmpeg's WAV muxer drops chapter metadata, but
    cue markers are what audio editors and ffprobe read). Returns False
    for non-RIFF/RF64 files, where txt/JSON/MP3 chapters still apply."""
    data = bytearray(wav.read_bytes())
    if len(data) < 44 or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
        return False
    if len(data) > 0xFFFFFF00:
        return False
    sample_rate = 48000
    offset = 12
    while offset + 8 <= len(data):
        chunk_id = bytes(data[offset:offset + 4])
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        if chunk_id == b"fmt " and chunk_size >= 8:
            sample_rate = struct.unpack_from("<I", data, offset + 12)[0] or sample_rate
            break
        offset += 8 + chunk_size + (chunk_size % 2)

    cue = b"cue " + struct.pack("<I", 4 + 24 * len(chapters))
    cue += struct.pack("<I", len(chapters))
    for chapter in chapters:
        sample = int(round(chapter.start_seconds * sample_rate))
        cue += struct.pack("<II4sIII", chapter.index, sample, b"data", 0, 0, sample)
    adtl = b"adtl"
    for chapter in chapters:
        text = chapter.title.encode("utf-8") + b"\x00"
        if len(text) % 2:
            text += b"\x00"
        adtl += b"labl" + struct.pack("<I", 4 + len(text))
        adtl += struct.pack("<I", chapter.index) + text
    list_chunk = b"LIST" + struct.pack("<I", len(adtl)) + adtl
    data += cue + list_chunk
    struct.pack_into("<I", data, 4, len(data) - 8)
    wav.write_bytes(bytes(data))
    return True


def write_chapter_files(chapters: Sequence[Chapter],
                        output: Path) -> tuple[Path, Path]:
    """Export ``<stem>.chapters.txt`` (YouTube format) and
    ``<stem>.chapters.json`` (Podcasting 2.0 style) next to the master."""
    txt_path = output.with_suffix(".chapters.txt")
    json_path = output.with_suffix(".chapters.json")
    txt_path.write_text(
        "".join(f"{format_timestamp(c.start_seconds)} {c.title}\n" for c in chapters),
        encoding="utf-8",
    )
    payload = {
        "version": "1.2.0",
        "chapters": [
            {"startTime": c.start_seconds, "endTime": c.end_seconds,
             "title": c.title}
            for c in chapters
        ],
    }
    json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return txt_path, json_path


def map_timestamp_through_segments(timestamp: float,
                                   segments: Sequence[tuple[float, float]]) -> float:
    """Map a time in the original audio to its time after only
    ``segments`` are kept (used to keep chapter starts accurate when the
    dead-air pass removes silence)."""
    kept_before = 0.0
    for start, end in segments:
        if timestamp <= start:
            return kept_before
        if timestamp < end:
            return kept_before + (timestamp - start)
        kept_before += end - start
    return kept_before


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


def _join_wavs(parts: Sequence[Path], out: Path, workdir: Path,
               crossfade_ms: int = DEFAULT_CROSSFADE_MS) -> None:
    """Join processed parts, optionally with a short equal-power-style
    triangular crossfade at each join to hide clicks/room-tone steps.

    The default 40 ms is far shorter than the silence kept at part edges,
    so speech is not overlapped in normal multi-part recordings; it only
    smooths the join. ``0`` disables crossfading (plain concatenation).
    """
    if crossfade_ms <= 0 or len(parts) <= 1:
        _concat_wavs(parts, out, workdir)
        return
    ffmpeg, _ = require_ffmpeg()
    durations = [probe_duration(p) for p in parts]
    fade = crossfade_ms / 1000.0
    if fade >= min(durations):
        raise TakeMergeError(
            f"Crossfade of {crossfade_ms} ms is longer than the shortest "
            f"processed part ({min(durations):.2f}s). Use a smaller "
            "--crossfade-ms value."
        )
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y"]
    for part in parts:
        cmd += ["-i", str(part)]
    graph: list[str] = []
    current = "[0:a]"
    for i in range(1, len(parts)):
        label = "[out]" if i == len(parts) - 1 else f"[x{i}]"
        graph.append(
            f"{current}[{i}:a]acrossfade=d={fade:.3f}:c1=tri:c2=tri{label}"
        )
        current = label
    cmd += ["-filter_complex", ";".join(graph), "-map", "[out]",
            "-ac", "2", "-c:a", "pcm_s16le", str(out)]
    _run_checked(cmd, "Joining parts with crossfades")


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


def _tighten_silences_detailed(path: Path, out: Path, target_pause: float = 0.33,
                               silence_threshold_db: float = -45.0
                               ) -> tuple[float, list[tuple[float, float]]]:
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

    Returns ``(seconds_removed, keep_segments)``. If nothing needed
    tightening, ``out`` is not written and the segments cover the file.
    """
    duration = probe_duration(path)
    silences = detect_silences(path, duration, silence_threshold_db,
                               min_duration=min(0.25, target_pause))
    segments = compute_keep_segments(duration, silences, target_pause)
    kept = sum(end - start for start, end in segments)
    removed = max(0.0, duration - kept)
    if removed < 0.02:
        return 0.0, [(0.0, duration)]
    _trim_to_segments(path, out, segments)
    return removed, segments


def tighten_silences_in_file(path: Path, out: Path, target_pause: float = 0.33,
                             silence_threshold_db: float = -45.0) -> float:
    """Wrapper returning only seconds removed (see detailed version)."""
    removed, _segments = _tighten_silences_detailed(
        path, out, target_pause, silence_threshold_db)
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


def _embed_chapters_wav(wav: Path, metadata_file: Path, out: Path) -> None:
    ffmpeg, _ = require_ffmpeg()
    _run_checked(
        [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(wav),
         "-i", str(metadata_file), "-map", "0:a", "-map_metadata", "1",
         "-map_chapters", "1", "-ac", "2", "-c:a", "pcm_s16le", str(out)],
        "Embedding chapters in WAV",
    )


def _encode_mp3(wav: Path, mp3: Path,
                metadata_file: Optional[Path] = None) -> None:
    ffmpeg, _ = require_ffmpeg()
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(wav)]
    if metadata_file is not None:
        cmd += ["-i", str(metadata_file), "-map", "0:a",
                "-map_metadata", "1", "-map_chapters", "1",
                "-id3v2_version", "3"]
    else:
        cmd += ["-vn"]
    cmd += ["-c:a", "libmp3lame", "-b:a", "192k", str(mp3)]
    _run_checked(cmd, "Encoding MP3")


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
    crossfade_ms: int = DEFAULT_CROSSFADE_MS
    chapters: list[dict] = field(default_factory=list)
    chapters_txt: Optional[str] = None
    chapters_json: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def merge_parts(parts: Sequence[Path], output: Path, preset: Preset,
                target_pause: float = 0.33, clean: str = "gentle",
                make_mp3: bool = True, silence_threshold_db: float = -45.0,
                crossfade_ms: int = DEFAULT_CROSSFADE_MS,
                chapters: bool = True) -> MergeResult:
    require_ffmpeg()
    if not parts:
        raise TakeMergeError("No parts to merge.")
    if not 0 <= crossfade_ms <= MAX_CROSSFADE_MS:
        raise TakeMergeError(
            f"--crossfade-ms must be between 0 and {MAX_CROSSFADE_MS} "
            f"(got {crossfade_ms}). 0 disables crossfades; the default "
            f"{DEFAULT_CROSSFADE_MS} ms only smooths joins."
        )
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
    chapter_list: list[Chapter] = []
    # Preflight: processed/mastered WAV copies live in the temp dir
    # (~0.19 MB per second of audio each). Fail early with a useful
    # message instead of dying mid-merge on a small /tmp.
    temp_root = Path(tempfile.gettempdir())
    try:
        free_bytes = shutil.disk_usage(temp_root).free
    except OSError:
        free_bytes = None
    estimated_bytes = int(input_total * 48000 * 2 * 2 * 4)
    if free_bytes is not None and free_bytes < estimated_bytes:
        raise TakeMergeError(
            f"Not enough free space in temp directory {temp_root} "
            f"({free_bytes / 1e6:.0f} MB free, roughly "
            f"{estimated_bytes / 1e6:.0f} MB needed for this merge). "
            "Point TMPDIR at a larger disk, e.g. "
            "TMPDIR=/path/with/space takemerge merge ..."
        )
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

        processed_durations = [probe_duration(p) for p in processed]
        fade_seconds = crossfade_ms / 1000.0 if len(processed) > 1 else 0.0
        chapter_starts: list[float] = []
        cursor = 0.0
        for i, duration in enumerate(processed_durations):
            chapter_starts.append(max(0.0, cursor - i * fade_seconds))
            cursor += duration

        joined = workdir / "joined.wav"
        _join_wavs(processed, joined, workdir, crossfade_ms)
        mastered = workdir / "mastered.wav"
        _master_loudnorm(joined, mastered, preset)
        # Second dead-air pass (Issue #1): denoise can reveal long pauses
        # that raw-part detection missed. Tighten on the mastered signal,
        # then re-master so loudness/peak targets still hold exactly.
        # Bounded loop: each pass only shortens detected silence.
        for pass_no in range(3):
            tightened = workdir / f"tightened-{pass_no}.wav"
            removed, keep_segments = _tighten_silences_detailed(
                mastered, tightened, target_pause, silence_threshold_db)
            if removed < 0.02:
                break
            kept_total -= removed
            # Keep chapter starts truthful after silence removal.
            chapter_starts = [
                map_timestamp_through_segments(start, keep_segments)
                for start in chapter_starts
            ]
            remastered = workdir / f"remastered-{pass_no}.wav"
            _master_loudnorm(tightened, remastered, preset)
            mastered = remastered
        if chapters:
            chapter_list = build_chapters(
                list(parts), chapter_starts, probe_duration(mastered))
            metadata_file = write_ffmetadata(
                chapter_list, workdir / "chapters.ffmetadata")
            embedded = workdir / "mastered-chapters.wav"
            _embed_chapters_wav(mastered, metadata_file, embedded)
            write_wav_cue_chapters(embedded, chapter_list)
            mastered = embedded
        shutil.copyfile(mastered, output)

    chapters_txt: Optional[Path] = None
    chapters_json: Optional[Path] = None
    if chapters and chapter_list:
        chapters_txt, chapters_json = write_chapter_files(chapter_list, output)

    mp3_path: Optional[Path] = None
    if make_mp3:
        mp3_path = output.with_suffix(".mp3")
        if chapters and chapter_list:
            with tempfile.TemporaryDirectory(prefix="takemerge-") as tmp:
                metadata_file = write_ffmetadata(
                    chapter_list, Path(tmp) / "chapters.ffmetadata")
                _encode_mp3(output, mp3_path, metadata_file)
        else:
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
        crossfade_ms=crossfade_ms,
        chapters=[c.to_dict() for c in chapter_list],
        chapters_txt=str(chapters_txt) if chapters_txt else None,
        chapters_json=str(chapters_json) if chapters_json else None,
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
        f"- **Join crossfade:** {result.crossfade_ms} ms"
        + (" (disabled)" if result.crossfade_ms == 0 else ""),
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
    if result.chapters:
        lines += ["", "## Chapters", "",
                  "| # | Start | End | Title | Source part |",
                  "|---|-------|-----|-------|-------------|"]
        for chapter in result.chapters:
            lines.append(
                f"| {chapter['index']} | {format_timestamp(chapter['start_seconds'])} "
                f"({chapter['start_seconds']:.2f}s) | "
                f"{format_timestamp(chapter['end_seconds'])} | {chapter['title']} | "
                f"{chapter['source_part']} |"
            )
        if result.chapters_txt:
            lines += ["", f"Chapter files: `{result.chapters_txt}` (YouTube format), "
                      f"`{result.chapters_json}` (Podcasting 2.0 JSON). "
                      "Chapters are also embedded in the WAV/MP3 metadata."]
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
        for filt in ("loudnorm", "silencedetect", "afftdn", "deesser", "acompressor", "acrossfade"):
            rows.append((f"filter:{filt}", filt in proc.stdout,
                         "available" if filt in proc.stdout else "missing in this ffmpeg build"))
    temp_root = Path(tempfile.gettempdir())
    try:
        free_gb = shutil.disk_usage(temp_root).free / 1e9
        rows.append(("temp directory", free_gb > 0.2,
                     f"{temp_root} ({free_gb:.1f} GB free; set TMPDIR to a "
                     "larger disk for long merges if this is small)"))
    except OSError:
        rows.append(("temp directory", False, f"{temp_root} (could not check free space)"))
    return rows
