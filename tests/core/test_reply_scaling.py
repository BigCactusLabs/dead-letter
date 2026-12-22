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
    output = directory / "candidate.md"
    opts = ConvertOptions(thread_mode="structured")
    header = "From: sender@example.test\nContent-Type: text/plain; charset=utf-8\n\nLatest.\n"

    warm_source = directory / "warm.eml"
    warm_source.write_text(header + sample * 10 + "End.")
    warm = convert(warm_source, output=output, options=opts)
    assert warm.success, warm.error

    small = directory / "candidate_2000.eml"
    large = directory / "candidate_4000.eml"
    small.write_text(header + sample * 2000 + "End.")
    large.write_text(header + sample * 4000 + "End.")

    # Interleave paired 2000/4000 measurements so CPU frequency shifts,
    # P/E-core migration, or shared-runner contention affect both sizes equally.
    ratios: list[float] = []
    small_times: list[float] = []
    large_times: list[float] = []
    for round_idx in range(5):
        pair: dict[int, float] = {}
        order = ((2000, small), (4000, large)) if round_idx % 2 == 0 else ((4000, large), (2000, small))
        for count, source in order:
            started = process_time()
            result = convert(source, output=output, options=opts)
            pair[count] = process_time() - started
            assert result.success, result.error
            assert result.output is not None and "End." in result.output.read_text()
        small_times.append(pair[2000])
        large_times.append(pair[4000])
        ratios.append(pair[4000] / pair[2000])

    med_ratio = median(ratios)
    print(
        f"{family} padding={padding} 2000={median(small_times):.6f}s "
        f"4000={median(large_times):.6f}s ratio={med_ratio:.2f}x",
        flush=True,
    )
    assert median(large_times) < 2 and med_ratio <= 3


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
