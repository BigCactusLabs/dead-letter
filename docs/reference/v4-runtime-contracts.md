---
title: dead-letter v4 Runtime Contracts
doc_type: reference
status: canonical
last_updated: 2026-12-06
audience:
  - maintainers
  - contributors
scope:
  - src/dead_letter/core
  - src/dead_letter/backend
---

# dead-letter v4 Runtime Contracts

This document is the canonical runtime contract reference for v4 core and backend behavior. Other docs (README and phase plans) are summaries and should defer to this file when there is any ambiguity.

## Core Conversion API (`dead_letter.core`)

### `convert(path, *, output=None, options=None) -> ConvertResult`

Converts one `.eml` file.

Rules:

- `path` must have `.eml` suffix.
- Writes markdown output unless `dry_run=True`.
- If `output` is omitted, writes next to source using a slugified subject filename. If the subject slugifies to empty (for example a subject in a non-Latin script with no ASCII decomposition), falls back to the slugified source filename stem, and only then to `email`.
- A `Subject` with an unsupported or non-text charset decodes as UTF-8 with replacement characters; a malformed RFC 2047 encoded word is kept as its original text. Neither aborts conversion.
- `embed_inline_images` data URIs are single-line: MIME base64 line folding is removed from the URI, not from attachment bytes.
- `output` is treated as the Markdown filename when it ends in `.md`, unless it ends with a path separator or names an existing directory; otherwise it is a directory and the slugified filename is written inside it.
- With `strip_signature_images` or `strip_tracking_pixels`, a stripped inline asset is omitted from rendered Markdown and attachment output only when no remaining body image references its Content-ID. With `embed_inline_images`, rendered data URIs count as references, so embedded images keep their attachment files and metadata.
- If output path collides, appends incrementing suffix (`-2`, `-3`, ...).
- The source is opened once without blocking and must be a regular file; the bytes parsed are read through that same descriptor. A FIFO, device or directory named `.eml` returns a failed `ConvertResult` at once instead of blocking.
- After a successful write, `delete_eml=True` checks that the source name still has the device and nonzero inode of the file that was read. A mismatch or unavailable identity fails conversion before deletion. The check and unlink are separate operations. Another writer can replace the name between them.
- If source deletion fails or is refused after writing markdown, the written markdown file is removed and conversion returns failure.
- `delete_eml` is disabled when `dry_run=True`.
- If the source file is missing at conversion time, conversion returns a failed `ConvertResult` instead of raising.

### `convert_dir(directory, *, output=None, options=None) -> list[ConvertResult]`

Converts all `.eml` files under a directory (recursive).

Rules:

- Processes files in sorted order.
- Matches `.eml` suffixes case-insensitively.
- Skips symlinked files whose resolved paths escape the requested directory tree.
- Skips macOS AppleDouble metadata sidecars (`._*.eml` starting with the four-byte AppleDouble magic `00 05 16 07`) without blocking on FIFOs or devices; real email whose literal filename starts with `._` is still converted. Unreadable `._*.eml` entries are kept so they report per-file failures instead of disappearing silently, and zero-inode `._*.eml` entries are kept without probing their header (so real mail is still converted by `convert_dir`, while MCP `convert_directory` reports them as per-file failures). Entries that vanish, become non-regular, or change/escape while probing are dropped without reopening.
- A `.eml` symlink inside the tree whose resolved target does not end in `.eml`, or an admitted path that encounters a symlink loop (`RuntimeError`) before conversion, is reported as a per-file failure (`success=False`) instead of aborting the rest of the directory (symlink loops already present during directory discovery are skipped).
- Deduplicates in-tree alias paths that resolve to the same source file. The retained path is the file's own path when it is among the candidates, otherwise the alias path that sorts first, so it does not depend on directory listing order or Python version.
- Does not follow symlinked directories. Skips unreadable directories; a directory whose listing fails partway keeps the entries read before the failure.
- Returns one `ConvertResult` per file.
- In directory mode with `output` set, source-relative subdirectories are mirrored under output root.
- `output` is always a directory, even when a component ends in `.md`; output subdirectories are created only when a file is written, so `dry_run=True` creates nothing.

### `convert_to_bundle(path, *, bundle_root, options=None, source_handling="move") -> BundleResult`

Converts one `.eml` file into a self-contained bundle directory.

Rules:

- `path` must have `.eml` suffix.
- Bundle directories are created under `<bundle_root>/<source-stem>` with collision-safe numeric suffixes when needed.
- `message.md` is always the bundle markdown filename.
- Retained extracted attachments and calendar files are written under `attachments/` when present. Inline signature/tracking assets stripped from the rendered output, or inline CID assets no longer referenced by the retained output, are omitted.
- Attachment filenames are normalized to safe basenames before writing; directory segments from MIME-provided names are stripped.
- A named attachment with an empty payload is written as a zero-byte file. A metadata-only part with no payload creates no file. A text attachment whose declared charset cannot encode it (unknown, non-text, `idna`, `undefined`) is written as UTF-8.
- An embedded `message/rfc822` part (e.g. Outlook/Apple Mail "Forward as Attachment") is recorded as an attachment with content type `message/rfc822`; its filename is the part's own filename if present, else the embedded message's slugified `Subject` plus `.eml`, else `forwarded-message.eml`. Parts with `Content-Transfer-Encoding: base64` or `quoted-printable` are decoded first, so the attachment payload is the original embedded-message bytes rather than a double-encoded copy; otherwise the part is re-serialized as-is. That payload is written under `attachments/` like any other attachment. Body text (plain and HTML) is collected only from the top-level entity, so the embedded message never replaces or leaks into the outer body; this also applies to `multipart/digest` containers.
- When retained attachments are written, markdown front matter includes relative `attachment_files` entries such as `attachments/logo.png`.
- The source is opened once without blocking and must be a regular file; a FIFO, device or directory named `.eml` returns a failed `BundleResult` at once.
- `source_handling="move"` moves the original `.eml` into the bundle root.
- `source_handling="copy"` writes the bytes that were parsed into the bundle root and leaves the source in place. The copy keeps the access and modification times, permission bits, platform file flags and supported Linux extended attributes (including access ACLs) from that descriptor, skipping Linux extended attributes that exceed the destination filesystem's attribute-size limit (`E2BIG`, `ERANGE`) while still surfacing `ENOSPC`. Because bundle `copy` writes the parsed bytes rather than delegating to Windows `CopyFile2`, Windows NTFS alternate data streams (such as `Zone.Identifier`) are not copied.
- `source_handling="delete"` removes the source after successful bundle creation and leaves no `.eml` artifact in the bundle.
- Before a move or deletion, the converter checks the source identity as for `delete_eml`. If the check fails, it removes the bundle and reports failure. A writer can still replace the source after the check, including during a cross-volume move. Use `source_handling="copy"` when writers can change the source name concurrently.
- `source_handling` is the only retained-source control for this API; `ConvertOptions.delete_eml` does not change bundle behavior.
- In `dry_run=True`, planned bundle paths are returned but no bundle directory, attachments, markdown, or source moves/copies/deletes are performed.
- If bundle creation fails after filesystem work has started, any partial bundle directory is removed.
- If the source file is missing at conversion time, conversion returns a failed `BundleResult` instead of raising.

### Streaming MBOX conversion

`dead_letter.core.mbox_import.convert_mbox()` returns a lazy iterator; consume
it under `contextlib.closing`, without collecting the archive in a list. See
the [Takeout contract](gmail-takeout.md) for source preservation, framing,
bundle output and reports, and [workers](mbox-workers.md) for process limits.

**0.4.10 and later:** non-resumed flat imports and the lower-level `iter_mbox()`
accept `cancel_requested`, a thread-safe zero-argument callback such as
`threading.Event.is_set`. A true result raises
`dead_letter.core.mbox.MboxCancelled`, rather than yielding a failed message.
Framing checks between bounded reads and writes, including oversized-record
drains. Timed workers poll at most every 100 ms, then kill and reap the direct
worker before raising. Once final artifact publication begins, it finishes
and its result is yielded before the next cancellation check, so callers can
account for completed output. Already yielded results remain valid.

