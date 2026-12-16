"""Killable end-to-end scaling checks for reply and forward candidates."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from statistics import median
from time import process_time

import pytest

from dead_letter.core import ConvertOptions, convert


def _samples(pad: str) -> dict[str, str]:
    return {
        "wrapped_fields": f"To:{pad}\nvalue\nSubject:{pad}\nvalue\n",
        "fields": f"To:{pad} Alice\nSubject:{pad} Q2\n",
        "wrapped_prose": f"On x,{pad}\n",
        "undated": f"On Sat,{pad} Carol wrote:\n",
        "missing_header": f"Note{pad}:\n> Begin forwarded message:\n> some text\n",
        "forward_note": f"> Begin forwarded message:\n> From: Carol\n> Body.\nNote{pad}.\n",
    }


def _time_conversions(directory: Path, family: str, padding: int) -> None:
    sample = _samples(" " * padding)[family]
    source = directory / "candidate.eml"
    output = directory / "candidate.md"
    times = []
    for count in (2000, 4000):
        source.write_text(
            "From: sender@example.test\nContent-Type: text/plain; charset=utf-8\n\n"
            + "Latest.\n" + sample * count + "End."
        )
        elapsed = []
        for _ in range(3):
            started = process_time()
            result = convert(source, output=output, options=ConvertOptions(thread_mode="structured"))
            elapsed.append(process_time() - started)
            assert result.success, result.error
            assert result.output is not None and "End." in result.output.read_text()
        times.append(median(elapsed))
    print(f"{family} padding={padding} 2000={times[0]:.6f}s 4000={times[1]:.6f}s", flush=True)
    assert times[1] < 2 and times[1] <= times[0] * 3


@pytest.mark.parametrize("family", list(_samples("")))
@pytest.mark.parametrize("padding", [0, 640])
def test_reply_conversion_scales_linearly(tmp_path: Path, family: str, padding: int) -> None:
    result = subprocess.run(
        [sys.executable, __file__, str(tmp_path), family, str(padding)],
        capture_output=True, text=True, timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


if __name__ == "__main__":
    _time_conversions(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]))
