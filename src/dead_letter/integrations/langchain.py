"""LangChain adapters: a blob parser and a document loader for email."""

from __future__ import annotations

import os
from collections.abc import Callable, Generator, Iterator, Mapping
from contextlib import closing
from pathlib import Path, PurePath
from typing import Any

from dead_letter.core._paths import resolve_path
from dead_letter.core.mbox import MboxLimits, UnescapeMode
from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES, ConversionOutput, ConvertOptions
from dead_letter.integrations._common import (
    ConversionFailure,
    ConvertedMessage,
    FailurePolicy,
    InputFormat,
    LoadSettings,
    OnError,
    convert_message_bytes,
    derive_source_name,
    encode_bounded_text,
    extract_url_path,
    finish_message,
    has_mbox_postmark,
    iter_path,
    read_failure,
    resolve_options,
    validate_callback,
    validate_choice,
    validate_max_bytes,
)

_BlobParserBase: Any = object
_LoaderBase: Any = object
_Document: Any = None
_AVAILABLE = False
try:
    # Optional framework, absent from this project's own environment.
    from langchain_core.document_loaders import BaseBlobParser, BaseLoader  # type: ignore[import-not-found]
    from langchain_core.documents import Document  # type: ignore[import-not-found]  # Same optional framework.
except ModuleNotFoundError as exc:
    if (exc.name or "").split(".", 1)[0] != "langchain_core":
        raise
else:
    _BlobParserBase, _LoaderBase, _Document = BaseBlobParser, BaseLoader, Document
    _AVAILABLE = True


def _require_langchain(name: str) -> None:
    if not _AVAILABLE:
        raise ImportError(f"{name} requires LangChain: pip install langchain-core")


_MBOX_BLOB_ERROR = "A blob must hold one message; load an MBOX archive with DeadLetterLoader"


def _is_mbox_location(location: Any) -> bool:
    if not location:
        return False
    text = os.fspath(location) if isinstance(location, os.PathLike) else str(location)
    url_path = extract_url_path(text)
    path_part = text if url_path is None else url_path
    return PurePath(path_part).suffix.lower() == ".mbox"


def _sanitize_blob_metadata(blob: Any, *, include_full_path: bool) -> dict[Any, Any]:
    meta = dict(blob.metadata or {})
    if include_full_path or "source" not in meta:
        return meta
    raw_source = meta["source"]
    if isinstance(raw_source, (str, os.PathLike)):
        raw_text = os.fspath(raw_source)
        if (
            extract_url_path(raw_text) is not None
            or "/" in raw_text
            or "\\" in raw_text
            or (blob.path is not None and raw_text == str(blob.path))
        ):
            meta["source"] = derive_source_name(raw_text)
    return meta


def _document(message: ConvertedMessage, extra_metadata: Mapping[Any, Any]) -> Any:
    return _Document(
        page_content=message.markdown, metadata=message.metadata(extra_metadata), id=message.doc_id,
    )


