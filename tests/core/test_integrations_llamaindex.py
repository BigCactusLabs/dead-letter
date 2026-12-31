"""LlamaIndex reader, against doubles of the llama-index-core 0.14.26 reader and document contract."""

from __future__ import annotations

import hashlib
import importlib
import io
import json
import os
import pickle
import sys
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

import pytest

from dead_letter.core import ConvertOptions
from dead_letter.core.mbox import MboxFormatError
from dead_letter.integrations import (
    ADAPTER_SAFETY_METADATA_KEYS,
    DEFAULT_EXCLUDED_EMBED_METADATA_KEYS,
    DEFAULT_EXCLUDED_LLM_METADATA_KEYS,
    ConversionFailure,
    DeadLetterConversionError,
)
from dead_letter.integrations import llamaindex as adapter_module

POSTMARK = b"From sender@example.invalid Thu Jun 11 00:38:38 2020\n"
EML = (
    b"From: a@example.com\nTo: \"Doe, John\" <j@example.com>\nSubject: Offer\nMessage-ID: <same@x>\n"
    b"Content-Type: text/html\n\n<p>Visible</p><p style='display:none'>RAWSECRET</p>\n"
)
EML_ID = f"eml:{hashlib.sha256(EML).hexdigest()}"


class Document:
    def __init__(
        self, *, text: str, metadata: dict[str, Any], id_: str,
        excluded_llm_metadata_keys: list[str], excluded_embed_metadata_keys: list[str],
    ) -> None:
        assert type(excluded_llm_metadata_keys) is type(excluded_embed_metadata_keys) is list
        self.text, self.metadata, self.id_ = text, metadata, id_
        self.excluded_llm_metadata_keys = excluded_llm_metadata_keys
        self.excluded_embed_metadata_keys = excluded_embed_metadata_keys


class BaseReader:
    def lazy_load_data(self, *args: Any, **load_kwargs: Any) -> Iterable[Document]:
        raise NotImplementedError

    def load_data(self, *args: Any, **load_kwargs: Any) -> list[Document]:
        return list(self.lazy_load_data(*args, **load_kwargs))


def _validate_is_flat_dict(metadata: dict[str, Any]) -> None:
    """The upstream check behind ``flat_metadata=True`` vector stores."""
    for key, value in metadata.items():
        assert isinstance(key, str) and isinstance(value, (str, int, float, type(None)))


class RemoteFS:
    protocol: Any = ("s3", "s3a")

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files
        self.opened: list[tuple[str, str]] = []
        self.streams: list[io.BytesIO] = []

    def open(self, path: str, mode: str = "rb") -> io.BytesIO:
        self.opened.append((path, mode))
        if path not in self.files:
            raise FileNotFoundError(path)
        self.streams.append(io.BytesIO(self.files[path]))
        return self.streams[-1]


@pytest.fixture
def adapter() -> Iterator[Any]:
    names = (
        "llama_index", "llama_index.core", "llama_index.core.readers", "llama_index.core.readers.base",
        "llama_index.core.schema",
    )
    modules = {name: ModuleType(name) for name in names}
    vars(modules["llama_index.core.readers.base"]).update(BaseReader=BaseReader)
    vars(modules["llama_index.core.schema"]).update(Document=Document)
    with pytest.MonkeyPatch.context() as patch:
        for name, module in modules.items():
            patch.setitem(sys.modules, name, module)
        yield importlib.reload(adapter_module)
    importlib.reload(adapter_module)


@pytest.fixture
def message(tmp_path: Path) -> Path:
    source = tmp_path / "m.eml"
    source.write_bytes(EML)
    return source


# Import guard ------------------------------------------------------------------


def test_without_llama_index_only_use_fails() -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "llama_index", None)
        patch.delitem(sys.modules, "llama_index.core.readers.base", raising=False)
        module: Any = importlib.reload(adapter_module)
        with pytest.raises(ImportError, match="pip install llama-index-core"):
            module.DeadLetterReader()
    importlib.reload(adapter_module)


def test_an_unrelated_import_error_is_not_masked() -> None:
    broken = ModuleType("llama_index.core.readers.base")

    def missing(_name: str) -> Any:
        raise ModuleNotFoundError("No module named 'fsspec'", name="fsspec")

    vars(broken)["__getattr__"] = missing
    try:
        with pytest.MonkeyPatch.context() as patch:
            for name in ("llama_index", "llama_index.core", "llama_index.core.readers"):
                patch.setitem(sys.modules, name, ModuleType(name))
            patch.setitem(sys.modules, broken.__name__, broken)
            with pytest.raises(ModuleNotFoundError, match="fsspec"):
                importlib.reload(adapter_module)
    finally:
        importlib.reload(adapter_module)


