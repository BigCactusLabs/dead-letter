"""Crafted ZIP/TGZ members fail as fatal staging results, never as exceptions (#378)."""
from __future__ import annotations

import gzip
import io
import struct
import tarfile
import zipfile

import pytest

from dead_letter.core import convert_mbox_archive
from dead_letter.core import mbox_archive as archive

MAIL = b"From sender@example.test Thu Jun 11 00:38:38 2020\nSubject: hello\n\nBody\n"


def zip_bytes(*, flags=0, central_name=b"mail.mbox", local_name=b"mail.mbox"):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("mail.mbox", MAIL)
    data = bytearray(buffer.getvalue())
    local, central = data.find(b"PK\x03\x04"), data.find(b"PK\x01\x02")
    for at, name in ((local + 30, local_name), (central + 46, central_name)):
        assert len(name) == len(b"mail.mbox")
        data[at:at + len(name)] = name
    for at in (local + 6, central + 8):  # general-purpose flag words
        struct.pack_into("<H", data, at, struct.unpack_from("<H", data, at)[0] | flags)
    return bytes(data)


def tgz_bytes(pax=None, global_pax=None):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT,
                      pax_headers=global_pax or {}) as out:
        info = tarfile.TarInfo("mail.mbox")
        info.size, info.pax_headers = len(MAIL), pax or {}
        out.addfile(info, io.BytesIO(MAIL))
    return gzip.compress(buffer.getvalue())


def staging_result(tmp_path, name, data):
    source = tmp_path / name
    source.write_bytes(data)
    stage = tmp_path / "stage"
    stage.mkdir()
    rows = list(convert_mbox_archive(source, staging_dir=stage, output=tmp_path / "out"))
    assert len(rows) == 1
    [row] = rows
    assert not row.success and row.mbox is None and row.output is None
    assert row.error["stage"] == "mbox"
    assert list(stage.iterdir()) == []
    assert not (tmp_path / "out").exists()
    assert source.read_bytes() == data
    return row.error


def test_valid_fixtures_convert(tmp_path):
    # Guards the byte surgery below: unflagged inputs are ordinary archives.
    for name, data in (("plain.zip", zip_bytes()), ("plain.tgz", tgz_bytes({"comment": "x"}))):
        source = tmp_path / name
        source.write_bytes(data)
        rows = list(convert_mbox_archive(source, output=tmp_path / f"{name}.out"))
        assert [row.success for row in rows] == [True]


@pytest.mark.parametrize("flags", [0x01, 0x20, 0x40, 0x41, 0x61])
def test_encrypted_patched_or_strongly_encrypted_zip_member_is_unsupported(tmp_path, flags):
    error = staging_result(tmp_path, "mail.zip", zip_bytes(flags=flags))
    assert error["code"] == "mbox_archive_unsupported"
    assert error["message"] == "Encrypted or unsupported ZIP compression"


def test_central_name_flagged_utf8_but_invalid_is_corrupt(tmp_path):
    error = staging_result(tmp_path, "mail.zip", zip_bytes(flags=0x800, central_name=b"ma\xffl.mbox"))
    assert error["code"] == "mbox_archive_corrupt"


def test_local_name_flagged_utf8_but_invalid_is_corrupt(tmp_path):
    # The central name is valid; zipfile decodes the local copy in open().
    error = staging_result(tmp_path, "mail.zip", zip_bytes(flags=0x800, local_name=b"ma\xffl.mbox"))
    assert error["code"] == "mbox_archive_corrupt"


@pytest.mark.parametrize("pax", [
    {"GNU.sparse.realsize": "abc"},
    {"GNU.sparse.realsize": "30"},
    {"GNU.sparse.realsize": "-5"},
    {"GNU.sparse.size": "abc"},
    {"GNU.sparse.name": "mail.mbox"},
    {"GNU.sparse.major": "1", "GNU.sparse.minor": "1"},
    {"GNU.sparse.map": "x"},
])
def test_every_gnu_sparse_pax_keyword_is_unsupported(tmp_path, pax):
    error = staging_result(tmp_path, "mail.tgz", tgz_bytes(pax))
    assert error == {"code": "mbox_archive_unsupported", "stage": "mbox",
                     "message": "Sparse TAR members are not supported"}


