"""Offline regressions for `scripts/verify.py workflows`; no linters or pytest executed."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import verify


class VerifyWorkflowsTests(unittest.TestCase):
    def test_workflows_all_pass_exits_zero(self):
        calls = []

        def fake_run_check(name, command):
            calls.append((name, command))
            return {"name": name, "command": command, "status": "passed", "returncode": 0}

        with patch.object(verify.shutil, "which", side_effect=lambda exe: f"/usr/bin/{exe}"), \
             patch.object(verify, "run_check", side_effect=fake_run_check), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = verify.main(["workflows"])

        document = json.loads(output.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(document["mode"], "workflows")
        self.assertEqual(document["exit_code"], 0)
        self.assertEqual(document["counts"], {"passed": 3, "failed": 0, "could-not-run": 0})
        self.assertEqual([name for name, _ in calls], ["actionlint", "zizmor", "workflow-security"])
        self.assertEqual(calls[0][1], ["actionlint", "-color"])
        self.assertEqual(
            calls[1][1],
            ["uv", "tool", "run", "--from", "zizmor==1.30.1", "zizmor", "--no-progress", "--persona=regular", ".github/workflows"],
        )
        self.assertEqual(
            calls[2][1],
            ["uv", "run", "--locked", "--no-sync", "pytest", "-q", "tests/plugin/test_workflow_security.py"],
        )

    def test_missing_shellcheck_marks_actionlint_could_not_run_even_when_actionlint_present(self):
        calls = []

        def fake_which(exe):
            return None if exe == "shellcheck" else f"/usr/bin/{exe}"

        def fake_run_check(name, command):
            calls.append(name)
            return {"name": name, "command": command, "status": "passed", "returncode": 0}

        with patch.object(verify.shutil, "which", side_effect=fake_which), \
             patch.object(verify, "run_check", side_effect=fake_run_check), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = verify.main(["workflows"])

        document = json.loads(output.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(document["exit_code"], 2)
        self.assertEqual(document["counts"], {"passed": 2, "failed": 0, "could-not-run": 1})
        self.assertEqual(calls, ["zizmor", "workflow-security"])
        actionlint = document["results"][0]
        self.assertEqual(actionlint["name"], "actionlint")
        self.assertEqual(actionlint["status"], "could-not-run")
        self.assertIn("shellcheck", actionlint["reason"])

    def test_missing_actionlint_marks_could_not_run_and_runs_remaining_checks(self):
        calls = []

        def fake_which(exe):
            return None if exe == "actionlint" else f"/usr/bin/{exe}"

        def fake_run_check(name, command):
            calls.append(name)
            return {"name": name, "command": command, "status": "passed", "returncode": 0}

        with patch.object(verify.shutil, "which", side_effect=fake_which), \
             patch.object(verify, "run_check", side_effect=fake_run_check), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = verify.main(["workflows"])

        document = json.loads(output.getvalue())
        self.assertEqual(code, 2)
        self.assertEqual(calls, ["zizmor", "workflow-security"])
        self.assertEqual(document["results"][0]["status"], "could-not-run")
        self.assertEqual(document["results"][0]["reason"], "missing executable: actionlint")

    def test_actionlint_failure_does_not_stop_zizmor_or_workflow_security(self):
        calls = []

        def fake_run_check(name, command):
            calls.append(name)
            status = "failed" if name == "actionlint" else "passed"
            return {"name": name, "command": command, "status": status, "returncode": 1 if status == "failed" else 0}

        with patch.object(verify.shutil, "which", side_effect=lambda exe: f"/usr/bin/{exe}"), \
             patch.object(verify, "run_check", side_effect=fake_run_check), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            code = verify.main(["workflows"])

        document = json.loads(output.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(document["exit_code"], 1)
        self.assertEqual(document["counts"], {"passed": 2, "failed": 1, "could-not-run": 0})
        self.assertEqual(calls, ["actionlint", "zizmor", "workflow-security"])

    def test_cli_rejects_suite_and_dist_dir_with_workflows_mode(self):
        with patch.object(verify, "workflow_checks") as run, contextlib.redirect_stderr(io.StringIO()):
            for args in (
                ["workflows", "--suite", "plugin"],
                ["workflows", "--dist-dir", "dist", "--checksums", "SHA256SUMS"],
                ["workflows", "--dist-dir", "dist"],
                ["workflows", "--checksums", "SHA256SUMS"],
            ):
                with self.subTest(args=args), self.assertRaises(SystemExit) as raised:
                    verify.main(args)
                self.assertEqual(raised.exception.code, 2)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
