"""Release guard regressions; stdlib-only so they also run without app extras."""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import release_cut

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
        "plugin/.mcp.json": release.encode({"mcpServers": {"dead-letter": {"command": "uv", "args": ["run", "--frozen", "--project", "${CLAUDE_PLUGIN_ROOT}", "dead-letter-mcp"], "env": {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1", "DEAD_LETTER_MCP_DISABLE_SKILLS": "1"}}}}),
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
                    "dead-letter[mcp]==0.3.1", "dead-letter==0.6.0", "dead-letter[cli]==0.6.0"):
            with self.subTest(pin=pin):
                data = sources()
                data["plugin/pyproject.toml"] = data["plugin/pyproject.toml"].replace("dead-letter==0.3.1", pin)
                with self.assertRaises(ValueError):
                    release.check(data)

    def test_split_release_plugin_pin_requires_mcp_extra_and_lock_activation(self):
        data = release.prepare(sources(), "0.6.0")
        prepared = release.prepare_plugin(data, "0.5.0")
        self.assertEqual(release.check(prepared, locked=False), {"package": "0.6.0", "plugin": "0.5.0", "plugin_pin": "0.6.0"})
        self.assertIn('dependencies = ["dead-letter[mcp]==0.6.0"]', prepared["plugin/pyproject.toml"])
        valid_lock = (
            'version = 1\n\n'
            '[[package]]\nname = "anyio"\nversion = "4.16.0"\nsource = { registry = "https://pypi.org/simple" }\n\n'
            '[[package]]\nname = "dead-letter"\nversion = "0.6.0"\nsource = { registry = "https://pypi.org/simple" }\n\n'
            '[[package]]\nname = "dead-letter-plugin"\nversion = "0.0.0"\nsource = { virtual = "." }\n'
            'dependencies = [\n    { name = "dead-letter", extra = ["mcp"] },\n]\n\n'
            '[package.metadata]\n'
            'requires-dist = [{ name = "dead-letter", extras = ["mcp"], specifier = "==0.6.0" }]\n\n'
            '[[package]]\nname = "mcp"\nversion = "2.4.0"\nsource = { registry = "https://pypi.org/simple" }\n\n'
            '[[package]]\nname = "pyyaml"\nversion = "6.0.4"\nsource = { registry = "https://pypi.org/simple" }\n'
        )
        relocked = dict(prepared, **{"plugin/uv.lock": valid_lock})
        self.assertEqual(release.check(relocked), {"package": "0.6.0", "plugin": "0.5.0", "plugin_pin": "0.6.0"})
        # Upgrading from an existing [mcp] pin to a newer split release works too.
        next_pkg = release.prepare(relocked, "0.6.1")
        next_plug = release.prepare_plugin(next_pkg, "0.5.1")
        self.assertIn('dependencies = ["dead-letter[mcp]==0.6.1"]', next_plug["plugin/pyproject.toml"])

        # Each missing lockfile activation signal must fail closed.
        for label, bad_lock in (
            ("missing_dep_extra", valid_lock.replace('{ name = "dead-letter", extra = ["mcp"] }', '{ name = "dead-letter" }')),
            ("wrong_dep_extra", valid_lock.replace('extra = ["mcp"]', 'extra = ["cli"]')),
            ("missing_requires_dist_extra", valid_lock.replace('extras = ["mcp"], ', '')),
            ("missing_requires_dist_block", valid_lock.replace(
                '[package.metadata]\nrequires-dist = [{ name = "dead-letter", extras = ["mcp"], specifier = "==0.6.0" }]\n\n',
                '',
            )),
            ("missing_mcp_pkg", valid_lock.replace('name = "mcp"', 'name = "other-pkg"')),
            ("missing_anyio_pkg", valid_lock.replace('name = "anyio"', 'name = "other-pkg"')),
            ("missing_pyyaml_pkg", valid_lock.replace('name = "pyyaml"', 'name = "other-pkg"')),
        ):
            with self.subTest(label=label):
                broken = dict(prepared, **{"plugin/uv.lock": bad_lock})
                with self.assertRaises(ValueError):
                    release.check(broken)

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
        env = {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1", "DEAD_LETTER_MCP_DISABLE_SKILLS": "1"}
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

    def test_plugin_launcher_must_keep_the_mcp_skill_off(self):
        """The portable skill must not compete with the plugin's own gated skill."""
        current = release.plugin_environment("0.3.1")
        for env in (release.legacy_plugin_environment("0.3.1"), {**current, "DEAD_LETTER_MCP_DISABLE_SKILLS": "0"}):
            with self.subTest(env=env):
                data = sources()
                launcher = json.loads(data["plugin/.mcp.json"])["mcpServers"]["dead-letter"]
                data["plugin/.mcp.json"] = release.encode({"mcpServers": {"dead-letter": dict(launcher, env=env)}})
                with self.assertRaisesRegex(ValueError, "plugin/.mcp.json env must be exactly"):
                    release.check(data)

    def test_plugin_environment_is_keyed_to_the_plugin_version_outside_the_plugin_root(self):
        launcher = json.loads(sources()["plugin/.mcp.json"])["mcpServers"]["dead-letter"]
        skills_off = {"DEAD_LETTER_MCP_DISABLE_SKILLS": "1"}
        self.assertEqual(launcher["env"], {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1", **skills_off})
        for env in (
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.0", **skills_off},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv", **skills_off},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_ROOT}/venv-0.3.1", **skills_off},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_ROOT}/.venv", **skills_off},
            {"UV_PROJECT_ENVIRONMENT": ".venv", **skills_off},
            {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.1", **skills_off, "UV_PYTHON": "3.14"},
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
                         {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_DATA}/venv-0.3.2", "DEAD_LETTER_MCP_DISABLE_SKILLS": "1"})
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

    def test_promote_changelog_and_prepare_cli_patch_include_dated_section(self):
        sample = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- New feature.\n\n## [0.3.1] - 2026-09-19\n\n- Old.\n"
        promoted = release.promote_changelog(sample, "0.4.0", "2026-10-01")
        self.assertIn("## [Unreleased]\n\n## [0.4.0] - 2026-10-01\n\n### Added\n\n- New feature.\n", promoted)
        for bad_changelog, ver, dt, pattern in (
            ("## [Unreleased]\n\n### Added\n\n## [0.3.1] - 2026-09-19\n", "0.4.0", "2026-10-01", "no release entries"),
            (sample, "0.3.1", "2026-10-01", "already has a section"),
            (sample, "0.4.0", "2026-02-30", "YYYY-MM-DD"),
            ("# Changelog\n\n## [0.3.1] - 2026-09-19\n", "0.4.0", "2026-10-01", "exactly one"),
        ):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                release.promote_changelog(bad_changelog, ver, dt)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, content in sources().items():
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text(content, encoding="utf-8")
            (root / "CHANGELOG.md").write_text(sample, encoding="utf-8")
            stdout = io.StringIO()
            with patch("sys.stdout", stdout), patch("sys.stderr"):
                self.assertEqual(release.main(["--root", directory, "prepare", "0.4.0", "--date", "2026-10-01"]), 0)
            diff = stdout.getvalue()
            self.assertIn("+++ b/CHANGELOG.md", diff)
            self.assertIn("+## [0.4.0] - 2026-10-01", diff)
            stdout_no_cl = io.StringIO()
            with patch("sys.stdout", stdout_no_cl), patch("sys.stderr"):
                self.assertEqual(release.main(["--root", directory, "prepare", "0.4.0", "--no-changelog"]), 0)
            self.assertNotIn("CHANGELOG.md", stdout_no_cl.getvalue())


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

    def test_check_uv_requires_uv_resolution_after_index_readiness(self):
        with patch.object(release, "fetch_json", side_effect=[{"info": {"version": "0.3.1"}, "urls": [{"yanked": False}]}, {"versions": ["0.3.1"]}]), \
             patch.object(release, "uv_resolves", return_value=False) as uv_probe:
            self.assertFalse(release.pypi_ready("0.3.1", check_uv=True))
            uv_probe.assert_called_once_with("0.3.1")
        with patch.object(release, "fetch_json", side_effect=[{"info": {"version": "0.3.1"}, "urls": [{"yanked": False}]}, {"versions": ["0.3.1"]}]), \
             patch.object(release, "uv_resolves", return_value=True):
            self.assertTrue(release.pypi_ready("0.3.1", check_uv=True))
        with patch.object(release.shutil, "which", return_value=None), self.assertRaisesRegex(ValueError, "uv is required"):
            release.wait_pypi("0.3.1", attempts=1, interval=0, check_uv=True)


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


class ReleaseNotesTests(unittest.TestCase):
    def test_extracts_section_and_rewrites_only_repo_relative_links(self):
        changelog = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "- Pending note with [doc](docs/unreleased.md).\n\n"
            "## [0.3.1] - 2026-09-19\n\n"
            "### Added\n\n"
            "- See [contract](docs/reference/contracts-core.md#section) and [guide](./README.md \"Read me\").\n"
            "- Check [the plugin\n"
            "  directory](plugin/) and [bracket](<docs/a.md>).\n"
            "- Keep [site](https://example.com/docs/a.md), [mail](mailto:a@example.com), and [local](#added).\n"
            "- Keep inline code `[code](docs/ignored.md)` and `` `[nested](docs/ignored2.md)` ``.\n"
            "- Ref link [r][ref].\n\n"
            "```markdown\n"
            "## [0.3.1] - 2026-09-19\n"
            "Keep [fenced](docs/fenced.md)\n"
            "```\n\n"
            "[ref]: docs/ref.md#top\n\n"
            "## [0.3.0] - 2026-09-01\n\n"
            "- Older [doc](docs/old.md).\n"
        )
        existing = {"docs/reference/contracts-core.md", "README.md", "plugin", "docs/a.md", "docs/ref.md"}
        rel_date, notes, rewritten = release_cut.extract_release_notes(
            changelog, "0.3.1", stable_check=release.stable, path_exists=existing.__contains__
        )
        self.assertEqual(rel_date, "2026-09-19")
        self.assertEqual(
            rewritten,
            ["docs/reference/contracts-core.md", "README.md", "plugin/", "docs/a.md", "docs/ref.md"],
        )
        blob = "https://github.com/BigCactusLabs/dead-letter/blob/v0.3.1"
        self.assertIn(f"[contract]({blob}/docs/reference/contracts-core.md#section)", notes)
        self.assertIn(f'[guide]({blob}/README.md "Read me")', notes)
        self.assertIn(f"directory]({blob}/plugin/)", notes)
        self.assertIn(f"[bracket](<{blob}/docs/a.md>)", notes)
        self.assertIn(f"[ref]: {blob}/docs/ref.md#top", notes)
        self.assertIn("[site](https://example.com/docs/a.md)", notes)
        self.assertIn("[mail](mailto:a@example.com)", notes)
        self.assertIn("[local](#added)", notes)
        self.assertIn("`[code](docs/ignored.md)`", notes)
        self.assertIn("`` `[nested](docs/ignored2.md)` ``", notes)
        self.assertIn("Keep [fenced](docs/fenced.md)", notes)
        self.assertNotIn("docs/unreleased.md", notes)
        self.assertNotIn("docs/old.md", notes)
        self.assertTrue(notes.endswith("\n"))

    def test_rejects_missing_duplicate_empty_or_invalid_date_sections(self):
        cases = (
            ("## [Unreleased]\n\n- Only unreleased.\n", "missing dated"),
            ("## [0.3.1] - 2026-09-19\n\n- One.\n\n## [0.3.1] - 2026-09-20\n\n- Two.\n", "duplicate"),
            ("## [0.3.1] - 2026-02-30\n\n- Bad date.\n", "invalid release date"),
            ("## [0.3.1] - 2026-09-19\n\n## [0.3.0] - 2026-09-01\n\n- Prev.\n", "is empty"),
        )
        for changelog, pattern in cases:
            with self.subTest(pattern=pattern), self.assertRaisesRegex(ValueError, pattern):
                release_cut.extract_release_notes(changelog, "0.3.1", stable_check=release.stable)

    def test_rejects_unsafe_or_missing_relative_links(self):
        for bad_link in ("../escape.md", "/etc/passwd", "docs/file.md?raw=1", "docs/missing.md"):
            with self.subTest(bad_link=bad_link):
                changelog = f"## [0.3.1] - 2026-09-19\n\n- [bad]({bad_link})\n"
                with self.assertRaises(ValueError):
                    release_cut.extract_release_notes(
                        changelog, "0.3.1", stable_check=release.stable, path_exists=lambda p: p == "README.md"
                    )

    def test_cli_release_notes_output_must_be_outside_repo(self):
        with tempfile.TemporaryDirectory() as repo_dir, tempfile.TemporaryDirectory() as out_dir:
            root = Path(repo_dir)
            (root / "README.md").write_text("# hi\n", encoding="utf-8")
            (root / "CHANGELOG.md").write_text(
                "## [0.3.1] - 2026-09-19\n\n- See [readme](README.md).\n", encoding="utf-8"
            )
            inside = root / "release-notes.md"
            stderr = io.StringIO()
            with patch("sys.stderr", stderr):
                self.assertEqual(
                    release.main(["--root", str(root), "release-notes", "0.3.1", "--output", str(inside)]), 1
                )
            self.assertIn("outside the repository", stderr.getvalue())
            self.assertFalse(inside.exists())

            outside = Path(out_dir) / "notes.md"
            self.assertEqual(
                release.main(["--root", str(root), "release-notes", "0.3.1", "--verify-links", "--output", str(outside)]),
                0,
            )
            self.assertEqual(
                outside.read_text(encoding="utf-8"),
                "- See [readme](https://github.com/BigCactusLabs/dead-letter/blob/v0.3.1/README.md).\n",
            )


class ReleaseCutTests(unittest.TestCase):
    def make_repo(
        self,
        *,
        data: dict[str, str] | None = None,
        changelog: str | None = None,
        extra_files: dict[str, str] | None = None,
    ) -> tuple[Path, Path, str]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        bare = base / "origin.git"
        repo = base / "repo"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(bare)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
        subprocess.run(["git", "config", "tag.gpgSign", "false"], cwd=repo, check=True)
        subprocess.run(["git", "config", "commit.gpgSign", "false"], cwd=repo, check=True)

        files = data if data is not None else sources()
        for name, content in files.items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        (repo / "README.md").write_text("# dead-letter\n", encoding="utf-8")
        (repo / "CHANGELOG.md").write_text(
            changelog
            if changelog is not None
            else "## [0.3.1] - 2026-09-19\n\n### Added\n\n- Added release guide in [README](README.md).\n",
            encoding="utf-8",
        )
        for name, content in (extra_files or {}).items():
            target = repo / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "chore: prepare 0.3.1"], cwd=repo, check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "main"], cwd=repo, check=True)
        sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True).stdout.strip()
        return repo, bare, sha

    def test_cut_dry_run_reads_exact_commit_and_writes_nothing(self):
        repo, bare, sha = self.make_repo()
        # Dirty the working tree with drifted metadata to prove cut reads from --commit, not disk.
        (repo / "pyproject.toml").write_text("[project]\nname='broken'\n", encoding="utf-8")
        stdout = io.StringIO()
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), patch("sys.stdout", stdout):
            code = release.main(["--root", str(repo), "cut", "0.3.1", "--commit", sha, "--json"])
        self.assertEqual(code, 0)
        report = json.loads(stdout.getvalue())
        self.assertFalse(report["published"])
        self.assertEqual(report["tag"], "v0.3.1")
        self.assertEqual(report["title"], "dead-letter 0.3.1")
        self.assertEqual(report["commit"], sha)
        self.assertEqual(report["rewritten_links"], ["README.md"])
        # No local or remote tags were created.
        tags = subprocess.run(["git", "tag", "-l"], cwd=repo, check=True, text=True, capture_output=True).stdout.strip()
        self.assertEqual(tags, "")

    def test_cut_rejects_bad_sha_origin_ancestry_existing_tag_and_no_fetch_publish(self):
        repo, bare, sha = self.make_repo()
        # Bad SHA
        with self.assertRaisesRegex(ValueError, "40-character"):
            release_cut.cut_package(
                repo, "0.3.1", sha[:12], files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )
        # --no-fetch + --publish
        with self.assertRaisesRegex(ValueError, "--no-fetch"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                publish=True, no_fetch=True,
            )
        # Disallowed origin remote (using default ALLOWED_REMOTES against local bare path)
        with self.assertRaisesRegex(ValueError, "BigCactusLabs/dead-letter"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )
        # Commit not on origin/main
        subprocess.run(["git", "checkout", "-q", "-b", "side"], cwd=repo, check=True)
        (repo / "README.md").write_text("# unpushed\n", encoding="utf-8")
        subprocess.run(["git", "commit", "-q", "-am", "side commit"], cwd=repo, check=True)
        side_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True).stdout.strip()
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), self.assertRaisesRegex(ValueError, "ancestor of origin/main"):
            release_cut.cut_package(
                repo, "0.3.1", side_sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )
        # Existing tag on origin
        subprocess.run(["git", "tag", "-a", "v0.3.1", sha, "-m", "existing"], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "origin", "refs/tags/v0.3.1"], cwd=repo, check=True)
        subprocess.run(["git", "tag", "-d", "v0.3.1"], cwd=repo, check=True, capture_output=True)
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), self.assertRaisesRegex(ValueError, "already exists"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )
        # Disallowed origin pushurl even when fetch URL matches
        subprocess.run(["git", "remote", "set-url", "--push", "origin", "https://example.invalid/other.git"], cwd=repo, check=True)
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), self.assertRaisesRegex(ValueError, "BigCactusLabs/dead-letter"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )

    def test_cut_rejects_broken_changelog_link_at_commit(self):
        repo, bare, sha = self.make_repo(
            changelog="## [0.3.1] - 2026-09-19\n\n- Broken [link](docs/does-not-exist.md).\n"
        )
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), \
             self.assertRaisesRegex(ValueError, "does not exist in target tree"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
            )

    def test_format_cut_report_text_covers_package_and_plugin_modes(self):
        pkg_dry = release_cut.format_cut_report({
            "kind": "package", "published": False, "version": "0.3.1", "tag": "v0.3.1",
            "title": "dead-letter 0.3.1", "commit": "a" * 40, "changelog_date": "2026-09-19",
            "notes_sha256": "b" * 64, "rewritten_links": ["README.md"], "commands": [["git", "tag"]],
        })
        self.assertIn("DRY-RUN PLAN", pkg_dry)
        self.assertIn("1 rewritten", pkg_dry)
        self.assertIn("Re-run with --publish", pkg_dry)
        plug_dry = release_cut.format_cut_report({
            "kind": "plugin", "published": False, "version": "0.4.0", "tag": "plugin-v0.4.0",
            "commit": "a" * 40, "plugin_pin": "0.3.1", "commands": [["git", "tag"]],
        })
        self.assertIn("dead-letter==0.3.1", plug_dry)
        self.assertIn("wait-pypi" if "wait-pypi" in plug_dry else "PyPI readiness", plug_dry)
        plug_split = release_cut.format_cut_report({
            "kind": "plugin", "published": False, "version": "0.5.0", "tag": "plugin-v0.5.0",
            "commit": "a" * 40, "plugin_pin": "0.6.0", "commands": [["git", "tag"]],
        })
        self.assertIn("dead-letter[mcp]==0.6.0", plug_split)

    def test_cut_publish_tags_pushes_and_creates_release_with_outside_notes(self):
        repo, bare, sha = self.make_repo()
        gh_calls: list[list[str]] = []
        captured_notes: dict[str, str] = {}
        real_run = release_cut.subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == "gh":
                gh_calls.append(command)
                if command[1:3] == ["auth", "status"]:
                    return subprocess.CompletedProcess(command, 0, "Logged in", "")
                if command[1:3] == ["release", "view"]:
                    return subprocess.CompletedProcess(command, 1, "", "release not found")
                if command[1:3] == ["release", "create"]:
                    notes_file = Path(command[command.index("--notes-file") + 1])
                    self.assertFalse(notes_file.resolve().is_relative_to(repo.resolve()))
                    captured_notes["body"] = notes_file.read_text(encoding="utf-8")
                    return subprocess.CompletedProcess(command, 0, "https://github.com/BigCactusLabs/dead-letter/releases/tag/v0.3.1\n", "")
            return real_run(command, **kwargs)

        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), \
             patch.object(release_cut.subprocess, "run", side_effect=fake_run):
            report = release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                publish=True,
            )

        self.assertTrue(report["published"])
        self.assertEqual(report["release_url"], "https://github.com/BigCactusLabs/dead-letter/releases/tag/v0.3.1")
        self.assertEqual([c[1:3] for c in gh_calls], [["auth", "status"], ["release", "view"], ["release", "create"]])
        create_cmd = gh_calls[-1]
        self.assertIn("--verify-tag", create_cmd)
        self.assertIn("--latest", create_cmd)
        self.assertIn("dead-letter 0.3.1", create_cmd)
        self.assertEqual(
            captured_notes["body"],
            "### Added\n\n- Added release guide in [README](https://github.com/BigCactusLabs/dead-letter/blob/v0.3.1/README.md).\n",
        )
        remote_peeled = subprocess.run(
            ["git", "rev-parse", "refs/tags/v0.3.1^{commit}"], cwd=bare, check=True, text=True, capture_output=True
        ).stdout.strip()
        self.assertEqual(remote_peeled, sha)

    def test_cut_publish_fails_before_tagging_if_release_view_errors_or_exists(self):
        for view_result in (
            subprocess.CompletedProcess(["gh"], 0, '{"tagName":"v0.3.1"}', ""),
            subprocess.CompletedProcess(["gh"], 1, "", "HTTP 500: server error"),
        ):
            with self.subTest(rc=view_result.returncode):
                repo, bare, sha = self.make_repo()
                real_run = release_cut.subprocess.run

                def fake_run(command, **kwargs):
                    if command[0] == "gh":
                        if command[1:3] == ["auth", "status"]:
                            return subprocess.CompletedProcess(command, 0, "ok", "")
                        if command[1:3] == ["release", "view"]:
                            return view_result
                    return real_run(command, **kwargs)

                with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), \
                     patch.object(release_cut.subprocess, "run", side_effect=fake_run), \
                     self.assertRaises(ValueError):
                    release_cut.cut_package(
                        repo, "0.3.1", sha, files=release.FILES,
                        stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                        publish=True,
                    )
                tags = subprocess.run(["git", "tag", "-l"], cwd=repo, check=True, text=True, capture_output=True).stdout.strip()
                self.assertEqual(tags, "")

    def test_cut_publish_reports_recovery_if_release_create_fails_after_push(self):
        repo, bare, sha = self.make_repo()
        real_run = release_cut.subprocess.run

        def fake_run(command, **kwargs):
            if command[0] == "gh":
                if command[1:3] == ["auth", "status"]:
                    return subprocess.CompletedProcess(command, 0, "ok", "")
                if command[1:3] == ["release", "view"]:
                    return subprocess.CompletedProcess(command, 1, "", "release not found")
                if command[1:3] == ["release", "create"]:
                    return subprocess.CompletedProcess(command, 1, "", "API timeout")
            return real_run(command, **kwargs)

        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), \
             patch.object(release_cut.subprocess, "run", side_effect=fake_run), \
             self.assertRaisesRegex(ValueError, "Do not re-tag"):
            release_cut.cut_package(
                repo, "0.3.1", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                publish=True,
            )

    def test_cut_plugin_dry_run_and_publish_wait_for_pypi_before_tagging(self):
        data = sources()
        for name in ("plugin/.claude-plugin/plugin.json", "plugin/.mcp.json"):
            data[name] = data[name].replace("0.3.1", "0.4.0")
        data = with_pin(data, "0.3.0")
        repo, bare, sha = self.make_repo(data=data)

        # Dry-run makes zero writes and never calls wait_pypi.
        wait_calls: list[str] = []
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})):
            dry = release_cut.cut_plugin(
                repo, "0.4.0", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                wait_pypi=wait_calls.append, publish=False,
            )
        self.assertFalse(dry["published"])
        self.assertEqual(dry["tag"], "plugin-v0.4.0")
        self.assertEqual(dry["plugin_pin"], "0.3.0")
        self.assertEqual(wait_calls, [])

        # If wait_pypi fails, no tag is created.
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})), \
             self.assertRaisesRegex(ValueError, "not ready"):
            release_cut.cut_plugin(
                repo, "0.4.0", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                wait_pypi=lambda v: (_ for _ in ()).throw(ValueError("not ready")), publish=True,
            )
        tags = subprocess.run(["git", "tag", "-l"], cwd=repo, check=True, text=True, capture_output=True).stdout.strip()
        self.assertEqual(tags, "")

        # When wait_pypi succeeds, plugin tag is created and pushed without invoking gh.
        with patch.object(release_cut, "ALLOWED_REMOTES", frozenset({str(bare)})):
            pub = release_cut.cut_plugin(
                repo, "0.4.0", sha, files=release.FILES,
                stable_check=release.stable, check_sources=release.check, check_tag=release.check_tag,
                wait_pypi=wait_calls.append, publish=True,
            )
        self.assertTrue(pub["published"])
        self.assertEqual(wait_calls, ["0.3.0"])
        remote_peeled = subprocess.run(
            ["git", "rev-parse", "refs/tags/plugin-v0.4.0^{commit}"], cwd=bare, check=True, text=True, capture_output=True
        ).stdout.strip()
        self.assertEqual(remote_peeled, sha)


if __name__ == "__main__":
    unittest.main()