The callback cannot preempt an in-process MIME parser or a blocked filesystem
call; use timed workers for cancellable parsing. In 0.4.10 and earlier, combining the
callback with `resume=True` is rejected; from 0.4.11 it is accepted and
[resume](mbox-resume.md#cancellation-and-compressed-input-0411) retries the
record in progress on the next run. From 0.4.11, `convert_mbox_archive()` also accepts
`cancel_requested` for staging and conversion and an optional
`staging_check(path, bytes_written)` callback, called before each 64 KiB copy
chunk and at the end. The callback owns staging free-space policy when supplied;
without it, the existing declared-member-size check applies. Omitting
the callback preserves existing behavior, including the MCP tool's separate
cancellation limitations.

### `ConvertOptions`

`options` uses this fixed field set:

- `strip_signatures` — in each message section, removes the signature delimiter (a line containing only `--`, with or without trailing spaces) and everything after it. A delimiter written as `\--` also matches, because html-to-markdown 3.17 and later escape it that way.
- `strip_disclaimers`
- `strip_quoted_headers`
- `strip_signature_images`
- `strip_tracking_pixels`
- `strip_hidden_text` — default `true` (keyword-only on `ConvertOptions` to preserve positional compatibility). Prompt-injection defence: before sanitization, removes HTML text hidden via inline CSS or attributes (`display:none`, the `hidden` attribute, `mso-hide:all`, `opacity:0`, `visibility:hidden|collapse`, zero `font-size`, zero-size `overflow:hidden` clip boxes, positioned `clip: rect(0,0,0,0)` / `clip-path: inset(>=50%)`, clipped or nowrap large negative `text-indent`, transparent text colour, and text colour matching an explicitly declared background). Visible descendants that explicitly override the hiding (for example `visibility:visible`, a positive `font-size`, or a contrasting `color`) are preserved, and a background is never assumed when none is declared. Unicode Tag characters U+E0000–U+E007F are removed from HTML and plain-text bodies (and from `stripped_images[].reference` in diagnostics), re-sanitizing HTML whenever stripping mutates it. Diagnostics report only a count and reason labels (`stripped_hidden_text`), never the stripped text.
- `embed_inline_images`
- `include_all_headers`
- `include_raw_html`
- `no_calendar_summary` — omits the front matter `calendar` summaries of `text/calendar` parts; their payloads are then not decoded. Calendar parts stay listed (and written in bundles) as attachments either way. With summaries enabled, a part larger than 2 MiB (2,097,152 decoded bytes) is not parsed or summarized, and diagnostics add a `calendar_summary_skipped` warning.
- `allow_fallback_on_html_error`
- `allow_html_repair_on_panic`
- `delete_eml`
- `dry_run`
- `thread_mode` — `"latest"` (default) or `"structured"`. Structured mode appends per-message sections for prior replies and forwarded messages. Gmail HTML forwards and unquoted plain-text forward separators are kept in latest mode too; see the forwarded-message rules below for the exceptions.
- `thread_order` — `"oldest-first"` (default) or `"latest-first"`. Only meaningful when `thread_mode` is `"structured"`.
- `report`

### Thread history

When `thread_mode="structured"`, the renderer appends per-message sections after the latest message. Each section uses a header ladder rooted in the parsed sender (`## From {sender}` plus optional date / subject). Sections whose attribution line could not be parsed render as `## Earlier message`; threads that the parser could not split at all render as a single `## Earlier in thread` section. Front matter gains a `thread_messages: N` key when N > 0, counting forward and reply sections. A reply section that would hold only an Outlook `-----Original Message-----` separator line (which mail-parser-reply splits off ahead of the From/Sent block it introduces) is omitted and not counted.

The shared attribution parser limits regex input to 1,000 Python characters,
including line breaks. For longer text, it considers only complete leading
lines within that budget; it never turns a truncated physical line into an
apparent attribution. A short single-line, wrapped Gmail or multiline Outlook
header can still be recognized before a large body. An over-budget or
unrecognized candidate keeps its text through the existing fallback, and match
offsets still refer to the original input. This bounds attribution regex work;
it does not impose a deadline on the rest of email parsing or conversion.

HTML sanitization preserves paragraph boundaries in stripped block elements,
including `center`, `details` and `summary`, before classification. History
extraction adds a line break between adjacent inline content, looking through
inline ancestors. Inside `pre`, it inserts a text newline only when neither
adjacent edge already has a newline or is blank. Unwrapping current-body quote
containers preserves each exposed paragraph edge; existing block and break
boundaries remain intact.

Before Markdown rendering, nesting is capped at 512 element levels by iterative
unwrapping, preserving text and block boundaries. Nested blockquotes are capped
separately at 64 levels to bound the size of Markdown quote prefixes. Any
flattening adds a `html_depth_flattened` diagnostics warning because formatting
beyond the nesting limit is reduced. If the renderer still reports skipped content, conversion uses
block-separated text instead of the incomplete Markdown and adds a diagnostics
warning: `html_depth_limit` for a traversal-depth limit, or `html_content_skipped`
for truncated input. This applies to current content and rendered history zones.

Plain-text Outlook history splits before mail-parser-reply, including English.
Each separator plus contiguous sender and sent/date header block starts a
history slice; the separator is consumed. Each slice uses the reply parser
for further message splits, or stays one raw QUOTED zone when parsing is skipped.
Structural splitting requires separator and header lines at column 0;
indented examples stay body. Supported
labels are English, German, French, Spanish (`Enviado el` included), Dutch,
Italian desktop, Japanese and Simplified Chinese (`发件人`, `发送时间`, `收件人`, `主题`, `抄送`), with ASCII/full-width colons and an optional
space, tab or NBSP before the colon. Dashed separators include `Original Message`,
`Ursprüngliche Nachricht`, `Message d'origine`/`Message d’origine`,
`Mensaje original` and `Oorspronkelijk bericht`; underscore separators work
across these locales. Traditional Chinese history labels and other localized dashed
separators remain unconfirmed. A message containing only Outlook history uses
the existing quote-only fallback in both modes, without separate thread headings.

Plain-text calls budget consecutive Unicode whitespace (`\s`) runs in the
indentation-protected input: for runs longer than 64 Python characters, sum the
squared lengths and skip mail-parser-reply when the total exceeds 1,048,576.
One budget covers a message: the latest message spends it first, then each
Outlook history slice; a slice that would exceed what remains stays one raw
QUOTED zone. Sentinels break runs across indented lines; ordinary short spacing
and long prose/token lines still parse. The no-split fallback keeps all text. If the
budget is exceeded before `On … wrote:`, that reply boundary can be missed and
an enclosed forward can remain current forwarded content instead of history.
Other dependency slow paths remain for separate follow-up, including long
`On ` lines and HTML Outlook `<pre>` blank lines; this is not a conversion deadline.

Forwarded messages are content, not reply history:

- **Gmail HTML.** Wrappers are classified on the unchanged tree before extraction. The first non-empty line is read through inline formatting and empty elements, ending at a `<br>` or block boundary; Unicode format characters and soft hyphens count as whitespace. A recognized forward separator takes precedence, including separators in descendant elements (gogcli). Inside `div.gmail_attr` only, a dashed label with non-empty text (not only dashes and spaces) between two or more dashes on each side is also a separator, independent of its wording; the localized separator list still governs bare HTML text and plain text. Otherwise, a `div.gmail_quote` with a direct-child blockquote identifies reply history: **its first direct-child blockquote and at most one immediately preceding attribution unit** move to history. Second and later direct-child blockquotes that are not themselves recognized wrappers also move to history, without an attribution unit; talon, quotequail and Proton all treat them as quoted. Text before the unit, between the blockquotes and after them stays authored. Prefer the last non-empty direct `div.gmail_attr` as a whole unit; otherwise take the last non-empty adjacent line of this wrapper's direct content (a line that is direct content of the wrapper, or the last line of one non-wrapper block that is a direct child; that block moves whole only when the line is also its first line). Attribution lines longer than 1000 characters are never recognized. The unit covers only sibling nodes that hold no other line and no planned history, so an inline element that spans several lines, or a block that already holds planned quotes, leaves the attribution in the body. A bare-line unit must be recognized by the attribution parser after whitespace collapse; the parser is called only for text ending in `:` or `：`. A preceding dashed label joins the attribution unit only when its wording is one of the dashed Outlook separators listed under plain-text Outlook history (`Original Message` and its localized forms). The label may be a line in the same parent or its own block-level sibling (Proton's div-per-line layout); only `<br>` elements, whitespace or blocks holding nothing else may separate it from the attribution. Any other dashed line, such as `----- see below -----`, stays authored. A nested wrapper owns its own lines; an ancestor cannot take them. A bare `blockquote.gmail_quote` is structural reply evidence itself, and takes at most one attribution unit from its parent's direct content by the same rule. Without structural evidence, the first line must be a recognized attribution, or be inside `gmail_attr` and end in `:` or `：`; if a `gmail_attr` first line is neither a separator nor attribution-shaped, its own first two collected lines are joined with a space and checked against the attribution parser, so a `<br>` before `wrote:` does not hide it. No-signal **div** wrappers are unwrapped as current body, including a long wrapper below `Thanks!`; `gmail_quote_container` alone is not a quote wrapper. Siblings are classified independently. Wrappers inside reply history stay in that history. Inside a forward, nested forwards split out and reply quotes stay with their forward; transparent containers sharing one separator produce one section. Attribution history moves as HTML, preserving links and original characters; authored content outside that unit stays in the body. A message that is only reply history keeps its quoted provenance and is rendered through the existing quote-only fallback. Forward collection is capped at 64 sections. Forwards past the cap stay in the body with their own text (or in their enclosing forward); reply, Outlook, and Front history inside or after uncollected forwards is still extracted, unless the uncollected forward sits inside a collected one, whose section keeps it. Body is rendered before sections, so excess sibling forwards can appear before the first 64 sections, with no content lost.
- **Yahoo HTML.** The same rules apply to `div` and `blockquote` wrappers with any class token containing `yahoo_quoted`, or an ID starting with `yahoo_quoted_`. A wrapper around current body is retained; reply and forward wrappers require the evidence above.
- **Proton HTML.** The same rules apply to `protonmail_quote` wrappers. A forward separator takes precedence over Proton's direct-child blockquote. A body container can hold a note followed by a separate nested forward.
- **OWA-prefixed HTML.** Any run of leading `x_` prefixes is ignored on wrapper and `gmail_attr` class tokens (`x_x_gmail_quote`, for example) and on the Outlook `divRplyFwdMsg` id (`x_divRplyFwdMsg`, `x_x_divRplyFwdMsg`), in classification and in quote-pattern detection. A prefixed wrapper or id inside history that is already being extracted, such as an Outlook boundary or a reply blockquote, remains part of that history. Front boundaries keep their existing handling.
- **Plain text.** A forward starts at an unindented separator line: Gmail's `---------- Forwarded message ---------` (any run of 2+ dashes), Thunderbird/Yahoo `-------- Forwarded Message --------` and its localized labels, or Apple Mail `Begin forwarded message:` and its localized forms (including Japanese `転送されたメッセージ:`, Simplified Chinese `下面是被转发的邮件`, Traditional Chinese `開始轉寄郵件`, and Korean `전달된 메시지 시작`); Apple markers accept ASCII or full-width colons. The next non-blank line must look like a header (`From:`, `Von:`, `De :`, `发件人：`, …: a label, an optional space or no-break space, then an ASCII or full-width colon), and the first separator must not sit inside reply history; otherwise the text keeps its reply handling. A separator is inside reply history when an Outlook separator line (underscores or one of the dashed separators above) followed by a From + Sent/Date header block appears anywhere before it (Outlook history is unquoted, so everything after that block is history), or when the last line before it that is neither blank nor `>`-quoted is a reply attribution that mail-parser-reply recognizes (`On … wrote:`, including one wrapped across lines; only checked when that line ends in `:` or `：`). A `>` line, a `… wrote:`-like line, or a bare `From:`/`Sent:` pair in the forwarder's own note, followed by ordinary text, does not make the separator reply history. The separators live in one list in `dead_letter/core/forwarding.py`, drawn from Gmail samples, Thunderbird l10n sources, and the MIT-licensed crisp-oss/email-forward-parser fixtures.
- **`thread_mode="latest"`** keeps Gmail, Yahoo and Proton HTML forwards and unquoted plain-text forwards (Gmail, Thunderbird, Yahoo, Apple Mail separators) inline: separator line, forwarded header lines, then the forwarded body. Body text that sits after or between top-level HTML forwards is emitted before the forwards; no content is lost. Reply quotes are still dropped, including a reply quote that contains a forward. A text/plain forward inside `>` quoting (Apple Mail's plain-text layout) is kept when its separator opens a quote block that no attribution line (a line ending in `:`) or quoted line directly precedes, with one `>` level removed from the separator and the forwarded text; a quoted separator under `On … wrote:` stays reply history and is dropped. HTML-derived `>`-quoted forwards (Apple Mail HTML) keep their previous latest-mode output. Signature and disclaimer stripping run separately on the text between forward separators, `>`-quoted or not, whose next non-blank line is a header line, so a `-- ` line in one forward removes only the rest of that forward, never a later one. Only that header check applies there, not the reply-history rules: a separator right after a signature line ending in `:` (`Contact:`) still starts a new part. Wrappers with no reply or forward evidence stay in the body in both modes. Latest-mode output for Thunderbird and Apple Mail HTML forwards and for plain-text forwards that meet the rule above is unchanged. An English separator that appears after reply history or without a following header line is now left to reply handling.
- **`thread_mode="structured"`** uses the same HTML wrapper classifications as latest mode and renders one section per forward, before any reply sections, in document order (outermost first for nested forwards). The separator line is dropped. When a `From:` header parses, the section heading is `## Forwarded from {sender}` with the same optional date / subject ladder, for HTML-derived text, Markdown emphasis pairs that wrap a value (`**Dave**`, `__Budget__`) unwrapped in the sender and subject and doubled angle brackets removed from the sender; plain-text values keep literal `**` and `__`; the first From, Date and Subject lines of the top header block (labels in English and the localized forms listed below, with an ASCII or full-width colon and an optional space or no-break space before it) (up to the first blank line; in Apple Mail's bold-label layout, up to the first line that is not a bold-label header) move into the heading, while `To`, `Cc`, other header lines and the body stay in the section. Otherwise the heading is `## Forwarded message`. `thread_order` reorders reply sections only. A `>`-quoted separator (Apple Mail plain text) counts as a forward only when no attribution line (a line ending in `:`) or quoted line directly precedes it, and in latest mode only for text/plain bodies. A forward nested one `>` level deeper inside a quoted forward gets its own section once the outer level is removed, up to 64 plain-text forward sections. Each nested search reads the whole body of the enclosing forward, so the characters searched across those searches are capped at four times the length of the body text or 1,000,000 characters, whichever is larger (ordinary chains split fully; only very large deeply nested bodies reach the budget); the search stops at the first forward that would pass that budget. Past either limit, the remaining nested forwards stay in the enclosing section, unchanged and in order, and no content is lost. Zone content, and so the analysis snapshot, keeps the full forwarded header block.
- **Forwarded-header labels.** One label table in `dead_letter/core/forwarding.py` maps labels to fields. From: `From`, `De`, `Von`, `Da`, `Mittente`, `Van`, `差出人`, `送信者`, `送信元`, `发件人`, `寄件人`, `寄件者`, `從`. Date: `Date`, `Sent`, `Envoyé`, `Datum`, `Gesendet`, `Fecha`, `Enviado`, `Enviado el`, `Data`, `Inviato`, `Verzonden`, `送信日時`, `日時`, `日付`, `发送时间`, `日期`, `寄件日期`. Subject: `Subject`, `Objet`, `Sujet`, `Betreff`, `Asunto`, `Oggetto`, `Assunto`, `Onderwerp`, `件名`, `主题`, `標題`, `主旨`. To, Cc, Bcc and Reply-To labels (`À`, `Pour`, `An`, `Para`, `A`, `Aan`, `宛先`, `送信先`, `收件人`, `到`, `收件者`, `至`, `Copie à`, `Kopie`, `Kopie (CC)`, `抄送`, `副本`, `참조`, `回复给`, `回覆給`, `密送`, `密件副本`) continue the block and stay in the section. Short labels such as `A`, `An`, `Da`, `De` and `至` require a complete label and colon and are only read in the header block right after a forward separator. Sources: crisp-oss/email-forward-parser per-locale fixtures (Gmail, Apple Mail, Thunderbird, Yahoo, New Outlook), Thunderbird l10n `mime.properties`, Proton WebClients locale files, mail-parser-reply Outlook label sets, Microsoft's Exchange `MessageHeaders.xml` (Outlook/OWA labels, via an unofficial mirror; the erroneous Italian OWA `Inizio`/`Fine` row is excluded), a 2024 Gmail zh-CN forward (`发件人：`) and a 2019 Apple Mail ja forward (`転送されたメッセージ:`). Existing `送信者`, `日時`, `到` and `Pour` also cover Thunderbird/ReplyWithHeader output; they are not evidence for Outlook history. Gmail ja labels have no sample. Apple Mail zh marker and header labels, and the Korean marker, come from the current macOS MailCore string table; no raw Chinese capture is available.
- **Outlook HTML.** A top-level `divRplyFwdMsg` boundary takes the rest of the document in order. A boundary nested inside a recognized wrapper (`gmail_quote`, `protonmail_quote`, `yahoo_quoted`) takes only the content from the boundary to the end of the nearest enclosing wrapper, keeping the intervening wrapper markup and no `<body>` markup. Content after that wrapper stays authored and is still classified. This follows talon's sibling-scoped Microsoft split and Proton's rule that an Outlook header inside another quote belongs to that quote. `message/rfc822` attachments are handled as before.
- **Known limits, no confirmed real-client shape (#241).** An Outlook `-----Original Message-----` line followed by `From:`/`Sent:` lines inside a Gmail wrapper is not reply evidence; only the wrapper's first line is classified. A wrapper is classified by its first non-empty line even when that line belongs to a nested wrapper; ownership is enforced only during extraction.

### `ConvertResult`

```text
source: Path
output: Path | None
subject: str
sender: str
date: str | None
attachments: list[str]
success: bool
error: str | None
dry_run: bool
error_code: str | None
plain_text_fallback_available: bool | None
html_repair_available: bool | None
```

### `BundleResult`

```text
source: Path
bundle: Path | None
markdown: Path | None
source_artifact: Path | None
attachments: list[Path]
success: bool
error: str | None
dry_run: bool
error_code: str | None
plain_text_fallback_available: bool | None
html_repair_available: bool | None
```

Notes:

- `ConvertResult.attachments` and `BundleResult.attachments` reflect retained attachment output after conversion-time stripping; stripped or unreferenced inline signature/tracking assets are omitted.
- On success, `bundle` points to the bundle directory and `markdown` points to `bundle/message.md`.
- On success with `source_handling in {"move", "copy"}`, `source_artifact` points to the retained `.eml` inside the bundle.
- On success with `source_handling="delete"`, `source_artifact=None`.
- On failure, `bundle=None`, `markdown=None`, `source_artifact=None`, and `attachments=[]`.
- In dry-run mode, planned bundle paths are still returned, but no files are written.

## Backend API (`dead_letter.backend`)

### Status Enum

`queued | running | succeeded | completed_with_errors | failed | cancelled`

### Error Envelope

Non-2xx API responses use:

```json
{
  "errors": [
    {"path":"string|null","code":"string","message":"string","stage":"validation|backend|core"}
  ]
}
```

### Local API Session and CSRF

#### `GET /api/session`

Returns the per-process CSRF token required by mutating local UI requests.

Response (`200`):

```json
{
  "csrf_token": "string"
}
```

Rules:

- The token is generated once per `create_app()` process and changes after the local server restarts.
- All `/api/*` requests, including `GET /api/session`, require a trusted loopback `Host` (`localhost`, `127.0.0.1`, or `::1`).
- Untrusted `Host` failures use the standard error envelope with `code="host_validation_failed"`.
- `GET`, `HEAD`, and `OPTIONS` `/api/*` requests are not gated by CSRF.
- Every non-safe `/api/*` request (`POST`, `PUT`, `DELETE`, etc.) must include `X-Dead-Letter-CSRF: <csrf_token>`.
- Browser requests with `Sec-Fetch-Site: cross-site` are rejected with `403`.
- Requests with an `Origin` header that does not match the request origin are rejected with `403`.
- CSRF failures use the standard error envelope with `code="csrf_validation_failed"`.
- A response sent before the request body was read to the end (Host/CSRF rejections, body-limit `413`s, MBOX upload rejections) carries `Connection: close`, so the client stops sending and the server never drains the unread bytes.
- No CORS support is provided; the same-origin local UI is the only browser client. Script clients must call `/api/session` and include the CSRF header before using mutating endpoints.

#### `GET /api/about` (0.4.11)

Returns the running package version for the local UI's project footer.

Response (`200`):

```json
{
  "version": "string"
}
```

Rules:

- `version` is `dead_letter.__version__` of the process serving the API.
- The route is read-only, takes no parameters, and follows the same trusted loopback `Host` rule as every other `/api/*` route.

### Workflow Settings

#### `GET /api/settings`

Returns the saved Inbox/Cabinet workflow folders.

Response (`200`):

```json
{
  "configured": false,
  "inbox_path": null,
  "cabinet_path": null
}
```

Rules:

- First run returns `configured=false` with null folder paths.
- If the persisted settings file is malformed, the backend treats settings as unconfigured and returns the same `configured=false` shape.
- Once configured, `inbox_path` and `cabinet_path` are resolved absolute paths.
- `POST /api/jobs`, `POST /api/import`, `POST /api/import-batch`, and `POST /api/watch` return `409` until workflow folders have been saved.
- Settings are persisted to a platform-specific local config file:
  - macOS: `~/Library/Application Support/dead-letter/settings.json`
  - Windows: `~/AppData/Roaming/dead-letter/settings.json`
  - Linux/other Unix: `~/.config/dead-letter/settings.json`

#### `PUT /api/settings`

Persists workflow folders.

Request:

```json
{
  "inbox_path": "string",
  "cabinet_path": "string"
}
```

Response (`200`):

```json
{
  "configured": true,
  "inbox_path": "absolute Inbox path string",
  "cabinet_path": "absolute Cabinet path string"
}
```

Rules:

- Inbox and Cabinet must resolve to separate directories.
- Cabinet cannot equal Inbox or be nested inside it.
- Inbox cannot be nested inside Cabinet.
- Missing directories are created on save.
- Settings are persisted to the platform-specific dead-letter settings file.

### `POST /api/jobs`

Creates a conversion job.

Request:

```json
{
  "mode": "file|directory",
  "input_path": "string",
  "options": {
    "strip_signatures": "bool",
    "strip_disclaimers": "bool",
    "strip_quoted_headers": "bool",
    "strip_signature_images": "bool",
    "strip_tracking_pixels": "bool",
    "strip_hidden_text": "bool (default true)",
    "embed_inline_images": "bool",
    "include_all_headers": "bool",
    "include_raw_html": "bool",
    "no_calendar_summary": "bool",
    "allow_fallback_on_html_error": "bool",
    "allow_html_repair_on_panic": "bool",
    "delete_eml": "bool",
    "dry_run": "bool",
    "report": "bool",
    "thread_mode": "string  // 'latest' (default) or 'structured'",
    "thread_order": "string  // 'oldest-first' (default) or 'latest-first', only meaningful when thread_mode='structured'"
  }
}
```

Success response (`202`):

```json
{
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null"
  }
}
```

Error responses:

- `400` for schema validation and semantic validation failures.
- `409` when workflow settings are not configured.
- `500` for unexpected backend failures.

Output placement is server-owned:

- All backend jobs write Cabinet bundles under the configured Cabinet root.
- Single-file create responses include an expected `bundle_path` derived from the source stem.
- Directory jobs report `bundle_path=null` because multiple bundles may be written.
- Terminal status responses update `bundle_path` to the actual resolved bundle directory for successful single-file jobs.
- Cabinet sources are rejected as job input.
- Successful file jobs move the source `.eml` into the Cabinet bundle by default.
- `delete_eml=true` changes successful file handling to delete the source instead of retaining a `.eml` artifact in Cabinet.
- Failed file jobs leave the source at its original path.

### `POST /api/mbox/jobs` (0.4.10)

Starts an explicit local-path archive import. Configure Inbox/Cabinet first,
then use the same loopback Host, same-origin and CSRF protections as other
mutating API routes.

```json
{
  "input_path": "Downloads/Takeout/Mail/All mail.mbox",
  "options": {"thread_mode": "structured", "timeout_seconds": 30}
}
```

Admission and output rules:

- `input_path` is relative to the server's filesystem-browser root (the OS
  user's home directory by default). It selects one regular `.mbox` file or,
  from 0.4.11, a `.zip`, `.tgz` or `.tar.gz` archive (case-insensitive).
  Absolute paths, root escapes, symlinks escaping the root, Cabinet sources
  and directories are rejected.
  The file must already be present on the server; this endpoint is not an upload.
  To send an archive from the browser, use
  [`POST /api/mbox/uploads`](#post-apimboxuploads-0411).
- Archives larger than 16 GiB are rejected before staging; for compressed
  input this is the container file size. The admitted
  device/inode, size and modification/change timestamps are rechecked before
  work and at message boundaries, with the core reader's own handle checks.
  These are best-effort mutation checks, not a filesystem snapshot; use an
  immutable export. A detected source change fails the job even if cancellation
  was also requested.
- Queued and running MBOX jobs share one slot by default, reserved before
  output or temporary work begins. `JobManager(max_mbox_jobs=...)` can change
  that server-side limit. EML worker concurrency is a separate setting.
- Every job owns a new `<Cabinet>/mbox-<job-id>/` directory. Source bytes are
  always preserved; each completed message becomes a bundle with Markdown,
  retained attachments and `source.eml`. The create response uses the usual
  `id`/`status` fields and adds `output_location.job_path`; `bundle_path` is null.
  Completed bundles survive cancellation and later failures. From 0.4.11
  the job also writes the core resume journal and a job descriptor
  there, so a stopped job can continue in the same folder
  ([MBOX job resume](#mbox-job-resume-0411)).
- Options accept the conversion flags `strip_signatures`, `strip_disclaimers`,
  `strip_quoted_headers`, `strip_signature_images`, `strip_tracking_pixels`, `strip_hidden_text`,
  `embed_inline_images`, `include_all_headers`, `include_raw_html`,
  `no_calendar_summary`, `allow_fallback_on_html_error`,
  `allow_html_repair_on_panic`, `thread_mode` and `thread_order`, with their
  existing defaults. `timeout_seconds` is a finite JSON number in `(0, 300]`,
  default 30. From 0.4.11 the route also accepts optional `member`: the exact
  `.mbox` member name, as with CLI `--mbox-member`. Web member names are
  limited to 1024 characters and cannot contain NUL or control characters;
  violations return `422` on both the job and upload routes. One eligible member
  is selected automatically; several members without a selection fail before
  conversion with `mbox_archive_multiple_mbox`. Other archive errors retain
  their core `mbox_archive_*` codes. `member` on a flat `.mbox` returns `422`.
  Unknown request/option fields are rejected, including `delete_eml`,
  `dry_run`, `report`, `output`, `source_handling` and `resume`.
- Compressed jobs (0.4.11) use the core archive importer and default
  `ArchiveLimits`. They stage one member in a private, job-owned directory
  under `<Inbox>/mbox-uploads/`, separate from the selected source and Cabinet
  output. Admission creates this parent folder (and the Inbox if needed) when
  missing and checks that it is a real folder inside the Inbox before reserving
  a slot or creating Cabinet job output. An unsafe parent returns a clear
  `403 invalid_request` naming `mbox-uploads`. Private job staging is created
  only when the worker starts and removed before completion, failure or
  cancellation becomes terminal. Tasks cancelled before their first step create
  no private staging directory. Only job-owned temporary data is removed; the source archive is always kept.
- Jobs enforce a 1 GiB **free-space reserve**, not a total byte quota
  (0.4.11). Cabinet free space is checked before conversion and after each
  message result. Compressed jobs also check staging-volume free space before
  staging and at least every 64 MiB written. A low reading or inability to
  measure free space stops the job with fatal `mbox_disk_reserve`. Completed
  bundles and a partial report are kept, and staging is removed. Cancellation
  takes precedence only if it was requested before the reserve failure was
  detected. A later cancel, including during report publication, leaves the
  reserve failure as `failed`. Report errors always take precedence over
  cancellation, including after a reserve stop. Concurrent disk use and writes
  within a message/check interval can still exhaust storage; space is not reserved
  from other processes.
- The runner uses timed, sequential message workers, default `preserve`
  quoting, a 64 MiB stored-message cap and a 1 MiB physical-line cap. It does
  not pre-scan for a message count. Retained job state contains counters and
  at most 20 errors, with path/code/message lengths capped at 512/64/512
  characters. A terminal fatal reason remains in that sample even after many
  recoverable errors; `failures_omitted` counts errors outside the sample.

Success is `202`. Admission failures use `400` for invalid input/options,
`403` for path confinement failures, `409` for missing settings or occupied
archive slots (`mbox_busy`), and `413` for an oversized archive
(`mbox_too_large`). A flat-input `member`, an overlong member name or a member
containing control characters returns `422`; other schema failures remain `400`.
Validation and busy failures create no job output.

Poll the existing `GET /api/jobs/{id}` route. MBOX snapshots have `kind="mbox"`,
`diagnostics=null`, no retry actions, and an additive `mbox` object:

```json
{
  "source_path": "/home/user/Downloads/Takeout/Mail/All mail.mbox",
  "records_total": null,
  "records_processed": 12,
  "bytes_total": 1048576,
  "bytes_processed": 524288,
  "failures_omitted": 0,
  "phase": "converting"
}
```

Phases are `queued`, `converting`, `publishing` and `finished`. For compressed
input, `bytes_total` initially reports the container size, then switches to
the decompressed member size at the first message result. Member offsets and
hashes refer to decompressed bytes. Byte progress is
the last processed record's end offset, not a live read counter or a count of
successful messages. It can stay still while a message is framed/converted,
and reach the archive size before report publication finishes. Use `mbox` for
archive progress; legacy EML `progress.total` remains zero. `summary` counts
actual written/skipped results and errors, including archive-level failures.

Ordinary message failures, timeouts and generic worker crashes permit later
records and produce `completed_with_errors`. Archive-fatal results, source
changes, `mbox_publish_failed`, `mbox_storage_error`, `mbox_disk_reserve` and
report failures make the job `failed`. Error text does not include private exception tracebacks.
The [worker contract](mbox-workers.md#errors-and-reports) explains the reserved
storage-exhaustion outcome, including failure to write a receipt.

The runner spools report rows to disk and publishes
`<job_path>/.dead-letter-report.json`. A resumed run (0.4.11) publishes
the next free name, `.dead-letter-report-2.json` and so on, and never replaces
an earlier report. Its schema remains 1, with MBOX provenance,
`mbox_options` and terminal status. After the first compressed message result,
`archive` also includes the core container/member provenance and container size.
`archive.observed_summary` records the actual observed counts; `report.summary` counts committed report rows.
`archive.report_complete` means all observed outcomes were appended, not that
the whole source archive was imported. After an append failure, a completed
bundle may exist without a committed report row; the retained prefix report
has `report_complete=false`. A cancelled prefix can have `report_complete=true`.
If final report writing/rename fails, the job fails with `report_path=null`.
Report staging prevents an earlier success report from becoming canonical
while an accepted cancellation still requires a rewritten report.

`POST /api/jobs/{id}/cancel` returns `202` when accepted. The response
acknowledges the request; the job remains queued/running while the runner stops
the framer/worker, waits for direct-child termination and iterator cleanup, and
publishes the partial report before terminal `cancelled` is visible. A
fatal source/report error always takes precedence over cancellation. A cancel
requested before a disk-reserve failure was detected takes precedence over
that reserve stop; a later cancel does not change its failed status. Report
finalization eventually seals cancellation; a request after that point returns `409`, even if the
terminal snapshot has not yet been installed. Graceful server shutdown stops
new archive admission, signals active jobs and waits for this same cleanup.

The UI's **Import a local MBOX archive** action opens this path/timeout form
and displays byte progress, processed messages, cancellation state, retained
output and omitted errors. Its EML drag-and-drop/upload flow remains separate.
Archive jobs use the existing bounded, in-memory history and have no automatic
retry. From 0.4.11 a stopped job offers **Resume import**, and the idle
and done panels list stopped imports from the Cabinet, including ones from an
earlier server process ([MBOX job resume](#mbox-job-resume-0411)). The free-space reserve is not a total
output/temp-disk byte quota or worker-memory cap: allow space for staging,
bundles and the disk-backed report. Cancellation/timeouts cannot bound
blocked OS I/O, and a hard process kill cannot guarantee a final report or cleanup.

<a id="post-apimboxuploads-unreleased"></a>

### `POST /api/mbox/uploads` (0.4.11)

Sends one `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive from the browser, stages
it under the Inbox and starts the same archive job as `POST /api/mbox/jobs`. Configure Inbox/Cabinet
first; the loopback Host, same-origin and CSRF rules apply. For an archive that
is already on the machine running dead-letter, the local-path route is faster
and needs no second copy.

The body is the raw archive bytes, not multipart form data:

```http
POST /api/mbox/uploads?options=%7B%22thread_mode%22%3A%22structured%22%7D
Content-Type: application/octet-stream
Content-Length: 1048576
X-Dead-Letter-Upload-Length: 1048576
X-Dead-Letter-Filename: All%20mail%20Including%20Spam%20and%20Trash.mbox
X-Dead-Letter-CSRF: <csrf_token>
```

- `Content-Length` is required and chunked bodies are refused.
  `X-Dead-Letter-Upload-Length` must repeat the same decimal byte count.
- `X-Dead-Letter-Filename` is the percent-encoded UTF-8 file name. The server
  keeps the part after the last `/` or `\`, requires a case-insensitive `.mbox`,
  `.zip`, `.tgz` or `.tar.gz` suffix, replaces `<>:"|?*` with `_`, drops leading
  dots and spaces, caps the stem at 200 UTF-8 bytes and uses `upload` for an empty stem. Invalid UTF-8
  and control characters are rejected.
- The optional `options` query parameter is one JSON object with the same
  fields, defaults and validation as `options` on `POST /api/mbox/jobs`.

Every check that does not need the body runs before the first body byte is
read, in this order. Each rejection uses the error envelope, reads no body and
closes the connection; a client that sent `Expect: 100-continue` never receives
`100 Continue`.

1. `409 invalid_request` (path `settings`): Inbox/Cabinet are not configured.
2. `411 mbox_upload_length_required`: no `Content-Length`, or a
   `Transfer-Encoding` header.
3. `400 mbox_upload_length_mismatch`: the declared length is missing, either
   length header is not a decimal byte count of at most 20 digits, or the
   declared length differs from `Content-Length`. Longer headers are refused
   before they are converted to a number. A `Content-Length` whose value is
   above 16 GiB + 1 MiB gets the body-limit backstop's plain `413` instead
   (see [HTTP Status Mapping](#http-status-mapping)).
4. `413 mbox_too_large`: the declared length is above 16 GiB.
5. `400 invalid_request`: the file name or `options` is invalid. A `member`
   option for a flat `.mbox`, a member longer than 1024 characters, or a member
   containing NUL/control characters returns `422 invalid_request`.
6. `415 mbox_upload_unsupported_media_type`: the content type is not
   `application/octet-stream`.
7. `409 mbox_busy`: the archive slot is occupied. The upload reserves the same
   single slot as `POST /api/mbox/jobs` before it reads the body, and the
   accepted job keeps it, so a path import cannot start while bytes arrive.
8. `403 invalid_request` (path `mbox-uploads`): `<Inbox>/mbox-uploads` is a
   symlink, is not a folder, or resolves outside the Inbox. The server creates
   the folder when it is missing and stages only under the checked path.
   For compressed input, this folder check runs before the slot check in step 7.
9. `507 mbox_upload_insufficient_storage`: the staging folder's free space,
   less the declared length, is below 1 GiB. The 1 GiB margin leaves room for
   the job's report spool and first bundles and for the host itself. Free space
   cannot be reserved, so this is a check, not a quota.

The body is written to `<Inbox>/mbox-uploads/.upload-<random>.part`, created
exclusively, in writes of about 1 MiB off the event loop. The server counts the
bytes it actually receives:

- more than the declared length: `413 mbox_upload_too_long`;
- fewer, because the body ended or the client disconnected:
  `400 mbox_upload_incomplete`;
- no data for 60 seconds: `408 mbox_upload_timeout`;
- free space rechecked every 256 MiB against the bytes still to come (and again
  before and during a fallback copy, which transiently needs roughly twice the
  archive size), and `ENOSPC`/`EDQUOT` while creating the staging folder or
  `.part` file, writing, flushing or publishing: `507 mbox_upload_insufficient_storage`
  (a verified partial copy created in `mbox-uploads/` is removed on space
  exhaustion so the disk is not left full; `message` names a retained artifact
  only if cleanup could not remove it, and never names another writer's
  replacement file as a partial);
- staging filesystem reporting inode `0` (cannot verify archive identity):
  rejected before streaming the body with `500 backend_error`;
- uncertain fallback-copy publication failure or mid-copy destination swap:
  `500 backend_error` (naming any retained partial path in `message`);
- any other staging failure: `500 backend_error`.

After the last byte the file is flushed to disk and published as `<stem><suffix>`,
or `<stem>-2<suffix>`, `<stem>-3<suffix>`, and so on when the name is taken
(capped at 10,000 attempts).
Compressed suffixes are preserved, including `.tar.gz` as a double suffix;
flat uploads retain the normalized `.mbox` suffix. Publication gives the name
to the complete `.part` file with a hard link (`os.link`) or, where hard links
are unavailable or refused (`EPERM`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`,
`EMLINK`, `EXDEV`, `EACCES` on POSIX, or any non-exists, non-space error on Windows), with
an atomic no-replace rename (`renameat2` `RENAME_NOREPLACE` on Linux,
`renamex_np` `RENAME_EXCL` on macOS, `rename` on Windows), so the final name
never holds a placeholder or partial archive and existing files are preserved.
Note that Samba SMB servers implement no-replace rename as an existence check
followed by a replacing rename, so two concurrent clients writing to the same
SMB share can still race. Where the filesystem supports neither hard links nor
no-replace rename (such as FAT or exFAT on macOS), the server claims the name
exclusively (`xb`), checks free space for the duplicate copy, copies and
`fsync`s the archive in a worker thread, verifies the destination inode still
matches before returning, and removes the `.part` file afterward; other
processes can see a partial file while the copy runs, and a crash during the
copy can leave a partial archive. If a fallback copy fails or is cancelled, the
server checks the claimed inode and renames an unchanged partial file aside to
a short hidden `.upload-partial-*.partial` name (re-checking the claimed inode
before removing that quarantined partial on `507`/space exhaustion, including
when overlapped by cancellation, and reporting any retained path on other
failures; if quarantine fails, the partial can remain at the original name). The `.part`
file is removed when created and not consumed by rename, and if job admission
fails or is cancelled after publication, the server checks the published device
and nonzero inode before removing the staged archive. As with `delete_eml` and
bundle `move`/`delete`, those identity checks and pathname operations are
separate calls, so a narrow check-then-act window remains against concurrent
local writers. Every failure releases the archive slot.

Success is `202` with the same body as `POST /api/mbox/jobs`. The job snapshot
has `origin="upload"`, and `mbox.source_path` is the staged archive. That
archive is the job's immutable source: it stays in `<Inbox>/mbox-uploads/`
after the job succeeds, fails or is cancelled, and is not deleted for you. The
Inbox watcher ignores it because it only picks up `.eml` files. Output follows
the local-path rules: a new `<Cabinet>/mbox-<job-id>/` of copy-only bundles,
each with its own `source.eml`. Compressed input uses separate, private
per-job member staging under the same upload area, with the cleanup and
1 GiB staging/Cabinet reserve rules described above.

Limits: an interrupted upload cannot be resumed and starts again from byte
zero. Once the upload has started its job, that job can be resumed like a
local-path job (0.4.11); resume reuses the kept copy in `mbox-uploads/` and
is refused if that copy was changed or removed. The upload's 507 check covers the
source copy only; the job then enforces its own staging and output reserve
with `mbox_disk_reserve`. Allow space for the decompressed member and bundles.
The reserve is not a total output/temp-disk byte quota. Browsers
can report an early rejection as a network error, because the server closes the
connection while the browser is still sending.

The app-wide request-body limit (see [HTTP Status Mapping](#http-status-mapping))
is raised to 16 GiB + 1 MiB on this route, so the endpoint's own checks answer
every request near the cap. A declared length above that limit gets the
middleware's plain `413` instead of `mbox_too_large`.

The archive form's **Upload archive** choice sends the chosen file to this
route with upload progress and a cancel button, then shows the job's progress
like a local-path import. Cancel is disabled once every byte is sent, because
the server may already be creating the job.

### MBOX job resume (0.4.11)

Web archive jobs (#272) run through the [core resume journal](mbox-resume.md)
from their first run. Before conversion the runner probes the Cabinet for
no-replace bundle publication; where it is unavailable, the job runs without
resume, as before, and can never be resumed.

Each job folder holds a private `.dead-letter-web-job.json` descriptor, written
atomically (temporary file, flush, rename) when a run starts and again when it
ends. A run holds the folder's `.dead-letter-web-job.lock` (an OS file lock,
released when the process exits or dies) from before it writes `running` until
after its final write, so only one server process at a time owns a job's
descriptor. A run that cannot take that lock, or finds the descriptor changed
since its resume request read it, fails with `mbox_resume_busy` and writes
nothing. It records the job id, origin (`manual` or `upload`), the request's
`input_path`, the resolved source, the source's device, inode, size and
modification time at admission, the validated options, the last state and stop
code, whether the job can be resumed, the count of processed records and the
number of runs. The server reads it only from a real file (not a link) of at most
64 KiB whose job id matches its folder, checked with `lstat` and a same-file
check so links are refused even where the platform has no `O_NOFOLLOW`. Do not edit it; a descriptor that fails
these checks makes the job unknown to resume.

| Outcome of the last run | Can be resumed |
| --- | --- |
| Cancelled, with no other fatal error | Yes (`reason: "cancelled"`) |
| Failed with only `mbox_disk_reserve` or `mbox_storage_error` | Yes (`reason: "disk_space"`) |
| Descriptor still `running` and no process holds the job lock | Yes (`reason: "interrupted"`; server stop or crash) |
| Succeeded or completed with errors | No |
| Source changed, report error, `mbox_resume_conflict`, `mbox_resume_mismatch`, `mbox_resume_io_error`, archive format errors | No |
| `mbox_resume_busy` (another server held the job, or another writer such as a CLI resume held the journal) | The earlier stop stays recorded; no report is written |

If the final descriptor write fails, the folder still says `running`. This
server process then neither lists nor resumes that job, even after it leaves
the retained job history. After a restart it is listed as interrupted; resuming it is safe, because completed bundles are reused and a
journal conflict stops the run again.

`GET /api/mbox/resumable` returns up to 20 resumable jobs in the current
Cabinet, newest first, whose source still has its recorded identity. It returns
an empty list before settings are configured.

```json
{
  "jobs": [{
    "id": "32 hex characters",
    "origin": "manual|upload",
    "source_name": "Takeout.zip",
    "member": "Takeout/Mail/All mail.mbox|null",
    "reason": "cancelled|disk_space|interrupted",
    "records_processed": 120,
    "updated_at": "ISO-8601 string",
    "job_path": "absolute MBOX job directory"
  }]
}
```

`records_processed` is null for an interrupted job, because the killed run never
wrote its final count.

`POST /api/mbox/jobs/{id}/resume` takes no body and applies the loopback Host,
same-origin and CSRF rules of other mutating routes. It re-admits the source
with the checks a new job gets: local-path jobs through the browser-root path
rules, upload jobs through the kept copy in `<Inbox>/mbox-uploads/`. The
resolved path and the device, nonzero inode, size and modification time must equal the
recorded ones (sources and descriptors on filesystems reporting inode `0` are refused). The resumed job reserves the same archive slot, enforces the
same 1 GiB reserve and, for compressed input, stages the recorded member again
in new private staging. It keeps the original job id and `job_path`, replaces
any retained in-memory snapshot of that id, and returns `202` with the usual
create response. Completed bundles are verified and reused, never written twice
or replaced; the record in progress when the job stopped is converted again.

| Status | Code | Meaning |
| --- | --- | --- |
| `404` | `invalid_request` | Not a job id, no such job folder, or no valid descriptor |
| `409` | `mbox_resume_unavailable` | The job is still running (here or in another server process), its last run cannot be resumed, its stop was not recorded, or another resume changed its descriptor after this request read it |
| `409` | `mbox_source_changed` | The source is missing, no longer admissible, or changed since the job started |
| `409` | `mbox_busy` | Another archive job holds the slot |
| `409` | `invalid_request` | Settings are not configured |

Admission errors from the upload area keep their own status and code.

While a job runs, the `mbox` object adds `resumed` (true for a resumed run) and
`records_reused` (completed records verified and reused). `GET /api/jobs/{id}`
adds top-level `resumable`, true for a terminal archive job that can be resumed.
`summary.written` counts reused bundles too, as in the core resume report, and
the report's `mbox_options` add `resume: true` and `recovery_counts`.

A resumed run fails with `mbox_resume_mismatch` when the converter changed
between runs, for example after a dead-letter upgrade, because the journal binds
the dependency versions and source fingerprint; start a new import then. A
server killed during compressed staging leaves that run's private
`mbox-job-*` staging directory under `<Inbox>/mbox-uploads/`; remove it only
when no import is running.

### `GET /api/jobs/{id}`

Returns job snapshot.

Response (`200`):

```json
{
  "id": "string",
  "status": "queued|running|succeeded|completed_with_errors|failed|cancelled",
  "kind": "eml|mbox",
  "origin": "manual|import|watch|upload",
  "cancel_requested": true,
  "resumable": false,
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null",
    "job_path": "absolute MBOX job directory string|null"
  },
  "progress": {"total": 0, "completed": 0, "failed": 0, "current": null},
  "mbox": null,
  "summary": {"written": 0, "skipped": 0, "errors": 0},
  "errors": [{"path": "string|null", "code": "string", "message": "string", "stage": "validation|backend|core"}],
  "recovery_actions": [
    {
      "kind": "retry_with_html_repair|retry_with_html_fallback",
      "label": "string",
      "message": "string"
    }
  ],
  "diagnostics": {
    "state": "normal|degraded|review_recommended",
    "selected_body": "html|plain",
    "segmentation_path": "html|plain_fallback",
    "client_hint": "gmail|outlook|front|proton|yahoo|generic|null",
    "confidence": "high|medium|low",
    "fallback_used": "plain_text_reply_parser|html_failure_plain_text_fallback|html_markdown_panic_repaired|null",
    "warnings": [{"code": "string", "message": "string", "severity": "warning"}],
    "stripped_images": [{"category": "signature_image|tracking_pixel", "reason": "string", "reference": "string"}],
    "stripped_hidden_text": {"count": 0, "reasons": ["string"]},
    "attachments": {"referenced": 0, "retained": 0}
  },
  "report_path": "string|null",
  "created_at": "ISO-8601 string",
  "started_at": "ISO-8601 string|null",
  "finished_at": "ISO-8601 string|null"
}
```

Directory-job variant:

```json
{
  "id": "string",
  "status": "queued|running|succeeded|completed_with_errors|failed|cancelled",
  "diagnostics": null
}
```

The example's null `mbox` is the EML variant; archive snapshots use the object
defined above. The following diagnostics/report rules describe EML jobs:

- `diagnostics` is populated for `mode="file"` jobs only.
- Directory jobs return `"diagnostics": null`.
- `diagnostics.attachments` is an object when the message has attachments eligible for retention, and `null` otherwise. `referenced` counts attachments before any filtering pass — `filter_images` exclusions and the unreferenced-inline-asset pass alike; `retained` counts those written to the output. A `retained < referenced` gap signals dropped attachments and is machine-detectable; see [quality-diagnostics.md](quality-diagnostics.md) for the associated warning codes.
- When `report=true` and report generation succeeds, `report_path` points to a per-job JSON artifact under Cabinet named `.dead-letter-report-<job_id>.json`.
- Report generation still occurs for successful zero-file jobs; those reports contain `total=0` and an empty `results` array.
- `recovery_actions` is empty by default.
- Eligible strict HTML panic failures expose `retry_with_html_repair` first when the backend detects the targeted repair path.
- If a repaired retry later fails and plain text exists, the replacement failed job can expose `retry_with_html_fallback`.
- `state="normal"` means conversion completed without low-confidence or warning flags.
- `state="degraded"` means conversion succeeded with recoverable quality warnings.
- `state="review_recommended"` means conversion succeeded, but the operator should inspect the Markdown before relying on it.
- `diagnostics` is an operator-safe summary, not the raw internal conversion trace.
- `diagnostics.stripped_images[].reason` is a detector label such as `gmail_signature_wrapper`, `front_signature_wrapper`, `dimension_heuristic`, or `hidden_image`.
- `diagnostics.stripped_hidden_text` is populated only when `strip_hidden_text` is enabled and at least one hidden-text block or Unicode tag character run was removed (returned as `null` by the job-status API when absent, matching `attachments`, and omitted from raw MCP diagnostics dicts and per-job reports). `reasons` is a sorted, de-duplicated list of labels such as `css_display_none`, `html_hidden_attr`, `css_mso_hide`, `css_opacity_zero`, `css_visibility_hidden`, `css_font_size_zero`, `css_zero_size_clip`, `css_clip_hidden`, `css_offscreen_indent`, `css_color_transparent`, `css_matching_bg_color`, `unicode_tag_smuggling`. It never contains the stripped text and does not affect `state`.

`404` means unknown job id or a previously terminal job that has been evicted from retention.

Cabinet bundle layout for successful conversions:

- `message.md`
- `<original filename>.eml` when the source was retained
- `attachments/` when retained extracted files were written

Failure behavior:

- Failed imported files remain in Inbox.
- Failed manual file jobs leave the source at its original path.

### `POST /api/jobs/{id}/cancel`

Requests cancellation.

Success response (`202` when accepted):

```json
{"id":"string","status":"queued|running|cancelled","accepted":true}
```

Other responses:

- `409` when the job is terminal, or MBOX report finalization has sealed
  cancellation (standard top-level `errors` envelope).
- `404` for unknown or evicted job id.

### `POST /api/jobs/{id}/retry`

Requests a new file job derived from the original job request plus an explicit recovery action.

Request body:

```json
{"action":"retry_with_html_repair"}
```

Success response (`202`):

```json
{
  "id": "string",
  "status": "queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string|null"
  }
}
```

Notes:

- Reuses the original `mode="file"` input path and options.
- `retry_with_html_repair` forces `allow_html_repair_on_panic=true` for the new job only.
- `retry_with_html_fallback` forces `allow_fallback_on_html_error=true` for the new job only.
- Does not mutate the original job snapshot or saved UI options.
- Returns `409` when the retry action is not currently available for the referenced job.
- MBOX jobs do not expose retry actions; starting an archive again creates a new
  job and output directory. A stopped archive job can instead be resumed in its
  folder ([MBOX job resume](#mbox-job-resume-0411), from 0.4.11).

### `GET /api/jobs/history`

Returns terminal jobs and aggregate counters.

Query: `limit` (int, default 50, max 200)

Response (`200`):

```json
{
  "jobs": [ "...JobStatusResponse objects, newest first..." ],
  "totals": {
    "jobs_completed": 0,
    "total_written": 0,
    "total_skipped": 0,
    "total_errors": 0
  }
}
```

Rules:

- Returns only terminal jobs (`succeeded`, `completed_with_errors`, `failed`, `cancelled`).
- `jobs` is sorted by `finished_at` descending, truncated to `limit`.
- `totals` aggregates across all retained terminal jobs regardless of `limit`.
- Cancelled jobs contribute partial counts to totals.
- Each item in `jobs` uses the same shape as `GET /api/jobs/{id}` responses.

### `GET /api/fs/list`

Lists a directory under the configured filesystem root.

Query:

- `path`: root-relative directory path, default `""` for root
- `filter`: optional file suffix filter such as `.eml`

Response (`200`):

```json
{
  "path": "string",
  "entries": [
    {
      "name": "string",
      "path": "string",
      "input_path": "absolute path string",
      "type": "file|directory",
      "size": 0,
      "modified": "ISO-8601 string"
    }
  ]
}
```

Rules:

- `path` and entry `path` values are root-relative.
- `path` preserves the logical browser path the user clicked, including in-root symlink paths.
- `input_path` is an absolute resolved local path safe to submit to `POST /api/jobs`.
- Hidden entries whose names start with `.` are excluded.
- Directories are always included even when `filter` is present.
- Entries are sorted with directories first, then files, alphabetically within each group.
- The Brume frontend does not depend on this endpoint; it remains part of the backend contract for API/tooling clients.

Error responses:

- `403` for traversal/escape attempts
- `404` for missing paths
- `400` for non-directory targets

All non-2xx responses use the standard top-level error envelope.

### `POST /api/import`

Copies one uploaded `.eml` into the configured Inbox and immediately starts a file job.

Request:

- multipart form upload
- field name: `file`
- optional field name: `options` containing a JSON-serialized `JobOptions` object

Success response (`202`):

```json
{
  "imported_path":"absolute Inbox path string",
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": "absolute bundle path string"
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- Only `.eml` filenames are accepted.
- Invalid `options` payloads return `400` with the standard error envelope and `path="options"`.
- Uploaded files larger than 100 MB are rejected with `413`.
- The upload is streamed into a hidden `.upload-<id>.part` file in Inbox, which neither Watch nor directory scans pick up, then published under a collision-safe filename (`name.eml`, `name-2.eml`, ...) without replacing an existing file, capped at 10,000 attempts. Exceeding the cap returns `500` with `backend_error`. The `.eml` name is given to the complete upload with a hard link or, where hard links are unavailable or refused (`EPERM`, `ENOTSUP`, `EOPNOTSUPP`, `ENOSYS`, `EMLINK`, `EXDEV`, `EACCES` on POSIX, or any non-exists, non-space error on Windows), with an atomic rename that fails if the name exists (`renameat2` `RENAME_NOREPLACE` on Linux, `renamex_np` `RENAME_EXCL` on macOS, `rename` on Windows), so it never holds a partial file. Note that Samba SMB servers implement no-replace rename as an existence check followed by a replacing rename, so two concurrent clients writing to the same SMB share can still race.
- Where the filesystem supports neither operation (FAT and exFAT on macOS), the server claims the name exclusively and copies the upload in a worker thread. Watch suppresses the name for the entire copy and final close. Other processes can see a partial file. When the filesystem provides a nonzero inode, the server checks after a successful copy that the destination still has the claimed inode before publishing (failing with `500` rather than submitting another writer's replacement file); on filesystems reporting inode `0`, EML fallback copy skips mid-copy swap verification and still proceeds (unlike MBOX uploads, which reject zero-inode staging filesystems before streaming). If writing, closing, or request cancellation interrupts the fallback copy, the server waits for the worker to finish, checks the claimed inode, and renames an unchanged partial file aside to a short hidden `.upload-partial-*.partial` name (which Watch and directory scans ignore). If quarantine itself fails or the inode is unavailable, the file can remain visible at the original `.eml` name and Watch can discover it after a restart or dedupe-window expiry. On write or close failure, the server returns the outcome (and any retained path) in a `500 backend_error` and creates no import job. A process crash during the copy can still leave a partial `.eml` file.
- A cancelled or failed upload removes its `.part` file when created and not consumed by rename. A server crash during an upload can leave a stale `.upload-*.part` file in Inbox; nothing removes it automatically.
- Import immediately creates a file-mode job using the imported Inbox path and the provided options.
- If an active watcher already covers the imported path and supports suppression, that path is suppressed in the same step that publishes it, before the import job is created, so Watch does not also submit it. If no job is created, the suppression is withdrawn.
- Cancellation during the fallback copy waits for the writer to finish, renames an unchanged partial file aside to `.upload-partial-*.partial` before releasing Watch suppression, and propagates cancellation (even if the worker also raises an `OSError`) rather than returning `500`. If the request fails or is cancelled after the file is published but before the job is created, the server checks the published device and nonzero inode before removing the file and withdraws Watch suppression afterward. As with `delete_eml` and bundle `move`/`delete`, identity checks before rollback `unlink` and quarantine `rename` are best-effort against concurrent local writers and a narrow check-then-act window remains.
- With the default backend source-handling mode, the imported Inbox copy is moved into the resulting Cabinet bundle after successful conversion.
- If the import job fails, the copied Inbox file remains in Inbox.
- If job creation raises a backend error after successful publication, the unchanged copied Inbox file is removed (subject to the best-effort identity check above; a file without a nonzero inode or detected as replaced is left in place) and no watch suppression remains.

All non-2xx responses use the standard top-level error envelope.

### `POST /api/import-batch`

Copies multiple uploaded `.eml` files into a reserved Inbox batch directory and immediately starts one directory job.

Request:

- multipart form upload
- repeated field name: `files`
- optional field name: `options` containing a JSON-serialized `JobOptions` object

Success response (`202`):

```json
{
  "imported_paths": [
    "absolute Inbox batch file path string"
  ],
  "id":"string",
  "status":"queued",
  "output_location": {
    "strategy": "cabinet",
    "cabinet_path": "absolute Cabinet path string",
    "bundle_path": null
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- At least one uploaded file is required.
- Batch uploads accept at most 100 files. Larger batches are rejected with `413` before any batch directory is staged.
- Every uploaded filename must end with `.eml`; any non-`.eml` filename is rejected with `422`.
- Uploaded files larger than 100 MB are rejected with `413`.
- The aggregate staged batch payload is capped at 100 MB. If the total exceeds the cap after staging a file, the reserved `_batch-*` directory is removed and the endpoint returns `413`.
- Uploaded files are streamed through hidden part files into `Inbox/_batch-<uuid>/` and published under collision-safe filenames (`name.eml`, `name-2.eml`, ...) the same way as single imports, capped at 10,000 attempts. Exceeding the cap returns `500` with `backend_error`.
- Import immediately creates one directory-mode job using the reserved batch directory and the provided options. Directory-mode discovery skips confirmed macOS AppleDouble metadata sidecars (`._*.eml` starting with the AppleDouble magic) while keeping literal `._`-prefixed mail and unreadable or zero-inode `._*.eml` files eligible for conversion/per-file error reporting (entries that vanish, become non-regular, or change/escape while probing are dropped without reopening).
- Active watch sessions ignore `_batch-*` directories, so batch imports do not create duplicate watch-origin jobs.
- If batch import setup fails or is cancelled before the job is created, the reserved `_batch-*` directory is removed (and a fallback-copy failure reports that staging was removed rather than pointing at a deleted `.partial` path).
- After the batch job reaches a terminal state, the reserved `_batch-*` directory is removed only when it is empty. If retained source `.eml` files remain, the directory is preserved.

All non-2xx responses use the standard top-level error envelope.

### Watch API

#### `POST /api/watch`

Starts watching one directory target.

Request:

```json
{
  "path": "string",
  "options": { "...JobOptions": true }
}
```

Response (`200`):

```json
{
  "active": true,
  "path": "absolute path string",
  "files_detected": 0,
  "jobs_created": 0,
  "failed_events": 0,
  "latest_job_id": "string|null",
  "latest_job_status": "queued|running|succeeded|completed_with_errors|failed|cancelled|null",
  "last_error": {
    "path": "string|null",
    "code": "watch_processing_error",
    "message": "string",
    "stage": "backend"
  }
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- `path=""` watches the configured Inbox by default.
- Non-empty `path` may be either an absolute path or a browser-root-relative path.
- Only one watch session is active at a time.
- Watch targets inside Cabinet are rejected.
- Live event watching is registered before the start request returns; `.eml` files already present are then snapshotted and auto-submitted once alongside live events, so a file created during startup is not missed.
- New `.eml` files are auto-submitted as file-mode jobs using the provided options.
- Paths inside reserved `_batch-*` directories are ignored.
- Watch skips macOS AppleDouble metadata files such as `._hello.eml` (including in-root `._`-named symlinks to AppleDouble targets) after checking the file header; if a `._` candidate disappears during stability polling or before its header is read, Watch ignores it without recording a failure. Email with a literal `._` prefix is still eligible.
- Symlinked `.eml` files whose resolved targets escape the active watch directory are ignored.
- Watch processing waits for file stability and suppresses near-duplicate events
  for a short dedupe window. All paths in a live event batch use the time Watch
  received the batch, even if resolving the paths or queuing them takes longer
  than the window. Watch applies the same rule when it receives the startup scan.
- Watch processing failures are counted in `failed_events` and the latest failure is exposed as `last_error`.
- `files_detected`, `jobs_created`, and `latest_job_id` / `latest_job_status` include both the startup backlog sweep and later live watch events.
- `latest_job_id` / `latest_job_status` identify the most recently created watch job so clients can inspect its full snapshot through `GET /api/jobs/{id}`.

Error responses:

- `403` for traversal/escape attempts
- `404` for missing paths
- `400` for non-directory targets
- `409` when workflow settings are missing or a watch session is already active

All non-2xx responses use the standard top-level error envelope.

#### `GET /api/watch`

Returns current aggregate watch status:

```json
{
  "active": false,
  "path": "absolute path string|null",
  "files_detected": 0,
  "jobs_created": 0,
  "failed_events": 0,
  "latest_job_id": "string|null",
  "latest_job_status": "queued|running|succeeded|completed_with_errors|failed|cancelled|null",
  "last_error": null
}
```

#### `DELETE /api/watch`

Stops the active watch session and returns the same aggregate watch-status shape.

### `POST /api/open-folder`

Opens the configured Cabinet folder in the host operating system's file manager.

Request: empty body.

Response (`200`):

```json
{
  "path": "absolute Cabinet path string"
}
```

Rules:

- Workflow folders must already be configured, otherwise the endpoint returns `409`.
- The Cabinet directory is created if it does not already exist.
- This endpoint has a local OS side effect: macOS launches `open`, Windows launches `explorer`, and Linux/other Unix launches `xdg-open`.
- If Cabinet creation or file-manager launch fails, the endpoint returns `500` with `backend_error`.

All non-2xx responses use the standard top-level error envelope.

## Error Taxonomy

Common error codes:

- `validation_error`: request schema validation failure.
- `invalid_request`: semantic input validation failure.
- `host_validation_failed`: `/api/*` request used an untrusted non-loopback `Host`.
- `csrf_validation_failed`: mutating `/api/*` request failed CSRF, cross-site, or cross-origin validation.
- `backend_error`: unhandled API layer failure.
- `backend_exception`: worker-side exception around core conversion call.
- `conversion_error`: mapped core conversion failure (`ConvertResult.success=False`).
- `job_failure`: orchestration-level failure in runner. When an `ExceptionGroup` is raised from `TaskGroup`, each sub-exception produces its own `ErrorItem`.
- `watch_processing_error`: per-file or watcher-loop failure while watch mode is active.

## Cancellation Semantics

- MBOX jobs use the worker/partial-report lifecycle described under
  `POST /api/mbox/jobs`; the following queue rules describe EML jobs.
- Cancellation is cooperative and flag-based (`cancel_requested`).
- New queue items are not started after workers observe `cancel_requested=True`.
- In multi-worker mode, one or more files already in progress may still complete before terminal `cancelled`.

## Retention Semantics

- Job registry is in-memory.
- Terminal jobs are retained with a bounded cap (`max_retained_terminal_jobs`, default `2000`).
- Oldest terminal jobs are pruned first.
- Active jobs are not pruned.

## CLI (`dead-letter`)

### `dead-letter convert <path> [flags]`

Converts one `.eml` file or a directory of `.eml` files. `input_path` may also
be an `.mbox`, `.zip`, `.tgz` or `.tar.gz` archive; the archive options
(`--mbox-unescape`, `--max-message-mib`, `--mbox-bundles`, `--mbox-resume`,
`--mbox-member`, `--mbox-staging-dir`, `--mbox-timeout`, `--mbox-memory-mib`,
`--mbox-cpu-seconds`, `--mbox-max-output-mib`) are specified in
[Gmail Takeout / MBOX](gmail-takeout.md), [resumable imports](mbox-resume.md)
and [MBOX Workers](mbox-workers.md). The separate `dead-letter analyze`
subcommand is specified in [Experimental analysis](experimental-analysis.md).

Options:

- `--output PATH` — output file or directory
- `--thread-mode {latest,structured}` — thread history rendering; defaults to `latest`
- `--thread-order {oldest-first,latest-first}` — section order in `structured` mode; defaults to `oldest-first` (no effect when `--thread-mode latest`)

Flags (`store_true`, default `false`, except `--strip-hidden-text`, which defaults on):

- `--strip-signatures`
- `--strip-disclaimers`
- `--strip-quoted-headers`
- `--strip-signature-images`
- `--strip-tracking-pixels`
- `--strip-hidden-text` / `--no-strip-hidden-text` (default on)
- `--embed-inline-images`
- `--include-all-headers`
- `--include-raw-html`
- `--no-calendar-summary`
- `--allow-fallback-on-html-error`
- `--allow-html-repair-on-panic`
- `--delete-eml`
- `--dry-run`
- `--report` — write `.dead-letter-report.json`
  - when `--output PATH` is provided, the report is written under that output directory
  - without `--output`, file conversions write the report next to the source `.eml`
  - without `--output`, directory conversions write the report to the input directory root
  - report `results[].source` uses the source basename for file mode and source-relative POSIX paths for directory mode

Backward compatibility: bare `dead-letter <path>` (without `convert` subcommand) is treated as `dead-letter convert <path>` when the first argument is not a registered subcommand and does not start with `-`.

### `dead-letter doctor [--json]`

Validates runtime environment. Checks:

1. Python version (>= 3.12 required)
2. Core dependencies importable (mail-parser, nh3, html-to-markdown, selectolax, icalendar, pyyaml, mail-parser-reply)
3. CLI extras (watchfiles)
4. UI extras (FastAPI, uvicorn, httpx)
5. Experimental analysis (`typesafe_analysis`): whether the TypeSafe SDK is installed and `TYPESAFE_API_KEY` is set. Presence only; the provider is never contacted, and the check is `skip` unless both are present
6. Inbox path readable and traversable (from saved settings)
7. Cabinet path writable and traversable, confirmed by a temp-file write probe (from saved settings)

Exit codes:

- `0` — all checks pass or skip
- `1` — one or more checks failed

`--json` emits structured output:

```json
{
  "version": "0.2.4",
  "python": "3.14.0",
  "platform": "darwin",
  "checks": [
    {"name": "python_version", "status": "ok", "message": "..."},
    {"name": "cabinet_path", "status": "err", "message": "...", "fix": "..."}
  ]
}
```

## MCP Server (`dead_letter.backend.mcp_server`)

Published as the `dead-letter-mcp` console script (`dead-letter[mcp]`, MCP Python
SDK 2.x) and described by `server.json` for the MCP Registry.

From 0.4.5, `serverInfo` also carries a `title`, `description`,
`websiteUrl`, the package `version`, and a 64×64 PNG icon embedded as a
`data:` URI (no network fetch), and each tool has a human-readable `title`.
Clients decide whether and where to display these fields.

From 0.4.11 the server also returns `instructions` in the `initialize` result:
one plain-text paragraph, under 1,000 characters, that names the task (local
`.eml` files, `.eml` folders and flat `.mbox` archives such as a Gmail
Takeout export, converted to Markdown with YAML front matter), states that
tools never modify or delete sources, repeats the `convert_mbox` caps, points
larger or compressed archives to the CLI, and marks email content as
untrusted data. It adds no capability and changes no tool. Claude Code cuts
server instructions at 4,096 characters, so the task words come first.

From 0.4.6, each tool also declares MCP annotations.
`get_diagnostics` is `readOnlyHint: true`. The four conversion tools are
`readOnlyHint: false`, `destructiveHint: false` and `idempotentHint: false`:
they only create new, collision-safe output paths and never modify or remove
sources, and a repeat call adds numbered copies. Every tool is
`openWorldHint: false`; none makes network requests. Hints describe behavior
for clients; they are not a security boundary.

Packages from 0.4.5 expose the five tools below. `convert_mbox` (#145) was
added in 0.4.5; 0.4.0 and earlier expose the other four.

| Tool | Required arguments | Returns |
| --- | --- | --- |
| `convert_eml` | `eml_path` | Markdown text (front matter + body). Writes a file too when `output_path` is given. |
| `convert_eml_to_bundle` | `eml_path`, `bundle_root` | JSON: `bundle_path`, `markdown_path`, `attachment_paths`, and `diagnostics` when available. |
| `convert_directory` | `directory`, `output_directory` | JSON: `total`, `successes`, `failures`, `output_paths`, `errors`. |
| `convert_mbox` | `path`, `output_directory` | JSON: `output_directory`, `processed`, `converted`, `skipped`, `failed`, `truncated`, `report_path`, `failures` (at most 20 of `index`, `code`, `message`), `failures_omitted`, and `message` when truncated. Never returns message content. |
| `get_diagnostics` | `eml_path` | Diagnostics JSON — `state`, `selected_body`, `segmentation_path`, `client_hint`, `confidence`, `fallback_used`, `warnings`, plus conditional `stripped_images`, `stripped_hidden_text` (count and reason labels only) and `attachments` (see [quality-diagnostics.md](quality-diagnostics.md)). Writes nothing permanent. |

All five accept `preset` (`default`, `clean`, `verbose`, `raw`) plus per-flag
overrides: `strip_signatures`, `strip_disclaimers`, `strip_tracking_pixels`,
`strip_hidden_text`, `strip_signature_images`, `strip_quoted_headers`, `embed_inline_images`,
`include_all_headers`, `include_raw_html`, `no_calendar_summary`, `thread_mode`,
and `thread_order`. An explicit flag overrides the preset; `None` leaves the
preset value in place.

Presets:

| Preset | Flags set |
| --- | --- |
| `default` | `strip_signatures`, `strip_tracking_pixels`, `strip_hidden_text`, `strip_signature_images` |
| `clean` | `default` plus `strip_disclaimers`, `strip_quoted_headers` |
| `verbose` | `include_all_headers`, `include_raw_html`; `strip_hidden_text` is off (hidden text preserved) |
| `raw` | none; `strip_hidden_text` is off (hidden text preserved) |

### MCP-only constraints

These differ from the CLI and the Python API:

- **Resilience is forced on.** `_resolve_options` sets
  `allow_fallback_on_html_error` and `allow_html_repair_on_panic` to `True` for
  every tool call, whatever the preset. MCP output can therefore differ from an
  equivalent CLI run on a malformed HTML body.
- **`convert_eml_to_bundle` is copy-only.** `source_handling` accepts `"copy"`;
  `"move"` and `"delete"` are rejected with a `ToolError`. The original `.eml`
  is never modified over MCP.
- **`convert_directory` requires `output_directory`.** Unlike `convert_dir`, it
  has no in-place default. The inputSchema lists it as required, and an empty
  string is rejected.
- **Directory batches cap at 50 files.** `MCP_MAX_DIRECTORY_FILES = 50`; a larger
  directory is rejected before any conversion runs. The tree is walked once:
  confirmed macOS AppleDouble sidecars (`._*.eml` starting with the AppleDouble
  magic) are skipped and do not count toward the cap (real emails whose literal
  filename starts with `._`, unreadable `._*.eml` files, and zero-inode
  `._*.eml` entries—which are not opened during admission—remain counted and
  eligible for per-file reporting; entries that vanish, become non-regular, or
  change/escape while probing are dropped without reopening), the walk stops at the 51st `.eml` file, and the admitted files are the ones
  converted, so files added during the call are not picked up. Each admitted
  path is re-checked before it is opened; one that no longer resolves to a
  regular file inside `directory` (for example, swapped for an escaping
  symlink, a symlink loop or a FIFO), or that has disappeared, is a per-file
  `conversion_error`, is not opened, and the rest of the batch continues.
  Admission also records each file's device and inode (`os.stat`, following
  links). The file is read through one nonblocking descriptor that must be a
  regular file with that identity, so an entry swapped after the re-check (a
  FIFO, an escaping symlink, or a different file, including an editor's
  atomic save) is a per-file `conversion_error` and none of its bytes are
  read. If the file system reports a zero inode number at admission, the file
  still counts toward the cap. MCP reports a per-file `conversion_error`
  before opening it and continues with the other files. The identity check
  cannot detect inode reuse after deletion, hard links to the admitted file,
  in-place edits, or a replacement during the admission walk itself.
- **`convert_mbox` is bounded (0.4.5 and later, #145).** It reuses the CLI's MBOX
  importer with the default `preserve` unescape mode and default per-message
  limits. It exposes only `bundles` plus the conversion options above
  (including `dry_run`); unescape modes, worker timeouts and the per-message
  size override are CLI/Python-only.
  - `path` must be one existing, readable regular file whose name ends in
    `.mbox` (case-insensitive). Compressed archives, other suffixes and Apple
    Mail `.mbox` directories are rejected before any output is written.
  - Paths are local to the server host and use the OS permissions of the user
    running the MCP server. `~` is expanded and symlinks are resolved. The tool
    can read a permitted source and write to a permitted output directory;
    it does not enforce an Inbox/Cabinet root or an MCP client root allowlist.
    For container deployments, the configured [mounts](containers.md) determine
    which host paths the server can access.
  - The archive must be at most `MCP_MAX_MBOX_BYTES` (256 MiB); a larger one is
    rejected before conversion. The cap is also enforced on the bytes actually
    read: if a record ends past 256 MiB (the file grew or was swapped after
    the check), conversion stops at that record. After iteration the source is
    re-stated; a changed device, inode, size or modification time fails the
    call. Both cases publish the partial report as `"failed"`.
  - Conversion stops after `MCP_MAX_MBOX_MESSAGES` (1000) records. The
    iterator is closed, nothing further is converted, and `truncated` is `true`
    when the last processed record ended before end of file. The rest of the
    archive is not converted; use the CLI. There is no resume.
  - `output_directory` is required and must not be an existing file. Output
    names are collision-safe, as in the CLI. Unless `dry_run` is set, a
    streaming report with the CLI's MBOX report schema (`job.id` `"mcp"`,
    `mbox_options.max_messages`, `mbox_options.truncated`) is written to
    `.dead-letter-report.json` in `output_directory`, or `-2`, `-3`, ... when
    that name exists; earlier reports are never overwritten. `dry_run` writes
    nothing and returns `report_path: null`.
  - The source archive is opened read-only and never modified, moved or
    deleted.
  - MCP request cancellation is **not supported**. In real-stdio tests, the
    locked Python client sends `notifications/cancelled` when its waiting
    scope is cancelled; conversion continues while the session stays open and
    publishes a complete report. The client stops waiting, the source stays
    unchanged, and the same session accepts another conversion, which can
    finish first. Closing the session ends the server process: a conversion
    still running stops, leaves the Markdown already written, and publishes
    no report. Byte/message caps are not a wall-clock
    deadline; parsing and filesystem I/O have no MCP time limit.
  - Real-stdio tests cover missing paths, directories, other suffixes, and
    (on non-root POSIX) unreadable sources and unwritable output directories,
    with privacy checks and a successful call in the same session after each
    error. An unwritable output directory can fail during message writes and
    report publication rather than before conversion; no output is left in
    that tested case.

### Directory success-JSON contract

**From 0.4.8 (#186):** `convert_directory` replaces each `errors[].error`
(raw exception text) with `errors[].error_code`. This is an intentional change
to the successful tool response, not just the tool-error envelope. The legacy
`error` key is not retained; callers must read `error_code` instead.

For example, a mixed batch returns this JSON in a successful `CallToolResult`
(`is_error=False`), even though one file failed:

```json
{
  "total": 2,
  "successes": 1,
  "failures": 1,
  "output_paths": ["/output/good.md"],
  "errors": [
    {"file": "/input/failed.eml", "error_code": "html_markdown_failed"}
  ]
}
```

- Each failed file contributes exactly `file` and `error_code`. `file` remains
  the source path; `error_code` is the core's stable code, or `conversion_error`
  when the core code is missing or empty. Current core codes are
  `html_markdown_failed` and `conversion_error`.
- `total`, `successes`, `failures`, and `output_paths` are unchanged. Empty
  directories and all-success batches return `errors: []`. The same error
  shape applies with `dry_run=True`.
- Raw per-file error details are logged at WARNING on the server (stderr for
  stdio), with the code and source path. They are never returned in this
  summary. Core `ConvertResult.error` values are not modified.
- Source and output paths remain data, not instructions or authorization for
  further tool use. Server logs may contain private, email-derived text and
  must not be treated as sanitized, model-safe summaries.

### Error contract

Tool failures do **not** reach the client as exceptions. The server catches
them and returns a `CallToolResult` with `is_error=True`; the exception class
name is never transmitted. Anticipated failures raise `ToolError`, and the
client receives the text `Error executing tool <name>: <message>`. Clients must
check that the text contains one of these messages:

- `File not found: <path>` — missing `.eml`; `<path>` is the caller's argument
- `Expected a .eml file: <path>` — the source exists but is not a `.eml` file
- `Directory not found: <path>` — missing directory
- `Cannot create bundle_root <path>: <reason>` — `convert_eml_to_bundle` could
  not create `bundle_root`
- `Conversion failed: <error_code>` — pipeline failure in `convert_eml`,
  `convert_eml_to_bundle` or `get_diagnostics`, where `<error_code>` is
  `html_markdown_failed` or `conversion_error` (any other failure the core
  pipeline reports, including an output write error), optionally followed by
  `Plain text fallback is available.` and/or `HTML repair is available.` The
  raw parser or renderer error is logged on the server (stderr for stdio) and
  is not sent to the client, because it can quote email content.
  `convert_directory` uses the per-file codes in the success-JSON contract
  above rather than raising for per-file failures.
- `MCP directory conversion supports at most 50 .eml files; found more than 50.`
  (before #318 the message ended `found <n>.` with the full count; the walk
  now stops at the first file past the cap, so the total is not known)
- `MCP convert_eml_to_bundle only supports source_handling='copy'; use the CLI/API for move/delete.`
- `output_directory is required for MCP directory conversion`

For tools other than `convert_mbox`, any other exception (one that escapes the
core pipeline, such as a failure reading back the converted Markdown, a broken
internal invariant or an unexpected crash) reaches the client only as
`Error executing tool <name>`, with no further text. MCP SDK 2.1 and later mask
these by design, and dead-letter relies on that so internal and email-derived
text stays on the server.

`convert_mbox` raises `ToolError`, so the MCP Python SDK version locked in
`uv.lock` delivers its message to the client, prefixed by `Error executing
tool convert_mbox: `:

- `output_directory is required for MCP MBOX conversion`
- `MCP convert_mbox accepts only a flat .mbox file; extract compressed archives first.`
- `File not found: <path>`
- `MBOX path is not a regular file: <path>`
- `File not readable: <path>`
- `MCP MBOX conversion supports archives up to 256 MiB; found <n> bytes. Use the dead-letter CLI for larger archives.`
- `MBOX conversion failed: <reason>` — core output validation (for example,
  `MBOX output must be a directory distinct from the source`) or a failure
  before any message was processed
- `MBOX conversion failed after <n> messages: <reason>; partial report: <path>`
  — an error after conversion started (for example, a full disk while
  spooling the report, `MBOX archive exceeds the MCP limit of 256 MiB; use the
  dead-letter CLI`, or `MBOX changed during MCP conversion; use an immutable
  export`). Outputs already written stay in place and the report
  is still published with `job.status` `"failed"`; it lists the entries
  committed before the error. If the report itself cannot be written, the
  message ends with `the report could not be written: <reason>` instead.
- `MBOX report could not be written after <n> messages: <reason>` — conversion
  completed but report publication failed. Existing message outputs remain;
  a failed report reservation is removed where filesystem cleanup succeeds.

**Hardening from 0.4.6 (#187):** MBOX conversion/report failure reasons use
`mbox_io_error` (optionally followed by a known errno name and the OS-generated
reason), `mbox_invalid_input`, or `mbox_conversion_error`. The fixed core output
validation message and MCP-owned archive-limit/change messages above remain
readable. Raw exception text, custom `strerror`, filenames and arbitrary
exception class names are never used as these reasons. Caller-provided input
paths in validation errors and the requested output/report paths remain part
of the response. Exception details are logged locally, not erased.

Per-message failures are not tool errors; they appear in `failures` and the
report. In this hardening, summary codes are allowlisted:
`mbox_empty_message`, `mbox_message_too_large`, `mbox_line_too_long`,
`mbox_invalid_message`, `mbox_archive_error`, `html_markdown_failed` and
`conversion_error`. Each has a fixed message; an unknown code becomes
`conversion_error`. Both string fields are therefore bounded independently
of the importer's error text. The report retains the original error details
and provenance. Local reports and logs can contain private metadata and must
not be treated as sanitized, model-safe summaries.

**Cleanup ordering from 0.4.6 (#145):** the importer is closed before final
source verification and report publication. A failure during early-stop
iterator cleanup is inside the same failure boundary as iteration: the
partial report is marked failed, never successful. This is not durable resume,
transactional output/report publication or a power-loss recovery guarantee.

### Distribution

The same MCP server ships three ways: as `dead-letter[mcp]` from PyPI (run
with `uvx` or `uv run`), inside the Claude Code plugin under `plugin/`, and as
a one-click MCP Bundle (`.mcpb`) for Claude Desktop and other MCPB-aware
clients, built from `mcpb/`. None of these change the tool contract above —
the bundle runs the same `dead-letter-mcp` entry point via `uv run` against a
pinned PyPI version.

## HTTP Status Mapping

- `200`: settings get/put, filesystem list, watch get/start/stop, job snapshot, open Cabinet folder
- `202`: job create accepted, import accepted, cancel accepted
- `400`: request rejected (schema or semantic validation), or an MBOX upload whose declared lengths disagree or whose body ended early
- `403`: untrusted API `Host`, CSRF validation failure, hostile browser-origin signal, filesystem/watch path escaping the configured browser root, or an `<Inbox>/mbox-uploads` entry that is a symlink, not a folder, or outside the Inbox
- `404`: unknown or evicted job id, or missing browse/watch target
- `408`: an MBOX upload sent no data for 60 seconds (`mbox_upload_timeout`)
- `409`: workflow settings missing, or invalid lifecycle/watch conflict, including an occupied archive slot (`mbox_busy`)
- `411`: an MBOX upload without `Content-Length` or with a chunked body
- `413`: import payload exceeds the 100 MB per-file limit, the 100-file batch limit, or the 100 MB aggregate batch limit; an MBOX archive or upload exceeds 16 GiB (`mbox_too_large`) or sends more than it declared (`mbox_upload_too_long`); or any API request body exceeds the app-wide 110 MiB backstop (16 GiB + 1 MiB on `POST /api/mbox/uploads`). The backstop answers before the route reads the rest of the body, with Starlette's plain `Content Too Large` (`{"detail": "Content Too Large"}` for a body without `Content-Length`) rather than the error envelope
- `415`: an MBOX upload that is not `application/octet-stream`
- `422`: batch import contains non-`.eml` files (`POST /api/import-batch` rejects any upload whose filename does not end in `.eml`; clients are expected to filter or confirm-and-skip before upload)
- `500`: unexpected backend failure
- `507`: not enough free space to stage an MBOX upload and keep 1 GiB free, or the disk or quota filled while staging it (`mbox_upload_insufficient_storage`)
