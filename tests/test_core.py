"""Unit tests (no ffmpeg needed except the integration test class)."""

import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from takemerge.core import (  # noqa: E402
    PRESETS,
    PartAnalysis,
    __version__,
    SilenceSpan,
    compute_gains,
    compute_keep_segments,
    natural_sort_key,
    parse_loudnorm_json,
    parse_silence_spans,
)


class TestNaturalSort(unittest.TestCase):
    def test_part2_before_part10(self):
        names = ["part10.wav", "part2.wav", "part1.wav", "intro.wav", "outro.wav"]
        self.assertEqual(
            sorted(names, key=natural_sort_key),
            ["intro.wav", "outro.wav", "part1.wav", "part2.wav", "part10.wav"],
        )

    def test_mixed_case_and_numbers(self):
        names = ["Part12.mp3", "part3.mp3", "PART1.mp3"]
        self.assertEqual(
            sorted(names, key=natural_sort_key),
            ["PART1.mp3", "part3.mp3", "Part12.mp3"],
        )


class TestSilenceParsing(unittest.TestCase):
    def test_parse_spans(self):
        stderr = (
            "[silencedetect @ 0x1] silence_start: 1.5\n"
            "[silencedetect @ 0x1] silence_end: 3.5 | silence_duration: 2.0\n"
            "[silencedetect @ 0x1] silence_start: 8.0\n"
        )
        spans = parse_silence_spans(stderr, total_duration=10.0)
        self.assertEqual(spans, [SilenceSpan(1.5, 3.5), SilenceSpan(8.0, 10.0)])

    def test_no_silence(self):
        self.assertEqual(parse_silence_spans("nothing here", 5.0), [])


class TestKeepSegments(unittest.TestCase):
    def test_internal_long_silence_tightened_to_target(self):
        segments = compute_keep_segments(10.0, [SilenceSpan(4.0, 6.0)], target_pause=0.33)
        kept = sum(end - start for start, end in segments)
        self.assertAlmostEqual(kept, 10.0 - (2.0 - 0.33), places=6)
        # Kept silence (before + after the removed middle) equals the target.
        kept_pause = (segments[0][1] - 4.0) + (6.0 - segments[1][0])
        self.assertAlmostEqual(kept_pause, 0.33, places=6)

    def test_short_pause_untouched(self):
        segments = compute_keep_segments(10.0, [SilenceSpan(4.0, 4.3)], target_pause=0.33)
        self.assertEqual(segments, [(0.0, 10.0)])

    def test_leading_and_trailing_trimmed_to_edge_keep(self):
        segments = compute_keep_segments(
            10.0, [SilenceSpan(0.0, 2.0), SilenceSpan(8.0, 10.0)], target_pause=0.33
        )
        kept = sum(end - start for start, end in segments)
        self.assertAlmostEqual(kept, 6.2, places=6)  # 0.1 + 6.0 + 0.1

    def test_fully_silent_part_kept_whole(self):
        segments = compute_keep_segments(5.0, [SilenceSpan(0.0, 5.0)], target_pause=0.33)
        self.assertEqual(segments, [(0.0, 5.0)])


class TestLoudnormParsing(unittest.TestCase):
    def test_parse_measurement(self):
        stderr = (
            "ffmpeg noise\n"
            '{\n\t"input_i" : "-23.45",\n\t"input_tp" : "-3.10",\n'
            '\t"input_lra" : "6.20",\n\t"input_thresh" : "-34.00",\n'
            '\t"target_offset" : "0.12"\n}\n'
        )
        loud = parse_loudnorm_json(stderr)
        self.assertAlmostEqual(loud.integrated_lufs, -23.45)
        self.assertAlmostEqual(loud.true_peak_dbtp, -3.10)
        self.assertAlmostEqual(loud.loudness_range, 6.20)
        self.assertAlmostEqual(loud.target_offset, 0.12)

    def test_parse_silent(self):
        stderr = '{"input_i":"-inf","input_tp":"-inf","input_lra":"0.00","input_thresh":"-70.00"}'
        loud = parse_loudnorm_json(stderr)
        self.assertTrue(math.isinf(loud.integrated_lufs))


class TestPresetsAndGains(unittest.TestCase):
    def test_preset_values(self):
        self.assertEqual(PRESETS["youtube"].target_lufs, -14.0)
        self.assertEqual(PRESETS["podcast"].target_lufs, -16.0)
        self.assertEqual(PRESETS["shorts"].target_lufs, -14.0)
        self.assertEqual(PRESETS["broadcast"].target_lufs, -23.0)
        for preset in PRESETS.values():
            self.assertLessEqual(preset.true_peak_dbtp, -1.0)

    def _analysis(self, name, lufs):
        return PartAnalysis(path=name, name=name, duration_seconds=5.0,
                            integrated_lufs=lufs, true_peak_dbtp=-3.0)

    def test_gain_match_to_median(self):
        analyses = [self._analysis("a.wav", -20.0),
                    self._analysis("b.wav", -26.0),
                    self._analysis("c.wav", -14.0)]
        median = compute_gains(analyses)
        self.assertEqual(median, -20.0)
        self.assertEqual([a.gain_applied_db for a in analyses], [0.0, 6.0, -6.0])

    def test_gain_clamped_with_warning(self):
        analyses = [self._analysis("a.wav", -14.0), self._analysis("b.wav", -40.0)]
        compute_gains(analyses)
        self.assertEqual(analyses[1].gain_applied_db, 12.0)
        self.assertTrue(any("clamped" in w for w in analyses[1].warnings))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe not installed")