def test_reader_is_a_real_subclass_that_checks_arguments_and_pickles(adapter: Any, message: Path) -> None:
    assert issubclass(adapter.DeadLetterReader, BaseReader)
    for kwargs in (
        {"on_error": "stub"}, {"max_bytes": 0}, {"input_format": "zip"}, {"mbox_unescape": "x"},
        {"options": ConvertOptions(), "preset": "clean"},
    ):
        with pytest.raises(ValueError):
            adapter.DeadLetterReader(**kwargs)
    with pytest.raises(TypeError, match="excluded_llm_metadata_keys"):
        adapter.DeadLetterReader(excluded_llm_metadata_keys="source")
    # SimpleDirectoryReader sends its extractors to worker processes.
    copy = pickle.loads(pickle.dumps(adapter.DeadLetterReader(preset="clean")))
    assert copy.load_data(message)[0].id_ == EML_ID


# Local sources -------------------------------------------------------------------


def test_document_follows_the_directory_reader_protocol(adapter: Any, message: Path, tmp_path: Path) -> None:
    extra = {"file_path": "x", "file_size": 3, "source": "crm", "file_type": None}
    extra |= dict.fromkeys(ADAPTER_SAFETY_METADATA_KEYS, "forged")
    given = dict(extra)
    document, = adapter.DeadLetterReader().load_data(message, extra_info=extra)
    assert type(document) is Document and document.id_ == EML_ID
    assert "Visible" in document.text and "RAWSECRET" not in document.text
    assert (document.metadata["file_path"], document.metadata["file_size"], document.metadata["source"]) == ("x", 3, "crm")
    assert "forged" not in document.metadata.values() and "file_type" not in document.metadata
    assert json.loads(document.metadata["email_to"]) == ["Doe, John <j@example.com>"]
    _validate_is_flat_dict(document.metadata)
    assert extra == given
    plain, = adapter.DeadLetterReader().load_data(message, extra_info=None)
    assert plain.metadata["source"] == "m.eml"
    assert str(tmp_path) not in json.dumps(plain.metadata) + plain.text


def test_excluded_keys_are_defaults_or_the_callers_own(adapter: Any, message: Path) -> None:
    reader = adapter.DeadLetterReader()
    first, = reader.load_data(message)
    assert tuple(first.excluded_llm_metadata_keys) == DEFAULT_EXCLUDED_LLM_METADATA_KEYS
    assert tuple(first.excluded_embed_metadata_keys) == DEFAULT_EXCLUDED_EMBED_METADATA_KEYS
    assert first.metadata.keys() <= set(first.excluded_llm_metadata_keys)
    # SimpleDirectoryReader extends the lists of every document in place.
    first.excluded_llm_metadata_keys.append("file_name")
    second, = reader.load_data(message)
    assert "file_name" not in second.excluded_llm_metadata_keys
    custom, = adapter.DeadLetterReader(
        excluded_llm_metadata_keys=[], excluded_embed_metadata_keys=["source"],
    ).load_data(message)
    assert (custom.excluded_llm_metadata_keys, custom.excluded_embed_metadata_keys) == ([], ["source"])


def test_directory_and_mailbox(adapter: Any, message: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = adapter.DeadLetterReader()
    assert [document.metadata["source"] for document in reader.load_data(tmp_path)] == ["m.eml"]
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(staging))
    mailbox = tmp_path / "a.mbox"
    mailbox.write_bytes((POSTMARK + EML + b"\n") * 2)
    documents = reader.load_data(mailbox)
    assert [document.metadata["mbox_index"] for document in documents] == [1, 2]
    assert documents[0].id_ == f"mbox:{documents[0].metadata['mbox_sha256']}:1"
    lazy = reader.lazy_load_data(mailbox)
    next(lazy)
    assert os.listdir(staging)
    lazy.close()
    assert not os.listdir(staging)
    mailbox.write_bytes(b"not a mailbox\n")
    with pytest.raises(MboxFormatError):
        adapter.DeadLetterReader(on_error="skip").load_data(mailbox)


def test_failures_are_reset_by_each_load(adapter: Any, message: Path, tmp_path: Path) -> None:
    empty = tmp_path / "empty.eml"
    empty.touch()
    seen: list[ConversionFailure] = []
    reader = adapter.DeadLetterReader(on_error="skip", on_error_callback=seen.append)
    for _run in range(2):
        assert len(reader.load_data(tmp_path)) == 1
        assert [(f.source, f.error_code) for f in reader.failures] == [("empty.eml", "empty_message")]
    reader.load_data(message)
    assert reader.failures == [] and len(seen) == 2
    with pytest.raises(DeadLetterConversionError, match="empty_message"):
        adapter.DeadLetterReader().load_data(empty)


# Filesystems ----------------------------------------------------------------------


