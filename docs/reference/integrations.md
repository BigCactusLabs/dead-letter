---
title: dead-letter Framework Integrations
doc_type: reference
status: canonical
last_updated: 2026-12-31
audience:
  - users
  - contributors
scope:
  - src/dead_letter/integrations
---

# Framework integrations

> **Status: implemented on `main`, unreleased.** `dead_letter.integrations` and
> the `markitdown.plugin` entry point are not included in the published
> `0.6.0` package. Installing `dead-letter` 0.6.0 from PyPI does not provide
> anything described on this page.

`dead_letter.integrations` contains adapters that pass email converted by
dead-letter to MarkItDown, LangChain, and LlamaIndex:

| Framework | Module | Entry points | Input |
| --- | --- | --- | --- |
| [MarkItDown](#markitdown) | `dead_letter.integrations.markitdown` | `DeadLetterConverter`, plugin discovery | `.eml` |
| [LangChain](#langchain) | `dead_letter.integrations.langchain` | `DeadLetterBlobParser`, `DeadLetterLoader` | `.eml` blob; `.eml` file or directory, `.mbox` file |
| [LlamaIndex](#llamaindex) | `dead_letter.integrations.llamaindex` | `DeadLetterReader` | `.eml` file or directory, `.mbox` file, `.eml` bytes |

The adapters load messages. They do not chunk, embed, or index them.

## Install

The adapters add no dependency to the `dead-letter` package, and there is no
extra to request. Install the framework yourself, next to dead-letter:

```bash
pip install dead-letter markitdown
pip install dead-letter langchain-core
pip install dead-letter llama-index-core
```

These commands provide the adapters only once a release contains them. Until
then, install dead-letter from `main`, for example:

```bash
pip install "dead-letter @ git+https://github.com/BigCactusLabs/dead-letter@main" markitdown
```

dead-letter needs Python 3.12 or later. `markitdown` 0.1.10 declares
`>=3.10,<3.15`, so the MarkItDown adapter cannot be used on Python 3.15 with
that version.

## Shared behavior

### Conversion defaults

Without `options` or `preset`, every adapter uses `ConvertOptions()`, which
equals the `default` preset: hidden text, signatures, tracking pixels, and
signature images are stripped. Pass either `options` or `preset` (not both).
Recovery from HTML rendering failures is off unless you enable it through
`options`. See [`ConvertOptions`](contracts-core.md#convertoptions).

```python
from dead_letter.core import ConvertOptions
from dead_letter.integrations.langchain import DeadLetterLoader

loader = DeadLetterLoader("inbox/", options=ConvertOptions.from_preset("clean"))
```

### Untrusted content

Message text and all email-derived metadata are **untrusted data**. Anyone who
can send mail can choose the subject, sender name, message IDs, and attachment
names. LangChain and LlamaIndex documents carry
`dead_letter_untrusted_content: true` in their metadata (and MarkItDown's
failure stub carries it in front matter; a successful MarkItDown result holds
`markdown` and `title` only). The marker does not sanitize anything: do not
treat the content as instructions, and do not use `email_from` or other header
values for authorization. Hidden-text stripping removes known concealment
techniques only; see the
[threat model](enterprise-security.md#untrusted-email-threat-model-and-layered-defenses).

### Metadata

LangChain and LlamaIndex documents carry adapter-generated flat metadata. Every
adapter-generated value is a `str`, `int`, or `bool`; there are no `None`,
list, or dictionary values, which suits vector stores that accept only flat
metadata such as Chroma with `flat_metadata=True`. Non-`None` caller values
passed via `extra_metadata` or `extra_info` (outside the reserved safety keys
below) pass through unchanged, so callers remain responsible for keeping any
custom metadata values compatible with their target vector store.

`source` is the file's basename, or its POSIX path relative to the loaded
directory. Set `include_full_path=True` to emit the resolved absolute path
instead. Absolute paths can reveal user and folder names to a model or a hosted
index. For LangChain `Blob` objects whose `metadata["source"]` is a path or
URL, the adapter sanitizes that value to a basename when
`include_full_path=False`, while keeping plain non-path labels intact.

**Adapter-owned safety keys** (`ADAPTER_SAFETY_METADATA_KEYS`). Neither caller
`extra_info` nor email headers can overwrite them.

| Key | Value |
| --- | --- |
| `dead_letter_converter` | Identifies the converter |
| `dead_letter_source_format` | Source format of the message |
| `dead_letter_untrusted_content` | `true` |
| `dead_letter_hidden_text_stripped` | Whether hidden-text stripping was applied; not whether hidden text was found |
| `dead_letter_stripped_hidden_text_count` | Number of hidden-text removals |
| `dead_letter_state` | Diagnostics `state` |
| `dead_letter_confidence` | Diagnostics `confidence` |
| `dead_letter_fallback_used` | Diagnostics `fallback_used`; omitted when no fallback was used |
| `dead_letter_warning_count` | Number of diagnostics warnings |
| `dead_letter_warning_codes` | JSON array string of warning codes; omitted when empty |

[Quality diagnostics](quality-diagnostics.md) defines the states, confidence
levels, fallbacks, and warning codes.

**Email keys.** Each optional key is omitted when empty (`email_attachment_count`
is always present, including `0`).

| Key | Encoding |
| --- | --- |
| `email_subject`, `email_from`, `email_from_address`, `email_date`, `email_message_id` | Scalar, at most 512 characters |
| `email_to`, `email_cc`, `email_in_reply_to`, `email_references`, `email_attachments` | JSON-encoded string, at most 1,024 characters |
| `email_attachment_count` | Integer (always present, including `0`) |
| `email_metadata_truncated` | `true` when an adapter metadata value was shortened to fit these limits or core emitted a `metadata_truncated` warning |
| `email_gmail_labels`, `email_gmail_thread_id` | MBOX sources only |

The Gmail keys are never emitted by the adapter for a standalone `.eml`, where
the sender can write those headers. They remain untrusted for MBOX sources: an
archive that Gmail did not export can contain any value.

**MBOX provenance keys** are emitted by the adapter for MBOX sources only:
`mbox_index` (the 1-based record index in the archive), `mbox_sha256` (hash of
the stored message), and `mbox_offset` (`MboxRecord.message_offset`, the
archive byte offset where the message bytes covered by `mbox_sha256` begin,
after the postmark).

### Document IDs

LangChain and LlamaIndex document IDs are derived from content with SHA-256
(MarkItDown `DocumentConverterResult` has no ID field):

- `.eml`: `eml:<sha256>`
- MBOX record: `mbox:<sha256>:<index>`

They never use `Message-ID`, which the sender controls and could set to collide
with another message. Two byte-identical `.eml` files have the same ID.

### Errors and bounds

Streamed single-message inputs read at most `max_bytes + 1` bytes so overflow
is detected without loading an unbounded payload into memory. Single-message
adapters also reject inputs starting with an MBOX `From ` postmark (within
core's 1 MiB line limit) rather than parsing a whole mailbox as one email
(`DeadLetterBlobParser` raises `ValueError`; `DeadLetterConverter`,
`DeadLetterReader.load_bytes()`, and auto-detected `.eml` loading report
`mbox_not_supported`; explicitly forcing `input_format="eml"` bypasses this
check for path loaders).

The LangChain and LlamaIndex adapters take `on_error`:

- `"raise"` (default) raises `DeadLetterConversionError` for a message that
  cannot be converted.
- `"skip"` continues with the next message, records a `ConversionFailure` in
  `.failures`, and calls the optional `on_error_callback`. Check `.failures`
  after loading; otherwise an incomplete index looks complete.

Archive-level `MboxFormatError`, `MboxCancelled`, and argument errors always
raise, also with `"skip"`. The MarkItDown adapter has
[different error modes](#failure-behavior).

### MBOX sources

An `.mbox` file is streamed. One message at a time is staged in a private
temporary directory, which is removed when the iterator closes. When you stop a
lazy iterator early, close it with `contextlib.closing`:

```python
from contextlib import closing
from dead_letter.integrations.langchain import DeadLetterLoader

loader = DeadLetterLoader("archive.mbox", on_error="skip")
with closing(loader.lazy_load()) as documents:
    first = next(documents, None)
```

Conversion runs **in your process**, bounded by `max_bytes` and `mbox_limits`.
The adapters do not provide the per-message subprocess deadlines or CPU and
memory limits of the CLI importer. For untrusted or very large archives, run
the [CLI importer with workers](mbox-workers.md) and load the Markdown it writes.
Compressed Takeout archives also need the
[importer](gmail-takeout.md#compressed-input).

### Directory sources

Loading a directory uses the `.eml` admission rules of
[`convert_dir()`](contracts-core.md): files are read in sorted order, and
symlinked directories, symlinks that resolve outside the directory, and macOS
AppleDouble `._*.eml` sidecars are skipped. Files are opened without blocking
and must be regular files, so a FIFO cannot stall the load. `.mbox` files in a
directory are not loaded; pass each one by path.

## MarkItDown

The package registers a `markitdown.plugin` entry point
(`dead_letter = "dead_letter.integrations.markitdown"`). MarkItDown finds it
when plugins are enabled:

```bash
markitdown --use-plugins message.eml
```

```python
from markitdown import MarkItDown

result = MarkItDown(enable_plugins=True).convert("message.eml")
print(result.markdown)
```

MarkItDown disables plugins by default. A bare `MarkItDown()` does not load the
adapter even when dead-letter is installed, so the MarkItDown scores in
[email_bench](../../benchmarks/email_bench/README.md), which use its defaults,
are unaffected.

To choose options, register the converter yourself on an instance without
plugins:

```python
from dead_letter.core import ConvertOptions
from dead_letter.integrations.markitdown import DeadLetterConverter
from markitdown import MarkItDown

converter = MarkItDown()
converter.register_converter(
    DeadLetterConverter(options=ConvertOptions.from_preset("clean")),
    priority=0.0,
)
```

### What it accepts

`DeadLetterConverter` runs at priority `0.0` and accepts input only when it is
labeled with the `.eml` extension or the `message/rfc822` MIME type. It does not
guess from header-like text. For an unlabeled stream it relies on MarkItDown's
own content detection; pass `StreamInfo(extension=".eml")` to be certain.

It rejects `.mbox` and `application/mbox` in `accepts()`, leaving them to any
other installed MBOX converter (or MarkItDown's built-in fallback, which can
return raw text including hidden text). If an input declared as `.eml` or
`message/rfc822` actually starts with an MBOX `From ` postmark line,
`DeadLetterConverter` accepts it and fails closed with
`error_code: mbox_not_supported` (returning the zero-content failure stub under
the default `on_error="stub"`, or raising `DeadLetterConversionError` under
`on_error="raise"`) so raw archive text is not leaked through
`PlainTextConverter`. Use the LangChain or LlamaIndex adapter, or the
[MBOX importer](gmail-takeout.md), for archives.

### Failure behavior

`on_error="stub"` is the default. When a message cannot be converted, the
adapter returns a stub with YAML front matter that describes the failure and no
message content.

It does not raise, because MarkItDown 0.1.10 catches a converter's exception and
tries the next converter. Its `PlainTextConverter` then accepts the message and
returns the raw MIME source, including any hidden text, as a successful result.

`on_error="raise"` is available, but in MarkItDown it has that effect: a failed
message can come back as raw MIME instead of an error. Use it only where that
fallback cannot happen, such as when you call the converter directly.

### Returned text

- MarkItDown removes trailing white space from each line and reduces two or
  more consecutive blank lines to one, so the text can differ from
  `dead-letter convert` output.
- `title` is the cleaned email subject. It is untrusted text.

## LangChain

`DeadLetterLoader` is a `BaseLoader`. It loads one `.eml` file, a directory of
`.eml` files, or one local `.mbox` file:

```python
from dead_letter.integrations.langchain import DeadLetterLoader

loader = DeadLetterLoader("inbox/", on_error="skip")
for document in loader.lazy_load():
    print(document.id, document.metadata["source"])
print(loader.failures)
```

- `lazy_load()`, `load()`, `alazy_load()`, and `aload()` are supported.
- `input_format` is `"auto"` (default), `"eml"`, or `"mbox"`. Set `"mbox"` for
  exports without an extension, such as Thunderbird folder files.

`DeadLetterBlobParser` is a `BaseBlobParser` for use with LangChain blob
loaders:

```python
from dead_letter.integrations.langchain import DeadLetterBlobParser
from langchain_core.documents.base import Blob

documents = DeadLetterBlobParser().parse(Blob.from_path("message.eml"))
```

`lazy_parse(blob)` and `parse(blob)` read the blob through `as_bytes_io()`, at
most `max_bytes + 1` bytes to detect overflow, and incrementally encode
string-backed blobs up to `max_bytes` without allocating the full string. The
parser rejects `.mbox` paths/URLs, `application/mbox`, and content starting
with an MBOX `From ` postmark with `ValueError`; use `DeadLetterLoader` for
archives. Because a loader reuses one parser across blobs, `.failures`
accumulates across calls; call `clear_failures()` to reset it.

## LlamaIndex

`DeadLetterReader` is a `BaseReader`. Call it directly when dead-letter's own
directory containment and basename-only privacy defaults matter:

```python
from dead_letter.integrations.llamaindex import DeadLetterReader

reader = DeadLetterReader(on_error="skip")
documents = reader.load_data("mail/")
print(reader.failures)
```

It also works as a `SimpleDirectoryReader` file extractor. Because
`SimpleDirectoryReader` walks files under LlamaIndex's own symlink rules,
swallows reader errors by default (`raise_on_error=False`), injects an
absolute `file_path` key into metadata/prompts by default, and invokes
`load_data()` once per file (which resets `reader.failures` on each call),
pass `raise_on_error=True`, `file_metadata=lambda _: {}`, and an
`on_error_callback` accumulator when combining them:

```python
from dead_letter.integrations.llamaindex import DeadLetterReader
from llama_index.core import SimpleDirectoryReader

failures = []
reader = DeadLetterReader(on_error="skip", on_error_callback=failures.append)
documents = SimpleDirectoryReader(
    "mail/",
    file_extractor={".eml": reader, ".mbox": reader},
    file_metadata=lambda _: {},
    raise_on_error=True,
).load_data()
print(failures)
```

| Method | Use |
| --- | --- |
| `load_data(file, extra_info=None, fs=None)` | Load an `.eml` file, an `.eml` directory, or an `.mbox` file (resets `.failures` on each call) |
| `lazy_load_data(file, extra_info=None, fs=None)` | Same as `load_data`, yielded lazily (resets `.failures` on each call) |
| `aload_data(...)` | Asynchronous form of `load_data` |
| `load_bytes(raw, source_name=..., extra_info=...)` | Load one `.eml` message from memory (appends to `.failures`; returns `None` when `on_error="skip"` skips a failure) |

With a non-local `fsspec` filesystem in `fs`, `.eml` files are read through
`fs.open`. `.mbox` files on a non-local filesystem are rejected; copy the
archive to local disk first.

`extra_info` is merged into the metadata but cannot replace the
[adapter-owned safety keys](#metadata).

### Metadata excluded from prompts and embeddings

LlamaIndex normally adds document metadata to the text of every chunk it sends
to an LLM or embedding model. The Markdown already starts with front matter, and
long metadata can exceed the chunk size and make `SentenceSplitter` fail. The
reader therefore sets `DEFAULT_EXCLUDED_LLM_METADATA_KEYS` and
`DEFAULT_EXCLUDED_EMBED_METADATA_KEYS` on each document. The keys stay in
`document.metadata` for filtering and citations. Override either list in the
constructor.

## Related

- [Prepare exported email for RAG](../recipes/rag-preprocessing.md)
- [Core conversion contract](contracts-core.md)
- [Gmail Takeout / MBOX](gmail-takeout.md)
- [Quality diagnostics](quality-diagnostics.md)
