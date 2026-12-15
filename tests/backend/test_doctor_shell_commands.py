"""Doctor commands preserve configured path arguments in POSIX shells."""

import shlex

import pytest

from dead_letter.backend import doctor


@pytest.mark.parametrize("check", [doctor.check_inbox_path, doctor.check_cabinet_path])
def test_missing_folder_fix_quotes_path(tmp_path, check):
    path = tmp_path / "Mail with $(shell) and 'quotes'"

    assert shlex.split(check(path).fix) == ["mkdir", "-p", str(path)]


@pytest.mark.parametrize("check", [doctor.check_inbox_path, doctor.check_cabinet_path])
def test_permissions_fix_quotes_path(tmp_path, monkeypatch, check):
    path = tmp_path / "Mail with $(shell) and 'quotes'"
    path.mkdir()
    monkeypatch.setattr(doctor.os, "access", lambda *_args: False)

    fix = check(path).fix
    command = fix.split("`")[1]
    assert shlex.split(command) == ["ls", "-la", str(path)]
