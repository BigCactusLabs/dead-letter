"""Release guard regressions; stdlib-only so they also run without app extras."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("release_tools", ROOT / "scripts/release.py")
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def sources() -> dict[str, str]:
    version = "0.3.1"
    return {
        "pyproject.toml": '[build-system]\nrequires = ["wheel"]\n\n[project]\nname = "dead-letter"\nversion = "0.3.1"\n\n[tool.example]\nvalue = "untouched"\n',
        "uv.lock": 'version = 1\n\n[[package]]\nname = "dead-letter"\nversion = "0.3.1"\nsource = { editable = "." }\n\n[[package]]\nname = "dependency"\nversion = "0.3.1"\nsource = { registry = "https://pypi.org/simple" }\n',
        "src/dead_letter/__init__.py": 'from unavailable_module import never_import_this\n__version__ = "0.3.1"\n',
        "server.json": release.encode({"name": release.SERVER, "version": version, "packages": [
            {"registryType": "pypi", "version": version, "runtimeArguments": [{"name": "--from", "value": f"dead-letter[mcp]=={version}"}, {"type": "named", "name": "--exclude-newer", "value": "2026-10-29T21:00:00Z"}]},
            {"registryType": "mcpb", "version": version, "identifier": f"{release.ASSET_ROOT}/v{version}/dead-letter-mcp-{version}.mcpb", "fileSha256": "0" * 64}]}),
        "mcpb/manifest.json": release.encode({"version": version, "tools": [{"name": "convert_eml"}]}),
        "mcpb/pyproject.toml": '[project]\nname = "dead-letter-mcpb"\nversion = "0.3.1"\ndependencies = ["dead-letter[mcp]==0.3.1"]\n\n[tool.uv]\npackage = false\n',
        ".well-known/ard.json": release.encode({"entries": [{"version": version, "type": "mcp"}, {"version": version, "type": "skill"}]}),
        "plugin/.claude-plugin/plugin.json": release.encode({"name": "dead-letter", "version": version}),
        "plugin/.mcp.json": release.encode({"mcpServers": {"dead-letter": {"command": "uv", "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1"}}}}),
        "plugin/.python-version": "3.12\n",
        "plugin/pyproject.toml": '[project]\nname = "dead-letter-plugin"\nversion = "0.0.0"\ndependencies = ["dead-letter==0.3.1"]\n\n[tool.uv]\npackage = false\n',
        "plugin/uv.lock": 'version = 1\n\n[[package]]\nname = "dead-letter"\nversion = "0.3.1"\nsource = { registry = "https://pypi.org/simple" }\n\n[[package]]\nname = "dead-letter-plugin"\nversion = "0.0.0"\nsource = { virtual = "." }\n',
    }


def with_pin(data: dict[str, str], pin: str) -> dict[str, str]:
    """Move the plugin project and plugin lock to one pin together."""
    data = dict(data)
    for name in ("plugin/pyproject.toml", "plugin/uv.lock"):
        data[name] = data[name].replace("0.3.1", pin)
    return data


class ReleaseMetadataTests(unittest.TestCase):
    def test_check_is_offline_and_never_imports_package(self):
        with patch.object(release.urllib.request, "urlopen", side_effect=AssertionError("network")):
            self.assertEqual(release.check(sources()), {"package": "0.3.1", "plugin": "0.3.1", "plugin_pin": "0.3.1"})

    def test_every_package_sync_surface_rejects_drift(self):
        for name in release.FILES[:7]:
            with self.subTest(name=name):
                data = sources()
                data[name] = data[name].replace("0.3.1", "0.3.2")
                with self.assertRaises(ValueError):
                    release.check(data)

    def test_plugin_versions_are_independent(self):
        data = sources()
        for name in ("plugin/.claude-plugin/plugin.json", "plugin/.mcp.json"):
            data[name] = data[name].replace("0.3.1", "0.4.0")
        data = with_pin(data, "0.3.0")
        self.assertEqual(release.check(data)["plugin_pin"], "0.3.0")
        release.check_tag(release.check(data), "plugin-v0.4.0", plugin=True)

    def test_plugin_pin_cannot_be_floating_or_a_range(self):
        for pin in ("dead-letter", "dead-letter>=0.3.1", "dead-letter==0.3.*", "dead-letter==0.3.1;evil",
                    "dead-letter[mcp]==0.3.1"):
            with self.subTest(pin=pin):
                data = sources()
                data["plugin/pyproject.toml"] = data["plugin/pyproject.toml"].replace("dead-letter==0.3.1", pin)
                with self.assertRaises(ValueError):
                    release.check(data)

    def test_plugin_project_and_lock_must_match(self):
        for name, old, new in (
            ("plugin/pyproject.toml", "dead-letter==0.3.1", "dead-letter==0.3.0"),
            ("plugin/pyproject.toml", '"dead-letter==0.3.1"', '"dead-letter[mcp]==0.3.1"'),
            ("plugin/pyproject.toml", "package = false", "package = true"),
            ("plugin/uv.lock", 'version = "0.3.1"', 'version = "0.3.0"'),
            ("plugin/uv.lock", 'registry = "https://pypi.org/simple"', 'path = "../dist/dead_letter.whl"'),
            ("plugin/uv.lock", 'virtual = "."', 'editable = "."'),
        ):
            with self.subTest(name=name, new=new):
                data = sources()
                data[name] = data[name].replace(old, new)
                with self.assertRaises(ValueError):
                    release.check(data)

    def test_plugin_launcher_must_use_exact_locked_form(self):
        env = {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1"}
        for launcher in (
            {"command": "uvx", "args": ["--from", "dead-letter==0.3.1", "dead-letter-mcp"]},
            {"command": "uvx", "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": env},
            {"command": "uv", "args": ["run", "--frozen", "--isolated", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"]},
            {"command": "uv", "args": ["run", "--frozen", "--isolated", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": env},
            {"command": "uv", "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"]},
            {"command": "uv", "args": ["run", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": env},
            {"command": "uv", "args": ["run", "--frozen", "--project", ".", "dead-letter-mcp"], "env": env},
            {"command": "uv", "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": env, "cwd": "/tmp"},
        ):
            with self.subTest(launcher=launcher):
                data = sources()
                data["plugin/.mcp.json"] = release.encode({"mcpServers": {"dead-letter": launcher}})
                with self.assertRaisesRegex(ValueError, "plugin/.mcp.json must launch"):
                    release.check(data)

    def test_plugin_environment_is_keyed_to_the_plugin_version_outside_the_plugin_root(self):
        launcher = json.loads(sources()["plugin/.mcp.json"])["mcpServers"]["dead-letter"]
        self.assertEqual(launcher["env"], {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1"})
        for env in (
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.0"},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv"},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_ROOT}/venv-0.3.1"},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_ROOT}/.venv"},
            {"UV_PROJECT_ENVIRONMENT": ".venv"},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1", "UV_PYTHON": "3.14"},
            {},
            None,
        ):
            with self.subTest(env=env):
                data = sources()
                data["plugin/.mcp.json"] = release.encode({"mcpServers": {"dead-letter": dict(launcher, env=env)}})
                with self.assertRaisesRegex(ValueError, "plugin/.mcp.json env must be exactly"):
                    release.check(data)
        data = sources()
        data["plugin/.claude-plugin/plugin.json"] = data["plugin/.claude-plugin/plugin.json"].replace("0.3.1", "0.4.0")
        with self.assertRaisesRegex(ValueError, "venv-0.4.0"):
            release.check(data)

    def test_plugin_interpreter_pin_is_required_and_exact(self):
        for value in (None, "", "3.14\n", ">=3.12\n", "3.12.13\n"):
            with self.subTest(value=value):
                data = sources()
                if value is None:
                    data.pop("plugin/.python-version")
                else:
                    data["plugin/.python-version"] = value
                with self.assertRaisesRegex(ValueError, "must pin Python 3.12"):
                    release.check(data)
        data = sources()
        data["plugin/.python-version"] = " 3.12\n"
        self.assertEqual(release.check(data)["plugin_pin"], "0.3.1")

    def test_registry_cutoff_must_exist_once_and_be_a_utc_timestamp(self):
        for value in (None, "2026-10-29", "7 days", "2026-10-29T21:00:00+00:00",
                      "2026-13-29T21:00:00Z", "2026-10-29T25:00:00Z", "2026-10-29T21:00:00Z\n"):
            with self.subTest(value=value):
                data = sources()
                server = json.loads(data["server.json"])
                runtime = server["packages"][0]["runtimeArguments"]
                if value is None:
                    runtime.pop()
                else:
                    runtime[-1]["value"] = value
                data["server.json"] = release.encode(server)
                with self.assertRaises(ValueError):
                    release.check(data)
        data = sources()
        server = json.loads(data["server.json"])
        runtime = server["packages"][0]["runtimeArguments"]
        runtime.append(dict(runtime[-1]))
        data["server.json"] = release.encode(server)
        with self.assertRaisesRegex(ValueError, "exactly one registry --exclude-newer"):
            release.check(data)

    def test_tag_namespaces_and_prereleases_cannot_cross_publish(self):
        values = release.check(sources())
        for tag in ("plugin-v0.3.1", "v0.3.2", "v0.3.1rc1", "v0.3.1+local", "v00.3.1", "v0.3.1\n", "main"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                release.check_tag(values, tag)
        with self.assertRaises(ValueError):
            release.check_tag(values, "v0.3.1", plugin=True)
        release.check_tag(values, "v0.3.1")

    def test_url_drift_and_publish_time_artifacts_rejected_in_source(self):
        for mutate in (
            lambda server: server["packages"][1].update(identifier="https://example.invalid/bundle"),
            lambda server: server["packages"][1].update(fileSha256="a" * 64),
            lambda server: server["packages"].append({"registryType": "oci"}),
            lambda server: server["packages"].append(server["packages"][0]),
        ):
            data = sources()
            server = json.loads(data["server.json"])
            mutate(server)
            data["server.json"] = release.encode(server)
            with self.assertRaises(ValueError):
                release.check(data)

    def test_prepare_synchronizes_fields_without_changing_inputs(self):
        before = sources()
        unchanged = dict(before)
        after = release.prepare(before, "0.4.0")
        self.assertEqual(before, unchanged)
        self.assertEqual(release.check(after), {"package": "0.4.0", "plugin": "0.3.1", "plugin_pin": "0.3.1"})
        for name in ("plugin/.claude-plugin/plugin.json", "plugin/.mcp.json", "plugin/pyproject.toml", "plugin/uv.lock"):
            self.assertEqual(after[name], before[name])
        self.assertIn('name = "dependency"\nversion = "0.3.1"', after["uv.lock"])
        self.assertIn('[tool.example]\nvalue = "untouched"', after["pyproject.toml"])
        self.assertEqual(json.loads(after["mcpb/manifest.json"])["tools"], [{"name": "convert_eml"}])
        manifest_only = dict(before, **{"mcpb/manifest.json": after["mcpb/manifest.json"]})
        hunk = [line for line in release.patch(before, manifest_only).splitlines() if line.startswith(("+ ", "- "))]
        self.assertEqual(hunk, ['-  "version": "0.3.1",', '+  "version": "0.4.0",'])

    def test_prepare_plugin_updates_pin_but_leaves_the_lock_to_uv(self):
        before = release.prepare(sources(), "0.4.0")
        after = release.prepare_plugin(before, "0.3.2")
        self.assertEqual(release.check(after, locked=False), {"package": "0.4.0", "plugin": "0.3.2", "plugin_pin": "0.4.0"})
        self.assertIn('dependencies = ["dead-letter==0.4.0"]', after["plugin/pyproject.toml"])
        self.assertEqual(after["plugin/uv.lock"], before["plugin/uv.lock"])
        self.assertEqual(after["plugin/.mcp.json"], before["plugin/.mcp.json"].replace("venv-0.3.1", "venv-0.3.2"))
        self.assertEqual(json.loads(after["plugin/.mcp.json"])["mcpServers"]["dead-letter"]["env"],
                         {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.2"})
        with self.assertRaises(ValueError):
            release.check(after)
        relocked = dict(after, **{"plugin/uv.lock": after["plugin/uv.lock"].replace('version = "0.3.1"', 'version = "0.4.0"')})
        self.assertEqual(release.check(relocked)["plugin_pin"], "0.4.0")

    def test_prepare_plugin_can_keep_an_older_pin_and_never_rolls_back(self):
        data = release.prepare(sources(), "0.4.0")
        self.assertEqual(release.check(release.prepare_plugin(data, "1.0.0", "0.3.1"))["plugin_pin"], "0.3.1")
        for version, pin in (("0.3.1", None), ("0.3.0", None), ("0.3.2", "0.4"), ("0.3.2", "0.4.0rc1")):
            with self.subTest(version=version, pin=pin), self.assertRaises(ValueError):
                release.prepare_plugin(data, version, pin)

    def test_no_version_reuse_or_rollback(self):
        for version in ("0.3.1", "0.3.0", "0.2.9"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                release.prepare(sources(), version)

    def test_patch_is_git_apply_compatible_and_complete(self):
        before = sources()
        after = release.prepare(before, "0.4.0")
        diff = release.patch(before, after)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in before.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(content, encoding="utf-8")
            subprocess.run(["git", "init", "-q", directory], check=True, capture_output=True)
            subprocess.run(["git", "apply", "--check", "-"], input=diff, text=True, cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "apply", "-"], input=diff, text=True, cwd=root, check=True, capture_output=True)
            self.assertEqual(release.read_sources(root), after)

    def test_tag_check_requires_dated_changelog(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in sources().items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(content, encoding="utf-8")
            (root / "CHANGELOG.md").write_text("## [Unreleased]\n", encoding="utf-8")
            with patch("sys.stderr"), patch("sys.stdout"):
                self.assertEqual(release.main(["--root", directory, "check", "--tag", "v0.3.1"]), 1)
                (root / "CHANGELOG.md").write_text("## [0.3.1] - 2026-09-19\n", encoding="utf-8")
                self.assertEqual(release.main(["--root", directory, "check", "--tag", "v0.3.1"]), 0)


class RegistryCutoffTests(unittest.TestCase):
    def test_latest_upload_is_rounded_up_to_utc_minute(self):
        data = {"urls": [{"upload_time_iso_8601": value} for value in (
            "2026-10-29T20:59:18.795Z", "2026-10-29T20:59:16.936Z")]}
        self.assertEqual(release.registry_cutoff(data), "2026-10-29T21:00:00Z")

    def test_minute_boundary_and_day_rollover(self):
        for upload, expected in (("2026-10-29T21:00:00Z", "2026-10-29T21:01:00Z"),
                                 ("2026-12-31T23:59:59.999Z", "2027-01-01T00:00:00Z")):
            with self.subTest(upload=upload):
                self.assertEqual(release.registry_cutoff({"urls": [{"upload_time_iso_8601": upload}]}), expected)

    def test_missing_or_unparsable_uploads_fail_closed(self):
        for data in ({}, {"urls": []}, {"urls": [{}]}, {"urls": [{"upload_time_iso_8601": "2026-10-29"}]},
                     {"urls": [{"upload_time_iso_8601": "2026-10-29T21:00:00Z"}, {"upload_time_iso_8601": "bad"}]}):
            with self.subTest(data=data), self.assertRaises((ValueError, KeyError)):
                release.registry_cutoff(data)


class PyPIReadinessTests(unittest.TestCase):
    def test_json_only_is_not_installable(self):
        with patch.object(release, "fetch_json", side_effect=[{"info": {"version": "0.3.1"}, "urls": [{"yanked": False}]}, {"versions": ["0.3.0"]}]):
            self.assertFalse(release.pypi_ready("0.3.1"))

    def test_both_indexes_and_unyanked_distribution_required(self):
        for yanked, expected in ((False, True), (True, False)):
            with self.subTest(yanked=yanked), patch.object(release, "fetch_json", side_effect=[{"info": {"version": "0.3.1"}, "urls": [{"yanked": yanked}]}, {"versions": ["0.3.1"]}]):
                self.assertEqual(release.pypi_ready("0.3.1"), expected)

    def test_wait_is_bounded_and_network_failure_is_not_success(self):
        with patch.object(release, "pypi_ready", side_effect=OSError("offline")) as probe, patch.object(release.time, "sleep") as sleep:
            with self.assertRaises(ValueError):
                release.wait_pypi("0.3.1", attempts=3, interval=0)
            self.assertEqual(probe.call_count, 3)
            self.assertEqual(sleep.call_count, 2)

    def test_eventual_readiness_stops_retries(self):
        with patch.object(release, "pypi_ready", side_effect=[False, True]) as probe, patch.object(release.time, "sleep"), patch("sys.stdout"):
            release.wait_pypi("0.3.1", attempts=3, interval=0)
            self.assertEqual(probe.call_count, 2)


class ReleaseAssetTests(unittest.TestCase):
    def exercise(self, existing: bytes | None, local: bytes = b"artifact"):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / "dead-letter-server-0.3.1.json"
        path.write_bytes(local)
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            if command[2] == "view":
                assets = [{"name": path.name}] if existing is not None else []
                return subprocess.CompletedProcess(command, 0, json.dumps({"assets": assets}))
            if command[2] == "download":
                (Path(command[command.index("--dir") + 1]) / path.name).write_bytes(existing)
            return subprocess.CompletedProcess(command, 0)

        return path, calls, run

    def test_new_asset_is_uploaded_without_clobber(self):
        path, calls, run = self.exercise(None)
        with patch.object(release.subprocess, "run", side_effect=run):
            release.upload_assets("v0.3.1", [path])
        self.assertEqual([c[2] for c in calls], ["view", "upload"])
        self.assertNotIn("--clobber", calls[-1])

    def test_identical_asset_is_not_uploaded_again(self):
        path, calls, run = self.exercise(b"artifact")
        with patch.object(release.subprocess, "run", side_effect=run):
            release.upload_assets("v0.3.1", [path])
        self.assertEqual([c[2] for c in calls], ["view", "download"])

    def test_different_asset_fails_before_any_write(self):
        path, calls, run = self.exercise(b"published bytes")
        with patch.object(release.subprocess, "run", side_effect=run), self.assertRaises(ValueError):
            release.upload_assets("v0.3.1", [path])
        self.assertNotIn("upload", [c[2] for c in calls])

    def test_asset_read_failure_is_not_treated_as_absence(self):
        path, calls, run = self.exercise(None)
        with patch.object(release.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "gh")), self.assertRaises(subprocess.CalledProcessError):
            release.upload_assets("v0.3.1", [path])

    def test_plugin_tag_cannot_upload_package_assets(self):
        path, calls, run = self.exercise(None)
        with patch.object(release.subprocess, "run", side_effect=run), self.assertRaises(ValueError):
            release.upload_assets("plugin-v0.3.1", [path])
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
