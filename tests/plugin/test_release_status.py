"""Synthetic release evidence only: no public credentials, mail, or publications."""
from __future__ import annotations

import base64
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import release
import release_evidence as e
import release_status as s

VERSION = "1.2.3"
NOW = datetime(2026, 9, 19, tzinfo=timezone.utc)
SHA = "a" * 40
PYPI = f"https://pypi.org/pypi/dead-letter/{VERSION}/json"
GITHUB = f"{e.API}{e.REPO}/releases/tags/v{VERSION}"
TOKEN = "https://ghcr.io/token?service=ghcr.io&scope=repository%3Abigcactuslabs%2Fdead-letter%3Apull"
OCI = f"https://ghcr.io/v2/bigcactuslabs/dead-letter/manifests/{VERSION}"
LAUNCHER = {**s.PLUGIN_LAUNCHER, "env": s.plugin_environment()}
REMOVE_UI = '    rm bin/"dead-letter-ui"\n'


def file_entry(name, kind="sdist", sha="b" * 64, age=1):
    return {"filename": name, "packagetype": kind, "url": "https://files.pythonhosted.org/packages/fixture/" + name,
            "digests": {"sha256": sha}, "yanked": False, "upload_time_iso_8601": (NOW - timedelta(days=age)).isoformat()}


def python_release(version=VERSION):
    return {"info": {"name": "dead-letter", "version": version}, "urls": [
        file_entry(f"dead_letter-{version}.tar.gz"), file_entry(f"dead_letter-{version}-py3-none-any.whl", "bdist_wheel", "c" * 64)]}


def formula_text(version=VERSION):
    # dead-letter-ui is not shipped from 0.6.0 on; >=0.6.0 resolves [mcp] extra resources.
    split_mcp = tuple(map(int, version.split("."))) >= (0, 6, 0)
    remove_ui = "" if split_mcp else REMOVE_UI
    mcp_resources = (
        f'  resource "mcp" do\n'
        f'    url "https://files.pythonhosted.org/packages/fixture/mcp-2.4.0-py3-none-any.whl"\n'
        f'    sha256 "{"1" * 64}"\n'
        f'  end\n'
        f'  resource "anyio" do\n'
        f'    url "https://files.pythonhosted.org/packages/fixture/anyio-4.16.0-py3-none-any.whl"\n'
        f'    sha256 "{"2" * 64}"\n'
        f'  end\n'
        f'  resource "pyyaml" do\n'
        f'    url "https://files.pythonhosted.org/packages/fixture/pyyaml-6.0.4-cp314-cp314-macosx_11_0_arm64.whl"\n'
        f'    sha256 "{"3" * 64}"\n'
        f'  end\n'
        if split_mcp
        else ""
    )
    return f'''class DeadLetter < Formula
  include Language::Python::Virtualenv
  url "https://files.pythonhosted.org/packages/fixture/dead_letter-{version}.tar.gz"
  sha256 "{'b' * 64}"
  depends_on arch: :arm64
  depends_on "python@3.14"
  resource "six" do
    url "https://files.pythonhosted.org/packages/fixture/six-1.17.0-py3-none-any.whl"
    sha256 "{'d' * 64}"
  end
{mcp_resources}  def install
{remove_ui}  end
end
'''


def removing(text, entrypoint):
    """Add an ``rm`` of one entrypoint to the formula's install block."""
    return text.replace("  def install\n", f'  def install\n    rm bin/"{entrypoint}"\n', 1)


class MemoryClient(e.Client):
    def __init__(self):
        self.responses = {}
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(url)
        value = self.responses.get(url, e.Missing("not found"))
        if isinstance(value, Exception):
            raise value
        if isinstance(value, tuple):
            return value
        return json.dumps(value).encode(), {}

    def add_file(self, repo, path, text, sha=SHA):
        body = text.encode()
        blob = hashlib.sha1(f"blob {len(body)}\0".encode() + body).hexdigest()
        self.responses[f"{e.API}{repo}/contents/{path}?ref={sha}"] = {
            "type": "file", "encoding": "base64", "sha": blob, "size": len(body), "content": base64.b64encode(body).decode()}


def hosted_ard_payload(version=VERSION, *, include_extra=False):
    entries = [
        {
            "identifier": s.ARD_MCP_ID,
            "displayName": "dead-letter MCP server",
            "type": "application/mcp-server-card+json",
            "url": f"https://github.com/{e.REPO}/releases/download/v{version}/dead-letter-server-{version}.json",
            "version": version,
            "metadata": {
                "registry": f"https://registry.modelcontextprotocol.io/v0.1/servers/io.github.BigCactusLabs%2Fdead-letter/versions/{version}",
                "package": f"https://pypi.org/project/dead-letter/{version}/",
            },
        },
        {
            "identifier": s.ARD_SKILL_ID,
            "displayName": "dead-letter Agent Skill",
            "type": "application/agent-skills+md",
            "url": f"https://raw.githubusercontent.com/{e.REPO}/v{version}/skills/dead-letter/SKILL.md",
            "version": version,
            "metadata": {
                "install": f"gh skill install {e.REPO} dead-letter@v{version}",
            },
        },
    ]
    if include_extra:
        entries.insert(0, {
            "identifier": "urn:air:bigcactuslabs.xyz:field-notes:correspondence",
            "type": "text/html",
            "url": "https://bigcactuslabs.xyz/field-notes/",
            "version": "1.0.0",
        })
    return {"entries": entries}


def uvx_launcher(package="dead-letter", pin=VERSION):
    return {"command": "uvx", "args": ["--from", f"{package}=={pin}"]}


def add_plugin(client, version, launcher, pin=VERSION):
    """Publish one plugin version whose tag, marketplace entry and manifest agree."""
    client.responses[f"{e.API}{e.REPO}/git/ref/tags/plugin-v{version}"] = {"object": {"sha": SHA, "type": "commit"}}
    client.add_file(e.MARKETPLACE, ".claude-plugin/marketplace.json", json.dumps({"plugins": [{
        "name": "dead-letter", "version": version, "source": {
            "source": "git-subdir", "url": f"https://github.com/{e.REPO}.git", "path": "plugin",
            "ref": f"plugin-v{version}", "sha": SHA}}]}))
    client.add_file(e.REPO, "plugin/.claude-plugin/plugin.json", json.dumps({"version": version}))
    client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": launcher}}))
    dep = f"dead-letter[mcp]=={pin}" if tuple(map(int, pin.split("."))) >= (0, 6, 0) else f"dead-letter=={pin}"
    client.add_file(e.REPO, "plugin/pyproject.toml", f'[project]\ndependencies = ["{dep}"]\n')


