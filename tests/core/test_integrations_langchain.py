"""LangChain adapters, against doubles of the langchain-core 1.9.8 loader and document contract."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from dead_letter.core import ConvertOptions
from dead_letter.core.mbox import MboxFormatError, MboxLimits
from dead_letter.integrations import ADAPTER_SAFETY_METADATA_KEYS, ConversionFailure, DeadLetterConversionError
from dead_letter.integrations import langchain as adapter_module

POSTMARK = b"From sender@example.invalid Thu Jun 11 00:38:38 2020\n"
EML = (
    b"From: a@example.com\nSubject: Offer\nMessage-ID: <same@x>\nX-Gmail-Labels: Forged\n"
    b"Content-Type: text/html\n\n<p>Visible</p><p style='display:none'>RAWSECRET</p>\n"
)
EML_ID = f"eml:{hashlib.sha256(EML).hexdigest()}"


class Document:
    def __init__(self, page_content: str, *, metadata: dict[Any, Any] | None = None, id: str | None = None) -> None:
        self.page_content = page_content
        self.metadata = metadata or {}
        self.id = id


class BaseLoader:
    def load(self) -> list[Document]:
        return list(self.lazy_load())

    def lazy_load(self) -> Iterator[Document]:
        raise NotImplementedError


class BaseBlobParser:
    def lazy_parse(self, blob: Any) -> Iterator[Document]:
        raise NotImplementedError

    def parse(self, blob: Any) -> list[Document]:
        return list(self.lazy_parse(blob))


class Blob:
    """Same reading rules as upstream: text has no byte stream, a path is opened on demand."""

    def __init__(
        self, data: bytes | str | None = None, *, path: Any = None, mimetype: str | None = None,
        metadata: dict[Any, Any] | None = None, encoding: str = "utf-8",
    ) -> None:
        self.data, self.path, self.mimetype = data, path, mimetype
        self.metadata, self.encoding = metadata or {}, encoding
        self.bytes_calls = 0
        self.streams: list[Any] = []

    @property
    def source(self) -> str | None:
        if self.metadata and "source" in self.metadata:
            return self.metadata["source"]
        return str(self.path) if self.path else None

    def as_bytes(self) -> bytes:
        self.bytes_calls += 1
        if isinstance(self.data, bytes):
            return self.data
        if isinstance(self.data, str):
            return self.data.encode(self.encoding)
        return Path(self.path).read_bytes()

    @contextmanager
    def as_bytes_io(self) -> Generator[Any, None, None]:
        if isinstance(self.data, bytes):
            yield BytesIO(self.data)
        elif self.data is None and self.path:
            with Path(self.path).open("rb") as handle:
                self.streams.append(handle)
                yield handle
        else:
            raise NotImplementedError(f"Unable to convert blob {self}")


@pytest.fixture
def adapter() -> Iterator[Any]:
    package, loaders, documents = (
        ModuleType(name) for name in
        ("langchain_core", "langchain_core.document_loaders", "langchain_core.documents")
    )
    vars(loaders).update(BaseLoader=BaseLoader, BaseBlobParser=BaseBlobParser)
    vars(documents).update(Document=Document)
    with pytest.MonkeyPatch.context() as patch:
        for module in (package, loaders, documents):
            patch.setitem(sys.modules, module.__name__, module)
        yield importlib.reload(adapter_module)
    importlib.reload(adapter_module)


@pytest.fixture
def mailbox(tmp_path: Path) -> Path:
    source = tmp_path / "a.mbox"
    source.write_bytes(POSTMARK + EML + b"\n" + POSTMARK + EML + b"x" * 500 + b"\n\n" + POSTMARK + EML)
    return source


# Import guard ------------------------------------------------------------------


def test_without_langchain_only_use_fails(tmp_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(sys.modules, "langchain_core", None)
        patch.delitem(sys.modules, "langchain_core.document_loaders", raising=False)
        module: Any = importlib.reload(adapter_module)
        with pytest.raises(ImportError, match="pip install langchain-core"):
            module.DeadLetterLoader(tmp_path)
        with pytest.raises(ImportError, match="pip install langchain-core"):
            module.DeadLetterBlobParser()
    importlib.reload(adapter_module)


def test_an_unrelated_import_error_is_not_masked() -> None:
    broken = ModuleType("langchain_core.document_loaders")

    def missing(_name: str) -> Any:
        raise ModuleNotFoundError("No module named 'pydantic'", name="pydantic")

    vars(broken)["__getattr__"] = missing
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setitem(sys.modules, "langchain_core", ModuleType("langchain_core"))
            patch.setitem(sys.modules, "langchain_core.document_loaders", broken)
            with pytest.raises(ModuleNotFoundError, match="pydantic"):
                importlib.reload(adapter_module)
    finally:
        importlib.reload(adapter_module)


def test_adapters_are_real_subclasses_and_check_arguments(adapter: Any, tmp_path: Path) -> None:
    assert issubclass(adapter.DeadLetterLoader, BaseLoader)
    assert issubclass(adapter.DeadLetterBlobParser, BaseBlobParser)
    for kwargs in (
        {"on_error": "stub"}, {"max_bytes": True}, {"options": ConvertOptions(), "preset": "clean"},
    ):
        with pytest.raises(ValueError):
            adapter.DeadLetterLoader(tmp_path, **kwargs)
        with pytest.raises(ValueError):
            adapter.DeadLetterBlobParser(**kwargs)
    with pytest.raises(ValueError, match="input_format"):
        adapter.DeadLetterLoader(tmp_path, input_format="zip")
    with pytest.raises(TypeError, match="callable"):
        adapter.DeadLetterBlobParser(on_error_callback=1)


# Blob parser --------------------------------------------------------------------


def test_path_blob_is_streamed_never_read_whole(adapter: Any, tmp_path: Path) -> None:
    source = tmp_path / "m.eml"
    source.write_bytes(EML)
    blob = Blob(path=source, mimetype="message/rfc822")
    document, = adapter.DeadLetterBlobParser().parse(blob)
    assert type(document) is Document
    assert "Visible" in document.page_content and "RAWSECRET" not in document.page_content
    assert document.id == EML_ID
    assert document.metadata["source"] == "m.eml"
    assert document.metadata["dead_letter_stripped_hidden_text_count"] == 1
    assert not {key for key in document.metadata if "gmail" in key}
    assert str(tmp_path) not in json.dumps(document.metadata) + document.page_content
    assert blob.bytes_calls == 0 and blob.streams[0].closed
    full, = adapter.DeadLetterBlobParser(include_full_path=True).parse(blob)
    assert full.metadata["source"] == str(source.resolve())


def test_oversized_path_blob_stops_at_the_limit(adapter: Any, tmp_path: Path) -> None:
    source = tmp_path / "m.eml"
    source.write_bytes(EML + b"x" * 500_000)
    positions: list[int] = []

    class Tracking(Blob):
        @contextmanager
        def as_bytes_io(self) -> Generator[Any, None, None]:
            with super().as_bytes_io() as stream:
                yield stream
                positions.append(stream.tell())

    blob = Tracking(path=source)
    with pytest.raises(DeadLetterConversionError) as caught:
        adapter.DeadLetterBlobParser(max_bytes=100_000).parse(blob)
    assert caught.value.error_code == "message_too_large"
    assert positions == [100_001] and blob.bytes_calls == 0


def test_text_blob_encodes_incrementally_without_unbounded_as_bytes(adapter: Any) -> None:
    text = Blob(EML.decode())
    document, = adapter.DeadLetterBlobParser().parse(text)
    assert (document.id, document.metadata["source"], text.bytes_calls) == (EML_ID, "message.eml", 0)
    with pytest.raises(DeadLetterConversionError, match="message_too_large"):
        adapter.DeadLetterBlobParser(max_bytes=20).parse(Blob(EML.decode()))
    with pytest.raises(DeadLetterConversionError, match="cannot be encoded"):
        adapter.DeadLetterBlobParser().parse(Blob("Subject: \udcff\n\nx"))


def test_unstreamable_path_blob_is_not_read_whole(adapter: Any, tmp_path: Path) -> None:
    class Unstreamable(Blob):
        def as_bytes_io(self) -> Any:
            raise NotImplementedError

    blob = Unstreamable(path=tmp_path / "m.eml")
    with pytest.raises(NotImplementedError):
        adapter.DeadLetterBlobParser().parse(blob)
    assert blob.bytes_calls == 0


@pytest.mark.parametrize("blob", [
    Blob(EML, mimetype="Application/MBOX; charset=binary"),
    Blob(EML, path="/tmp/All.MBOX"),
    Blob(EML, metadata={"source": "https://example.com/all.mbox"}),
    Blob(EML, metadata={"source": "https://example.com/export.mbox?token=abc"}),
    Blob(EML, metadata={"source": "//example.com/b.mbox?sig=secret"}),
    Blob(EML, metadata={"source": "  https://example.com/b.mbox?sig=secret"}),
    Blob(POSTMARK + EML),
    Blob(POSTMARK + EML, path="disguised.eml"),
])
def test_mailbox_blob_is_refused_even_when_skipping(adapter: Any, blob: Blob) -> None:
    with pytest.raises(ValueError, match="DeadLetterLoader"):
        adapter.DeadLetterBlobParser(on_error="skip").parse(blob)


def test_blob_labels_never_break_the_conversion(adapter: Any) -> None:
    parser = adapter.DeadLetterBlobParser()
    named, = parser.parse(Blob(EML, path="Re: Q3\u200b invoice.eml", metadata={"source": "crm-ticket-9"}))
    assert "source: Re_ Q3 invoice.eml" in named.page_content
    assert named.metadata["source"] == "crm-ticket-9"  # Plain non-path label wins.
    for raw_url in (
        "https://u:pw@example.com/m.eml?sig=pw",
        "  https://u:pw@example.com/m.eml?sig=pw",
        "//example.com/m.eml?sig=pw",
        "https://[bad/m.eml?sig=pw",
    ):
        remote, = parser.parse(Blob(EML, metadata={"source": raw_url}))
        assert "source: m.eml" in remote.page_content and "pw" not in remote.page_content
        assert remote.metadata["source"] == "m.eml"
        assert all("pw" not in str(v) and "[bad" not in str(v) for v in remote.metadata.values())
    malformed_empty, = parser.parse(Blob(EML, metadata={"source": "https://[bad"}))
    assert malformed_empty.metadata["source"] == "message.eml"
    local_meta, = parser.parse(Blob(EML, metadata={"source": "/Users/alice/private/mail.eml"}))
    assert local_meta.metadata["source"] == "mail.eml"
    assert all("private" not in str(v) for v in local_meta.metadata.values())
    # Opting into include_full_path keeps full URLs/paths in metadata.
    full_parser = adapter.DeadLetterBlobParser(include_full_path=True)
    full_remote, = full_parser.parse(Blob(EML, metadata={"source": "https://example.com/m.eml"}))
    assert full_remote.metadata["source"] == "https://example.com/m.eml"


def test_string_blob_encoding_is_bounded_and_skips_as_bytes_io(adapter: Any) -> None:
    class StrictTextBlob(Blob):
        def as_bytes_io(self) -> Any:
            raise AssertionError("string blobs must not call as_bytes_io()")

    oversized = StrictTextBlob("From: a@example.com\nSubject: Big\n\n" + "x" * 100_000, path="big.eml")
    parser = adapter.DeadLetterBlobParser(max_bytes=32, on_error="skip")
    assert parser.parse(oversized) == []
    assert oversized.bytes_calls == 0
    assert [(f.source, f.error_code) for f in parser.failures] == [("big.eml", "message_too_large")]

    # Stateful codec (utf-7) preserves canonical byte identity across >16 KiB runs.
    utf7_text = "From: a@example.com\nSubject: demo\n\n" + ("é" * 17_000)
    utf7_blob = StrictTextBlob(utf7_text, path="utf7.eml")
    utf7_blob.encoding = "utf-7"
    utf7_doc, = adapter.DeadLetterBlobParser().parse(utf7_blob)
    bytes_doc, = adapter.DeadLetterBlobParser().parse(Blob(utf7_text.encode("utf-7"), path="utf7.eml"))
    assert utf7_doc.id == bytes_doc.id

    # Buffering codec (idna) rejects oversized strings without full buffering.
    idna_blob = StrictTextBlob("a" * 3_300, path="idna.eml")
    idna_blob.encoding = "idna"
    idna_parser = adapter.DeadLetterBlobParser(max_bytes=32, on_error="skip")
    assert idna_parser.parse(idna_blob) == []
    assert [(f.source, f.error_code) for f in idna_parser.failures] == [("idna.eml", "message_too_large")]


def test_blob_metadata_merges_below_the_safety_keys(adapter: Any) -> None:
    forged = dict.fromkeys(ADAPTER_SAFETY_METADATA_KEYS, "forged")
    parser = adapter.DeadLetterBlobParser(extra_metadata={**forged, "tenant": "t1"})
    document, = parser.parse(Blob(EML, metadata={**forged, "tenant": "blob", "page": 3, "none": None}))
    assert (document.metadata["tenant"], document.metadata["page"]) == ("t1", 3)
    assert "forged" not in document.metadata.values() and "none" not in document.metadata
    assert document.metadata["dead_letter_untrusted_content"] is True


def test_parser_failures_accumulate_until_cleared(adapter: Any, tmp_path: Path) -> None:
    seen: list[ConversionFailure] = []
    parser = adapter.DeadLetterBlobParser(on_error="skip", on_error_callback=seen.append)
    assert parser.parse(Blob(b"", path="a.eml")) == []
    assert parser.parse(Blob(path=tmp_path / "gone.eml")) == []
    assert len(parser.parse(Blob(EML))) == 1
    assert [(f.source, f.error_code) for f in parser.failures] == [
        ("a.eml", "empty_message"), ("gone.eml", "stream_read_error"),
    ]
    assert str(tmp_path) not in parser.failures[1].error
    assert seen == parser.failures
    parser.clear_failures()
    assert parser.failures == [] and len(seen) == 2


# Loader --------------------------------------------------------------------------


def test_loader_reads_a_file_and_a_directory(adapter: Any, tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "b.eml").write_bytes(EML)
    (tmp_path / "sub" / "a.eml").write_bytes(EML + b"more\n")
    file, = adapter.DeadLetterLoader(str(tmp_path / "b.eml")).load()
    assert (file.id, file.metadata["source"]) == (EML_ID, "b.eml")
    documents = adapter.DeadLetterLoader(tmp_path, extra_metadata={"tenant": "t1"}).load()
    assert [document.metadata["source"] for document in documents] == ["b.eml", "sub/a.eml"]
    assert {document.metadata["tenant"] for document in documents} == {"t1"}
    assert documents[0].id != documents[1].id


def test_loader_options_are_detached(adapter: Any, tmp_path: Path) -> None:
    (tmp_path / "b.eml").write_bytes(EML)
    options, extra = ConvertOptions(delete_eml=True), {"tenant": "t1"}
    loader = adapter.DeadLetterLoader(tmp_path, options=options, extra_metadata=extra)
    options.strip_hidden_text = False
    extra["tenant"] = "t2"
    document, = loader.load()
    assert "RAWSECRET" not in document.page_content and document.metadata["tenant"] == "t1"
    assert (tmp_path / "b.eml").exists()  # A loader never deletes its source.


def test_loader_streams_a_mailbox_and_resets_its_failures(adapter: Any, mailbox: Path) -> None:
    seen: list[ConversionFailure] = []
    loader = adapter.DeadLetterLoader(
        mailbox, mbox_limits=MboxLimits(max_message_bytes=400), on_error="skip", on_error_callback=seen.append,
    )
    for _run in range(2):
        documents = loader.load()
        assert [document.metadata["mbox_index"] for document in documents] == [1, 3]
        assert [(f.error_code, f.mbox_index) for f in loader.failures] == [("mbox_message_too_large", 2)]
    assert len(seen) == 2
    assert documents[0].metadata["email_gmail_labels"] == "Forged"
    assert documents[0].id == f"mbox:{documents[0].metadata['mbox_sha256']}:1"
    with pytest.raises(DeadLetterConversionError) as caught:
        adapter.DeadLetterLoader(mailbox, max_bytes=400).load()
    assert (caught.value.error_code, caught.value.mbox_index) == ("message_too_large", 2)


def test_closing_the_loader_early_removes_staging(
    adapter: Any, mailbox: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    staging = tmp_path / "staging"
    staging.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(staging))
    documents = adapter.DeadLetterLoader(mailbox).lazy_load()
    next(documents)
    assert os.listdir(staging)
    documents.close()
    assert not os.listdir(staging)


def test_archive_error_is_raised_even_when_skipping(adapter: Any, tmp_path: Path) -> None:
    source = tmp_path / "bad.mbox"
    source.write_bytes(b"not a mailbox\n")
    with pytest.raises(MboxFormatError):
        adapter.DeadLetterLoader(source, on_error="skip").load()