def test_global_gnu_sparse_pax_keyword_is_unsupported(tmp_path):
    error = staging_result(tmp_path, "mail.tgz", tgz_bytes(global_pax={"GNU.sparse.realsize": "30"}))
    assert error["code"] == "mbox_archive_unsupported"


def parser_raiser(module, exc):
    # A stand-in whose frame reports the parser module's file, as an error
    # raised inside zipfile or tarfile does.
    namespace = {"exc": exc}
    exec(compile("def raiser(*args, **kwargs):\n    raise exc\n", module.__file__, "exec"), namespace)
    return namespace["raiser"]


@pytest.mark.parametrize(("exc", "code"), [
    (ValueError("parser detail"), "mbox_archive_corrupt"),
    (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "mbox_archive_corrupt"),
    (NotImplementedError("parser detail"), "mbox_archive_unsupported"),
])
@pytest.mark.parametrize("name", ["mail.zip", "mail.tgz"])
def test_parser_value_and_not_implemented_errors_become_fatal_results(tmp_path, monkeypatch, exc, code, name):
    data = zip_bytes() if name.endswith(".zip") else tgz_bytes()
    if name.endswith(".zip"):
        monkeypatch.setattr(zipfile.ZipFile, "open", parser_raiser(zipfile, exc))
    else:
        monkeypatch.setattr(tarfile.TarFile, "extractfile", parser_raiser(tarfile, exc))
    error = staging_result(tmp_path, name, data)
    assert error["code"] == code
    # Parser text is not echoed; only the exception type is named.
    assert error["message"] == f"Archive staging failed ({type(exc).__name__})"


class CallerError(ValueError):
    pass


def archive_at(tmp_path, name):
    source = tmp_path / name
    source.write_bytes(zip_bytes() if name.endswith(".zip") else tgz_bytes())
    return source


@pytest.mark.parametrize("name", ["mail.zip", "mail.tgz"])
def test_staging_check_value_error_propagates_unchanged(tmp_path, name):
    raised = CallerError("caller reason")
    def staging_check(path, written):
        raise raised
    with pytest.raises(CallerError) as caught:
        list(convert_mbox_archive(archive_at(tmp_path, name), output=tmp_path / "out", staging_check=staging_check))
    assert caught.value is raised


@pytest.mark.parametrize("name", ["mail.zip", "mail.tgz"])
def test_cancel_callback_value_error_during_staging_propagates_unchanged(tmp_path, name):
    raised = CallerError("caller reason")
    calls = []
    def cancel_requested():
        calls.append(None)
        if len(calls) > 1:  # The first call precedes staging.
            raise raised
        return False
    with pytest.raises(CallerError) as caught:
        list(convert_mbox_archive(archive_at(tmp_path, name), output=tmp_path / "out",
                                  cancel_requested=cancel_requested))
    assert caught.value is raised


@pytest.mark.parametrize("name", ["mail.zip", "mail.tgz"])
def test_dead_letter_value_error_during_staging_is_not_reclassified(tmp_path, monkeypatch, name):
    raised = CallerError("internal")
    def broken(*args, **kwargs):
        raise raised
    monkeypatch.setattr(archive, "_copy_member", broken)
    with pytest.raises(CallerError) as caught:
        list(convert_mbox_archive(archive_at(tmp_path, name), output=tmp_path / "out"))
    assert caught.value is raised


def test_backstop_does_not_cover_other_exceptions(tmp_path, monkeypatch):
    source = archive_at(tmp_path, "mail.zip")
    monkeypatch.setattr(zipfile.ZipFile, "open", parser_raiser(zipfile, RuntimeError("unexpected")))
    with pytest.raises(RuntimeError, match="unexpected"):
        list(convert_mbox_archive(source, output=tmp_path / "out"))
