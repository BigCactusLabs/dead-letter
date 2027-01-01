"""Offline tests of `scripts/smoke_pst_package.py`; no cargo, maturin, uv or network."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import smoke_pst_package as smoke

WHEEL_CHECKS = ["wheel-build", "package-build", "wheel-smoke-constraints", "wheel-smoke-venv", "wheel-smoke-install",
                "wheel-smoke-native", "wheel-smoke-convert", "wheel-smoke-tests"]
WHEEL = "dead_letter_pst-0.1.0-cp312-abi3-linux_x86_64.whl"


class FakeTools:
    """Stands in for subprocess.run: records each call and writes the wheels a build would."""

    def __init__(self, fail=(), wheels=(WHEEL,), error=None):
        self.fail, self.wheels, self.error = fail, wheels, error
        self.calls = []

    def __call__(self, command, **options):
        self.calls.append((command, options))
        if self.error:
            raise self.error
        if command[0] == "uvx":
            out = Path(command[command.index("--out") + 1])
            out.mkdir()
            for name in self.wheels:
                (out / name).touch()
        if command[:2] == ["uv", "build"]:
            out = Path(command[command.index("--out-dir") + 1])
            out.mkdir()
            (out / "dead_letter-0.6.0-py3-none-any.whl").touch()
            (out / "dead_letter-0.6.0.tar.gz").touch()
        failed = any(word in part for part in command for word in self.fail)
        return subprocess.CompletedProcess(command, 101 if failed else 0)

    def command(self, word):
        (found,) = [command for command, _ in self.calls if any(word in part for part in command)]
        return found


class SmokePstPackageTests(unittest.TestCase):
    def run_main(self, *argv, tools=None, missing=()):
        tools = tools or FakeTools()
        with patch.object(smoke.shutil, "which", side_effect=lambda name: None if name in missing else f"/fake/{Path(name).name}"), \
             patch.object(smoke.subprocess, "run", side_effect=tools), \
             contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            code = smoke.main(list(argv))
        document = json.loads(output.getvalue())
        self.assertEqual(document["exit_code"], code)
        self.assertEqual(sum(document["counts"].values()), len(document["results"]))
        return code, {item["name"]: item for item in document["results"]}, tools

    def assert_usage_error(self, *argv):
        with patch.object(smoke.subprocess, "run") as run, contextlib.redirect_stderr(io.StringIO()) as errors, \
             self.assertRaises(SystemExit) as raised:
            smoke.main(list(argv))
        self.assertEqual(raised.exception.code, 2)
        run.assert_not_called()
        return errors.getvalue()

    def test_all_checks_pass_in_order(self):
        code, results, tools = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(list(results), ["cargo-test", *WHEEL_CHECKS])
        self.assertEqual({item["status"] for item in results.values()}, {"passed"})
        self.assertEqual(len(tools.calls), len(results))

    def test_build_commands_are_locked_and_pinned(self):
        _, _, tools = self.run_main("--python", "python3.14")
        manifest = str(ROOT / "packages/dead-letter-pst/Cargo.toml")
        self.assertEqual(tools.calls[0][0], ["cargo", "test", "--manifest-path", manifest, "--locked"])
        build = tools.command("maturin==")
        out = build[build.index("--out") + 1]
        self.assertEqual(build, [
            "uvx", "--from", f"maturin=={smoke.MATURIN_VERSION}", "maturin", "build", "--release", "--locked",
            "--manifest-path", manifest, "--out", out, "--interpreter", smoke.os.path.abspath("/fake/python3.14"),
        ])
        self.assertFalse(Path(out).is_relative_to(ROOT))
        self.assertFalse(Path(out).parent.exists(), "the temporary directory has to be removed")

    def test_maturin_version_can_be_replaced_by_an_exact_one(self):
        _, _, tools = self.run_main("--maturin-version", "1.12.6")
        self.assertIn("maturin==1.12.6", tools.command("maturin=="))

    def test_the_default_maturin_satisfies_the_package(self):
        package = tomllib.loads((ROOT / "packages/dead-letter-pst/pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(package["build-system"]["requires"], ["maturin>=1.7,<2.0"])
        self.assertEqual(smoke.maturin_version(smoke.MATURIN_VERSION), smoke.MATURIN_VERSION)

    def test_install_and_probes_use_only_the_temporary_venv(self):
        _, _, tools = self.run_main()
        install = tools.command("--constraints")
        python = install[install.index("--python") + 1]
        self.assertFalse(Path(python).is_relative_to(ROOT))
        self.assertIn("--locked", tools.command("export"))
        self.assertTrue(any(part.endswith(WHEEL) for part in install))
        self.assertTrue(any(part.endswith("dead_letter-0.6.0-py3-none-any.whl") for part in install))
        for name in ("wheel-smoke-native.py", "wheel-smoke-convert.py"):
            command = tools.command(name)
            self.assertEqual(command[:2], [python, "-I"])
            self.assertEqual(command[-1], str(smoke.EMPTY_PST))
        tests = tools.calls[-1][0]
        self.assertEqual(tests[:3], [python, "-m", "pytest"])
        self.assertIn("tests/core/test_pst.py", tests)

    def test_the_callers_python_environment_is_not_passed_on(self):
        with patch.dict(
            smoke.os.environ,
            {
                "VIRTUAL_ENV": "/repo/.venv",
                "PYTHONPATH": "/repo/src",
                "PYTEST_ADDOPTS": "-o pythonpath=src",
                "PYTEST_PLUGINS": "some_plugin",
            },
        ):
            _, _, tools = self.run_main()
        for _, options in tools.calls:
            self.assertNotIn("VIRTUAL_ENV", options["env"])
            self.assertNotIn("PYTHONPATH", options["env"])
            self.assertNotIn("PYTEST_ADDOPTS", options["env"])
            self.assertNotIn("PYTEST_PLUGINS", options["env"])

    def test_probe_write_error_preserves_prior_failure_and_exits_one(self):
        real_write = Path.write_text
        writes = 0

        def write_text(path: Path, data: str, *args, **kwargs):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise OSError("No space left on device")
            return real_write(path, data, *args, **kwargs)

        with patch.object(Path, "write_text", autospec=True, side_effect=write_text):
            code, results, _ = self.run_main(
                "--skip-cargo", "--no-run-pst-tests", tools=FakeTools(fail=("wheel-smoke-native.py",)),
            )
        self.assertEqual(code, 1)
        self.assertEqual(results["wheel-smoke-native"]["status"], "failed")
        self.assertEqual(results["wheel-smoke-convert"]["status"], "could-not-run")
        self.assertIn("No space left on device", results["wheel-smoke-convert"]["reason"])

    def test_tool_output_goes_to_stderr(self):
        _, _, tools = self.run_main()
        for _, options in tools.calls:
            self.assertIs(options["stdout"], options["stderr"])
            self.assertNotIn("shell", options)

    def test_pst_tests_can_be_left_out(self):
        code, results, tools = self.run_main("--no-run-pst-tests")
        self.assertEqual(code, 0)
        self.assertNotIn("wheel-smoke-tests", results)
        self.assertNotIn("pytest", tools.command("--constraints"))

    def test_skip_flags_are_reported(self):
        code, results, tools = self.run_main("--skip-cargo")
        self.assertEqual((code, results["cargo-test"]["status"]), (0, "skipped"))
        self.assertNotIn("cargo", [command[0] for command, _ in tools.calls])
        code, results, tools = self.run_main("--skip-wheel", missing=("uv", "uvx"))
        self.assertEqual((code, results["wheel"]["status"]), (0, "skipped"))
        self.assertEqual(len(tools.calls), 1)

    def test_invalid_arguments_exit_two(self):
        self.assertIn("nothing to run", self.assert_usage_error("--skip-cargo", "--skip-wheel"))
        for version in ("1.17", "latest", ">=1.7", "1.17.3 --index-url=x", "1.6.9", "2.0.0", "1.17.3\n"):
            with self.subTest(version=version):
                self.assertIn("--maturin-version", self.assert_usage_error("--maturin-version", version))

    def test_missing_tools_exit_two(self):
        for tool in ("cargo", "uv", "uvx"):
            with self.subTest(tool=tool):
                code, results, tools = self.run_main(missing=(tool,))
                self.assertEqual(code, 2)
                self.assertEqual({results[name]["status"] for name in WHEEL_CHECKS}, {"could-not-run"})
                self.assertEqual(results["wheel-build"]["reason"], f"missing executable: {tool}")
                self.assertEqual(results["cargo-test"]["status"], "could-not-run" if tool == "cargo" else "passed")
                self.assertEqual(len(tools.calls), 0 if tool == "cargo" else 1)

    def test_missing_interpreter_exits_two(self):
        code, results, _ = self.run_main("--skip-cargo", "--python", "python3.99", missing=("python3.99",))
        self.assertEqual(code, 2)
        self.assertEqual(results["wheel-build"]["reason"], "missing Python interpreter: python3.99")

    def test_a_tool_that_cannot_start_exits_two(self):
        code, results, _ = self.run_main("--skip-wheel", tools=FakeTools(error=OSError("no exec")))
        self.assertEqual((code, results["cargo-test"]["status"]), (2, "could-not-run"))

    def test_failed_rust_tests_exit_one_and_do_not_hide_the_wheel(self):
        code, results, _ = self.run_main(tools=FakeTools(fail=("--manifest-path",)), missing=("uvx",))
        self.assertEqual(code, 1)
        self.assertEqual((results["cargo-test"]["status"], results["cargo-test"]["returncode"]), ("failed", 101))
        self.assertEqual(results["wheel-build"]["status"], "could-not-run")

    def test_a_failed_build_exits_one_and_nothing_is_installed(self):
        code, results, tools = self.run_main(tools=FakeTools(fail=("maturin==",)))
        self.assertEqual(code, 1)
        self.assertEqual(results["cargo-test"]["status"], "passed")
        self.assertEqual(results["wheel-build"]["status"], "failed")
        self.assertEqual({results[name]["status"] for name in WHEEL_CHECKS[1:]}, {"could-not-run"})
        self.assertEqual(len(tools.calls), 2)

    def test_a_failed_probe_does_not_hide_the_others(self):
        code, results, _ = self.run_main(tools=FakeTools(fail=("wheel-smoke-native.py",)))
        self.assertEqual(code, 1)
        self.assertEqual([results[name]["status"] for name in WHEEL_CHECKS[-3:]], ["failed", "passed", "passed"])

    def test_anything_but_one_native_wheel_exits_one(self):
        for wheels in ((), (WHEEL, WHEEL.replace("0.1.0", "0.2.0"))):
            with self.subTest(wheels=wheels):
                code, results, _ = self.run_main(tools=FakeTools(wheels=wheels))
                self.assertEqual((code, results["wheel-smoke-install"]["status"]), (1, "failed"))
                self.assertEqual(results["wheel-smoke-native"]["status"], "could-not-run")

    def test_a_timeout_is_a_failure(self):
        code, results, _ = self.run_main("--skip-wheel", tools=FakeTools(error=subprocess.TimeoutExpired("cargo", 900)))
        self.assertEqual((code, results["cargo-test"]["reason"]), (1, "exceeded 900s timeout"))

    def test_a_temporary_directory_inside_the_checkout_is_refused(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            with patch.object(smoke, "ROOT", root.parent):
                code, results, tools = self.run_main("--skip-cargo")
        self.assertEqual(code, 2)
        self.assertIn("TMPDIR", results["wheel-build"]["reason"])
        self.assertEqual(tools.calls, [])

    def test_probes_are_valid_python(self):
        for probe in (smoke.NATIVE_PROBE, smoke.CONVERT_PROBE):
            compile(probe, "probe", "exec")


if __name__ == "__main__":
    unittest.main()
