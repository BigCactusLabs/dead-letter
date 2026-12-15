import os

import pytest

from dead_letter.core import ConvertOptions, _pipeline, convert, convert_to_bundle


@pytest.mark.parametrize("operation", ["move", "delete", "delete_eml"])
@pytest.mark.parametrize("change", ["size", "mtime"])
def test_changed_source_survives_destructive_conversion(tmp_path, monkeypatch, operation, change):
    source = tmp_path / "source.eml"
    source.write_bytes(b"Subject: synthetic\n\nmail")
    output = tmp_path / "out"
    output.mkdir()
    parse = _pipeline.parse_eml_bytes

    def parse_then_change(*args, **kwargs):
        parsed = parse(*args, **kwargs)
        before = source.stat()
        if change == "size":
            with source.open("ab") as handle:
                handle.write(b" completed")
            mtime = before.st_mtime_ns
        else:
            mtime = before.st_mtime_ns + 2_000_000_000
        os.utime(source, ns=(before.st_atime_ns, mtime))
        return parsed

    monkeypatch.setattr(_pipeline, "parse_eml_bytes", parse_then_change)
    if operation == "delete_eml":
        result = convert(source, output=output, options=ConvertOptions(delete_eml=True))
    else:
        result = convert_to_bundle(source, bundle_root=output, source_handling=operation)
    assert not result.success
    assert "Source changed after it was read" in result.error
    assert source.exists()
    assert list(output.iterdir()) == []
