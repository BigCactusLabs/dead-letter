"""MarkItDown plugin: convert ``.eml`` messages with dead-letter.

Registered as the ``dead_letter`` entry point of the ``markitdown.plugin``
group; enable it with ``MarkItDown(enable_plugins=True)``. MBOX archives are
refused: MarkItDown expects one document per file.
"""

from __future__ import annotations

import re
from typing import Any, BinaryIO, Literal

from dead_letter.core.types import DEFAULT_MAX_MESSAGE_BYTES, ConvertOptions
from dead_letter.integrations._common import (
    DEFAULT_SOURCE_NAME,
    DeadLetterConversionError,
    convert_message_stream,
    derive_source_name,
    resolve_options,
    validate_choice,
    validate_max_bytes,
)

_Base: Any = object
_Result: Any = None
_PRIORITY = 0.0
_AVAILABLE = False
try:
    # Optional framework, absent from this project's own environment.
    from markitdown import (  # type: ignore[import-not-found]
        PRIORITY_SPECIFIC_FILE_FORMAT,
        DocumentConverter,
        DocumentConverterResult,
    )
except ModuleNotFoundError as exc:
    if (exc.name or "").split(".", 1)[0] != "markitdown":
        raise
else:
    _Base, _Result, _PRIORITY = DocumentConverter, DocumentConverterResult, PRIORITY_SPECIFIC_FILE_FORMAT
    _AVAILABLE = True

__plugin_interface_version__ = 1

_PLUGIN_OPTIONS = ("options", "preset", "max_bytes", "on_error")
# Message files that are not RFC 5322, whatever media type is declared for them.
_OTHER_MESSAGE_SUFFIXES = (".emlx", ".msg")
_ERROR_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")


def register_converters(markitdown: Any, **kwargs: Any) -> None:
    """Plugin hook: register one converter, using only this plugin's own ``MarkItDown`` arguments."""
    settings = {name: kwargs[name] for name in _PLUGIN_OPTIONS if name in kwargs}
    converter = DeadLetterConverter(**settings)
    markitdown.register_converter(converter, priority=_PRIORITY)


def _base_mimetype(value: Any) -> str:
    return value.split(";", 1)[0].strip().lower() if isinstance(value, str) else ""


def _failure_stub(error_code: str | None) -> str:
    """A document that says the conversion failed, without any text from the message."""
    code = error_code if error_code and _ERROR_CODE_RE.fullmatch(error_code) else "conversion_failed"
    return (
        "---\n"
        "converter: dead-letter\n"
        "conversion_failed: true\n"
        f"error_code: {code}\n"
        "dead_letter_untrusted_content: true\n"
        "---\n\n"
        "dead-letter could not convert this email message; its raw MIME source was withheld.\n"
    )


class DeadLetterConverter(_Base):
    """MarkItDown converter for a single ``.eml`` message.

    MarkItDown catches a converter's exception and tries the next converter,
    and its plain-text converter returns the raw MIME source, hidden text
    included. A failed conversion therefore returns a stub document by default.
    With ``on_error="raise"`` a ``DeadLetterConversionError`` is raised instead:
    use that only when calling the converter directly.
    """

    def __init__(
        self,
        options: ConvertOptions | None = None,
        preset: str | None = None,
        max_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        on_error: Literal["stub", "raise"] = "stub",
    ) -> None:
        if not _AVAILABLE:
            raise ImportError("DeadLetterConverter requires MarkItDown: pip install markitdown")
        super().__init__()
        self._options = resolve_options(options=options, preset=preset)
        self._max_bytes = validate_max_bytes(max_bytes)
        self._on_error = validate_choice("on_error", on_error, ("stub", "raise"))

    def accepts(self, file_stream: BinaryIO, stream_info: Any, **kwargs: Any) -> bool:
        """Accept what is declared to be a message; content is never guessed to be one."""
        extension = (getattr(stream_info, "extension", None) or "").lower()
        mimetype = _base_mimetype(getattr(stream_info, "mimetype", None))
        if extension in {".mbox", *_OTHER_MESSAGE_SUFFIXES} or mimetype == "application/mbox":
            return False
        if any(
            str(getattr(stream_info, name, None) or "").lower().endswith(_OTHER_MESSAGE_SUFFIXES)
            for name in ("filename", "local_path")
        ):
            return False
        if extension or mimetype:
            return extension == ".eml" or mimetype == "message/rfc822"
        return any(
            str(getattr(stream_info, name, None) or "").lower().endswith(".eml")
            for name in ("filename", "local_path")
        )

    def convert(self, file_stream: BinaryIO, stream_info: Any, **kwargs: Any) -> Any:
        """Convert the message. MarkItDown's own ``kwargs`` never become conversion options."""
        source_name = DEFAULT_SOURCE_NAME
        try:
            source_name = derive_source_name(
                getattr(stream_info, "filename", None) or getattr(stream_info, "local_path", None)
            )
            output, _digest = convert_message_stream(
                file_stream,
                source_name=source_name,
                options=self._options,
                max_bytes=self._max_bytes,
                reject_mbox_postmark=True,
            )
        except Exception:
            # A stream or metadata value that breaks its contract: letting this out
            # would let MarkItDown fall back to PlainTextConverter with raw MIME.
            if self._on_error == "raise":
                raise
            return _Result(markdown=_failure_stub(None), title=None)
        if not output.success or output.markdown is None:
            if self._on_error == "raise":
                raise DeadLetterConversionError(source_name, output.error_code, output.error or "conversion failed")
            return _Result(markdown=_failure_stub(output.error_code), title=None)
        title = " ".join(output.metadata["subject"].split()) or None
        return _Result(markdown=output.markdown, title=title)
