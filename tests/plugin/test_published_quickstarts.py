"""Offline unit tests for scripts/verify_published_quickstarts.py (zero network)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import verify_published_quickstarts as vpq


class PublishedQuickstartsUnitTests(unittest.TestCase):
    def test_validate_tag_accepts_safe_refs_and_rejects_traversal(self):
        self.assertEqual(vpq.validate_tag("v0.4.11"), "v0.4.11")
        self.assertEqual(vpq.validate_tag("refs/tags/v0.4.11"), "refs/tags/v0.4.11")
        for bad in ("../main", "v0.4.11?x=1", "/leading", "has space", ""):
            with self.subTest(tag=bad):
                with self.assertRaises(vpq.QuickstartFailure):
                    vpq.validate_tag(bad)

    def test_expected_takeout_zip_sha_matches_committed_sample(self):
        expected = vpq.expected_takeout_zip_sha256()
        actual = vpq.sha256_file(ROOT / vpq.TAKEOUT_ZIP_REL)
        self.assertEqual(actual, expected)

    def test_compare_bundle_trees_ignores_metadata_and_reports_differences(self):
        note = "00000001-bb82fa241bd345d2/message.md"
        with tempfile.TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "vault"
            shutil.copytree(vpq.TAKEOUT_EXPECTED_VAULT, copy_dir)
            # A different report and CLI resume metadata do not count as output.
            (copy_dir / ".dead-letter-report.json").write_text("{}", encoding="utf-8")
            (copy_dir / ".dead-letter-resume").mkdir()
            (copy_dir / ".dead-letter-resume" / "journal.sqlite3").write_bytes(b"db")
            self.assertEqual(vpq.compare_bundle_trees(copy_dir, vpq.TAKEOUT_EXPECTED_VAULT), [])

            (copy_dir / note).write_bytes((copy_dir / note).read_bytes() + b"tampered")
            (copy_dir / "00000001-bb82fa241bd345d2/attachments/order-4821.csv").unlink()
            (copy_dir / "extra.md").write_text("extra", encoding="utf-8")
            self.assertEqual(
                vpq.compare_bundle_trees(copy_dir, vpq.TAKEOUT_EXPECTED_VAULT),
                [
                    "missing: 00000001-bb82fa241bd345d2/attachments/order-4821.csv",
                    f"content differs: {note}",
                    "unexpected: extra.md",
                ],
            )

    def test_runner_commands_need_only_the_cli(self):
        with patch.object(vpq.shutil, "which", return_value="/bin/uvx"):
            python_cmd, cli_cmd = vpq.resolve_runner_commands(
                python_path=None, package_spec="dead-letter==0.4.11", python_version="3.12",
            )
        runner = ["uvx", "--python", "3.12", "--from", "dead-letter==0.4.11"]
        self.assertEqual(python_cmd, [*runner, "python"])
        self.assertEqual(cli_cmd, [*runner, "dead-letter"])

        with tempfile.TemporaryDirectory() as tmp:
            python = Path(tmp) / "python"
            cli = Path(tmp) / ("dead-letter.exe" if sys.platform == "win32" else "dead-letter")
            python.touch()
            with self.assertRaisesRegex(vpq.QuickstartFailure, "CLI not found"):
                vpq.resolve_runner_commands(python_path=python, package_spec="unused", python_version="unused")
            cli.touch()
            self.assertEqual(
                vpq.resolve_runner_commands(python_path=python, package_spec="unused", python_version="unused"),
                ([str(python)], [str(cli.absolute())]),
            )

    def test_missing_uvx_is_unable_to_run(self):
        with patch.object(vpq.shutil, "which", return_value=None), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(vpq.main(["--local-fixtures"]), 2)
        self.assertIn("uvx is not installed", err.getvalue())

    def test_removed_web_ui_check_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            vpq.main(["--check-webui"])
        self.assertEqual(caught.exception.code, 2)

    def test_validate_mbox_report_checks_version_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = Path(tmp) / ".dead-letter-report.json"
            report.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "generator": {"version": "0.4.11"},
                        "summary": {"total": 5, "written": 5, "skipped": 0, "errors": 0},
                    }
                ),
                encoding="utf-8",
            )
            info = vpq.validate_mbox_report(report, expected_version="0.4.11")
            self.assertEqual(info["generator_version"], "0.4.11")

            with self.assertRaises(vpq.QuickstartFailure):
                vpq.validate_mbox_report(report, expected_version="0.4.10")

    def test_takeout_sample_bases_starter_lives_outside_vault_tree(self):
        base_file = ROOT / "docs/recipes/takeout-sample/gmail-archive.base"
        self.assertTrue(base_file.is_file())
        self.assertFalse(base_file.resolve().is_relative_to(vpq.TAKEOUT_EXPECTED_VAULT.resolve()))
        text = base_file.read_text(encoding="utf-8")
        self.assertIn('file.inFolder("Email/Gmail")', text)
        self.assertIn('file.ext == "md"', text)
        self.assertIn("file.asLink(subject)", text)


if __name__ == "__main__":
    unittest.main()
