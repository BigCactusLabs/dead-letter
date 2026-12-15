"""Directory analysis checks every destination before starting any item."""

import asyncio

import pytest

from dead_letter.analysis import AnalysisError, analyze_directory, directory
from tests.backend.test_analysis_eml import email_file


def test_case_variant_output_root_uses_filesystem_identity(tmp_path):
    archive = tmp_path / "archive"
    source = archive / "Mail" / "2026"
    source.mkdir(parents=True)
    output = archive / "mail"
    if output.exists():
        assert output.samefile(source.parent)
        with pytest.raises(AnalysisError, match="^analysis_output_inside_source$"):
            directory._validate_output_root(source, output)
    else:
        output.mkdir()
        directory._validate_output_root(source, output)


@pytest.mark.parametrize("output_exists", [True, False])
def test_casefolded_path_keys_do_not_prove_output_contains_source(
    tmp_path, monkeypatch, output_exists,
):
    archive = tmp_path / "archive"
    source = archive / "Mail" / "2026"
    source.mkdir(parents=True)
    output = archive / "disjoint"
    if output_exists:
        output.mkdir()
    # Model the colliding keys of distinct Mail and mail directories even when
    # the filesystem running the tests treats those two names as aliases.
    original_key = directory._path_key
    monkeypatch.setattr(
        directory, "_path_key",
        lambda path: original_key(archive / "mail" if path == output else path),
    )

    directory._validate_output_root(source, output)


@pytest.mark.parametrize("via_symlink", [False, True])
def test_output_cannot_contain_source(tmp_path, monkeypatch, via_symlink):
    output = tmp_path / "parent"
    source = output / "mail"
    nested = source / "mail" / "inner"
    nested.mkdir(parents=True)
    email_file(nested)
    if via_symlink:
        alias = tmp_path / "alias"
        alias.symlink_to(output, target_is_directory=True)
        output = alias
    before = set(tmp_path.rglob("*"))
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    with pytest.raises(AnalysisError, match="^analysis_output_inside_source$"):
        asyncio.run(analyze_directory(source, output, provider="typesafe", allow_remote=True))

    assert set(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("link_location", ["parent", "dangling_parent", "target", "attempts"])
def test_resolved_destination_inside_source_refuses_entire_run(
    tmp_path, monkeypatch, link_location,
):
    source = tmp_path / "mail"
    nested = source / "nested"
    nested.mkdir(parents=True)
    message = email_file(nested)
    email_file(source)
    output = tmp_path / "output"
    output.mkdir()
    if link_location in {"parent", "dangling_parent"}:
        link_target = source if link_location == "parent" else source / "missing"
        (output / "nested").symlink_to(link_target, target_is_directory=True)
    else:
        (output / "nested").mkdir()
        target = output / "nested" / message.with_suffix(".analysis.json").name
        if link_location == "target":
            target.symlink_to(source / "unwritten.json")
        else:
            target.with_name(target.name + ".attempts").symlink_to(source, target_is_directory=True)
    before = set(tmp_path.rglob("*"))

    def unexpected_preflight(**kwargs):
        pytest.fail("provider preflight")

    monkeypatch.setattr(directory, "preflight", unexpected_preflight)
    with pytest.raises(AnalysisError, match="^analysis_output_inside_source$"):
        asyncio.run(analyze_directory(source, output, provider="typesafe", allow_remote=True))

    assert set(tmp_path.rglob("*")) == before