class DeadLetterBlobParser(_BlobParserBase):
    """Parse a blob that holds one ``.eml`` message into one ``Document``.

    Works with ``GenericLoader``. ``failures`` collects every failed message
    over the life of the parser, because a loader calls it once per blob; empty
    it with ``clear_failures()``. ``on_error_callback`` receives each
    ``ConversionFailure``, before it is raised or skipped.
    """

    def __init__(
        self,
        options: ConvertOptions | None = None,
        preset: str | None = None,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        on_error: OnError = "raise",
        on_error_callback: Callable[[ConversionFailure], object] | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
        include_full_path: bool = False,
    ) -> None:
        _require_langchain("DeadLetterBlobParser")
        super().__init__()
        self._options = resolve_options(options=options, preset=preset)
        self._max_bytes = validate_max_bytes(max_bytes)
        self._on_error: OnError = validate_choice("on_error", on_error, ("raise", "skip"))
        self._callback = validate_callback(on_error_callback)
        self._extra_metadata = dict(extra_metadata or {})
        self._include_full_path = include_full_path
        self.failures: list[ConversionFailure] = []

    def clear_failures(self) -> None:
        self.failures = []

    def lazy_parse(self, blob: Any) -> Iterator[Any]:
        """Yield the blob's document, or nothing for a skipped failure.

        The blob's metadata wins over the generated keys, and
        ``extra_metadata`` over both, except for the adapter's safety keys.
        """
        mimetype = (blob.mimetype or "").split(";", 1)[0].strip().lower()
        location = blob.path or blob.source
        if mimetype == "application/mbox" or _is_mbox_location(location):
            raise ValueError(_MBOX_BLOB_ERROR)
        source_name = derive_source_name(None if location is None else str(location))
        source = source_name
        if self._include_full_path and location is not None:
            source = str(resolve_path(Path(blob.path))) if blob.path and blob.data is None else str(location)

        policy = FailurePolicy(self.failures, self._on_error, self._callback)
        try:
            converted = self._convert(blob, source_name)
        except OSError as exc:
            policy.report(read_failure(source, exc))
            return
        except (UnicodeError, LookupError):
            policy.report(ConversionFailure(source, "stream_read_error", "blob text cannot be encoded"))
            return
        message = finish_message(converted, source=source, policy=policy)
        if message is not None:
            blob_meta = _sanitize_blob_metadata(blob, include_full_path=self._include_full_path)
            yield _document(message, {**blob_meta, **self._extra_metadata})

    def _convert(self, blob: Any, source_name: str) -> tuple[ConversionOutput, str | None]:
        from dead_letter.core._pipeline import _read_bounded_stream

        raw: bytes | ConversionOutput
        if isinstance(blob.data, str):
            # Dispatch text blobs directly: upstream Blob.as_bytes_io() formats
            # the full blob into its NotImplementedError message before raising.
            encoding = getattr(blob, "encoding", None) or "utf-8"
            raw = encode_bounded_text(
                blob.data, encoding=encoding, max_bytes=self._max_bytes, options=self._options,
            )
        else:
            try:
                with blob.as_bytes_io() as stream:
                    raw = _read_bounded_stream(stream, self._options, self._max_bytes)
            except NotImplementedError:
                if isinstance(blob.data, bytes):
                    raw = blob.data
                else:
                    raise
        if isinstance(raw, ConversionOutput):
            return raw, None
        if has_mbox_postmark(raw):
            raise ValueError(_MBOX_BLOB_ERROR)
        return convert_message_bytes(
            raw, source_name=source_name, options=self._options, max_bytes=self._max_bytes,
        )


class DeadLetterLoader(_LoaderBase):
    """Load an ``.eml`` file, a directory tree of them, or an ``.mbox`` archive.

    ``failures`` holds the failed messages of the latest ``lazy_load()`` or
    ``load()``. With ``on_error="skip"`` a failed message is left out; an error
    of the whole archive, such as ``MboxFormatError``, is always raised.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        options: ConvertOptions | None = None,
        preset: str | None = None,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        mbox_limits: MboxLimits | None = None,
        mbox_unescape: UnescapeMode = "preserve",
        input_format: InputFormat = "auto",
        on_error: OnError = "raise",
        on_error_callback: Callable[[ConversionFailure], object] | None = None,
        extra_metadata: Mapping[str, Any] | None = None,
        include_full_path: bool = False,
    ) -> None:
        _require_langchain("DeadLetterLoader")
        super().__init__()
        self._path = path
        self._settings = LoadSettings(
            options=resolve_options(options=options, preset=preset),
            max_bytes=max_bytes,
            mbox_limits=mbox_limits,
            mbox_unescape=mbox_unescape,
            input_format=input_format,
            include_full_path=include_full_path,
        )
        self._on_error: OnError = validate_choice("on_error", on_error, ("raise", "skip"))
        self._callback = validate_callback(on_error_callback)
        self._extra_metadata = dict(extra_metadata or {})
        self.failures: list[ConversionFailure] = []

    def lazy_load(self) -> Iterator[Any]:
        """Yield one document per message. Close the iterator when stopping early."""
        self.failures = []
        return self._iter_documents(FailurePolicy(self.failures, self._on_error, self._callback))

    def _iter_documents(self, policy: FailurePolicy) -> Generator[Any, None, None]:
        with closing(iter_path(self._path, self._settings, policy)) as messages:
            for message in messages:
                yield _document(message, self._extra_metadata)
