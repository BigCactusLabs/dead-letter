---
title: Quality Diagnostics
doc_type: reference
status: canonical
last_updated: 2027-01-01
audience:
  - operators
  - maintainers
scope:
  - src/dead_letter/core
  - src/dead_letter/backend
---

# Quality Diagnostics

`dead-letter` records a summary quality signal for each conversion. [`dead-letter diagnostics`](contracts-cli.md#dead-letter-diagnostics) prints it for one `.eml`, `.emlx` or `.msg` file without converting it to disk. MCP `convert_eml_to_bundle` and `get_diagnostics` responses contain a redacted form of the same summary. Report entries for MBOX imports from the CLI or MCP `convert_mbox` include it in full; the `.eml` CLI `--report` and `dead-letter watch` events do not include `diagnostics`.

MCP responses omit `stripped_images[].reference` and replace each warning `message` with fixed text for its `code`, so image URLs, filenames and parser text do not leak through MCP diagnostic fields. Core diagnostics, `dead-letter diagnostics` and reports keep the full details described below. See [Diagnostics privacy](contracts-mcp.md#diagnostics-privacy).

This summary is intended for operator review. It is not the raw internal conversion trace.

## Fields

- `state`: `normal | degraded | review_recommended`
- `selected_body`: `html | plain`
- `segmentation_path`: `html | plain_fallback`
  - `html` means the selected HTML body stayed on an HTML rendering path.
  - `plain_fallback` means the final zoning path was plain text. This can be a normal outcome for plain-text mail, not just an error fallback.
- `client_hint`: `gmail | outlook | front | proton | yahoo | apple_mail | generic | null`
- `confidence`: `high | medium | low`
- `fallback_used`: `plain_text_reply_parser | html_failure_plain_text_fallback | html_markdown_panic_repaired | empty_visible_html_plain_text_fallback | null`
  - `plain_text_reply_parser` means the plain-text conversation parser was used for the final zoning step.
  - `html_failure_plain_text_fallback` means HTML rendering failed and the operator-enabled override allowed the conversion to continue on the plain-text path.
  - `html_markdown_panic_repaired` means HTML rendering initially panicked, then succeeded on the explicit repair retry path with reduced markup fidelity.
  - `empty_visible_html_plain_text_fallback` means the selected HTML body (or an HTML `multipart/alternative` branch beside other body parts) produced no visible Markdown (for example, blank/whitespace HTML or HTML whose content was entirely hidden or stripped), so conversion rendered the `text/plain` alternative instead with `confidence="low"` (`state="review_recommended"`).
  - Strict-mode HTML failures that do not convert do not emit diagnostics; `dead-letter diagnostics` reports `html_markdown_failed` with a hint that names the recovery flags.
- `warnings`: list of `code`, `message`, `severity`. MCP responses use a fixed `message` for each code, and `diagnostic_warning` for a code the server does not recognize
- `stripped_images`: list of `{category, reason, reference}` objects for images removed by `strip_signature_images` or `strip_tracking_pixels`. The key is omitted when nothing was stripped. An image is listed because it was removed from the Markdown; with `source_handling="delete"`, the file of an inline image listed here is still kept in the bundle's `attachments/`.
  - `category`: `signature_image | tracking_pixel`
  - `reason`: detection layer that matched (e.g., `gmail_signature_wrapper`, `front_signature_wrapper`, `thunderbird_signature_wrapper`, `apple_mail_signature_wrapper`, `gmail_mail_sig_url`, `filename_pattern:logo`, `structural_boundary_extension`, `dimension_heuristic`, `hidden_image`). Filename patterns are checked in a fixed order (`logo`, `banner`, `signature`, `spacer`, `pixel`, `separator`, then social-network names, then `icon`, `badge`); when several match, the first one names the reason
  - `reference`: the image `src` or CID that was stripped. Never present in MCP responses
- `stripped_hidden_text`: `{count, reasons}` populated when `strip_hidden_text` is enabled (the default) and hidden text was removed. The key is omitted when nothing was stripped.
  - `count`: number of hidden-text blocks/runs or invisible-Unicode runs removed or rewritten (one per contiguous run per reason). A hidden block without text counts when it holds an image with `alt` or `title` text or a link with a `title`, whatever the reason; the address of a link counts only for `html_not_rendered`. A block with none of these is removed without being counted.
  - `reasons`: sorted, de-duplicated labels such as `css_display_none`, `html_not_rendered`, `html_hidden_attr`, `css_mso_hide`, `css_opacity_zero`, `css_opacity_low`, `css_offscreen_position`, `css_transform_scale_zero`, `css_transform_scale_low`, `css_content_visibility_hidden`, `css_visibility_hidden`, `css_font_size_zero`, `css_font_size_tiny`, `css_zero_size_clip`, `css_clip_hidden`, `css_offscreen_indent`, `css_color_transparent`, `css_matching_bg_color`, `unicode_tag_smuggling`, `unicode_variation_selector`, `unicode_invisible_format`, `unicode_bidi_control`
  - No-payload-echo guarantee: only the count and reason labels are reported. The stripped text is never placed in diagnostics, warnings, logs, or errors.
- `attachments`: `{referenced, retained}` counts, populated when the message has attachments eligible for retention. The key is omitted when there are none.
  - `referenced`: attachment count before any filtering pass — this includes `filter_images` exclusions (signature-image/tracking-pixel layers), so a stripped image is still counted
  - `retained`: attachment count written to the rendered output and bundle. With `source_handling="delete"`, also in a dry run, it includes stripped inline signature images, so it equals `referenced` when every payload was recovered
  - A `retained < referenced` gap means attachments were dropped; pair it with the `attachment_reference_without_attachments` warning, or with `attachment_discarded_with_source_deleted` when `source_handling="delete"`, for a machine-detectable signal. An attachment whose payload could not be recovered for bundle writing also reports a `mime_defect`.

## State Meanings

- `normal`
  - Conversion completed without low-confidence or warning flags.
  - A plain-text-only message may still report `segmentation_path="plain_fallback"` here.
  - Typical operator action: none.
- `degraded`
  - Conversion succeeded, but the pipeline recorded recoverable quality warnings.
  - Typical operator action: skim the output before filing it away.
- `review_recommended`
  - Conversion succeeded, but confidence is low enough that the Markdown should be reviewed before relying on it.
  - Typical operator action: compare `message.md` against the source `.eml`.

## Confidence Meanings

- `high`
  - Strong structure signals were available.
  - Example: Gmail, Outlook, Proton, Yahoo, or supported Front quote boundaries were recognized directly.
- `medium`
  - Conversion succeeded on a standard path without strong provider-specific evidence.
- `low`
  - The pipeline had enough uncertainty that operator review is recommended.

## Warning Categories

Warning codes emitted by the pipeline:

- `mime_defect` — structural MIME parsing defects (e.g., malformed headers, encoding issues) recovered during parsing, including an attachment whose payload could not be recovered for bundle writing or whose decoded prefix was retained after invalid trailing base64 data
- `format_flowed_unmapped` — the text of a `text/plain` body part that declares `format=flowed` could not be matched to its part, so its line breaks are kept as sent instead of being unwrapped. Attached text files do not cause it
- `attachment_parser_disagreement` — stdlib MIME parsing found more named attachments than `mailparser`; the stdlib attachments are added to mail-parser's list instead of replacing it
- `attachment_reference_without_attachments` — rendered message body references attached files, but no retained attachments were extracted (for a `.msg` file, no attached messages either)
- `attachment_discarded_with_source_deleted` — `source_handling="delete"` removed the source `.eml`, but the payload of one or more attachment parts could not be recovered (`retained < referenced`, with a `mime_defect`), so bytes were permanently lost; severity `warning`. A stripped inline signature image does not cause it, because its file is [kept when the source is deleted](contracts-core.md#inline-images-when-the-source-is-deleted). Not emitted on dry runs, which never delete the source or discard bytes.
- `attachment_extraction_failed` — a command of the caller's [`attachment_extractor`](contracts-core.md#attachment-text-extraction) could not be started, or exited with a nonzero status. Like the next three, it is only emitted when a Python caller passes an extractor; its message holds a count, never a filename, a path or output of the command. The Markdown has a notice for each attachment without text, and the attachment itself is unchanged. An attachment of a configured type whose payload cannot be decoded gives `mime_defect` instead; damage in any other attachment gives no warning because of the extractor
- `attachment_extraction_timeout` — an extractor command was stopped because of `timeout_seconds`, `total_timeout_seconds` or `cpu_seconds`; its partial output was discarded
- `attachment_extraction_budget_exceeded` — an attachment was not read because a size, count, text or total time limit was reached, or its command was stopped because it printed more than `max_stdout_bytes`
- `attachment_extraction_truncated` — extracted text was cut at `max_output_chars` or `max_total_output_chars`; the text before the cut is shown
- `calendar_summary_skipped` — one or more `text/calendar` or `application/ics` parts exceeded the 2 MiB (2,097,152 decoded bytes, before line unfolding and charset conversion) parse cap, so no front matter `calendar` summary was produced for them; the attachment listing is unchanged
- `calendar_date_unreadable` — one or more calendar `DTSTART` or `DTEND` values could not be parsed as dates. An unreadable `DTSTART` leaves its event summarized in the front matter `calendar` list without dates (a readable `DTEND` is not shown on its own); an unreadable `DTEND` drops only the end. The event's summary text is kept. A repeated `DTSTART` or `DTEND`, or a value that is not a single date (such as `VALUE=PERIOD`), is omitted without this warning
- `calendar_text_truncated` — calendar event text was over a size limit: a description shown in a `## Calendar event` section was cut, an organizer, attendee, location, `RRULE` or time zone name was cut, a line of such text was over 65,536 characters, or the limit for all such text of a message was reached and the rest was left out. The calendar attachment is unchanged. An attendee list that stops at 50 entries does not cause it, because `attendee_count` holds the full number, and neither does a long `SUMMARY`
- `html_depth_flattened` — HTML nested deeper than 512 elements or 64 blockquotes was flattened; text is kept and formatting is reduced
- `html_depth_limit` — the renderer hit its traversal-depth limit, so block-separated text was used
- `html_content_skipped` — the renderer reported truncated input, so block-separated text was used
- `html_markdown_failed` — HTML-to-Markdown conversion panicked; plain-text fallback was used
- `html_markdown_repaired` — HTML-to-Markdown conversion initially panicked, then succeeded on the explicit repair retry path
- `empty_visible_html_plain_text_fallback` — the selected HTML body (or an HTML `multipart/alternative` branch beside other body parts) produced no visible Markdown (blank HTML or all content hidden/stripped), so the `text/plain` alternative was rendered instead; escalates confidence to `low` (`review_recommended`)
- `attached_message_empty_visible_html_plain_text_fallback` — one or more rendered attached (or nested attached) `message/rfc822` sections had an HTML body or branch with no visible Markdown and rendered their `text/plain` alternative instead; preserves the outer body's fields while escalating document confidence to `low` (`review_recommended`)
- `inline_image_embed_skipped` — with `embed_inline_images=True`, one or more surviving rendered inline `cid:` targets were not embedded as `data:` URIs (disallowed non-raster media type, magic-byte mismatch, undecodable payload, duplicate or ambiguous Content-ID, or per-image/cumulative/repeat/occurrence output budget exceeded); the `cid:` references remain unchanged and recoverable attachment bytes are unaffected (subject to independent image filtering or MIME decode defects)
- `encrypted_body_unreadable` — one or more S/MIME (`enveloped-data`, `authEnveloped-data`) or OpenPGP/MIME parts are encrypted. Nothing is decrypted: the body holds a fixed omission notice and, when recoverable, the original ciphertext is kept as an attachment. The notice names that attachment only when there is one
- `smime_opaque_unreadable` — one or more S/MIME packages could not be shown: an opaque signature that is corrupt, incomplete, oversized, nested more than 3 deep, detached from the content it signs, or holds something other than a MIME message, or a package of unknown type or in a multipart that cannot be split. The body holds an omission notice and, when recoverable, the original bytes are kept as an attachment
- `smime_compressed_unreadable` — one or more S/MIME `compressed-data` parts were left compressed, always, as a guard against decompression bombs. The body holds an omission notice and, when recoverable, the original bytes are kept as an attachment
- `inline_pgp_encrypted` — a whole `text/plain` part that is shown, also in place of HTML with nothing visible, is one armored OpenPGP message. The armor is shown as received, with a notice. Text that only mentions or quotes such a block does not count
- `amp_only_no_static_fallback` — a `text/x-amp-html` part has no static HTML or plain-text body beside it with anything visible after filtering. The AMP is not shown and, when recoverable, is kept as an attachment. AMP mail with a static body gives no warning
- `emlx_metadata_unreadable` — the property list of an Apple Mail [`.emlx` file](contracts-core.md#apple-mail-emlx-files) is missing, malformed, binary, over 1 MiB, contains an internal DTD subset or XML entity declarations, or is not a genuine `<plist>` root with one `<dict>` child; the message is converted and front matter `source_emlx` holds only `partial`
- `emlx_partial_content_missing` — the source is a `.partial.emlx` file, so message content or attachments that Apple Mail did not store in it may be missing. Emitted for every such file; single-message conversion never looks up sibling Apple Mail `Attachments` directories
- `emlx_trailing_bytes` — an `.emlx` file holds other bytes between the declared message and its property list, or after the property list. They are not converted, so a wrong byte count can also mean that the end of the message is missing; destructive deletion (`--delete-eml` and bundle `source_handling="delete"`) is refused with `delete_ambiguous_emlx_unsupported`, while bundle `source_handling="move"` remains permitted because it retains the original bytes
- `msg_rtf_unreadable` — the compressed RTF body of an Outlook [`.msg` file](contracts-core.md#outlook-msg-files) is damaged or over its 16 MiB limit, so the body comes from the other properties and can be plain text or empty. Also for the RTF body of a TNEF part, when it was needed
- `msg_external_reference_attachment` — one or more attachments of a `.msg` file are only paths or links to files outside it. They are listed by name; nothing outside the file is opened. Also for a TNEF part
- `msg_ole_attachment_skipped` — one or more embedded OLE objects of a `.msg` file or TNEF part are listed by name but not read
- `msg_embedded_limit_exceeded` — attached Outlook messages, and messages forwarded inside an S/MIME attachment, over their joint limit of 16 in a `.msg` file or nested more than 3 deep were not rendered. In a message with TNEF parts, attached Outlook messages, TNEF parts inside others (depth only) and attached MIME messages count together
- `msg_part_unreadable` — one or more recipients, attachments or attached messages of a `.msg` file are damaged and were left out; the name of a damaged attachment can still be listed
- `msg_budget_exceeded` — attachments, attached messages or recipients of a `.msg` file over its [size or part limits](contracts-core.md#msg-limits) were left out; recipients then come from the headers or display names. When the outer message itself is over a limit, this is the conversion's `error_code` instead
- `tnef_unreadable` — one or more [Outlook TNEF (`winmail.dat`) parts](contracts-core.md#outlook-tnef-winmaildat-parts) are damaged, cut short, empty, or declared as TNEF without being it. Nothing in them is used; when recoverable, the original bytes are kept as an attachment. When the message shows no body of its own, `confidence` is `low`, `state` is `review_recommended`, and the body holds an omission notice
- `tnef_budget_exceeded` — one or more TNEF parts, or attached messages in them, are over the limits on size or number of parts that all TNEF parts of a message share, and were not read. A whole part over them is treated like an unreadable one
- `tnef_part_unreadable` — some properties, attachments or attached messages inside a readable TNEF part are damaged and were left out. When that can include the body and no other is visible, the notice, `confidence` and `state` are those of `tnef_unreadable`
- `metadata_truncated` — an address header listed more than 256 mailboxes, held one over 2,000 bytes or more than 64 KiB of them, or `In-Reply-To` or `References` listed more than 128 identifiers, so the structured `metadata` keeps only the first ones or the start of the long one. Emitted only by the Python `convert_bytes()` and `convert_stream()`, which return that metadata; the Markdown is unchanged

The five S/MIME, OpenPGP and AMP codes above set `confidence` to `low` and `state` to `review_recommended`. They also cover attached messages shown as sections: a separate warning with the same code then starts with "in attached messages". A malformed `multipart/signed` or `multipart/encrypted` (also one without its required `protocol` parameter), a multipart holding security or AMP parts that cannot be split, a security or AMP part whose base64 cannot be decoded, or an `smime-type` that contradicts the package's own content type, is a `mime_defect`. A well-formed signature gives no warning, and no code means that a signature was or was not valid: none is ever verified. See [Signed, encrypted and AMP messages](contracts-core.md#signed-encrypted-and-amp-messages).

The `msg_*` codes also apply to messages in an Outlook `.pst` archive, which are read in the same way.

`pst_*` codes and `ost_unsupported` are not warnings. They are the error codes of a `.pst` run or of one message in it, such as `pst_worker_crashed`, `pst_message_timeout` or `pst_backend_unavailable`; a message that fails has no diagnostics. Items that are not mail are counted in `skipped_non_mail` and get no code. See [Outlook `.pst` archives](contracts-core.md#outlook-pst-archives).

Warnings are additive. The pipeline prefers preserving extra content over deleting potentially authored content.

## Common Outcomes

These examples show the core, `dead-letter diagnostics` and report form. MCP responses differ in `warnings[].message` and `stripped_images[].reference` as described above.

### HTML conversation segmented normally

```json
{
  "state": "normal",
  "selected_body": "html",
  "segmentation_path": "html",
  "client_hint": "gmail",
  "confidence": "high",
  "fallback_used": null,
  "warnings": []
}
```

### Plain-text message on the normal path

```json
{
  "state": "normal",
  "selected_body": "plain",
  "segmentation_path": "plain_fallback",
  "client_hint": "generic",
  "confidence": "medium",
  "fallback_used": "plain_text_reply_parser",
  "warnings": []
}
```

### Review recommended after low-confidence HTML fallback

```json
{
  "state": "review_recommended",
  "selected_body": "html",
  "segmentation_path": "plain_fallback",
  "client_hint": "gmail",
  "confidence": "low",
  "fallback_used": "plain_text_reply_parser",
  "warnings": []
}
```

### Degraded after operator-enabled HTML failure fallback

```json
{
  "state": "degraded",
  "selected_body": "html",
  "segmentation_path": "plain_fallback",
  "client_hint": "generic",
  "confidence": "low",
  "fallback_used": "html_failure_plain_text_fallback",
  "warnings": [
    {
      "code": "html_markdown_failed",
      "message": "html-to-markdown panic during conversion: ...",
      "severity": "warning"
    }
  ]
}
```

### Degraded after explicit HTML repair retry

```json
{
  "state": "degraded",
  "selected_body": "html",
  "segmentation_path": "html",
  "client_hint": "generic",
  "confidence": "medium",
  "fallback_used": "html_markdown_panic_repaired",
  "warnings": [
    {
      "code": "html_markdown_repaired",
      "message": "html-to-markdown panic during conversion: ...",
      "severity": "warning"
    }
  ]
}
```

### Normal with stripped hidden text

```json
{
  "state": "normal",
  "selected_body": "html",
  "segmentation_path": "html",
  "client_hint": null,
  "confidence": "high",
  "fallback_used": null,
  "warnings": [],
  "stripped_hidden_text": {"count": 3, "reasons": ["css_display_none", "unicode_tag_smuggling"]}
}
```

### Normal with stripped signature images

```json
{
  "state": "normal",
  "selected_body": "html",
  "segmentation_path": "html",
  "client_hint": "gmail",
  "confidence": "high",
  "fallback_used": null,
  "warnings": [],
  "stripped_images": [
    {"category": "signature_image", "reason": "gmail_signature_wrapper", "reference": "cid:logo.png"},
    {"category": "tracking_pixel", "reason": "dimension_heuristic", "reference": "https://t.example.com/pixel.gif"}
  ]
}
```

### Supported Front quote boundaries

Front-originated HTML is treated as high-confidence only when the parser finds
`blockquote.front-blockquote`. Generated companion classes on that blockquote
are allowed. Tracking pixels before the quote boundary do not affect quote
segmentation. Content inside the Front blockquote, including nested Gmail,
Outlook, or Front quote markup, is treated as quoted thread content. Siblings
after the Front blockquote are preserved as authored body content unless another
recognized parser rule handles them separately.

### Normal with a retained attachment

An Outlook/Exchange message whose real attachment carries a `Content-ID` alongside a stripped
inline signature image. The attachment is retained; the signature image is stripped.

```json
{
  "state": "normal",
  "selected_body": "html",
  "segmentation_path": "html",
  "client_hint": "outlook",
  "confidence": "high",
  "fallback_used": null,
  "warnings": [],
  "stripped_images": [
    {"category": "signature_image", "reason": "filename_pattern:logo", "reference": "cid:sig-logo"}
  ],
  "attachments": {"referenced": 1, "retained": 1}
}
```

## Stripped Content and State

`stripped_images` and `stripped_hidden_text` do not affect `state`; stripping is
expected behavior when enabled. `stripped_images` entries correspond to assets
removed from the rendered Markdown. Inline images among them are also absent from
the bundle's attachment files, unless `source_handling="delete"` removed the
source: then their files are kept.

## Thread Mode

- `thread_mode="structured"` adds per-message section headers for prior replies and forwarded messages. Gmail HTML forwards and plain-text forward separators are kept in latest mode as well, including a `>`-quoted text/plain forward that opens a quote block outside reply history. See [Thread history](contracts-core.md#thread-history) for the exact rules. Thread handling adds no diagnostic codes; attribution-parse failures emit `logging.DEBUG` on logger `dead_letter.core.attribution`.