class TestIntegrationMerge(unittest.TestCase):
    """Generate synthetic parts at different volumes and merge them."""

    def _make_part(self, path: Path, freq: int, volume_db: int) -> None:
        # 1.5s tone, 2s silence, 1.5s tone = 5s, with a long internal pause.
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1.5:sample_rate=48000",
            "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=2",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1.5:sample_rate=48000",
            "-filter_complex",
            f"[0:a][1:a][2:a]concat=n=3:v=0:a=1,volume={volume_db}dB[out]",
            "-map", "[out]", "-c:a", "pcm_s16le", str(path),
        ]
        subprocess.run(cmd, check=True, capture_output=True, text=True)

    def test_merge_end_to_end(self):
        from takemerge.core import collect_parts, merge_parts, write_reports

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            parts_dir = tmp_path / "parts"
            parts_dir.mkdir()
            # Deliberately different volumes; part10 proves natural sort.
            self._make_part(parts_dir / "part1.wav", 220, -6)
            self._make_part(parts_dir / "part2.wav", 262, -18)
            self._make_part(parts_dir / "part10.wav", 330, -12)

            parts = collect_parts([parts_dir])
            self.assertEqual([p.name for p in parts],
                             ["part1.wav", "part2.wav", "part10.wav"])

            out = tmp_path / "merged.wav"
            result = merge_parts(parts, out, PRESETS["youtube"],
                                 target_pause=0.33, clean="gentle", make_mp3=True)

            self.assertTrue(out.is_file())
            self.assertTrue(Path(result.output_mp3).is_file())
            # Inputs: 15s. Each 2s silence tightens to 0.33s -> ~9.99s.
            self.assertAlmostEqual(result.input_total_duration_seconds, 15.0, delta=0.2)
            self.assertLess(result.final_duration_seconds, 11.0)
            self.assertGreater(result.silence_removed_seconds, 4.0)
            # Mastered loudness near -14 LUFS, peak under ceiling.
            self.assertAlmostEqual(result.final_integrated_lufs, -14.0, delta=0.6)
            self.assertLessEqual(result.final_true_peak_dbtp, -1.2)
            self.assertTrue(result.qc_pass)
            # Quiet part2 must have received positive gain.
            gains = {p["name"]: p["gain_applied_db"] for p in result.parts}
            self.assertGreater(gains["part2.wav"], gains["part1.wav"])

            json_path, md_path = write_reports(result, tmp_path / "merged.qc")
            report = json.loads(json_path.read_text())
            self.assertEqual(len(report["parts"]), 3)
            self.assertIn("PASS", md_path.read_text())



class TestVersion(unittest.TestCase):
    def test_version_matches_release(self):
        self.assertEqual(__version__, "0.1.1")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe not installed")
class TestSecondDeadAirPass(unittest.TestCase):
    """Regression tests for Issue #1: leftover pauses >= 0.5s in the master."""

    def _silences_at_least(self, path, seconds=0.5, threshold_db=-45.0):
        from takemerge.core import detect_silences, probe_duration
        duration = probe_duration(path)
        return [s for s in detect_silences(path, duration, threshold_db,
                                           min_duration=0.25)
                if s.duration >= seconds]

    def test_tighten_silences_in_file_removes_long_pause(self):
        from takemerge.core import probe_duration, tighten_silences_in_file
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "in.wav"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-f", "lavfi", "-i", "sine=frequency=220:duration=1.5:sample_rate=48000",
                "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=0.9",
                "-f", "lavfi", "-i", "sine=frequency=220:duration=1.5:sample_rate=48000",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
                "-map", "[out]", "-c:a", "pcm_s16le", str(src),
            ], check=True, capture_output=True, text=True)
            self.assertEqual(len(self._silences_at_least(src)), 1)
            out = tmp_path / "out.wav"
            removed = tighten_silences_in_file(src, out, target_pause=0.33)
            self.assertGreater(removed, 0.4)
            self.assertEqual(self._silences_at_least(out), [])
            self.assertAlmostEqual(probe_duration(out), 3.33, delta=0.15)

    def test_no_long_pause_is_a_noop(self):
        from takemerge.core import tighten_silences_in_file
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            src = tmp_path / "in.wav"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-f", "lavfi", "-i", "sine=frequency=220:duration=2:sample_rate=48000",
                "-c:a", "pcm_s16le", str(src),
            ], check=True, capture_output=True, text=True)
            out = tmp_path / "out.wav"
            self.assertEqual(tighten_silences_in_file(src, out), 0.0)
            self.assertFalse(out.exists())

    def test_merge_output_has_no_long_pauses(self):
        """Room-tone-filled pause must not survive the master (Issue #1).

        Pause noise sits above the -45 dB raw-part threshold (pass 1
        misses it); voice-clean denoise pushes it below threshold in
        the master, where the second pass must catch it.
        """
        from takemerge.core import merge_parts
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            part = tmp_path / "part1.wav"
            subprocess.run([
                "ffmpeg", "-hide_banner", "-nostdin", "-y",
                "-f", "lavfi", "-i", "sine=frequency=220:duration=2:sample_rate=48000",
                "-f", "lavfi", "-i",
                "anoisesrc=color=white:duration=1.2:sample_rate=48000:amplitude=0.01",
                "-f", "lavfi", "-i", "sine=frequency=220:duration=2:sample_rate=48000",
                "-filter_complex", "[0:a][1:a][2:a]concat=n=3:v=0:a=1[out]",
                "-map", "[out]", "-ac", "1", "-c:a", "pcm_s16le", str(part),
            ], check=True, capture_output=True, text=True)
            out = tmp_path / "merged.wav"
            result = merge_parts([part], out, PRESETS["youtube"],
                                 target_pause=0.33, clean="gentle",
                                 make_mp3=False)
            self.assertTrue(result.qc_pass)
            self.assertEqual(self._silences_at_least(out), [])


if __name__ == "__main__":
    unittest.main()
