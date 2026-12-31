"""LlamaIndex adapter: a reader for email, also as a ``SimpleDirectoryReader`` extractor."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from contextlib import closing
from pathlib import Path, PurePath
from typing import Any

from dead_letter.core.mbox import MboxLimits, UnescapeMode
from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES, ConvertOptions
from dead_letter.integrations._common import (
    DEFAULT_EXCLUDED_EMBED_METADATA_KEYS,
    DEFAULT_EXCLUDED_LLM_METADATA_KEYS,
    DEFAULT_SOURCE_NAME,
    ConversionFailure,
    ConvertedMessage,
    FailurePolicy,
    InputFormat,
    LoadSettings,
    OnError,
    convert_message_bytes,
    convert_message_stream,
    derive_source_name,
    detect_format,
    finish_message,
    iter_path,
    read_failure,
    resolve_options,
    validate_callback,
    validate_choice,
)

_ReaderBase: Any = object
_Document: Any = None
_AVAILABLE = False
try:
    # Optional framework, absent from this project's own environment.
    from llama_index.core.readers.base import BaseReader  # type: ignore[import-not-found]
    from llama_index.core.schema import Document  # type: ignore[import-not-found]  # Same optional framework.
except ModuleNotFoundError as exc:
    if (exc.name or "").split(".", 1)[0] != "llama_index":
        raise
else:
    _ReaderBase, _Document = BaseReader, Document
    _AVAILABLE = True

_LOCAL_PROTOCOLS = frozenset({"file", "local"})


def _is_local(fs: Any) -> bool:
    protocol = getattr(fs, "protocol", None)
    names = (protocol,) if isinstance(protocol, str) else tuple(protocol or ())
    return any(name in _LOCAL_PROTOCOLS for name in names)


def _excluded_keys(name: str, keys: Iterable[str] | None, default: tuple[str, ...]) -> tuple[str, ...]:
    if keys is None:
        return default
    if isinstance(keys, str):
        raise TypeError(f"{name} must be a collection of key names, not a str")
    return tuple(keys)


class DeadLetterReader(_ReaderBase):
    """Read an ``.eml`` file, a directory tree of them, or an ``.mbox`` archive.

    Pass an instance as ``file_extractor={".eml": reader, ".mbox": reader}`` to
    use it from ``SimpleDirectoryReader``. ``failures`` holds the failed
    messages of the latest ``lazy_load_data()`` or ``load_data()``, plus those
    of later ``load_bytes()`` calls. Generated metadata is left out of LLM and
    embedding text by default, because the front matter already states it.
    """

    def __init__(
        self,
        options: ConvertOptions | None = None,
        preset: str | None = None,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        mbox_limits: MboxLimits | None = None,
        mbox_unescape: UnescapeMode = "preserve",
        input_format: InputFormat = "auto",
        on_error: OnError = "raise",
        on_error_callback: Callable[[ConversionFailure], object] | None = None,
        include_full_path: bool = False,
        excluded_llm_metadata_keys: Iterable[str] | None = None,
        excluded_embed_metadata_keys: Iterable[str] | None = None,
    ) -> None:
        if not _AVAILABLE:
            raise ImportError("DeadLetterReader requires LlamaIndex: pip install llama-index-core")
        super().__init__()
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
        self._excluded_llm = _excluded_keys(
            "excluded_llm_metadata_keys", excluded_llm_metadata_keys, DEFAULT_EXCLUDED_LLM_METADATA_KEYS,
        )
        self._excluded_embed = _excluded_keys(
            "excluded_embed_metadata_keys", excluded_embed_metadata_keys, DEFAULT_EXCLUDED_EMBED_METADATA_KEYS,
        )
        self.failures: list[ConversionFailure] = []

    def _policy(self) -> FailurePolicy:
        return FailurePolicy(self.failures, self._on_error, self._callback)

    def _document(self, message: ConvertedMessage, extra_info: Mapping[str, Any] | None) -> Any:
        return _Document(
            text=message.markdown,
            metadata=message.metadata(extra_info),
            id_=message.doc_id,
            # New lists: SimpleDirectoryReader extends them in place.
            excluded_llm_metadata_keys=list(self._excluded_llm),
            excluded_embed_metadata_keys=list(self._excluded_embed),
        )

    def lazy_load_data(
        self, file: str | Path, extra_info: dict[str, Any] | None = None, fs: Any | None = None,
    ) -> Iterator[Any]:
        """Yield one document per message. Close the iterator when stopping early.

        ``extra_info`` wins over the generated keys, except for the adapter's
        safety keys. ``fs`` is an fsspec filesystem; a remote one can read a
        single ``.eml`` file only.
        """
        self.failures = []
        extra = dict(extra_info or {})
        if fs is not None and not _is_local(fs):
            return self._iter_remote(file, extra, fs, self._policy())
        return self._iter_local(file, extra, self._policy())

    def _iter_local(
        self, file: str | Path, extra_info: dict[str, Any], policy: FailurePolicy,
    ) -> Generator[Any, None, None]:
        with closing(iter_path(file, self._settings, policy)) as messages:
            for message in messages:
                yield self._document(message, extra_info)

    def _iter_remote(
        self, file: str | Path, extra_info: dict[str, Any], fs: Any, policy: FailurePolicy,
    ) -> Generator[Any, None, None]:
        location = str(file)
        if detect_format(PurePath(location).name, self._settings.input_format) == "mbox":
            raise ValueError("Streaming .mbox requires a local regular file; remote filesystems are not supported")
        source_name = derive_source_name(location)
        source = location if self._settings.include_full_path else source_name
        try:
            with fs.open(location, "rb") as stream:
                converted = convert_message_stream(
                    stream,
                    source_name=source_name,
                    options=self._settings.options,
                    max_bytes=self._settings.max_bytes,
                    reject_mbox_postmark=self._settings.input_format == "auto",
                )
        except FileNotFoundError:
            raise
        except OSError as exc:
            policy.report(read_failure(source, exc))
            return
        message = finish_message(converted, source=source, policy=policy)
        if message is not None:
            yield self._document(message, extra_info)

    def load_bytes(
        self, raw: bytes, *, source_name: str = DEFAULT_SOURCE_NAME, extra_info: dict[str, Any] | None = None,
    ) -> Any:
        """The document of one ``.eml`` message held in memory, or None for a skipped failure."""
        name = derive_source_name(source_name)
        converted = convert_message_bytes(
            raw,
            source_name=name,
            options=self._settings.options,
            max_bytes=self._settings.max_bytes,
            reject_mbox_postmark=True,
        )
        message = finish_message(converted, source=name, policy=self._policy())
        return None if message is None else self._document(message, extra_info)
