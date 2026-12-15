"""CLI writes its report and prints no traceback for crafted archives (#378)."""
from __future__ import annotations

import gzip
import io
import json
import struct
import tarfile
import zipfile

import pytest

from dead_letter.backend import cli

MAIL = b"From sender@example.test Thu Jun 11 00:38:38 2020\nSubject: hello\n\nBody\n"


def flagged_zip(flags, name=b"mail.mbox"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("mail.mbox", MAIL)
    data = bytearray(buffer.getvalue().replace(b"mail.mbox", name))
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = data.find(signature) + offset
        struct.pack_into("<H", data, at, struct.unpack_from("<H", data, at)[0] | flags)
    return bytes(data)


def sparse_tgz(value):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as out:
        info = tarfile.TarInfo("mail.mbox")
        info.size, info.pax_headers = len(MAIL), {"GNU.sparse.realsize": value}
        out.addfile(info, io.BytesIO(MAIL))
    return gzip.compress(buffer.getvalue())


@pytest.mark.parametrize(("name", "data", "code"), [
    ("patched.zip", flagged_zip(0x20), "mbox_archive_unsupported"),
    ("strong.zip", flagged_zip(0x40), "mbox_archive_unsupported"),
    ("bad-utf8.zip", flagged_zip(0x800, b"ma\xffl.mbox"), "mbox_archive_corrupt"),
    ("sparse-text.tgz", sparse_tgz("abc"), "mbox_archive_unsupported"),
    ("sparse-number.tgz", sparse_tgz("30"), "mbox_archive_unsupported"),
])
def test_crafted_archive_writes_report_without_traceback(tmp_path, capsys, name, data, code):
    source = tmp_path / name
    source.write_bytes(data)
    output = tmp_path / "out"
    assert cli.main(["convert", str(source), "--output", str(output), "--report"]) == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert f"{code}:" in err
    report = json.loads((output / ".dead-letter-report.json").read_text(encoding="utf-8"))
    assert report["job"]["status"] == "failed"
    [entry] = report["results"]
    assert entry["success"] is False and entry["error"]["code"] == code