@pytest.mark.parametrize("protocol", ["file", "local", ("file", "local"), ["file"]])
def test_local_filesystem_uses_the_local_path(adapter: Any, message: Path, protocol: Any) -> None:
    fs = RemoteFS({})
    fs.protocol = protocol
    document, = adapter.DeadLetterReader().load_data(message, fs=fs)
    assert document.id_ == EML_ID and fs.opened == []


@pytest.mark.parametrize("protocol", ["memory", ("s3", "s3a"), None])
def test_remote_message_is_read_through_its_filesystem(adapter: Any, protocol: Any) -> None:
    path = "bucket/private/m.eml"
    fs = RemoteFS({path: EML})
    fs.protocol = protocol
    document, = adapter.DeadLetterReader().load_data(PurePosixPath(path), extra_info={"tenant": "t1"}, fs=fs)
    assert fs.opened == [(path, "rb")] and fs.streams[0].closed
    assert (document.id_, document.metadata["source"], document.metadata["tenant"]) == (EML_ID, "m.eml", "t1")
    full, = adapter.DeadLetterReader(include_full_path=True).load_data(path, fs=fs)
    assert full.metadata["source"] == path


def test_remote_read_is_bounded(adapter: Any) -> None:
    class Tracking(RemoteFS):
        positions: list[int] = []

        def open(self, path: str, mode: str = "rb") -> io.BytesIO:
            positions = self.positions

            class Stream(io.BytesIO):
                def close(self) -> None:
                    if not self.closed:
                        positions.append(self.tell())
                    super().close()

            return Stream(self.files[path])

    fs = Tracking({"m.eml": EML + b"x" * 500_000})
    reader = adapter.DeadLetterReader(max_bytes=100_000, on_error="skip")
    assert reader.load_data("m.eml", fs=fs) == []
    assert [(f.source, f.error_code) for f in reader.failures] == [("m.eml", "message_too_large")]
    assert fs.positions == [100_001]


def test_remote_formats_and_errors(adapter: Any) -> None:
    fs = RemoteFS({"box/a.mbox": POSTMARK + EML, "box/export": EML})
    reader = adapter.DeadLetterReader(on_error="skip")
    for kwargs, path in (({}, "box/a.mbox"), ({"input_format": "mbox"}, "box/export")):
        with pytest.raises(ValueError, match="requires a local regular file"):
            adapter.DeadLetterReader(on_error="skip", **kwargs).load_data(path, fs=fs)
    with pytest.raises(ValueError, match="input_format"):
        reader.load_data("box/export", fs=fs)
    assert fs.opened == []
    assert len(adapter.DeadLetterReader(input_format="eml").load_data("box/export", fs=fs)) == 1
    with pytest.raises(FileNotFoundError):
        reader.load_data("box/gone.eml", fs=fs)

    class Denied(RemoteFS):
        def open(self, path: str, mode: str = "rb") -> io.BytesIO:
            raise PermissionError(13, "Permission denied", path)

    assert reader.load_data("box/private/m.eml", fs=Denied({})) == []
    assert reader.failures == [
        ConversionFailure("m.eml", "stream_read_error", "source file could not be read: Permission denied"),
    ]


# Bytes ------------------------------------------------------------------------------


def test_load_bytes(adapter: Any) -> None:
    document = adapter.DeadLetterReader().load_bytes(
        EML, source_name="Re: Q3 invoice.eml", extra_info={"tenant": "t1"},
    )
    assert (document.id_, document.metadata["source"], document.metadata["tenant"]) == (
        EML_ID, "Re_ Q3 invoice.eml", "t1",
    )
    assert "source: Re_ Q3 invoice.eml" in document.text
    with pytest.raises(DeadLetterConversionError, match="message_too_large"):
        adapter.DeadLetterReader(max_bytes=10).load_bytes(EML)
    reader = adapter.DeadLetterReader(on_error="skip")
    assert reader.load_bytes(b"") is None
    assert [f.error_code for f in reader.failures] == ["empty_message"]
    assert reader.load_bytes(POSTMARK + EML) is None
    assert [f.error_code for f in reader.failures] == ["empty_message", "mbox_not_supported"]
    with pytest.raises(DeadLetterConversionError) as caught:
        adapter.DeadLetterReader().load_bytes(POSTMARK + EML)
    assert caught.value.error_code == "mbox_not_supported"
    with pytest.raises(TypeError, match="bytes"):
        reader.load_bytes("text")


def test_remote_disguised_mbox_rejected_in_auto_mode(adapter: Any) -> None:
    fs = RemoteFS({"box/disguised.eml": POSTMARK + EML})
    reader = adapter.DeadLetterReader(on_error="skip")
    assert reader.load_data("box/disguised.eml", fs=fs) == []
    assert [f.error_code for f in reader.failures] == ["mbox_not_supported"]
    assert len(adapter.DeadLetterReader(input_format="eml").load_data("box/disguised.eml", fs=fs)) == 1
