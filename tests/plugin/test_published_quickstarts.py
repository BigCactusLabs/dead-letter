"""Offline unit tests for scripts/verify_published_quickstarts.py (zero network)."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import verify_published_quickstarts as vpq


class PublishedQuickstartsUnitTests(unittest.TestCase):
    def test_build_ui_package_spec_attaches_ui_extra(self):
        self.assertEqual(vpq.build_ui_package_spec("dead-letter"), "dead-letter[ui]")
        self.assertEqual(
            vpq.build_ui_package_spec("dead-letter==0.4.11"),
            "dead-letter[ui]==0.4.11",
        )
        self.assertEqual(
            vpq.build_ui_package_spec("dead-letter[ui]==0.4.11"),
            "dead-letter[ui]==0.4.11",
        )
        self.assertEqual(
            vpq.build_ui_package_spec("dead-letter[mcp]==0.4.11"),
            "dead-letter[mcp,ui]==0.4.11",
        )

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

    def test_compare_bundle_trees_ignores_metadata_and_supports_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy_dir = Path(tmp) / "vault"
            shutil.copytree(vpq.TAKEOUT_EXPECTED_VAULT, copy_dir)
            # Mutate report and add web resume metadata -> still passes byte comparison.
            (copy_dir / ".dead-letter-report.json").write_text("{}", encoding="utf-8")
            (copy_dir / ".dead-letter-resume").mkdir()
            (copy_dir / ".dead-letter-resume" / "journal.sqlite3").write_bytes(b"db")
            (copy_dir / ".dead-letter-web-job.json").write_text("{}", encoding="utf-8")
            (copy_dir / ".dead-letter-web-job.lock").write_text("", encoding="utf-8")
            self.assertEqual(
                vpq.compare_bundle_trees(copy_dir, vpq.TAKEOUT_EXPECTED_VAULT),
                [],
            )

            # Simulate upload-2 archive basename suffix in message.md while keeping
            # attachments/source.eml exact.
            note = copy_dir / "00000001-bb82fa241bd345d2/message.md"
            note.write_text(
                note.read_text(encoding="utf-8").replace(
                    vpq.TAKEOUT_ZIP_NAME, "takeout-20260921T120000Z-001-2.zip"
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                vpq.compare_bundle_trees(copy_dir, vpq.TAKEOUT_EXPECTED_VAULT),
                ["content differs: 00000001-bb82fa241bd345d2/message.md"],
            )
            self.assertEqual(
                vpq.compare_bundle_trees(
                    copy_dir,
                    vpq.TAKEOUT_EXPECTED_VAULT,
                    normalize_markdown=lambda s: s.replace(
                        "takeout-20260921T120000Z-001-2.zip", vpq.TAKEOUT_ZIP_NAME
                    ),
                ),
                [],
            )

            # Mutating an attachment is still caught even when normalize_markdown is set.
            csv_file = copy_dir / "00000001-bb82fa241bd345d2/attachments/order-4821.csv"
            csv_file.write_bytes(b"tampered")
            self.assertEqual(
                vpq.compare_bundle_trees(
                    copy_dir,
                    vpq.TAKEOUT_EXPECTED_VAULT,
                    normalize_markdown=lambda s: s.replace(
                        "takeout-20260921T120000Z-001-2.zip", vpq.TAKEOUT_ZIP_NAME
                    ),
                ),
                ["content differs: 00000001-bb82fa241bd345d2/attachments/order-4821.csv"],
            )

    def test_build_isolated_home_env_handles_posix_and_windows(self):
        with tempfile.TemporaryDirectory() as tmp:
            temp_home = Path(tmp) / "home"
            temp_home.mkdir()

            posix_env = vpq.build_isolated_home_env(
                temp_home,
                base_env={"XDG_CACHE_HOME": "/host/cache", "XDG_DATA_HOME": "/host/share"},
                platform="linux",
            )
            self.assertEqual(posix_env["HOME"], str(temp_home))
            self.assertEqual(posix_env["XDG_CONFIG_HOME"], str(temp_home / ".config"))
            self.assertEqual(posix_env["UV_CACHE_DIR"], "/host/cache/uv")
            self.assertEqual(posix_env["UV_PYTHON_INSTALL_DIR"], "/host/share/uv/python")
            self.assertEqual(posix_env["UV_TOOL_DIR"], "/host/share/uv/tools")

            win_env = vpq.build_isolated_home_env(
                temp_home,
                base_env={"LOCALAPPDATA": "/host/localappdata", "PYTHONPATH": "/bad"},
                platform="win32",
            )
            self.assertNotIn("PYTHONPATH", win_env)
            self.assertEqual(win_env["USERPROFILE"], str(temp_home))
            self.assertEqual(win_env["APPDATA"], str(temp_home / "AppData/Roaming"))
            self.assertTrue((temp_home / "AppData/Roaming").is_dir())
            self.assertEqual(win_env["UV_CACHE_DIR"], "/host/localappdata/uv/cache")
            self.assertEqual(win_env["UV_PYTHON_INSTALL_DIR"], "/host/localappdata/uv/python")
            self.assertEqual(win_env["UV_TOOL_DIR"], "/host/localappdata/uv/tools")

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