def fixture(pin=VERSION, tap_version=VERSION, ard_version=VERSION):
    client = MemoryClient()
    r = client.responses
    r[PYPI] = python_release()
    r[f"https://pypi.org/pypi/dead-letter/{pin}/json"] = python_release(pin)
    r[f"https://pypi.org/pypi/dead-letter/{tap_version}/json"] = python_release(tap_version)
    checksums = {f["filename"]: f["digests"]["sha256"] for f in r[PYPI]["urls"]}
    oci = json.dumps({"schemaVersion": 2, "manifests": [{"platform": {"os": "linux", "architecture": arch}}
                                                               for arch in ("amd64", "arm64")]}).encode()
    image_digest = "sha256:" + hashlib.sha256(oci).hexdigest()
    r[TOKEN] = {"token": "SYNTHETIC_TOKEN"}
    r[OCI] = (oci, {"docker-content-digest": image_digest})
    bundle_name = f"dead-letter-mcp-{VERSION}.mcpb"
    manifest_name = f"dead-letter-server-{VERSION}.json"
    bundle = b"synthetic bundle bytes, never executed"
    bundle_url = f"https://github.com/{e.REPO}/releases/download/v{VERSION}/{bundle_name}"
    server = {"name": e.SERVER, "version": VERSION, "packages": [
        {"registryType": "pypi", "identifier": "dead-letter", "version": VERSION,
         "runtimeArguments": [{"name": "--from", "value": f"dead-letter[mcp]=={VERSION}"}]},
        {"registryType": "mcpb", "identifier": bundle_url, "version": VERSION, "fileSha256": hashlib.sha256(bundle).hexdigest()},
        {"registryType": "oci", "identifier": e.IMAGE + "@" + image_digest}]}
    assets = {bundle_name: bundle, manifest_name: json.dumps(server).encode()}
    for name, body in list(assets.items()):
        assets[name + ".sha256"] = f"{hashlib.sha256(body).hexdigest()}  {name}\n".encode()
    r[GITHUB] = {"tag_name": "v" + VERSION, "draft": False, "prerelease": False, "immutable": False, "assets": []}
    for name, body in assets.items():
        url = f"https://github.com/{e.REPO}/releases/download/v{VERSION}/{name}"
        r[GITHUB]["assets"].append({"name": name, "browser_download_url": url, "size": len(body), "state": "uploaded"})
        r[url] = (body, {})
    r[s.REGISTRY + VERSION] = {"server": deepcopy(server), "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active"}}}
    for repo, ref in ((e.MARKETPLACE, "heads/main"), (e.TAP, "heads/main"), (e.REPO, "heads/release")):
        r[f"{e.API}{repo}/git/ref/{ref}"] = {"object": {"sha": SHA, "type": "commit"}}
    add_plugin(client, "9.0.0", LAUNCHER, pin)
    client.add_file(e.TAP, "Formula/dead-letter.rb", formula_text(tap_version))
    r[e.HOSTED_ARD] = hosted_ard_payload(ard_version)
    return client, checksums, image_digest


