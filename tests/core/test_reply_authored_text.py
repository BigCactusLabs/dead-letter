"""Reply and forward detection keeps authored text (#373)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from dead_letter.core import ConvertOptions, convert
from dead_letter.core.types import ThreadMode

MODES = [ThreadMode.LATEST, ThreadMode.STRUCTURED]


def _markdown(tmp_path: Path, body: str, subtype: str = "plain", **options: object) -> str:
    directory = tmp_path / f"run{len(list(tmp_path.iterdir()))}"
    directory.mkdir()
    source, output = directory / "m.eml", directory / "m.md"
    source.write_text(
        "From: a@example.test\nSubject: s\nMIME-Version: 1.0\n"
        f"Content-Type: text/{subtype}; charset=utf-8\n"
        "Content-Transfer-Encoding: 8bit\n\n" + body + "\n",
        encoding="utf-8",
    )
    result = convert(source, output=output, options=ConvertOptions(**options))
    assert result.success, result.error
    return output.read_text(encoding="utf-8").split("---\n", 2)[2].strip()


# strip_disclaimers ----------------------------------------------------------

def test_sentence_starting_with_disclaimer_is_kept(tmp_path: Path) -> None:
    body = (
        "Hi team,\n\nDisclaimers in section 4 of the contract still need legal review.\n\n"
        "The rest of the contract is fine; please sign by Friday."
    )

    assert _markdown(tmp_path, body, strip_disclaimers=True) == body
    assert _markdown(tmp_path, "Hi.\n\nConfidentiality notices go out Monday.", strip_disclaimers=True) == (
        "Hi.\n\nConfidentiality notices go out Monday."
    )


@pytest.mark.parametrize(
    "block",
    [
        "Disclaimer: This message is confidential.",
        "DISCLAIMER\nThis message is confidential.",
        "Confidentiality Notice : This message is confidential.",
        "Disclaimer",
    ],
    ids=["colon", "own_line", "spaced_colon", "last_line"],
)
def test_disclaimer_block_is_still_removed(tmp_path: Path, block: str) -> None:
    body = f"Please sign by Friday.\n\n{block}"

    assert _markdown(tmp_path, body, strip_disclaimers=True) == "Please sign by Friday."
    assert block.split("\n")[-1] in _markdown(tmp_path, body)


def test_disclaimer_pattern_is_linear_in_killable_process() -> None:
    script = textwrap.dedent("""\
        import time

        from dead_letter.core.zone_cleanup import _DISCLAIMER_RE

        for name, text in {
            'long_line': '\\nDisclaimer' + ' ' * 100_000 + 'x',
            'short_lines': '\\nDisclaimer  x' * 10_000,
        }.items():
            started = time.perf_counter()
            assert _DISCLAIMER_RE.sub('', text) == text
            elapsed = time.perf_counter() - started
            assert elapsed < 2, (name, elapsed)
        print('disclaimer bounded')
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "disclaimer bounded" in result.stdout
