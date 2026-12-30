"""Exercise tap preparation with real local Git and fake brew/pip/remote writes."""
from __future__ import annotations

import contextlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import homebrew_prepare as h
import homebrew_verify as hv
from release_evidence import Conflict, Unavailable, formula
from smoke_mcpb import PUBLISHED_TOOLS

VERSION = "1.2.3"
BODY = b"synthetic wheel; never imported or installed"
WHEEL_HASH = hashlib.sha256(BODY).hexdigest()
WHEEL = "six-1.17.0-py3-none-any.whl"
MCP_WHEEL = "mcp-2.4.0-py3-none-any.whl"
ANYIO_WHEEL = "anyio-4.16.0-py3-none-any.whl"
PYYAML_WHEEL = "pyyaml-6.0.4-cp314-cp314-macosx_11_0_arm64.whl"
BASE_URL = "https://files.pythonhosted.org/packages/fixture/"
NOW = datetime(2026, 9, 21, 16, 0, tzinfo=timezone.utc)
DIST = {"url": BASE_URL + f"dead_letter-{VERSION}-py3-none-any.whl", "digests": {"sha256": "b" * 64},
        "upload_time_iso_8601": (NOW - timedelta(days=2)).isoformat()}
PYYAML_RESOURCE_BLOCK = (
    f'  resource "pyyaml" do\n'
    f'    url "{BASE_URL}{PYYAML_WHEEL}"\n'
    f'    sha256 "{WHEEL_HASH}"\n'
    f'  end\n'
)
MCP_RESOURCE_BLOCKS = (
    f'  resource "mcp" do\n'
    f'    url "{BASE_URL}{MCP_WHEEL}"\n'
    f'    sha256 "{WHEEL_HASH}"\n'
    f'  end\n'
    f'  resource "anyio" do\n'
    f'    url "{BASE_URL}{ANYIO_WHEEL}"\n'
    f'    sha256 "{WHEEL_HASH}"\n'
    f'  end\n'
    + PYYAML_RESOURCE_BLOCK
)
TEXT = f'''class DeadLetter < Formula
  include Language::Python::Virtualenv
  url "{BASE_URL}dead_letter-0.4.5.tar.gz"
  sha256 "{'a' * 64}"
  depends_on arch: :arm64
  depends_on "libyaml"
  depends_on macos: :sequoia
  depends_on "python@3.14"
  resource "six" do
    url "{BASE_URL}{WHEEL}"
    sha256 "{WHEEL_HASH}"
  end
{MCP_RESOURCE_BLOCKS}  def install
    resources.each do |r|
      r.stage do
        venv.pip_install Dir["*.whl"].first || Pathname.pwd
      end
    end
    rm bin/"dead-letter-mcp"
    rm bin/"dead-letter-ui"
  end
  test do
    assert_match "\\"version\\": \\"#{{version}}\\"", shell_output("#{{bin}}/dead-letter doctor --json")
    refute_path_exists bin/"dead-letter-mcp"
    refute_path_exists bin/"dead-letter-ui"
  end
end
'''


class PublicMetadata:
    def __init__(self):
        self.documents = {
            "https://pypi.org/pypi/six/1.17.0/json": {
                "info": {"name": "six", "version": "1.17.0"},
                "urls": [{"filename": WHEEL, "url": BASE_URL + WHEEL, "digests": {"sha256": WHEEL_HASH}, "yanked": False}],
            },
            "https://pypi.org/pypi/mcp/2.4.0/json": {
                "info": {"name": "mcp", "version": "2.4.0"},
                "urls": [{"filename": MCP_WHEEL, "url": BASE_URL + MCP_WHEEL, "digests": {"sha256": WHEEL_HASH}, "yanked": False}],
            },
            "https://pypi.org/pypi/anyio/4.16.0/json": {
                "info": {"name": "anyio", "version": "4.16.0"},
                "urls": [{"filename": ANYIO_WHEEL, "url": BASE_URL + ANYIO_WHEEL, "digests": {"sha256": WHEEL_HASH}, "yanked": False}],
            },
            "https://pypi.org/pypi/pyyaml/6.0.4/json": {
                "info": {"name": "PyYAML", "version": "6.0.4"},
                "urls": [{"filename": PYYAML_WHEEL, "url": BASE_URL + PYYAML_WHEEL, "digests": {"sha256": WHEEL_HASH}, "yanked": False}],
            },
        }
        self.document = self.documents["https://pypi.org/pypi/six/1.17.0/json"]

    def json(self, url):
        if url not in self.documents:
            raise AssertionError("unexpected public request: " + url)
        return deepcopy(self.documents[url])


class HomebrewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.tap = self.root / "tap"
        self.tap.mkdir()
        self.output = self.root / "review"
        self.path = self.tap / h.FORMULA
        self.path.parent.mkdir()
        self.path.write_text(TEXT, encoding="utf-8")
        for args in (("init", "-b", "prepare/dead-letter-1.2.3"),
                     ("config", "user.name", "Synthetic Release Test"),
                     ("config", "user.email", "release@example.test"),
                     ("config", "core.autocrlf", "false"),
                     ("config", "commit.gpgsign", "false"),
                     ("remote", "add", "origin", h.REMOTE),
                     ("add", "."), ("commit", "-m", "synthetic baseline")):
            subprocess.run(["git", *args], cwd=self.tap, check=True, capture_output=True)
        self.recipe = h.plan(VERSION, DIST)
        self.client = PublicMetadata()
        self.calls = []
        self.real_run = h.run
        self.fallback = False
        self.fail_style = False
        self.extra_file = False
        self.change_install = False
        self.fail_bump_after_write = False
        self.downloaded_wheel = WHEEL
        self.keep_stale_bottle = False

    def fake_run(self, command, *, cwd, public=True):
        self.calls.append((command, public))
        if command[:2] == ["brew", "--repo"]:
            return str(self.tap)
        if command[:2] == ["brew", "--prefix"]:
            return str(self.root / "python-prefix")
        if command[:2] == ["brew", "bump-formula-pr"]:
            text = self.path.read_text(encoding="utf-8")
            text = text.replace(
                f'  url "{BASE_URL}dead_letter-0.4.5.tar.gz"\n',
                f'  url "{BASE_URL}dead_letter-{VERSION}-py3-none-any.whl"\n  version "{VERSION}"\n',
            ).replace('  sha256 "' + "a" * 64, '  sha256 "' + "b" * 64)
            if not self.keep_stale_bottle:
                text = text.replace(
                    '  bottle do\n'
                    '    root_url "https://github.com/BigCactusLabs/homebrew-tap/releases/download/dead-letter-0.4.5"\n'
                    f'    sha256 arm64_sequoia: "{"e" * 64}"\n'
                    '  end\n\n',
                    "",
                )
            if not self.fallback:
                text = text.replace(WHEEL, "six-1.17.0.tar.gz")
            if self.change_install:
                text = text.replace("venv.pip_install", "unsafe_install")
            self.path.write_text(text)
            if self.extra_file:
                (self.tap / "unexpected.txt").write_text("do not delete")
            if self.fail_bump_after_write:
                raise Unavailable("release check: brew bump-formula-pr failed (exit 1): Error: `brew audit` failed for dead-letter!")
            return ""
        if command[:2] == ["brew", "update-python-resources"]:
            self.path.write_text(self.path.read_text().replace(WHEEL, "six-1.17.0.tar.gz"))
            return ""
        if "-c" in command and Path(command[0]).name == "python3.14":
            return json.dumps([[3, 14], "arm64"])
        if "download" in command and Path(command[0]).name == "python3.14":
            self.assertIn("--no-deps", command)
            self.assertIn("--only-binary=:all:", command)
            self.assertIn("--isolated", command)
            self.assertIn("--platform", command)
            self.assertEqual(command[command.index("--platform") + 1], "macosx_15_0_arm64")
            self.assertEqual(command[command.index("--python-version") + 1], "3.14")
            self.assertEqual(command[command.index("--implementation") + 1], "cp")
            self.assertIn("six==1.17.0", command)
            dest = Path(command[command.index("--dest") + 1])
            (dest / self.downloaded_wheel).write_bytes(BODY)
            if "mcp==2.4.0" in command:
                (dest / MCP_WHEEL).write_bytes(BODY)
            if "anyio==4.16.0" in command:
                (dest / ANYIO_WHEEL).write_bytes(BODY)
            if "pyyaml==6.0.4" in command:
                (dest / PYYAML_WHEEL).write_bytes(BODY)
            return ""
        if command[:2] == ["brew", "style"]:
            if self.fail_style:
                raise Unavailable("style failed")
            return ""
        if command[0] == "git" and "push" in command:
            self.assertFalse(public)
            self.assertIn("credential.https://github.com.helper=!gh auth git-credential", command)
            self.assertNotIn("--force", command)
            return ""
        if command[:3] == ["gh", "pr", "create"]:
            self.assertFalse(public)
            self.assertIn("--draft", command)
            self.assertIn(h.TAP, command)
            return "https://github.com/BigCactusLabs/homebrew-tap/pull/999\n"
        if command[0] == "git":
            return self.real_run(command, cwd=cwd, public=public)
        raise AssertionError("unexpected command: " + repr(command))

    def prepare(self):
        with patch.object(h, "_utc_now", return_value=NOW), patch.object(h, "run", side_effect=self.fake_run), patch.object(h.platform, "system", return_value="Darwin"), patch.object(h.platform, "machine", return_value="arm64"):
            return h.prepare_tap(self.tap, self.output, self.recipe, client=self.client)

    def test_default_plan_has_no_execution_and_no_publish(self):
        with patch.object(h, "run", side_effect=AssertionError("must not run")):
            recipe = h.plan(VERSION, DIST)
            legacy = h.plan("0.5.0", {**DIST, "url": BASE_URL + "dead_letter-0.5.0-py3-none-any.whl"})
        self.assertIn("--write-only", recipe["commands"]["bump"])
        self.assertIn("--python-package-name=dead-letter[mcp]", recipe["commands"]["bump"])
        self.assertIn("--package-name=dead-letter[mcp]", recipe["commands"]["fallback"])
        self.assertIn("--python-package-name=dead-letter", legacy["commands"]["bump"])
        self.assertIn("--package-name=dead-letter", legacy["commands"]["fallback"])
        self.assertNotIn("--commit", recipe["commands"]["bump"])
        # Homebrew 7 audits the intermediate sdist formula; the wheel layout is
        # checked afterward by brew style and the native install checklist.
        self.assertIn("--no-audit", recipe["commands"]["bump"])
        self.assertNotIn("--python-extra-packages", json.dumps(recipe))
        self.assertTrue(recipe["wheel_url"].endswith(f"dead_letter-{VERSION}-py3-none-any.whl"))
        self.assertEqual(recipe["wheel_upload_time_utc"], "2026-09-19T16:00:00Z")
        self.assertEqual(recipe["homebrew_earliest_prepare_utc"], "2026-09-20T16:00:00Z")

    def test_fresh_plan_works_but_prepare_refuses_before_subprocess_or_write(self):
        fresh = deepcopy(DIST)
        fresh["upload_time_iso_8601"] = (NOW - timedelta(hours=23, minutes=59)).isoformat()
        recipe = h.plan(VERSION, fresh)
        self.assertEqual(recipe["homebrew_earliest_prepare_utc"], "2026-09-21T16:01:00Z")
        with patch.object(h, "_utc_now", return_value=NOW), patch.object(h, "run", side_effect=AssertionError("must not run")):
            with self.assertRaisesRegex(Unavailable, rf"{VERSION}.*24-hour.*2026-09-21T16:01:00Z"):
                h.prepare_tap(self.tap, self.output, recipe, client=self.client)
        self.assertEqual(self.path.read_text(), TEXT)
        self.assertFalse(self.output.exists())

    def test_exact_boundary_and_older_uploads_can_prepare(self):
        for age in (timedelta(hours=24), timedelta(days=3)):
            with self.subTest(age=age):
                recipe = h.plan(VERSION, {**DIST, "upload_time_iso_8601": (NOW - age).isoformat()})
                with patch.object(h, "_utc_now", return_value=NOW), patch.object(h, "tap_state", return_value="branch"), \
                        patch.object(h.platform, "system", return_value="Linux"), patch.object(h, "run", side_effect=AssertionError("must not run")):
                    with self.assertRaisesRegex(Unavailable, "native Apple-silicon"):
                        h.prepare_tap(self.tap, self.output, recipe, client=self.client)

    def test_offset_upload_time_is_normalized_to_utc(self):
        recipe = h.plan(VERSION, {**DIST, "upload_time_iso_8601": "2026-09-20T13:00:00-04:00"})
        self.assertEqual(recipe["wheel_upload_time_utc"], "2026-09-20T17:00:00Z")
        self.assertEqual(recipe["homebrew_earliest_prepare_utc"], "2026-09-21T17:00:00Z")

    def test_bad_upload_times_fail_as_unavailable(self):
        for label, value, message in (("missing", None, "missing"), ("malformed", "not-a-time", "malformed"),
                                      ("naive", "2026-09-20T12:00:00", "timezone")):
            with self.subTest(label=label), self.assertRaisesRegex(Unavailable, message):
                dist = deepcopy(DIST)
                if value is None:
                    dist.pop("upload_time_iso_8601")
                else:
                    dist["upload_time_iso_8601"] = value
                h.plan(VERSION, dist)

    def test_extreme_upload_times_fail_before_subprocess_or_write(self):
        for value in ("9999-12-31T00:00:00Z", "0001-01-01T00:00:00+01:00"):
            with self.subTest(value=value), patch.object(h, "run", side_effect=AssertionError("must not run")):
                with self.assertRaisesRegex(Unavailable, "out of range"):
                    h.plan(VERSION, {**DIST, "upload_time_iso_8601": value})
                recipe = {**self.recipe, "wheel_upload_time_utc": value}
                with self.assertRaisesRegex(Unavailable, "out of range"):
                    h.prepare_tap(self.tap, self.output, recipe, client=self.client)
                self.assertEqual(self.path.read_text(), TEXT)
                self.assertFalse(self.output.exists())

    def test_prepare_rejects_missing_or_inconsistent_recipe_time_before_subprocess(self):
        for key in ("wheel_upload_time_utc", "homebrew_earliest_prepare_utc"):
            with self.subTest(key=key):
                recipe = deepcopy(self.recipe)
                recipe.pop(key)
                with patch.object(h, "run", side_effect=AssertionError("must not run")):
                    with self.assertRaises(Unavailable):
                        h.prepare_tap(self.tap, self.output, recipe, client=self.client)
        self.assertEqual(self.path.read_text(), TEXT)
        self.assertFalse(self.output.exists())

    def test_public_brew_failure_reports_only_sanitized_final_stderr_line(self):
        completed = subprocess.CompletedProcess([], 7, "ignored stdout", "first line\n\x1b[31mfinal problem\x1b[0m\n")
        with patch.object(h.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(Unavailable, r"brew style failed \(exit 7\): final problem$"):
                h.run(["brew", "style"], cwd=self.tap)

    def test_brew_failure_ignores_trailing_control_only_lines(self):
        completed = subprocess.CompletedProcess([], 7, "", "first line\nfinal problem\n\x1b[0m\n\x00\x07\n")
        with patch.object(h.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(Unavailable, r"brew style failed \(exit 7\): final problem$"):
                h.run(["brew", "style"], cwd=self.tap)

    def test_brew_failure_empty_stderr_uses_local_fallback(self):
        completed = subprocess.CompletedProcess([], 2, "secret stdout", "\n")
        with patch.object(h.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(Unavailable, r"brew style failed \(exit 2\); inspect locally$"):
                h.run(["brew", "style"], cwd=self.tap)

    def test_brew_failure_detail_is_bounded_control_free_and_redacted(self):
        secret = "known-secret-value"
        stderr = ("old\n\x00failure https://alice:password@example.test/x?token=visible "
                  "ghp_abcdefghijklmnopqrstuvwxyz xoxb-123456-secret api_key=also-visible "
                  "Authorization: Basic dXNlcjpwYXNz Bearer bearer-value " + secret + " " + "x" * 500)
        completed = subprocess.CompletedProcess([], 3, "", stderr)
        with patch.dict(h.os.environ, {"SERVICE_PASSWORD": secret}), patch.object(h.subprocess, "run", return_value=completed):
            with self.assertRaises(Unavailable) as caught:
                h.run(["brew", "style"], cwd=self.tap)
        message = str(caught.exception)
        detail = message.split(": ", 1)[1]
        self.assertLessEqual(len(detail), h.BREW_ERROR_DETAIL_LIMIT)
        self.assertFalse(any(ord(char) < 32 or ord(char) == 127 for char in detail))
        for leaked in (secret, "alice", "password", "visible", "ghp_abcdefghijklmnopqrstuvwxyz", "xoxb-123456-secret", "also-visible", "dXNlcjpwYXNz", "bearer-value"):
            self.assertNotIn(leaked, detail)

    def test_authenticated_and_non_brew_failures_hide_stderr(self):
        completed = subprocess.CompletedProcess([], 4, "", "credential must stay hidden")
        with patch.object(h.subprocess, "run", return_value=completed):
            for command, public in ((["brew", "style"], False), (["git", "status"], True)):
                with self.subTest(command=command, public=public), self.assertRaises(Unavailable) as caught:
                    h.run(command, cwd=self.tap, public=public)
                self.assertIn("inspect locally", str(caught.exception))
                self.assertNotIn("credential", str(caught.exception))

    def test_preparation_restores_wheel_layout_and_writes_review_packet_only(self):
        packet = self.prepare()
        data = formula(self.path.read_text())
        self.assertEqual(data["version"], VERSION)
        self.assertNotIn(f'  version "{VERSION}"\n', self.path.read_text())
        self.assertTrue(data["resources"][0]["url"].endswith(".whl"))
        self.assertTrue(h.same_contract(TEXT, self.path.read_text()))
        self.assertNotIn('rm bin/"dead-letter-mcp"', self.path.read_text())
        self.assertNotIn('refute_path_exists bin/"dead-letter-mcp"', self.path.read_text())
        self.assertIn('    assert_path_exists bin/"dead-letter-mcp"\n', self.path.read_text())
        self.assertNotIn('shell_output("#{bin}/dead-letter doctor --json")', self.path.read_text())
        self.assertIn(', pipe_output("#{bin}/dead-letter doctor --json")\n', self.path.read_text())
        # 1.2.3 ships no dead-letter-ui, so `rm` would fail the install; the test still refutes it.
        self.assertNotIn('rm bin/"dead-letter-ui"', self.path.read_text())
        self.assertIn('refute_path_exists bin/"dead-letter-ui"', self.path.read_text())
        self.assertEqual(packet["status"], "prepared-not-tested")
        self.assertEqual(packet["diff_sha256"], hashlib.sha256((self.output / "formula.patch").read_bytes()).hexdigest())
        self.assertFalse(any("push" in c or "commit" in c or c[:2] == ["gh", "pr"] for c, _ in self.calls))
        body = (self.output / "pr-body.md").read_text()
        self.assertIn("- [ ]", body)
        self.assertIn("`dead-letter[mcp]` resource graph", body)
        self.assertIn("`dead-letter-ui` is not shipped in this release.", body)

    def test_prepare_rejects_core_only_resources_for_split_release(self):
        core_only = TEXT.replace(MCP_RESOURCE_BLOCKS, "")
        self.path.write_text(core_only, encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "core only baseline"], cwd=self.tap, check=True, capture_output=True)
        with self.assertRaisesRegex(Conflict, r"\[mcp\] extra resources"):
            self.prepare()
        self.assertEqual(self.path.read_text(), core_only)
        self.assertFalse(self.output.exists())

    def test_ui_removal_follows_the_target_version(self):
        for version, removes_ui in (("0.4.5", True), ("0.5.0", True), ("0.5.10", True),
                                    ("0.6.0", False), ("0.10.0", False), ("1.2.3", False)):
            with self.subTest(version=version):
                current = TEXT.replace("dead_letter-0.4.5.tar.gz", f"dead_letter-{version}-py3-none-any.whl")
                migrated = h.migrate_formula(current)
                self.assertEqual('    rm bin/"dead-letter-ui"\n' in migrated, removes_ui)
                self.assertIn('    refute_path_exists bin/"dead-letter-ui"\n', migrated)
                self.assertEqual(formula(migrated)["version"], version)
                self.assertEqual(h.migrate_formula(migrated), migrated)
                # The target decides, not the older version the tap still names.
                self.assertEqual('    rm bin/"dead-letter-ui"\n' in h.migrate_formula(TEXT, version), removes_ui)
                self.assertTrue(h.same_contract(TEXT, migrated))
                body = h.pr_body({"version": version, "wheel_url": "u", "wheel_sha256": "s", "diff_sha256": "d"})
                self.assertEqual("`dead-letter-ui` is not shipped" in body, not removes_ui)
                self.assertIn("- [ ] Verify `dead-letter-ui` was not installed by this formula.", body)

        # Live 0.5.0 tap formula puts a blank line before `rm bin/"dead-letter-ui"`;
        # stripping it for >=0.6.0 must not leave an extra blank line before `end`
        # (which fails `brew style` Layout/EmptyLinesAroundMethodBody).
        spaced = TEXT.replace(
            '    rm bin/"dead-letter-mcp"\n    rm bin/"dead-letter-ui"\n',
            '    venv.pip_install_and_link app_wheels.first\n\n    rm bin/"dead-letter-ui"\n',
        )
        migrated_060 = h.migrate_formula(spaced, "0.6.0")
        self.assertIn("    venv.pip_install_and_link app_wheels.first\n  end\n", migrated_060)
        self.assertNotIn('rm bin/"dead-letter-ui"', migrated_060)
        self.assertIn('    refute_path_exists bin/"dead-letter-ui"\n', migrated_060)

    def test_prepare_for_a_release_that_ships_the_ui_keeps_its_removal(self):
        version = "0.5.0"
        dist = {**DIST, "url": BASE_URL + f"dead_letter-{version}-py3-none-any.whl"}
        self.recipe = h.plan(version, dist)
        subprocess.run(["git", "branch", "-m", f"prepare/dead-letter-{version}"], cwd=self.tap, check=True)
        with patch.object(sys.modules[__name__], "VERSION", version):
            self.prepare()
        text = self.path.read_text()
        self.assertEqual(formula(text)["version"], version)
        self.assertIn('    rm bin/"dead-letter-ui"\n', text)
        self.assertNotIn('rm bin/"dead-letter-mcp"', text)

    def test_same_contract_rejects_a_wrong_ui_removal(self):
        for version in ("0.5.0", "0.6.0"):
            with self.subTest(version=version):
                good = h.migrate_formula(TEXT.replace("dead_letter-0.4.5", f"dead_letter-{version}"))
                line = '    rm bin/"dead-letter-ui"\n'
                bad = good.replace(line, "") if line in good else good.replace("  def install\n", "  def install\n" + line)
                self.assertTrue(h.same_contract(TEXT, good))
                self.assertFalse(h.same_contract(TEXT, bad))
        with self.assertRaisesRegex(Unavailable, "does not identify"):
            h.root_version(TEXT.replace("dead_letter-0.4.5", "other-0.4.5"))

    def test_resource_update_fallback_runs_when_bump_does_not_regenerate(self):
        self.fallback = True
        self.prepare()
        self.assertTrue(any(c[:2] == ["brew", "update-python-resources"] for c, _ in self.calls))

    def test_native_platform_required_before_brew_writes(self):
        with patch.object(h, "_utc_now", return_value=NOW), patch.object(h.platform, "system", return_value="Linux"):
            with self.assertRaisesRegex(Unavailable, "native Apple-silicon"):
                h.prepare_tap(self.tap, self.output, self.recipe, client=self.client)
        self.assertEqual(self.path.read_text(), TEXT)

    def test_dirty_tap_refused(self):
        (self.tap / "local-work.txt").write_text("unrelated")
        with self.assertRaisesRegex(ValueError, "no staged"):
            self.prepare()
        self.assertFalse(any(c[0] == "brew" for c, _ in self.calls))

    def test_main_branch_and_other_remote_refused(self):
        subprocess.run(["git", "branch", "-m", "main"], cwd=self.tap, check=True)
        with self.assertRaisesRegex(ValueError, "before editing"):
            h.tap_state(self.tap, VERSION, clean=True)
        subprocess.run(["git", "branch", "-m", "prepare/dead-letter-1.2.3"], cwd=self.tap, check=True)
        subprocess.run(["git", "remote", "set-url", "origin", "https://example.test/wrong"], cwd=self.tap, check=True)
        with self.assertRaisesRegex(ValueError, "origin"):
            h.tap_state(self.tap, VERSION, clean=True)

    def test_separate_push_url_to_other_repository_refused(self):
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "https://example.test/wrong"], cwd=self.tap, check=True)
        with self.assertRaisesRegex(ValueError, "push"):
            h.tap_state(self.tap, VERSION, clean=True)

    def test_style_or_layout_failure_restores_only_formula(self):
        self.fail_style = True
        with self.assertRaises(Unavailable):
            self.prepare()
        self.assertEqual(self.path.read_text(), TEXT)
        self.fail_style = False
        self.change_install = True
        with self.assertRaisesRegex(Conflict, "outside"):
            self.prepare()
        self.assertEqual(self.path.read_text(), TEXT)

    def test_brew_failure_after_writing_restores_formula(self):
        self.fail_bump_after_write = True
        with self.assertRaisesRegex(Unavailable, "brew audit"):
            self.prepare()
        self.assertEqual(self.path.read_text(), TEXT)
        self.assertFalse(self.output.exists())

    def test_pyyaml_resource_gets_libyaml_dependency_once(self):
        base = TEXT.replace('  depends_on "libyaml"\n', "").replace(PYYAML_RESOURCE_BLOCK, "")
        resource = '  resource "pyyaml" do\n    url "https://files.pythonhosted.org/p/pyyaml-6.0.3-cp314-cp314-macosx_11_0_arm64.whl"\n    sha256 "' + "c" * 64 + '"\n  end\n'
        text = base.replace('  depends_on "python@3.14"\n', '  depends_on "python@3.14"\n\n' + resource, 1)
        updated = h.require_libyaml(text)
        self.assertIn(
            '  depends_on arch: :arm64\n  depends_on "libyaml"\n  depends_on macos: :sequoia\n  depends_on "python@3.14"\n',
            updated,
        )
        self.assertEqual(h.require_libyaml(updated), updated)
        self.assertEqual(h.require_libyaml(base), base)
        # open-pr also accepts the required MCP entrypoint migration.
        self.assertTrue(h.same_contract(text, h.migrate_formula(updated)))
        self.assertTrue(h.same_contract(base, h.migrate_formula(base)))
        self.assertIn(', pipe_output("#{bin}/dead-letter doctor --json")\n', h.migrate_formula(base))
        self.assertEqual(h.migrate_formula(h.migrate_formula(base)), h.migrate_formula(base))
        # Dropping the removal while the test block still refutes the entrypoint is not the migration.
        self.assertFalse(h.same_contract(base, base.replace('    rm bin/"dead-letter-mcp"\n', '')))
        self.assertFalse(h.same_contract(text, h.migrate_formula(updated.replace('"libyaml"', '"openssl@3"'))))
        self.assertFalse(h.same_contract(base, h.migrate_formula(base.replace('  depends_on macos:', '  depends_on "libyaml"\n  depends_on macos:'))))

    def test_extra_file_is_not_deleted_or_silently_committed(self):
        self.extra_file = True
        with self.assertRaises(Conflict):
            self.prepare()
        self.assertEqual(self.path.read_text(), TEXT)
        self.assertTrue((self.tap / "unexpected.txt").exists())

    def test_same_version_and_review_directory_reuse_refused(self):
        self.path.write_text(h.migrate_formula(TEXT.replace("dead_letter-0.4.5.tar.gz", f"dead_letter-{VERSION}.tar.gz")))
        subprocess.run(["git", "commit", "-am", "synthetic same version"], cwd=self.tap, check=True, capture_output=True)
        with self.assertRaisesRegex(ValueError, "newer"):
            self.prepare()

    def test_wheel_checksum_or_yank_failure_stops_before_output(self):
        self.client.document["urls"][0]["digests"]["sha256"] = "c" * 64
        with self.assertRaisesRegex(Conflict, "checksum"):
            self.prepare()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.path.read_text(), TEXT)

    def test_explicit_open_pr_only_after_exact_patch_review(self):
        packet = self.prepare()
        self.calls.clear()
        with patch.object(h, "run", side_effect=self.fake_run):
            with self.assertRaisesRegex(ValueError, "exact preparation"):
                h.open_pr(self.tap, self.output, self.recipe, "0" * 64)
            self.assertFalse(any("push" in c or "commit" in c for c, _ in self.calls))
            result = h.open_pr(self.tap, self.output, self.recipe, packet["diff_sha256"])
        self.assertEqual(result["status"], "draft-pr-opened")
        self.assertEqual(result["merge"], "manual")
        self.assertFalse(any(c[:3] == ["gh", "pr", "merge"] for c, _ in self.calls))

    def test_formula_edit_after_review_prevents_any_remote_write(self):
        packet = self.prepare()
        self.path.write_text(self.path.read_text() + "# later edit\n")
        self.calls.clear()
        with patch.object(h, "run", side_effect=self.fake_run):
            with self.assertRaisesRegex(Conflict, "changed after review"):
                h.open_pr(self.tap, self.output, self.recipe, packet["diff_sha256"])
        self.assertFalse(any("push" in c or "commit" in c for c, _ in self.calls))

    def test_formula_mode_change_after_review_prevents_any_remote_write(self):
        packet = self.prepare()
        self.path.chmod(self.path.stat().st_mode | 0o111)
        self.calls.clear()
        with patch.object(h, "run", side_effect=self.fake_run):
            with self.assertRaisesRegex(Conflict, "mode change"):
                h.open_pr(self.tap, self.output, self.recipe, packet["diff_sha256"])
        self.assertFalse(any("push" in c or "commit" in c or "add" in c for c, _ in self.calls))

    def test_resource_versions_are_exact_for_sdist_and_wheels(self):
        for filename, expected in (("python_dateutil-2.9.0.post0.tar.gz", "2.9.0.post0"),
                                   ("python_dateutil-2.9.0.post0-py2.py3-none-any.whl", "2.9.0.post0"),
                                   ("six-1.17.0-1-py3-none-any.whl", "1.17.0")):
            self.assertEqual(h.resource_version({"name": filename.split("-")[0].replace("_", "-"), "url": BASE_URL + filename}), expected)
        with self.assertRaises(Unavailable):
            h.resource_version({"name": "six", "url": BASE_URL + "arbitrary.tar.gz"})

    def test_wheel_compatibility_enforces_cpython_abi_and_macos_floor(self):
        for good in (
            "six-1.17.0-py3-none-any.whl",
            "tzdata-2026.6-py2.py3-none-any.whl",
            "cffi-2.1.1-cp314-cp314-macosx_11_0_arm64.whl",
            "html_to_markdown-3.24.0-cp311-abi3-macosx_15_0_arm64.whl",
            "nh3-0.3.8-cp39-abi3-macosx_10_12_universal2.macosx_10_12_x86_64.macosx_11_0_arm64.whl",
            "pkg-1.0.0-1-cp314-cp314-macosx_14_0_universal2.whl",
        ):
            with self.subTest(good=good):
                self.assertTrue(h.wheel_compatible(good, "3.14", 15))
        for bad in (
            "legacy-1.0.0-py2-none-any.whl",
            "pkg-1.0.0-cp313-cp313-macosx_11_0_arm64.whl",
            "pkg-1.0.0-cp315-cp315-macosx_11_0_arm64.whl",
            "pkg-1.0.0-cp315-abi3-macosx_11_0_arm64.whl",
            "pkg-1.0.0-cp314-cp314-macosx_15_5_arm64.whl",
            "pkg-1.0.0-cp314-cp314-macosx_16_0_arm64.whl",
            "pkg-1.0.0-cp314-cp314-macosx_26_0_arm64.whl",
            "pkg-1.0.0-cp314-cp314-macosx_15_0_x86_64.whl",
            "pkg-1.0.0-cp314-cp314-manylinux_2_17_aarch64.whl",
            "not-a-wheel.tar.gz",
            "broken-name.whl",
        ):
            with self.subTest(bad=bad):
                self.assertFalse(h.wheel_compatible(bad, "3.14", 15))

    def test_prepare_rejects_wheel_exceeding_macos_floor(self):
        bad_wheel = "six-1.17.0-cp314-cp314-macosx_26_0_arm64.whl"
        self.downloaded_wheel = bad_wheel
        self.client.document["urls"] = [
            {"filename": bad_wheel, "url": BASE_URL + bad_wheel, "digests": {"sha256": WHEEL_HASH}, "yanked": False}
        ]
        with self.assertRaisesRegex(Conflict, "incompatible with CPython 3.14 on macOS 15 arm64"):
            self.prepare()
        self.assertEqual(self.path.read_text(), TEXT)
        self.assertFalse(self.output.exists())

    def test_prepare_strips_prior_version_bottle_block_without_double_blank_lines(self):
        bottle_block = (
            '\n  bottle do\n'
            '    root_url "https://github.com/BigCactusLabs/homebrew-tap/releases/download/dead-letter-0.4.5"\n'
            f'    sha256 arm64_sequoia: "{"e" * 64}"\n'
            '  end\n\n'
        )
        bottled = TEXT.replace('  depends_on arch: :arm64\n', bottle_block + '  depends_on arch: :arm64\n', 1)
        for keep_stale in (True, False):
            with self.subTest(keep_stale=keep_stale):
                self.setUp()
                self.keep_stale_bottle = keep_stale
                self.path.write_text(bottled, encoding="utf-8")
                subprocess.run(["git", "commit", "-am", "add bottle"], cwd=self.tap, check=True, capture_output=True)
                packet = self.prepare()
                final_text = self.path.read_text(encoding="utf-8")
                self.assertNotIn("bottle do", final_text)
                self.assertNotIn("\n\n\n", final_text)
                self.assertIsNone(formula(final_text)["bottle"])
                self.assertTrue(h.same_contract(bottled, final_text))
                self.assertEqual(packet["macos_floor"], "sequoia")
                self.assertEqual(packet["target_platform"], "macosx_15_0_arm64")

    def test_prepare_refuses_legacy_buildpath_installer_and_commented_macos_floor(self):
        legacy = TEXT.replace('    rm bin/"dead-letter-mcp"\n', '    venv.pip_install_and_link buildpath\n    rm bin/"dead-letter-mcp"\n')
        self.path.write_text(legacy, encoding="utf-8")
        subprocess.run(["git", "commit", "-am", "legacy buildpath"], cwd=self.tap, check=True, capture_output=True)
        with self.assertRaisesRegex(Unavailable, "staged .whl"):
            self.prepare()
        for bad_macos in ("depends_on macos: :unknown_os", "depends_on macos: :ventura # trailing comment"):
            with self.subTest(bad_macos=bad_macos):
                self.setUp()
                self.path.write_text(TEXT.replace("depends_on macos: :sequoia", bad_macos), encoding="utf-8")
                subprocess.run(["git", "commit", "-am", "bad macos"], cwd=self.tap, check=True, capture_output=True)
                with self.assertRaisesRegex(Unavailable, "macOS floor"):
                    self.prepare()
                self.assertFalse(any(c[0] == "brew" and c[1] == "bump-formula-pr" for c, _ in self.calls))

    def test_open_pr_ignores_edited_target_platform_in_packet(self):
        packet = self.prepare()
        packet_path = self.output / "preparation.json"
        edited = json.loads(packet_path.read_text(encoding="utf-8"))
        edited["target_platform"] = "macosx_99_0_arm64"
        packet_path.write_text(json.dumps(edited, indent=2) + "\n", encoding="utf-8")
        captured_body = []
        def capture_run(command, *, cwd, public=True):
            if command[:3] == ["gh", "pr", "create"]:
                captured_body.append(Path(command[command.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return self.fake_run(command, cwd=cwd, public=public)
        with patch.object(h, "run", side_effect=capture_run):
            h.open_pr(self.tap, self.output, self.recipe, packet["diff_sha256"])
        self.assertIn("macosx_15_0_arm64", captured_body[0])
        self.assertNotIn("macosx_99_0_arm64", captured_body[0])


class HomebrewVerifyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.fake_bin = self.root / "fake-bin"
        self.fake_bin.mkdir()
        self.prefix = self.root / "brew-prefix"
        self.prefix_bin = self.prefix / "bin"
        self.prefix_bin.mkdir(parents=True)
        self.state_path = self.root / "state.json"
        self.log_path = self.root / "calls.jsonl"
        self.state = {
            "prefix": str(self.prefix),
            "installed_versions": "",
            "fail_brew": [],
            "doctor_exit": 0,
            "doctor_stdout": json.dumps({
                "version": VERSION,
                "checks": [
                    {"name": "python_version", "status": "ok"},
                    {"name": "core_dependencies", "status": "ok"},
                    {"name": "cli_extras", "status": "skip"},
                    {"name": "mcp_extras", "status": "ok"},
                ],
            }),
            "mcp_tools": sorted(PUBLISHED_TOOLS),
        }
        self._write_state()
        self._install_fake_executables()

    def _write_state(self):
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")

    def _install_fake_executables(self):
        brew_script = f"""#!{sys.executable}
import json, os, pathlib, sys
state = json.loads(pathlib.Path({str(self.state_path)!r}).read_text(encoding="utf-8"))
with pathlib.Path({str(self.log_path)!r}).open("a", encoding="utf-8") as log:
    log.write(json.dumps({{
        "argv": sys.argv[1:],
        "gh_token": os.environ.get("GH_TOKEN"),
        "github_token": os.environ.get("GITHUB_TOKEN"),
        "hb_token": os.environ.get("HOMEBREW_GITHUB_API_TOKEN"),
        "no_auto_update": os.environ.get("HOMEBREW_NO_AUTO_UPDATE"),
        "no_analytics": os.environ.get("HOMEBREW_NO_ANALYTICS"),
    }}) + "\\n")
sub = sys.argv[1] if len(sys.argv) > 1 else ""
if sub in state.get("fail_brew", []):
    sys.stderr.write(f"Error: brew {{sub}} failed\\n")
    raise SystemExit(1)
if sub == "list":
    out = state.get("installed_versions", "")
    if out:
        sys.stdout.write(out + "\\n")
    raise SystemExit(0 if out else 1)
if sub == "--prefix":
    sys.stdout.write(state["prefix"] + "\\n")
    raise SystemExit(0)
raise SystemExit(0)
"""
        dead_letter_script = f"""#!{sys.executable}
import json, pathlib, sys
state = json.loads(pathlib.Path({str(self.state_path)!r}).read_text(encoding="utf-8"))
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "doctor":
    sys.stdout.write(state["doctor_stdout"])
    raise SystemExit(state["doctor_exit"])
if cmd == "convert":
    out_idx = sys.argv.index("--output") + 1
    out_path = pathlib.Path(sys.argv[out_idx])
    out_path.write_text("---\\nsubject: Synthetic\\n---\\n\\nBody\\n", encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(2)
"""
        mcp_script = f"""#!{sys.executable}
import json, pathlib, sys
state = json.loads(pathlib.Path({str(self.state_path)!r}).read_text(encoding="utf-8"))
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    if "id" not in msg:
        continue
    method = msg.get("method")
    if method == "initialize":
        result = {{"protocolVersion": "2025-03-26", "capabilities": {{}}, "serverInfo": {{"name": "fake", "version": "1"}}}}
    elif method == "tools/list":
        result = {{"tools": [{{"name": name}} for name in state["mcp_tools"]]}}
    else:
        result = {{}}
    sys.stdout.write(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": result}}) + "\\n")
    sys.stdout.flush()
"""
        for path, content in (
            (self.fake_bin / "brew", brew_script),
            (self.prefix_bin / "dead-letter", dead_letter_script),
            (self.prefix_bin / "dead-letter-mcp", mcp_script),
        ):
            path.write_text(content, encoding="utf-8")
            path.chmod(0o755)

    def _run_verify(self, **kwargs):
        env_patch = {
            "PATH": f"{self.fake_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "GH_TOKEN": "secret-gh",
            "GITHUB_TOKEN": "secret-github",
            "HOMEBREW_GITHUB_API_TOKEN": "secret-hb",
        }
        with patch.dict(os.environ, env_patch, clear=False):
            return hv.verify_homebrew(**kwargs)

    def _recorded_calls(self):
        return [json.loads(line) for line in self.log_path.read_text(encoding="utf-8").splitlines() if line]

    def test_full_passing_run_and_env_hygiene(self):
        report = self._run_verify(version=VERSION)
        self.assertEqual(report["exit_code"], 0)
        self.assertEqual(report["formula"], hv.BREW_NAME)
        self.assertEqual(report["version"], VERSION)
        self.assertEqual(report["counts"], {"passed": 10, "failed": 0, "skipped": 0, "could-not-run": 0})
        self.assertEqual([c["status"] for c in report["checks"]], ["passed"] * 10)
        install_check = next(c for c in report["checks"] if c["name"] == "brew-install")
        self.assertEqual(install_check["command"], ["brew", "install", "--build-from-source", hv.BREW_NAME])
        for call in self._recorded_calls():
            self.assertIsNone(call["gh_token"])
            self.assertIsNone(call["github_token"])
            self.assertIsNone(call["hb_token"])
            self.assertEqual(call["no_auto_update"], "1")
            self.assertEqual(call["no_analytics"], "1")

    def test_doctor_nonzero_exit_passes_for_legacy_version_and_reinstall_selected(self):
        self.state["installed_versions"] = "dead-letter 0.5.0"
        self.state["doctor_exit"] = 1
        self.state["doctor_stdout"] = json.dumps({
            "version": "0.5.0",
            "checks": [{"name": "ui_extras", "status": "err"}],
        })
        self._write_state()
        report = self._run_verify(version="0.5.0")
        self.assertEqual(report["exit_code"], 0)
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["doctor-json"]["status"], "passed")
        self.assertEqual(by_name["brew-install"]["command"], ["brew", "reinstall", "--build-from-source", hv.BREW_NAME])

    def test_doctor_split_release_requires_exit_zero_and_ok_mcp_extras(self):
        for label, exit_code, checks, fragment in (
            (
                "nonzero_exit",
                1,
                [
                    {"name": "core_dependencies", "status": "ok"},
                    {"name": "mcp_extras", "status": "ok"},
                ],
                "exited 1",
            ),
            (
                "skipped_mcp_extras",
                0,
                [
                    {"name": "core_dependencies", "status": "ok"},
                    {"name": "mcp_extras", "status": "skip"},
                ],
                "mcp_extras",
            ),
            (
                "broken_core",
                0,
                [
                    {"name": "core_dependencies", "status": "err"},
                    {"name": "mcp_extras", "status": "ok"},
                ],
                "core_dependencies",
            ),
        ):
            with self.subTest(label=label):
                self.state["doctor_exit"] = exit_code
                self.state["doctor_stdout"] = json.dumps({"version": VERSION, "checks": checks})
                self._write_state()
                report = self._run_verify(version=VERSION)
                self.assertEqual(report["exit_code"], 1)
                by_name = {c["name"]: c for c in report["checks"]}
                self.assertEqual(by_name["doctor-json"]["status"], "failed")
                self.assertIn(fragment, by_name["doctor-json"]["detail"])

    def test_ui_present_fails_ui_absent(self):
        ui_bin = self.prefix_bin / "dead-letter-ui"
        ui_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        ui_bin.chmod(0o755)
        report = self._run_verify(version=VERSION)
        self.assertEqual(report["exit_code"], 1)
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["ui-absent"]["status"], "failed")

    def test_mcp_missing_tool_fails_mcp_stdio(self):
        self.state["mcp_tools"] = sorted(PUBLISHED_TOOLS - {"convert_mbox"})
        self._write_state()
        report = self._run_verify(version=VERSION)
        self.assertEqual(report["exit_code"], 1)
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["mcp-stdio"]["status"], "failed")
        self.assertIn("convert_mbox", by_name["mcp-stdio"]["detail"])

    def test_missing_brew_returns_exit_2_could_not_run(self):
        empty_dir = self.root / "empty-path"
        empty_dir.mkdir()
        with patch.dict(os.environ, {"PATH": str(empty_dir)}, clear=False):
            report = hv.verify_homebrew(version=VERSION)
        self.assertEqual(report["exit_code"], 2)
        self.assertIsNone(report["version"])
        self.assertEqual(report["counts"]["could-not-run"], 1)
        self.assertEqual(report["checks"][0]["status"], "could-not-run")

    def test_markdown_and_execute_rendering(self):
        report = self._run_verify(version=VERSION)
        markdown = hv.format_report(report, as_markdown=True)
        self.assertIn("- [ ] Review the formula diff", markdown)
        self.assertIn(f"- [x] `brew audit --strict {hv.BREW_NAME}`.", markdown)
        self.assertIn(f"- [x] `brew install --build-from-source {hv.BREW_NAME}` (or reinstall).", markdown)
        self.assertIn(
            f"- [x] `brew test {hv.BREW_NAME}` and `brew linkage --test {hv.BREW_NAME}`.",
            markdown,
        )
        self.assertIn("- [x] Convert a synthetic `.eml` on native Apple silicon", markdown)
        self.assertIn("- [x] Verify `dead-letter-mcp` is installed", markdown)
        self.assertIn("- [x] Verify `dead-letter-ui` was not installed", markdown)
        self.assertIn("- [ ] Rerun `release.py status`", markdown)

        self.state["fail_brew"] = ["audit"]
        self._write_state()
        stdout = io.StringIO()
        args = SimpleNamespace(version=VERSION, reinstall=False, skip_install=True, fixture=None, json=False, markdown=True)
        with patch.dict(os.environ, {"PATH": f"{self.fake_bin}{os.pathsep}{os.environ.get('PATH', '')}"}, clear=False), \
                contextlib.redirect_stdout(stdout):
            code = hv.execute(args)
        self.assertEqual(code, 1)
        failed_md = stdout.getvalue()
        self.assertIn(f"- [ ] `brew audit --strict {hv.BREW_NAME}`.", failed_md)
        self.assertIn(f"- [ ] `brew install --build-from-source {hv.BREW_NAME}` (or reinstall).", failed_md)
        self.assertIn("- [x] Verify `dead-letter-ui` was not installed", failed_md)


if __name__ == "__main__":
    unittest.main()