class StatusTests(unittest.TestCase):
    def setUp(self):
        self.client, self.checksums, self.image = fixture()

    def report(self, **kwargs):
        return s.collect(VERSION, client=self.client, now=NOW, checksums=self.checksums, **kwargs)

    def test_all_channels_verified_and_no_latest(self):
        report = self.report()
        self.assertEqual(report["counts"]["verified"], 7)
        self.assertEqual(report["exit_code"], 0)
        self.assertTrue(all("latest" not in url for url in self.client.calls))
        self.assertNotIn("SYNTHETIC_TOKEN", json.dumps(report))

    def test_missing_build_evidence_never_self_attests(self):
        report = s.collect(VERSION, client=self.client, now=NOW)
        self.assertEqual(report["channels"]["pypi"]["status"], "unable-to-verify")
        self.assertEqual(report["channels"]["homebrew"]["status"], "unable-to-verify")
        self.assertEqual(report["exit_code"], 1)

    def test_network_failure_is_unknown_not_missing_and_does_not_stop_other_channels(self):
        self.client.responses[PYPI] = e.Unavailable("HTTP 503")
        report = self.report()
        self.assertEqual(report["channels"]["pypi"]["status"], "unable-to-verify")
        self.assertEqual(report["channels"]["github-release"]["status"], "verified")
        self.assertEqual(len(report["channels"]), 7)

    def test_pypi_checksum_conflict(self):
        self.client.responses[PYPI]["urls"][0]["digests"]["sha256"] = "d" * 64
        self.assertEqual(self.report()["channels"]["pypi"]["status"], "conflicting")

    def test_old_partial_release_needs_new_version(self):
        files = self.client.responses[PYPI]["urls"]
        files.pop()
        files[0]["upload_time_iso_8601"] = (NOW - timedelta(days=15)).isoformat()
        row = self.report()["channels"]["pypi"]
        self.assertEqual(row["status"], "missing")
        self.assertTrue(row["evidence"]["needs_new_version"])
        self.assertIn("Needs new version", row["next_action"])

    def test_recent_or_unknown_age_is_not_promise_of_retry(self):
        self.client.responses[PYPI]["urls"].pop()
        for date in ((NOW - timedelta(days=14)).isoformat(), "malformed"):
            self.client.responses[PYPI]["urls"][0]["upload_time_iso_8601"] = date
            row = self.report()["channels"]["pypi"]
            self.assertEqual(row["status"], "missing")
            self.assertFalse(row["evidence"]["needs_new_version"])
            self.assertIn("not verified", row["next_action"])

    def test_pypi_yanked_extra_and_malformed(self):
        original = deepcopy(self.client.responses[PYPI])
        for mutate, expected in ((lambda d: d["urls"][0].update(yanked=True), "conflicting"),
                                 (lambda d: d["urls"].append(file_entry("surprise.whl", "bdist_wheel")), "conflicting"),
                                 (lambda d: d.update(urls=None), "unable-to-verify")):
            self.client.responses[PYPI] = deepcopy(original)
            mutate(self.client.responses[PYPI])
            self.assertEqual(self.report()["channels"]["pypi"]["status"], expected)

    def test_github_missing_assets_and_immutable_recovery(self):
        self.client.responses[GITHUB]["assets"].pop()
        self.client.responses[GITHUB]["immutable"] = True
        row = self.report()["channels"]["github-release"]
        self.assertEqual(row["status"], "missing")
        self.assertIn("immutable", row["next_action"])

    def test_asset_tamper_blocks_registry_verification(self):
        asset = self.client.responses[GITHUB]["assets"][0]
        body, headers = self.client.responses[asset["browser_download_url"]]
        self.client.responses[asset["browser_download_url"]] = (b"x" * len(body), headers)
        report = self.report()
        self.assertEqual(report["channels"]["github-release"]["status"], "conflicting")
        self.assertEqual(report["channels"]["mcp-registry"]["status"], "unable-to-verify")

    def test_asset_url_cannot_redirect_to_arbitrary_host(self):
        self.client.responses[GITHUB]["assets"][0]["browser_download_url"] = "https://example.test/secret"
        self.assertEqual(self.report()["channels"]["github-release"]["status"], "conflicting")
        self.assertFalse(any("example.test" in url for url in self.client.calls))

    def test_registry_checks_exact_packages_and_active_state(self):
        self.client.responses[s.REGISTRY + VERSION]["server"]["packages"][1]["fileSha256"] = "e" * 64
        self.assertEqual(self.report()["channels"]["mcp-registry"]["status"], "conflicting")

    def test_oci_ledger_disagreement(self):
        self.assertEqual(self.report(expected_oci="sha256:" + "b" * 64)["channels"]["ghcr"]["status"], "conflicting")

    def test_ghcr_token_404_is_unknown_but_manifest_404_is_missing(self):
        self.client.responses[TOKEN] = e.Missing("404")
        self.assertEqual(self.report()["channels"]["ghcr"]["status"], "unable-to-verify")
        self.client.responses[TOKEN] = {"token": "fixture"}
        self.client.responses[OCI] = e.Missing("404")
        self.assertEqual(self.report()["channels"]["ghcr"]["status"], "missing")

    def test_ghcr_tag_header_tamper(self):
        body, headers = self.client.responses[OCI]
        self.client.responses[OCI] = (body, {"docker-content-digest": "sha256:" + "e" * 64})
        self.assertEqual(self.report()["channels"]["ghcr"]["status"], "conflicting")

    def test_independent_plugin_version_is_valid(self):
        row = self.report()["channels"]["plugin-marketplace"]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["evidence"]["plugin_version"], "9.0.0")

    def test_pre_lock_extra_launcher_pin_is_still_recognized(self):
        add_plugin(self.client, "0.4.0", uvx_launcher("dead-letter[mcp]"))
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "verified")

    def test_locked_project_launcher_reads_the_published_project_pin(self):
        self.client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": LAUNCHER}}))
        self.client.add_file(e.REPO, "plugin/pyproject.toml", f'[project]\ndependencies = ["dead-letter[mcp]=={VERSION}"]\n')
        row = self.report()["channels"]["plugin-marketplace"]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["evidence"]["runtime_pin"], VERSION)

    def test_locked_project_launcher_rejects_bare_pin_for_split_release_and_accepts_historical_bare_pin(self):
        self.client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": LAUNCHER}}))
        self.client.add_file(e.REPO, "plugin/pyproject.toml", f'[project]\ndependencies = ["dead-letter=={VERSION}"]\n')
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "conflicting")

        self.client, _, _ = fixture(pin="0.5.0")
        row = self.report()["channels"]["plugin-marketplace"]
        self.assertEqual(row["status"], "deferred")
        self.assertEqual(row["evidence"]["runtime_pin"], "0.5.0")

    def test_locked_project_launcher_rejects_floating_pin(self):
        self.client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": LAUNCHER}}))
        self.client.add_file(e.REPO, "plugin/pyproject.toml", '[project]\ndependencies = ["dead-letter>=1.0.0"]\n')
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "conflicting")

    def test_locked_project_fetch_failure_is_unable_to_verify(self):
        self.client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": LAUNCHER}}))
        self.client.responses[f"{e.API}{e.REPO}/contents/plugin/pyproject.toml?ref={SHA}"] = e.Unavailable("HTTP 503")
        row = self.report()["channels"]["plugin-marketplace"]
        self.assertEqual(row["status"], "unable-to-verify")
        self.assertEqual(row["evidence"]["error_type"], "Unavailable")
        self.assertEqual(row["evidence"]["error"], "HTTP 503")

    def test_each_launcher_form_is_accepted_only_for_the_versions_that_shipped_it(self):
        def current(version):
            del version
            return {**s.PLUGIN_LAUNCHER, "env": s.plugin_environment()}

        def data_venv_skills(version):
            return {"command": "uv", "args": s.DATA_VENV_PLUGIN_ARGS, "env": s.data_venv_plugin_environment(version)}

        def legacy(version):
            return {"command": "uv", "args": s.DATA_VENV_PLUGIN_ARGS, "env": s.legacy_plugin_environment(version)}

        def isolated(version):
            del version
            return {"command": "uv", "args": s.ISOLATED_PLUGIN_ARGS}

        def uvx(version):
            del version
            return uvx_launcher()

        for form, verified, conflicting in (
            (current, ("0.5.1", "0.10.0", "9.0.0"), ("0.4.13", "0.4.15", "0.4.17", "0.4.18", "0.5.0")),
            (data_venv_skills, ("0.4.18", "0.5.0"), ("0.4.13", "0.4.15", "0.4.17", "0.5.1", "9.0.0")),
            (legacy, ("0.4.16", "0.4.17"), ("0.4.13", "0.4.15", "0.4.18", "0.5.0", "0.5.1", "9.0.0")),
            (isolated, ("0.4.14", "0.4.15"), ("0.4.13", "0.4.16", "0.4.17", "0.4.18", "0.5.0", "0.5.1", "9.0.0")),
            (uvx, ("0.2.0", "0.4.13"), ("0.4.14", "0.4.17", "0.4.18", "0.5.1", "9.0.0")),
        ):
            for version in (*verified, *conflicting):
                with self.subTest(form=form.__name__, version=version):
                    add_plugin(self.client, version, form(version))
                    row = self.report()["channels"]["plugin-marketplace"]
                    self.assertEqual(row["status"], "verified" if version in verified else "conflicting")

    def test_locked_project_launcher_requires_supported_environment(self):
        unfrozen = deepcopy(LAUNCHER)
        unfrozen["args"].remove("--frozen")
        for launcher in (
            unfrozen,
            {**s.PLUGIN_LAUNCHER},
            {**s.PLUGIN_LAUNCHER, "env": {"DEAD_LETTER_MCP_DISABLE_SKILLS": "0"}},
            {**s.PLUGIN_LAUNCHER, "env": s.data_venv_plugin_environment("9.0.0")},
            {"command": "uv", "args": s.DATA_VENV_PLUGIN_ARGS, "env": s.data_venv_plugin_environment("9.0.0")},
            {"command": "uv", "args": s.DATA_VENV_PLUGIN_ARGS, "env": s.legacy_plugin_environment("9.0.0")},
            {"command": "uv", "args": s.DATA_VENV_PLUGIN_ARGS, "env": {"UV_PROJECT_ENVIRONMENT": "${CLAUDE_PLUGIN_ROOT}/.venv"}},
        ):
            with self.subTest(launcher=launcher):
                self.client.add_file(e.REPO, "plugin/.mcp.json", json.dumps({"mcpServers": {"dead-letter": launcher}}))
                row = self.report()["channels"]["plugin-marketplace"]
                self.assertEqual(row["status"], "conflicting")
                self.assertEqual(row["detail"], "plugin launcher does not run the shipped lock in a supported environment")

    def test_different_existing_plugin_pin_and_tap_are_deferred(self):
        self.client, _, _ = fixture(pin="1.2.2", tap_version="1.2.1")
        report = self.report()
        self.assertEqual(report["channels"]["plugin-marketplace"]["status"], "deferred")
        self.assertEqual(report["channels"]["homebrew"]["status"], "deferred")
        self.assertEqual(report["exit_code"], 0)

    def test_legacy_tap_mcp_removal_is_deferred(self):
        self.client, _, _ = fixture(tap_version="0.4.5")
        text = removing(formula_text("0.4.5"), "dead-letter-mcp")
        self.client.add_file(e.TAP, "Formula/dead-letter.rb", text)
        report = self.report()
        row = report["channels"]["homebrew"]
        self.assertEqual(row["status"], "deferred")
        self.assertEqual(row["evidence"]["formula_version"], "0.4.5")
        self.assertEqual(report["exit_code"], 0)

    def test_nonexistent_plugin_pin_is_not_deferred(self):
        self.client, _, _ = fixture(pin="1.2.2")
        self.client.responses["https://pypi.org/pypi/dead-letter/1.2.2/json"] = e.Missing("404")
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "conflicting")

    def test_plugin_branch_disagreement(self):
        self.client.responses[f"{e.API}{e.REPO}/git/ref/heads/release"]["object"]["sha"] = "b" * 40
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "conflicting")

    def test_annotated_plugin_tag_is_peeled(self):
        self.client.responses[f"{e.API}{e.REPO}/git/ref/tags/plugin-v9.0.0"]["object"] = {"sha": "b" * 40, "type": "tag"}
        self.client.responses[f"{e.API}{e.REPO}/git/tags/{'b' * 40}"] = {"object": {"sha": SHA, "type": "commit"}}
        self.assertEqual(self.report()["channels"]["plugin-marketplace"]["status"], "verified")

    def test_formula_never_confuses_dependency_version_for_root(self):
        text = formula_text().replace('  url "', '# root removed\n  # url "', 1)
        with self.assertRaises(e.Unavailable):
            e.formula(text)

    def test_formula_optional_resource_and_wrong_explicit_version_rejected(self):
        for text in (formula_text().replace('resource "six"', 'resource "fastapi"'), formula_text().replace("  depends_on arch", '  version "9.0.0"\n  depends_on arch')):
            with self.assertRaises(e.Conflict):
                e.formula(text)

    def test_formula_mcp_removal_depends_on_package_version(self):
        for version in ("0.4.5", "0.4.6", "0.4.7", "0.4.8", "0.10.0", "1.0.0"):
            with self.subTest(version=version):
                text = removing(formula_text(version), "dead-letter-mcp")
                if version in {"0.4.5", "0.4.6"}:
                    self.assertEqual(e.formula(text)["version"], version)
                    with self.assertRaisesRegex(e.Conflict, "UI entrypoint"):
                        e.formula(text.replace(REMOVE_UI, ""))
                else:
                    with self.assertRaisesRegex(e.Conflict, "MCP entrypoint"):
                        e.formula(text)

    def test_formula_mcp_test_assertion_depends_on_package_version(self):
        for version in ("0.4.5", "0.4.6", "0.4.7", "0.4.8", "0.10.0", "1.0.0"):
            with self.subTest(version=version):
                text = formula_text(version).replace(
                    "  def install", '  test do\n    refute_path_exists bin/"dead-letter-mcp"\n  end\n  def install')
                if version in {"0.4.5", "0.4.6"}:
                    self.assertEqual(e.formula(text)["version"], version)
                else:
                    with self.assertRaisesRegex(e.Conflict, "MCP entrypoint"):
                        e.formula(text)

    def test_formula_split_release_requires_mcp_anyio_and_pyyaml_resources(self):
        for missing in ("mcp", "anyio", "pyyaml"):
            with self.subTest(missing=missing):
                text = formula_text("0.6.0").replace(f'resource "{missing}"', 'resource "other-pkg"')
                with self.assertRaisesRegex(e.Conflict, r"\[mcp\] extra resources"):
                    e.formula(text)

    def test_formula_ui_removal_depends_on_package_version(self):
        for version in ("0.4.5", "0.4.7", "0.5.0", "0.5.10"):
            with self.subTest(version=version):
                text = formula_text(version)
                self.assertIn(REMOVE_UI, text)
                self.assertEqual(e.formula(text)["version"], version)
                with self.assertRaisesRegex(e.Conflict, "must remove the optional UI entrypoint"):
                    e.formula(text.replace(REMOVE_UI, ""))
        for version in ("0.6.0", "0.10.0", "1.0.0", "1.2.3"):
            with self.subTest(version=version):
                text = formula_text(version)
                self.assertNotIn(REMOVE_UI, text)
                refuting = text.replace("  def install", '  test do\n    refute_path_exists bin/"dead-letter-ui"\n  end\n  def install')
                for accepted in (text, refuting):
                    self.assertEqual(e.formula(accepted)["version"], version)
                with self.assertRaisesRegex(e.Conflict, "does not ship"):
                    e.formula(removing(text, "dead-letter-ui"))

    def test_formula_accepts_core_mcp_resources(self):
        # Resolved CLI+MCP resource names, including httpx2 (httpx is not a dependency).
        for name in ("mcp", "anyio", "mcp-types", "httpx2", "httpcore2", "starlette",
                     "sse-starlette", "uvicorn", "python-multipart"):
            with self.subTest(name=name):
                text = formula_text("0.5.0").replace('resource "six"', f'resource "{name}"')
                self.assertEqual(e.formula(text)["resources"][0]["name"], name)
                if name not in {"mcp", "anyio"}:
                    split_text = formula_text().replace('resource "six"', f'resource "{name}"')
                    self.assertIn(name, {r["name"] for r in e.formula(split_text)["resources"]})

    def test_formula_rejects_optional_resources_and_entrypoint_drift(self):
        for version in ("0.5.0", VERSION):
            for name in ("fastapi", "watchfiles", "httpx", "tiktoken", "typesafe-sdk", "pytest"):
                with self.subTest(version=version, name=name), self.assertRaisesRegex(e.Conflict, "non-core"):
                    e.formula(formula_text(version).replace('resource "six"', f'resource "{name}"'))
        for text in (removing(formula_text(), "dead-letter-mcp"), removing(formula_text(), "dead-letter-ui"),
                     formula_text("0.5.0").replace(REMOVE_UI, "")):
            with self.subTest(text=text), self.assertRaises(e.Conflict):
                e.formula(text)

    def test_status_cli_uses_no_checkout_metadata_or_write_commands(self):
        report = self.report()
        with patch.object(s, "collect", return_value=report), patch.object(release, "read_sources", side_effect=AssertionError("local source read")), patch.object(release, "upload_assets", side_effect=AssertionError("write")), patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(release.main(["--root", "/missing-checkout", "status", "--version", VERSION, "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue()), report)

    def test_hosted_ard_verified_ignores_extra_site_entries(self):
        self.client.responses[e.HOSTED_ARD] = hosted_ard_payload(VERSION, include_extra=True)
        row = self.report()["channels"]["hosted-ard"]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["evidence"]["hosted_version"], VERSION)
        self.assertEqual(row["evidence"]["url"], e.HOSTED_ARD)

    def test_hosted_ard_deferred_when_valid_other_version(self):
        self.client.responses[e.HOSTED_ARD] = hosted_ard_payload("1.2.2", include_extra=True)
        report = self.report()
        row = report["channels"]["hosted-ard"]
        self.assertEqual(row["status"], "deferred")
        self.assertEqual(row["evidence"]["hosted_version"], "1.2.2")
        self.assertEqual(report["exit_code"], 0)

    def test_hosted_ard_conflicts_on_missing_duplicate_type_version_or_url(self):
        base = hosted_ard_payload(VERSION)

        def mutate_and_check(fn, label):
            with self.subTest(case=label):
                payload = deepcopy(base)
                fn(payload)
                self.client.responses[e.HOSTED_ARD] = payload
                self.assertEqual(self.report()["channels"]["hosted-ard"]["status"], "conflicting")

        mutate_and_check(lambda d: d["entries"].pop(), "missing-skill")
        mutate_and_check(lambda d: d["entries"].pop(0), "missing-mcp")
        mutate_and_check(lambda d: d["entries"].append(deepcopy(d["entries"][0])), "duplicate-mcp")
        mutate_and_check(lambda d: d["entries"][0].update(type="application/json"), "bad-mcp-type")
        mutate_and_check(lambda d: d["entries"][1].update(type="text/markdown"), "bad-skill-type")
        mutate_and_check(lambda d: d["entries"][0].update(version="1.2.3-rc1"), "prerelease-version")
        mutate_and_check(lambda d: d["entries"][1].update(version="1.2.2"), "disagreeing-versions")
        mutate_and_check(lambda d: d["entries"][0].update(url="https://example.test/server.json"), "bad-mcp-url")
        mutate_and_check(lambda d: d["entries"][0]["metadata"].update(registry="https://example.test/reg"), "bad-registry-url")
        mutate_and_check(lambda d: d["entries"][0]["metadata"].update(package="https://pypi.org/project/dead-letter/9.9.9/"), "bad-package-url")
        mutate_and_check(lambda d: d["entries"][1].update(url="https://example.test/SKILL.md"), "bad-skill-url")
        mutate_and_check(lambda d: d["entries"][1]["metadata"].update(install="gh skill install other/repo dead-letter@v1.2.3"), "bad-install")
        mutate_and_check(lambda d: d["entries"][0].update(metadata=None), "non-dict-metadata")

    def test_hosted_ard_403_is_unable_to_verify_and_never_sends_gh_token(self):
        client = e.Client(token="SECRET")
        client.opener = Mock()
        client.opener.open.side_effect = HTTPError(e.HOSTED_ARD, 403, "Forbidden", {}, None)
        row = s.guarded(s.hosted_ard, client, VERSION)
        self.assertEqual(row["status"], "unable-to-verify")
        request = client.opener.open.call_args.args[0]
        self.assertFalse(request.has_header("Authorization"))
        self.assertEqual(request.get_header("User-agent"), "dead-letter-release-status/1")

        client_ok = e.Client(token="SECRET")
        response = Mock()
        response.status, response.headers = 200, {}
        response.read.return_value = json.dumps(hosted_ard_payload(VERSION)).encode()
        client_ok.opener = Mock()
        client_ok.opener.open.return_value.__enter__ = Mock(return_value=response)
        client_ok.opener.open.return_value.__exit__ = Mock(return_value=False)
        self.assertEqual(s.hosted_ard(client_ok, VERSION)["status"], "verified")
        request_ok = client_ok.opener.open.call_args.args[0]
        self.assertFalse(request_ok.has_header("Authorization"))
        self.assertEqual(request_ok.get_header("User-agent"), "dead-letter-release-status/1")

    def test_hosted_ard_malformed_entries_is_unable_to_verify(self):
        self.client.responses[e.HOSTED_ARD] = {"entries": "not-a-list"}
        self.assertEqual(self.report()["channels"]["hosted-ard"]["status"], "unable-to-verify")


class EvidenceTests(unittest.TestCase):
    def test_checksums_are_version_bound_and_reject_unsafe_duplicate_zero(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "SHA256SUMS"
            text = f"{'b' * 64}  dead_letter-{VERSION}-py3-none-any.whl\n{'c' * 64}  dead_letter-{VERSION}.tar.gz\n"
            path.write_text(text)
            self.assertEqual(len(e.read_checksums(path, VERSION)), 2)
            for bad in (text + text, text.replace("dead_letter-", "../dead_letter-"), text.replace("b", "0"), text.replace(VERSION, "1.2.2")):
                path.write_text(bad)
                with self.assertRaises(ValueError):
                    e.read_checksums(path, VERSION)

    def test_safe_urls_and_credential_redirect_boundaries(self):
        for url in ("http://pypi.org/x", "https://user:password@pypi.org/x", "https://evil.test/", 'https://files.pythonhosted.org/evil"url', "https://pypi.org:444/x"):
            with self.assertRaises(e.Unavailable):
                e.safe_url(url)
        redirect = e.SafeRedirects()
        req = Request("https://api.github.com/repos/test", headers={"Authorization": "Bearer SECRET"})
        with self.assertRaises(e.Unavailable):
            redirect.redirect_request(req, None, 302, "", {}, "https://github.com/test")
        req = Request("https://github.com/fixture")
        forwarded = redirect.redirect_request(req, None, 302, "", {}, "https://release-assets.githubusercontent.com/fixture")
        self.assertFalse(forwarded.has_header("Authorization"))

    def test_network_errors_are_cached_and_never_retried(self):
        client = e.Client(token="SECRET")
        for error, expected in ((HTTPError(PYPI, 404, "", {}, None), e.Missing),
                                (HTTPError(PYPI, 429, "", {}, None), e.Unavailable),
                                (URLError("SECRET"), e.Unavailable)):
            client.errors.clear()
            client.opener = Mock()
            client.opener.open.side_effect = error
            for _ in range(2):
                with self.assertRaises(expected) as caught:
                    client.get(PYPI)
                self.assertNotIn("SECRET", str(caught.exception))
            self.assertEqual(client.opener.open.call_count, 1)
            request = client.opener.open.call_args.args[0]
            self.assertEqual(request.get_method(), "GET")
            self.assertFalse(request.has_header("Authorization"))

    def test_github_token_only_on_api_host(self):
        client = e.Client(token="SECRET")
        response = Mock()
        response.status, response.headers = 200, {}
        response.read.return_value = b"{}"
        client.opener = Mock()
        client.opener.open.return_value.__enter__ = Mock(return_value=response)
        client.opener.open.return_value.__exit__ = Mock(return_value=False)
        client.get(GITHUB)
        self.assertEqual(client.opener.open.call_args.args[0].get_header("Authorization"), "Bearer SECRET")
        with self.assertRaises(e.Unavailable):
            client.get(PYPI, bearer="SECRET")

    def test_file_blob_mismatch_and_malformed_json(self):
        client, _, _ = fixture()
        key = f"{e.API}{e.TAP}/contents/Formula/dead-letter.rb?ref={SHA}"
        client.responses[key]["sha"] = "b" * 40
        with self.assertRaises(e.Conflict):
            client.file(e.TAP, "Formula/dead-letter.rb", SHA)
        for text in ("[]", "invalid", "null"):
            with self.assertRaises(e.Unavailable):
                e.object_json(text)

    def test_sdist_and_wheel_preparation_need_matching_full_build(self):
        client, sums, _ = fixture()
        self.assertEqual(e.released_sdist(client, VERSION, sums)["packagetype"], "sdist")
        self.assertEqual(e.released_wheel(client, VERSION, sums)["packagetype"], "bdist_wheel")
        sums[next(iter(sums))] = "d" * 64
        with self.assertRaises(e.Conflict):
            e.released_sdist(client, VERSION, sums)
        with self.assertRaises(e.Conflict):
            e.released_wheel(client, VERSION, sums)

    def test_formula_accepts_wheel_root_and_bottle_blocks_and_rejects_malformed_bottles(self):
        wheel_formula = formula_text().replace(
            f"dead_letter-{VERSION}.tar.gz", f"dead_letter-{VERSION}-py3-none-any.whl"
        ).replace('sha256 "' + "b" * 64 + '"', 'sha256 "' + "c" * 64 + '"', 1)
        parsed = e.formula(wheel_formula)
        self.assertEqual(parsed["packagetype"], "bdist_wheel")
        self.assertIsNone(parsed["bottle"])

        bottled = wheel_formula.replace(
            "  depends_on arch: :arm64\n",
            '  bottle do\n'
            f'    root_url "https://github.com/{e.TAP}/releases/download/dead-letter-{VERSION}"\n'
            f'    sha256                               arm64_sequoia: "{"e" * 64}"\n'
            f'    sha256 cellar: :any_skip_relocation, arm64_tahoe:   "{"f" * 64}"\n'
            f'    sha256 cellar: "/opt/homebrew/Cellar", arm64_sonoma: "{"1" * 64}"\n'
            '  end\n'
            '  depends_on arch: :arm64\n',
        )
        parsed_bottle = e.formula(bottled)["bottle"]
        self.assertEqual(parsed_bottle["rebuild"], 0)
        self.assertEqual(parsed_bottle["tags"]["arm64_sequoia"], {"cellar": None, "sha256": "e" * 64})
        self.assertEqual(parsed_bottle["tags"]["arm64_tahoe"], {"cellar": ":any_skip_relocation", "sha256": "f" * 64})
        self.assertEqual(parsed_bottle["tags"]["arm64_sonoma"], {"cellar": '"/opt/homebrew/Cellar"', "sha256": "1" * 64})

        for bad_block, exc in (
            ('  bottle do\n    root_url "https://evil.test/x"\n    sha256 arm64_sequoia: "' + "e" * 64 + '"\n  end\n', e.Unavailable),
            ('  bottle do\n    sha256 arm64_sequoia: "' + "e" * 64 + '"\n    sha256 arm64_sequoia: "' + "f" * 64 + '"\n  end\n', e.Conflict),
            ('  bottle do\n  end\n', e.Unavailable),
            ('=begin\n  bottle do\n    sha256 arm64_sequoia: "' + "e" * 64 + '"\n  end\n=end\n', e.Unavailable),
            ('  version "9.9.9" # trailing comment\n', e.Unavailable),
        ):
            with self.subTest(bad_block=bad_block), self.assertRaises(exc):
                e.formula(wheel_formula.replace("  depends_on arch: :arm64\n", bad_block + "  depends_on arch: :arm64\n"))


class HomebrewBottleStatusTests(unittest.TestCase):
    def _bottle_fixture(self, *, version=VERSION, rebuild=0, tap_version=VERSION, bottle_bytes=b"synthetic bottle tarball"):
        client, checksums, _ = fixture(tap_version=tap_version)
        bottle_sha = hashlib.sha256(bottle_bytes).hexdigest()
        tag = f"dead-letter-{tap_version}" if rebuild == 0 else f"dead-letter-{tap_version}-rebuild.{rebuild}"
        root_url = f"https://github.com/{e.TAP}/releases/download/{tag}"
        suffix = f".bottle.{rebuild}.tar.gz" if rebuild > 0 else ".bottle.tar.gz"
        asset_name = f"dead-letter-{tap_version}.arm64_sequoia{suffix}"
        asset_url = f"{root_url}/{asset_name}"
        rebuild_line = f"    rebuild {rebuild}\n" if rebuild > 0 else ""
        wheel_formula = formula_text(tap_version).replace(
            f"dead_letter-{tap_version}.tar.gz", f"dead_letter-{tap_version}-py3-none-any.whl"
        ).replace('sha256 "' + "b" * 64 + '"', 'sha256 "' + "c" * 64 + '"', 1).replace(
            "  depends_on arch: :arm64\n",
            '  bottle do\n'
            f'    root_url "{root_url}"\n'
            f'{rebuild_line}'
            f'    sha256 arm64_sequoia: "{bottle_sha}"\n'
            '  end\n'
            '  depends_on arch: :arm64\n',
        )
        client.add_file(e.TAP, "Formula/dead-letter.rb", wheel_formula)
        client.responses[f"{e.API}{e.TAP}/releases/tags/{tag}"] = {
            "tag_name": tag, "draft": False, "prerelease": False,
            "assets": [{"name": asset_name, "browser_download_url": asset_url, "size": len(bottle_bytes), "state": "uploaded"}],
        }
        client.responses[asset_url] = (bottle_bytes, {})
        return client, checksums, tag, asset_url, bottle_sha

    def test_bottled_wheel_formula_verifies_asset_bytes(self):
        client, checksums, tag, _, bottle_sha = self._bottle_fixture()
        row = s.collect(VERSION, client=client, now=NOW, checksums=checksums)["channels"]["homebrew"]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["evidence"]["packagetype"], "bdist_wheel")
        self.assertEqual(row["evidence"]["bottle"], {"status": "verified", "release_tag": tag, "rebuild": 0, "tags": {"arm64_sequoia": bottle_sha}})

    def test_rebuild_bottle_tag_and_asset_name_verified(self):
        client, checksums, tag, _, _ = self._bottle_fixture(rebuild=2)
        row = s.collect(VERSION, client=client, now=NOW, checksums=checksums)["channels"]["homebrew"]
        self.assertEqual(row["status"], "verified")
        self.assertEqual(row["evidence"]["bottle"]["release_tag"], tag)
        self.assertEqual(row["evidence"]["bottle"]["rebuild"], 2)

    def test_missing_or_mismatched_bottle_is_conflicting_never_verified_or_deferred(self):
        client, checksums, tag, _, _ = self._bottle_fixture()
        client.responses.pop(f"{e.API}{e.TAP}/releases/tags/{tag}")
        self.assertEqual(s.collect(VERSION, client=client, now=NOW, checksums=checksums)["channels"]["homebrew"]["status"], "conflicting")

        client2, checksums2, _, asset_url2, _ = self._bottle_fixture(tap_version="1.2.2")
        client2.responses[asset_url2] = (b"tampered bottle bytes!!", {})
        self.assertEqual(s.collect(VERSION, client=client2, now=NOW, checksums=checksums2)["channels"]["homebrew"]["status"], "conflicting")

        # Incomplete bottle asset metadata is unable-to-verify, not conflicting.
        client3, checksums3, tag3, _, _ = self._bottle_fixture()
        del client3.responses[f"{e.API}{e.TAP}/releases/tags/{tag3}"]["assets"][0]["size"]
        self.assertEqual(s.collect(VERSION, client=client3, now=NOW, checksums=checksums3)["channels"]["homebrew"]["status"], "unable-to-verify")

        # Target root checksum mismatch surfaces as conflicting even if bottle host returns 503.
        client4, checksums4, tag4, _, _ = self._bottle_fixture()
        checksums4[f"dead_letter-{VERSION}-py3-none-any.whl"] = "9" * 64
        client4.responses[f"{e.API}{e.TAP}/releases/tags/{tag4}"] = e.Unavailable("HTTP 503")
        self.assertEqual(s.collect(VERSION, client=client4, now=NOW, checksums=checksums4)["channels"]["homebrew"]["status"], "conflicting")


class GuardedEvidenceTests(unittest.TestCase):
    def test_unable_to_verify_records_failure_class(self):
        def broken():
            raise AttributeError("'list' object has no attribute 'get'")
        outcome = s.guarded(broken)
        self.assertEqual(outcome["status"], "unable-to-verify")
        self.assertEqual(outcome["evidence"]["error_type"], "AttributeError")
        self.assertIn("no attribute", outcome["evidence"]["error"])


class RunChecksumsAndLedgerTests(unittest.TestCase):
    def _sums_text(self, version=VERSION):
        return (
            f"{'b' * 64}  dead_letter-{version}.tar.gz\n"
            f"{'c' * 64}  dead_letter-{version}-py3-none-any.whl\n"
        )

    def test_fetch_run_checksums_auto_discovers_matching_tag_run(self):
        head_sha = "1" * 40
        runs = [
            {"databaseId": 999, "headSha": "2" * 40, "headBranch": "v9.9.9", "status": "completed", "conclusion": "success", "url": "https://github.com/x/y/runs/999"},
            {"databaseId": 12345, "headSha": head_sha, "headBranch": f"v{VERSION}", "status": "completed", "conclusion": "success", "url": f"https://github.com/{e.REPO}/actions/runs/12345"},
        ]
        commands = []

        def fake_run(cmd, **kwargs):
            commands.append(cmd)
            if cmd[:3] == ["gh", "run", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(runs), stderr="")
            if cmd[:3] == ["gh", "run", "download"]:
                dest = Path(cmd[cmd.index("-D") + 1])
                (dest / "SHA256SUMS").write_text(self._sums_text(), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected command: {cmd}")

        for run_id_arg in (None, "auto"):
            commands.clear()
            with self.subTest(run_id=run_id_arg), patch.object(s.subprocess, "run", side_effect=fake_run):
                sums, info = s.fetch_run_checksums(VERSION, run_id_arg)
            self.assertEqual(sums[f"dead_letter-{VERSION}.tar.gz"], "b" * 64)
            self.assertEqual(sums[f"dead_letter-{VERSION}-py3-none-any.whl"], "c" * 64)
            self.assertEqual(info, {
                "run_id": "12345",
                "head_sha": head_sha,
                "run_url": f"https://github.com/{e.REPO}/actions/runs/12345",
                "artifact": f"python-package-{head_sha}",
            })
            self.assertEqual(commands[0][:5], ["gh", "run", "list", "--repo", e.REPO])
            self.assertIn(f"python-package-{head_sha}", commands[1])

    def test_fetch_run_checksums_explicit_run_id_and_rejections(self):
        head_sha = "3" * 40
        run_view = {
            "databaseId": 54321,
            "headSha": head_sha,
            "headBranch": f"v{VERSION}",
            "status": "completed",
            "conclusion": "success",
            "url": f"https://github.com/{e.REPO}/actions/runs/54321",
        }

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ["gh", "run", "view"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(run_view), stderr="")
            if cmd[:3] == ["gh", "run", "download"]:
                dest = Path(cmd[cmd.index("-D") + 1])
                (dest / "SHA256SUMS").write_text(self._sums_text(), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"unexpected command: {cmd}")

        with patch.object(s.subprocess, "run", side_effect=fake_run):
            sums, info = s.fetch_run_checksums(VERSION, "54321")
        self.assertEqual(info["run_id"], "54321")
        self.assertEqual(len(sums), 2)

        # Reject non-digit run_id before invoking subprocess.
        with patch.object(s.subprocess, "run", side_effect=AssertionError("should not invoke gh")):
            with self.assertRaises(e.Unavailable):
                s.fetch_run_checksums(VERSION, "54321;rm")

        # Reject wrong-version run.
        wrong_view = {**run_view, "headBranch": "v9.9.9"}
        with patch.object(s.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(wrong_view), stderr="")):
            with self.assertRaises(e.Conflict):
                s.fetch_run_checksums(VERSION, "54321")

        # Reject gh failure or missing matching run.
        with patch.object(s.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 1, stdout="", stderr="err")):
            with self.assertRaises(e.Unavailable):
                s.fetch_run_checksums(VERSION, None)
        with patch.object(s.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 0, stdout="[]", stderr="")):
            with self.assertRaises(e.Unavailable):
                s.fetch_run_checksums(VERSION, None)

        # Reject invalid headSha.
        bad_sha_view = {**run_view, "headSha": "not-a-sha"}
        with patch.object(s.subprocess, "run", return_value=subprocess.CompletedProcess(["gh"], 0, stdout=json.dumps(bad_sha_view), stderr="")):
            with self.assertRaises(e.Unavailable):
                s.fetch_run_checksums(VERSION, "54321")

    def test_render_ledger_includes_all_nine_rows_statuses_and_evidence(self):
        client, checksums, image_digest = fixture(pin="1.2.2", ard_version="1.2.2")
        report = s.collect(VERSION, client=client, now=NOW, checksums=checksums)
        run_info = {
            "run_id": "12345",
            "head_sha": SHA,
            "run_url": f"https://github.com/{e.REPO}/actions/runs/12345",
            "artifact": f"python-package-{SHA}",
        }
        ledger = s.render_ledger(report, run_info=run_info)
        for row_name in ("Source", "Python build", "PyPI", "MCPB", "OCI", "Registry", "Plugin", "Homebrew", "Discovery"):
            self.assertIn(f"| {row_name} |", ledger)
        self.assertIn("`verified`", ledger)
        self.assertIn("`deferred`", ledger)
        self.assertIn(image_digest, ledger)
        self.assertIn(f"python-package-{SHA}", ledger)
        self.assertIn("Manual GUI/host testing still required", ledger)

        # print_report supports as_markdown=True and rejects conflicting output flags.
        with patch("sys.stdout", new_callable=io.StringIO) as out:
            s.print_report(report, as_markdown=True, run_info=run_info)
        self.assertEqual(out.getvalue().strip(), ledger)
        with self.assertRaises(ValueError):
            s.print_report(report, as_json=True, as_markdown=True)

        # Without run_info and with a missing channel, ledger records manual/attention items.
        client_missing, _, _ = fixture()
        client_missing.responses.pop(GITHUB)
        report_missing = s.collect(VERSION, client=client_missing, now=NOW)
        ledger_missing = s.render_ledger(report_missing)
        self.assertIn("| Source | `manual` |", ledger_missing)
        self.assertIn("| Python build | `unable-to-verify` |", ledger_missing)
        self.assertIn("**Needs attention:**", ledger_missing)


if __name__ == "__main__":
    unittest.main()

