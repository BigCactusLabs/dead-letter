"""Checkout attributes keep byte-sensitive files identical on every platform.

Git for Windows defaults to core.autocrlf=true, which rewrites LF text files as
CRLF on checkout unless .gitattributes says otherwise. Mail fixtures are parsed
and compared as raw bytes, generated benchmark files are compared with their
generator output, and bash rejects CRLF scripts, so none of them may change.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _checkout_attrs(*pathspecs: str) -> dict[str, str]:
    """Map each tracked path matching pathspecs to its effective text/eol attributes."""
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("needs git and a repository checkout")
    out = subprocess.run(
        [git, "ls-files", "--eol", "-z", "--", *pathspecs],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    attrs = {}
    for entry in filter(None, out.split("\0")):
        info, path = entry.split("\t", 1)
        attrs[path] = info.split("attr/", 1)[1].strip()
    return attrs


@pytest.mark.parametrize("pattern", ["*.eml", "*.mbox"])
def test_mail_files_are_checked_out_verbatim(pattern: str) -> None:
    attrs = _checkout_attrs(pattern)
    assert attrs, f"no tracked {pattern} files"
    assert {path: attr for path, attr in attrs.items() if attr != "-text"} == {}


@pytest.mark.parametrize(("pattern", "sample"), [("*.sh", "synthetic.sh"), ("*.command", "synthetic.command")])
def test_shell_scripts_are_checked_out_with_lf(pattern: str, sample: str) -> None:
    attrs = _checkout_attrs(pattern)
    assert {path: attr for path, attr in attrs.items() if attr != "text eol=lf"} == {}
    git = shutil.which("git")
    assert git is not None
    out = subprocess.run(
        [git, "check-attr", "text", "eol", "--", sample],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    parsed = dict(line.split(": ", 2)[1:] for line in out.splitlines() if line)
    assert parsed == {"text": "set", "eol": "lf"}


def test_generated_analysis_labels_are_checked_out_verbatim() -> None:
    labels = "benchmarks/analysis_eval/labels.json"
    assert _checkout_attrs(labels) == {labels: "-text"}
