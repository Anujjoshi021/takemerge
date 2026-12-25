"""CLI unit tests (no ffmpeg needed)."""

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from takemerge import cli  # noqa: E402
from takemerge.core import MergeResult, TakeMergeError  # noqa: E402


def _fake_result(output_wav: Path, *, qc_pass: bool = True) -> MergeResult:
    return MergeResult(
        output_wav=str(output_wav),
        output_mp3=None,
        preset="youtube",
        target_lufs=-14.0,
        true_peak_ceiling_dbtp=-1.5,
        median_part_lufs=-18.0,
        final_integrated_lufs=-14.0 if qc_pass else -20.0,
        final_true_peak_dbtp=-2.0,
        final_duration_seconds=9.5,
        input_total_duration_seconds=10.0,
        silence_removed_seconds=0.5,
        qc_pass=qc_pass,
        qc_notes=[] if qc_pass else ["Loudness missed target"],
        parts=[
            {
                "name": "part1.wav",
                "duration_seconds": 5.0,
                "integrated_lufs": -18.0,
                "gain_applied_db": 0.0,
                "long_silences": [],
                "warnings": [],
            },
            {
                "name": "part2.wav",
                "duration_seconds": 5.0,
                "integrated_lufs": -18.0,
                "gain_applied_db": 0.0,
                "long_silences": [],
                "warnings": [],
            },
        ],
    )


class TestMergeQuietFlag(unittest.TestCase):
    def _make_parts(self, root: Path) -> list[Path]:
        p1 = root / "part1.wav"
        p2 = root / "part2.wav"
        p1.write_bytes(b"")
        p2.write_bytes(b"")
        return [p1, p2]

    def test_quiet_suppresses_per_part_listing_and_prints_one_line_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = self._make_parts(root)
            out = root / "merged.wav"
            fake = _fake_result(out, qc_pass=True)

            for flag in ("--quiet", "-q"):
                with self.subTest(flag=flag):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with (
                        mock.patch.object(cli, "merge_parts", return_value=fake),
                        redirect_stdout(stdout),
                        redirect_stderr(stderr),
                    ):
                        code = cli.main(
                            ["merge", str(parts[0]), str(parts[1]), "-o", str(out), flag]
                        )

                    self.assertEqual(code, 0)
                    self.assertEqual(stderr.getvalue(), "")
                    lines = stdout.getvalue().splitlines()
                    self.assertEqual(len(lines), 1)
                    self.assertIn(str(out), lines[0])
                    self.assertIn("QC PASS", lines[0])
                    self.assertNotIn("part1.wav", stdout.getvalue())
                    self.assertNotIn("part2.wav", stdout.getvalue())
                    self.assertNotIn("Parts:", stdout.getvalue())
                    # QC reports are still written unless --no-report is passed.
                    self.assertTrue(out.with_suffix(".qc.json").is_file())
                    self.assertTrue(out.with_suffix(".qc.md").is_file())

    def test_quiet_preserves_qc_fail_exit_code_and_prints_fail_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = self._make_parts(root)
            out = root / "merged.wav"
            fake = _fake_result(out, qc_pass=False)

            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(cli, "merge_parts", return_value=fake),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main(
                    ["merge", str(parts[0]), str(parts[1]), "-o", str(out), "--no-report", "--quiet"]
                )

            self.assertEqual(code, 2)
            self.assertEqual(stderr.getvalue(), "")
            lines = stdout.getvalue().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertIn(str(out), lines[0])
            self.assertIn("QC FAIL", lines[0])
            self.assertNotIn("part1.wav", stdout.getvalue())

    def test_quiet_still_prints_errors_to_stderr_with_exit_code_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = self._make_parts(root)
            out = root / "merged.wav"

            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(cli, "merge_parts", side_effect=TakeMergeError("boom")),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main(
                    ["merge", str(parts[0]), str(parts[1]), "-o", str(out), "--quiet"]
                )

            self.assertEqual(code, 1)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("Error: boom", stderr.getvalue())

    def test_default_mode_still_prints_per_part_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parts = self._make_parts(root)
            out = root / "merged.wav"
            fake = _fake_result(out, qc_pass=True)

            stdout = io.StringIO()
            with (
                mock.patch.object(cli, "merge_parts", return_value=fake),
                redirect_stdout(stdout),
            ):
                code = cli.main(
                    ["merge", str(parts[0]), str(parts[1]), "-o", str(out), "--no-report"]
                )

            self.assertEqual(code, 0)
            self.assertIn("part1.wav", stdout.getvalue())
            self.assertIn("part2.wav", stdout.getvalue())
            self.assertIn("Parts:", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
