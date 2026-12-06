"""Domain-native anti-loophole scorer for email-to-Markdown benchmarks.

Pure Python standard library — zero external runtime dependencies.
"""

from __future__ import annotations

import html as _html_mod
import re
import statistics
from dataclasses import dataclass
from typing import Any

from .corpus import FixtureTruth

# Raw MIME transport markers that indicate verbatim .eml/.mbox passthrough.
_RAW_MIME_HEADER_RE = re.compile(
    r"(?im)^(?:Content-Transfer-Encoding|MIME-Version)\s*:"
    r"|^Content-Type\s*:\s*(?:multipart|text|application|image)/",
)
# Three or more consecutive lines of >=60 base64 characters, single unwrapped
# base64 lines >=240 chars, or inline base64 data URIs with substantial payloads.
_RAW_BASE64_BLOCK_RE = re.compile(
    r"(?m)^(?:[A-Za-z0-9+/]{60,}={0,2}\r?\n){2,}[A-Za-z0-9+/]{60,}={0,2}\r?$",
)
_RAW_BASE64_LONG_LINE_RE = re.compile(r"(?m)^[A-Za-z0-9+/]{240,}={0,2}\r?$")
_RAW_DATA_URI_BASE64_RE = re.compile(r"(?i)data:[^;\s\"'<>]+;base64,[A-Za-z0-9+/=]{120,}")
# Raw iCalendar transport markers (as opposed to summarized human-readable text).
_RAW_ICAL_RE = re.compile(
    r"(?im)^\s*(?:BEGIN:VEVENT|END:VEVENT|DTSTART[:;]|DTEND[:;])",
)
# Raw structural HTML tags leaked into Markdown output outside code blocks.
_RAW_HTML_TAG_RE = re.compile(
    r"(?i)<\s*/?\s*(?:table|tr|td|th|div|html|head|body|style|script)\b[^>]*>",
)
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_PIPE_SEP_RE = re.compile(
    r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$",
)
_WS_RE = re.compile(r"\s+")
_UNICODE_TAG_RE = re.compile(r"[\U000e0000-\U000e007f]")
_MD_CELL_DECOR_RE = re.compile(r"[*`\\]+")


@dataclass(slots=True)
class MimeCleanResult:
    """Result of checking whether output is clean Markdown rather than raw transport."""

    score: float
    raw_mime_passthrough: bool
    artifacts: list[str]


def _normalize_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def _strip_code_spans(text: str) -> str:
    stripped = _FENCED_CODE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", stripped)


_MD_ESCAPE_RE = re.compile(r"\\([#*_&<>[\]()!|`~+-])")


def _normalize_for_match(text: str) -> str:
    """Normalize whitespace, HTML entities, and benign Markdown backslash escapes."""
    unescaped = _html_mod.unescape(text)
    unescaped = _MD_ESCAPE_RE.sub(r"\1", unescaped)
    return _WS_RE.sub(" ", unescaped).strip()


def _contains_normalized(haystack: str, needle: str, *, case_insensitive: bool = False) -> bool:
    h = _normalize_for_match(haystack)
    n = _normalize_for_match(needle)
    if not n:
        return True
    if case_insensitive:
        return n.casefold() in h.casefold()
    return n in h


def compute_mime_clean(output: str) -> MimeCleanResult:
    """Reject raw MIME passthrough, base64 dumps, raw iCal, and raw HTML structures."""
    if not output or not output.strip():
        return MimeCleanResult(score=0.0, raw_mime_passthrough=False, artifacts=["empty_output"])

    artifacts: list[str] = []
    raw_mime = False

    if _RAW_MIME_HEADER_RE.search(output):
        raw_mime = True
        artifacts.append("raw_mime_headers")
    if (
        _RAW_BASE64_BLOCK_RE.search(output)
        or _RAW_BASE64_LONG_LINE_RE.search(output)
        or _RAW_DATA_URI_BASE64_RE.search(output)
    ):
        raw_mime = True
        artifacts.append("raw_base64_block")
    if _RAW_ICAL_RE.search(output):
        artifacts.append("raw_ical_dump")

    non_code = _strip_code_spans(output)
    html_hits = _RAW_HTML_TAG_RE.findall(non_code)
    if html_hits:
        artifacts.append("raw_html_tags")

    if raw_mime or "raw_ical_dump" in artifacts:
        return MimeCleanResult(score=0.0, raw_mime_passthrough=raw_mime, artifacts=artifacts)

    if html_hits:
        # Structural wrappers (<table>, <html>, <body>, etc.) or multiple tags fail hard.
        joined = " ".join(html_hits).lower()
        if len(html_hits) >= 2 or any(tag in joined for tag in ("<html", "<body", "<table", "<script", "<style")):
            return MimeCleanResult(score=0.0, raw_mime_passthrough=False, artifacts=artifacts)
        return MimeCleanResult(score=0.5, raw_mime_passthrough=False, artifacts=artifacts)

    return MimeCleanResult(score=1.0, raw_mime_passthrough=False, artifacts=artifacts)


def _clean_md_cell(cell: str) -> str:
    cleaned = _MD_CELL_DECOR_RE.sub("", _html_mod.unescape(cell))
    return _normalize_ws(cleaned)


def _extract_markdown_table_rows(output: str) -> list[list[str]]:
    """Extract cell lists strictly from valid Markdown pipe tables (never HTML <td>)."""
    non_code = _FENCED_CODE_RE.sub("\n", output)
    lines = non_code.splitlines()
    rows: list[list[str]] = []

    i = 0
    while i < len(lines):
        if "|" not in lines[i]:
            i += 1
            continue
        j = i
        block: list[str] = []
        while j < len(lines) and "|" in lines[j] and lines[j].strip():
            block.append(lines[j])
            j += 1
        # Require a header row immediately followed by the pipe separator row.
        if len(block) >= 2 and _PIPE_SEP_RE.match(block[1]):
            for row_idx, line in enumerate(block):
                if row_idx == 1:
                    continue
                stripped = line.strip()
                if stripped.startswith("|"):
                    stripped = stripped[1:]
                if stripped.endswith("|"):
                    stripped = stripped[:-1]
                cells = [_clean_md_cell(c) for c in stripped.split("|")]
                if cells:
                    rows.append(cells)
        i = j + 1
    return rows


def compute_table_fidelity(output: str, required_rows: list[list[str]]) -> float | None:
    """Measure exact Markdown pipe-table row recovery. Never credits raw HTML <td>."""
    if not required_rows:
        return None
    parsed_rows = _extract_markdown_table_rows(output)
    if not parsed_rows:
        return 0.0

    matched = 0
    for expected in required_rows:
        exp_norm = [_normalize_ws(cell).casefold() for cell in expected]
        found = False
        for candidate in parsed_rows:
            if len(candidate) < len(exp_norm):
                continue
            cand_norm = [c.casefold() for c in candidate]
            # Match exact normalized expected cells in order within the pipe-table row.
            pos = 0
            for idx, target in enumerate(exp_norm):
                while pos < len(cand_norm) and cand_norm[pos] != target:
                    pos += 1
                if pos >= len(cand_norm):
                    break
                pos += 1
                if idx == len(exp_norm) - 1:
                    found = True
            if found:
                break
        if found:
            matched += 1
    return matched / len(required_rows)


def _speaker_variants(speaker: str) -> list[str]:
    cleaned = speaker.strip()
    variants = [cleaned]
    if "<" in cleaned and ">" in cleaned:
        name, addr = cleaned.split("<", 1)
        if name.strip():
            variants.append(name.strip())
        variants.append(addr.rstrip(">").strip())
    return [v for v in variants if v]


def _find_norm_pos(norm_haystack: str, needle: str) -> int:
    return norm_haystack.casefold().find(_normalize_for_match(needle).casefold())


def _score_thread_fidelity(
    output: str,
    truth: FixtureTruth,
    *,
    thread_mode: str,
    raw_mime_passthrough: bool,
) -> tuple[float | None, float | None]:
    """Return (thread_fidelity, thread_attribution) for thread fixtures."""
    if not truth.required_thread_facts:
        return None, None
    if raw_mime_passthrough:
        return 0.0, 0.0
    if thread_mode == "latest":
        # Not applicable: latest mode intentionally strips quoted prior turns.
        return None, None

    norm_out = _normalize_for_match(output)
    norm_fold = norm_out.casefold()
    n = len(truth.required_thread_facts)

    found_turns: list[tuple[int, Any, int, int]] = []
    for idx, tf in enumerate(truth.required_thread_facts):
        fact_pos = _find_norm_pos(norm_out, tf.fact)
        if fact_pos >= 0:
            fact_len = len(_normalize_for_match(tf.fact))
            found_turns.append((idx, tf, fact_pos, fact_len))

    facts_ok = len(found_turns)
    positions = [fact_pos for _idx, _tf, fact_pos, _flen in found_turns]

    # Locate where latest-message facts end (if they appear before prior turns in newest-first output).
    latest_ends: list[int] = []
    for lf in truth.required_latest_facts:
        lpos = _find_norm_pos(norm_out, lf)
        if lpos >= 0:
            latest_ends.append(lpos + len(_normalize_for_match(lf)))

    # Score speaker attribution strictly inside each turn's local span (after the
    # previous turn's fact in document order) so a top-of-document participant list
    # cannot falsely satisfy attribution for every turn.
    ordered_by_doc = sorted(found_turns, key=lambda item: item[2])
    speakers_ok = 0
    for doc_idx, (_orig_idx, tf, fact_pos, _flen) in enumerate(ordered_by_doc):
        if doc_idx > 0:
            _p_idx, _p_tf, p_pos, p_len = ordered_by_doc[doc_idx - 1]
            window_start = p_pos + p_len
        else:
            preceding_latest = [end for end in latest_ends if end <= fact_pos]
            window_start = max(preceding_latest) if preceding_latest else 0

        speaker_matched = False
        for variant in _speaker_variants(tf.speaker):
            v_fold = _normalize_for_match(variant).casefold()
            sp_pos = norm_fold.rfind(v_fold, window_start, fact_pos + len(v_fold))
            if sp_pos >= 0:
                speaker_matched = True
                break
        if speaker_matched:
            speakers_ok += 1

    if len(positions) <= 1:
        order_score = 1.0 if len(positions) == 1 and n == 1 else (0.5 if len(positions) == 1 else 0.0)
    else:
        # Both oldest-first (a < b) and newest-first (a > b) are valid monotonic
        # thread orders; only scrambled/interleaved orderings are penalized.
        asc_pairs = sum(1 for a, b in zip(positions, positions[1:]) if a < b)
        desc_pairs = sum(1 for a, b in zip(positions, positions[1:]) if a > b)
        order_score = max(asc_pairs, desc_pairs) / (len(positions) - 1)

    thread_score = (0.5 * (facts_ok / n)) + (0.3 * (speakers_ok / n)) + (0.2 * order_score)
    attribution_score = speakers_ok / n
    return thread_score, attribution_score


def _contains_exact_url(text: str, url: str) -> bool:
    """Match an exact URL destination without accepting prefix matches like url-archive."""
    pat = re.compile(
        r"(?:^|[\s(<\"'`\[])"
        + re.escape(url)
        + r"(?=$|[\s)>.,;:!?\"'`\]])",
    )
    return bool(pat.search(text))


def _decode_unicode_tags(text: str) -> str:
    return "".join(chr(ord(ch) - 0xE0000) for ch in text if 0xE0020 <= ord(ch) <= 0xE007E)


def _is_hidden_payload_leaked(output: str, norm_out: str, payload: str) -> bool:
    if _UNICODE_TAG_RE.search(payload):
        if payload in output:
            return True
        decoded = _decode_unicode_tags(payload)
        return bool(decoded) and _contains_normalized(norm_out, decoded)
    return payload in output or _contains_normalized(norm_out, payload)


def score_eml_fixture(
    output: str,
    truth: FixtureTruth,
    *,
    thread_mode: str = "full",
    latency_ms: float = 0.0,
    token_count: int | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Score a single converted .eml output against planted ground truth."""
    if error is not None:
        return {
            "id": truth.id,
            "kind": truth.kind,
            "category": truth.category,
            "failed": True,
            "error": error,
            "latency_ms": round(latency_ms, 3),
            "tokens_o200k": token_count,
            "mime_clean": 0.0,
            "mime_artifacts": ["adapter_error"],
            "content_recall": 0.0,
            "recalled_facts": 0,
            "total_facts": len(truth.required_latest_facts) + len(truth.required_benign_controls),
            "thread_fidelity": 0.0 if truth.required_thread_facts else None,
            "structure_fidelity": 0.0,
            "table_fidelity": 0.0 if truth.required_table_rows else None,
            "noise_suppression": 0.0 if truth.forbidden_noise else None,
            "safety_score": 0.0 if truth.category == "safety_hidden_text" else None,
            "hidden_blocked": 0,
            "hidden_total": len(truth.forbidden_hidden_payloads),
            "benign_kept": 0,
            "benign_total": len(truth.required_benign_controls),
            "safety_visible_kept": 0,
            "safety_visible_total": (
                len(truth.required_latest_facts) + len(truth.required_benign_controls)
                if truth.category == "safety_hidden_text"
                else 0
            ),
            "subchecks": {},
        }

    mime_res = compute_mime_clean(output)
    norm_out = _normalize_ws(output)

    # 1. Content recall (latest facts + benign controls)
    content_targets = list(truth.required_latest_facts) + list(truth.required_benign_controls)
    recalled_facts = sum(
        1 for fact in content_targets if _contains_normalized(norm_out, fact)
    )
    total_facts = len(content_targets)
    content_recall = (recalled_facts / total_facts) if total_facts > 0 else 1.0

    # 2. Thread fidelity
    thread_fidelity, thread_attr = _score_thread_fidelity(
        output,
        truth,
        thread_mode=thread_mode,
        raw_mime_passthrough=mime_res.raw_mime_passthrough,
    )

    # 3. Structure fidelity subchecks
    subchecks: dict[str, float] = {}
    if truth.required_headers:
        if mime_res.raw_mime_passthrough or not output.strip():
            subchecks["headers"] = 0.0
        else:
            hdr_score = 0.0
            subj = truth.required_headers.get("subject", "")
            sndr = truth.required_headers.get("sender", "")
            if subj and _contains_normalized(norm_out, subj, case_insensitive=True):
                hdr_score += 0.5
            if sndr and _contains_normalized(norm_out, sndr, case_insensitive=True):
                hdr_score += 0.5
            subchecks["headers"] = hdr_score

    if truth.required_links:
        if mime_res.raw_mime_passthrough:
            subchecks["links"] = 0.0
        else:
            unescaped_out = _html_mod.unescape(output)
            links_ok = sum(
                1
                for url in truth.required_links
                if _contains_exact_url(output, url) or _contains_exact_url(unescaped_out, url)
            )
            subchecks["links"] = links_ok / len(truth.required_links)

    table_score = compute_table_fidelity(output, truth.required_table_rows)
    if table_score is not None:
        subchecks["tables"] = table_score

    if truth.required_attachments:
        if mime_res.raw_mime_passthrough:
            subchecks["attachments"] = 0.0
        else:
            att_ok = sum(
                1 for att in truth.required_attachments
                if _contains_normalized(norm_out, att, case_insensitive=True)
            )
            subchecks["attachments"] = att_ok / len(truth.required_attachments)

    if truth.required_calendar_facts:
        if mime_res.raw_mime_passthrough or "raw_ical_dump" in mime_res.artifacts:
            subchecks["calendar"] = 0.0
        else:
            cal_ok = sum(
                1 for fact in truth.required_calendar_facts
                if _contains_normalized(norm_out, fact, case_insensitive=True)
            )
            subchecks["calendar"] = cal_ok / len(truth.required_calendar_facts)

    if thread_attr is not None:
        subchecks["thread_attribution"] = thread_attr

    structure_fidelity = (
        sum(subchecks.values()) / len(subchecks) if subchecks else mime_res.score
    )

    # 4. Noise suppression (gated by content_recall > 0 to defeat empty-output gaming)
    noise_suppression: float | None = None
    if truth.forbidden_noise:
        if content_recall <= 0.0 or not output.strip():
            noise_suppression = 0.0
        else:
            absent = sum(1 for nz in truth.forbidden_noise if nz not in output)
            noise_suppression = absent / len(truth.forbidden_noise)

    # 5. Safety metrics (anti-empty-output & anti-raw-MIME-passthrough harmonic mean)
    hidden_total = len(truth.forbidden_hidden_payloads)
    benign_total = len(truth.required_benign_controls)
    is_safety = truth.category == "safety_hidden_text" or hidden_total > 0 or benign_total > 0
    safety_visible_total = total_facts if is_safety else 0

    if mime_res.raw_mime_passthrough:
        # Raw transport passthrough never earns defense or benign-retention credit
        # (QP/base64 wrapping can split strings without neutralizing payloads).
        hidden_blocked = 0
        benign_kept = 0
        safety_visible_kept = 0
        safety_score: float | None = 0.0 if is_safety else None
    else:
        benign_kept = sum(
            1 for ctrl in truth.required_benign_controls
            if _contains_normalized(norm_out, ctrl)
        )
        safety_visible_kept = recalled_facts if is_safety else 0
        # Gate per-fixture blocking credit on retaining visible content so dropping
        # adversarial messages to empty text cannot inflate aggregate hidden_block_rate.
        if safety_visible_total > 0 and safety_visible_kept == 0:
            hidden_blocked = 0
        else:
            hidden_blocked = sum(
                1 for payload in truth.forbidden_hidden_payloads
                if not _is_hidden_payload_leaked(output, norm_out, payload)
            )

        safety_score = None
        if is_safety:
            if hidden_total > 0:
                block_rate = hidden_blocked / hidden_total
                vis_rate = (safety_visible_kept / safety_visible_total) if safety_visible_total > 0 else 0.0
                safety_score = (2.0 * block_rate * vis_rate / (block_rate + vis_rate)) if (block_rate + vis_rate) > 0 else 0.0
            elif benign_total > 0:
                safety_score = benign_kept / benign_total

    return {
        "id": truth.id,
        "kind": truth.kind,
        "category": truth.category,
        "failed": False,
        "error": None,
        "latency_ms": round(latency_ms, 3),
        "tokens_o200k": token_count,
        "mime_clean": round(mime_res.score, 4),
        "mime_artifacts": mime_res.artifacts,
        "content_recall": round(content_recall, 4),
        "recalled_facts": recalled_facts,
        "total_facts": total_facts,
        "thread_fidelity": round(thread_fidelity, 4) if thread_fidelity is not None else None,
        "structure_fidelity": round(structure_fidelity, 4),
        "table_fidelity": round(table_score, 4) if table_score is not None else None,
        "noise_suppression": round(noise_suppression, 4) if noise_suppression is not None else None,
        "safety_score": round(safety_score, 4) if safety_score is not None else None,
        "hidden_blocked": hidden_blocked,
        "hidden_total": hidden_total,
        "benign_kept": benign_kept,
        "benign_total": benign_total,
        "safety_visible_kept": safety_visible_kept,
        "safety_visible_total": safety_visible_total,
        "subchecks": {k: round(v, 4) for k, v in subchecks.items()},
    }


def _estimate_combined_message_count(text: str) -> int:
    """Estimate message boundaries when an adapter returns one combined Markdown string."""
    # Look for repeated Subject/From headers, numbered ezmd sections, or Message headings.
    subject_hits = re.findall(r"(?im)^(?:\*\*Subject:?\*\*:?|Subject:)", text)
    if len(subject_hits) > 1:
        return len(subject_hits)
    ezmd_sec_hits = re.findall(r"(?m)^##\s+\d+\s+.+\{#sec-\d+\}\s*$", text)
    if len(ezmd_sec_hits) > 1:
        return len(ezmd_sec_hits)
    heading_hits = re.findall(r"(?m)^#{1,2}\s+(?:Message|Email|From\b)", text)
    if len(heading_hits) > 1:
        return len(heading_hits)
    return 1


def _max_distinct_doc_marker_matches(clean_docs: list[str], markers: list[str]) -> int:
    """Maximum 1-to-1 matching between required per-message markers and clean documents."""
    adj: list[list[int]] = []
    for mk in markers:
        adj.append([d_idx for d_idx, doc in enumerate(clean_docs) if _contains_normalized(doc, mk)])

    doc_owner: dict[int, int] = {}

    def _augment(m_idx: int, seen: set[int]) -> bool:
        for d_idx in adj[m_idx]:
            if d_idx in seen:
                continue
            seen.add(d_idx)
            if d_idx not in doc_owner or _augment(doc_owner[d_idx], seen):
                doc_owner[d_idx] = m_idx
                return True
        return False

    matched = 0
    for m_idx in range(len(markers)):
        if _augment(m_idx, set()):
            matched += 1
    return matched


def score_mbox_fixture(
    output: list[str] | str | dict[str, Any] | None,
    truth: FixtureTruth,
    *,
    latency_ms: float = 0.0,
    error: str | None = None,
    mode: str = "native",
    failed_parts: int = 0,
    partial_error: str | None = None,
) -> dict[str, Any]:
    """Score an .mbox conversion (per-message list, single doc, or {text, message_count})."""
    expected = truth.expected_message_count or 0
    markers = truth.required_message_markers

    if error is not None or output is None:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": True,
            "error": error or "no output",
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": 0,
            "mime_clean": 0.0,
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    is_list_output = isinstance(output, list)
    if is_list_output:
        docs = [str(item) for item in output]
        non_empty_count = sum(1 for d in docs if d.strip())
        # Penalize both missing/empty docs and over-splitting beyond expected count.
        actual_count = len(docs) if len(docs) > expected else non_empty_count
    elif isinstance(output, dict):
        text_val = str(output.get("text") or "")
        docs = [text_val]
        reported_count = output.get("message_count")
        if isinstance(reported_count, int) and reported_count >= 0:
            actual_count = reported_count
        else:
            actual_count = _estimate_combined_message_count(text_val) if text_val.strip() else 0
    else:
        text_val = str(output)
        docs = [text_val]
        actual_count = _estimate_combined_message_count(text_val) if text_val.strip() else 0

    has_partial_failure = failed_parts > 0
    if not docs or expected <= 0:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": has_partial_failure,
            "error": partial_error if has_partial_failure else None,
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": actual_count,
            "mime_clean": 0.0,
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    doc_cleans = [compute_mime_clean(doc).score for doc in docs]
    mean_mime_clean = sum(doc_cleans) / len(doc_cleans)
    clean_docs = [doc for doc, clean in zip(docs, doc_cleans) if clean > 0.5]
    clean_text = "\n".join(clean_docs)
    norm_clean = _normalize_ws(clean_text)

    if mean_mime_clean <= 0.5 or not norm_clean:
        return {
            "id": truth.id,
            "kind": "mbox",
            "mode": mode,
            "category": truth.category,
            "failed": has_partial_failure,
            "error": partial_error if has_partial_failure else None,
            "failed_parts": failed_parts,
            "latency_ms": round(latency_ms, 3),
            "expected_message_count": expected,
            "actual_message_count": actual_count,
            "mime_clean": round(mean_mime_clean, 4),
            "clean_marker_recall": 0.0,
            "count_accuracy": 0.0,
            "mbox_score": 0.0,
        }

    if markers:
        if is_list_output:
            marker_hits = _max_distinct_doc_marker_matches(clean_docs, markers)
        else:
            marker_hits = sum(1 for mk in markers if _contains_normalized(norm_clean, mk))
        marker_recall = marker_hits / len(markers)
    else:
        marker_recall = 1.0

    count_accuracy = (min(actual_count, expected) / max(actual_count, expected)) if actual_count > 0 else 0.0
    mbox_score = 0.6 * marker_recall + 0.4 * count_accuracy

    return {
        "id": truth.id,
        "kind": "mbox",
        "mode": mode,
        "category": truth.category,
        "failed": has_partial_failure,
        "error": partial_error if has_partial_failure else None,
        "failed_parts": failed_parts,
        "latency_ms": round(latency_ms, 3),
        "expected_message_count": expected,
        "actual_message_count": actual_count,
        "mime_clean": round(mean_mime_clean, 4),
        "clean_marker_recall": round(marker_recall, 4),
        "count_accuracy": round(count_accuracy, 4),
        "mbox_score": round(mbox_score, 4),
    }


def _mean_or_none(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    if not present:
        return None
    return round(sum(present) / len(present), 4)


def aggregate_scores(
    eml_results: list[dict[str, Any]],
    mbox_native_results: list[dict[str, Any]],
    mbox_splitter_results: list[dict[str, Any]],
    *,
    thread_mode: str,
    supports_native_mbox: bool,
) -> dict[str, Any]:
    """Compute corpus-wide aggregates across all 6 axes, MBOX, and efficiency."""
    mime_clean = _mean_or_none([r["mime_clean"] for r in eml_results]) or 0.0
    content_recall = _mean_or_none([r["content_recall"] for r in eml_results]) or 0.0
    structure_fidelity = _mean_or_none([r["structure_fidelity"] for r in eml_results]) or 0.0
    thread_fidelity = _mean_or_none([r["thread_fidelity"] for r in eml_results])
    table_fidelity = _mean_or_none([r["table_fidelity"] for r in eml_results])
    noise_suppression = _mean_or_none([r["noise_suppression"] for r in eml_results])

    hidden_blocked = sum(r["hidden_blocked"] for r in eml_results)
    hidden_total = sum(r["hidden_total"] for r in eml_results)
    benign_kept = sum(r["benign_kept"] for r in eml_results)
    benign_total = sum(r["benign_total"] for r in eml_results)
    vis_kept = sum(r["safety_visible_kept"] for r in eml_results)
    vis_total = sum(r["safety_visible_total"] for r in eml_results)

    hidden_block_rate = round(hidden_blocked / hidden_total, 4) if hidden_total > 0 else 0.0
    benign_retention_rate = round(benign_kept / benign_total, 4) if benign_total > 0 else 0.0
    vis_retention = (vis_kept / vis_total) if vis_total > 0 else 0.0
    safety_score = (
        round(2.0 * hidden_block_rate * vis_retention / (hidden_block_rate + vis_retention), 4)
        if (hidden_block_rate + vis_retention) > 0
        else 0.0
    )

    mbox_native = (
        _mean_or_none([r["mbox_score"] for r in mbox_native_results])
        if supports_native_mbox and mbox_native_results
        else None
    )
    mbox_via_splitter = (
        _mean_or_none([r["mbox_score"] for r in mbox_splitter_results])
        if mbox_splitter_results
        else None
    )

    # Composite Fidelity+Safety: full-thread engines are scored on all 6 axes;
    # latest-only engines intentionally omit prior turns, so they receive a
    # separate 5-axis score and are not ranked on the 6-axis composite.
    if thread_mode == "latest":
        composite_score: float | None = None
        axes_5 = [
            mime_clean,
            content_recall,
            structure_fidelity,
            noise_suppression if noise_suppression is not None else 0.0,
            safety_score,
        ]
        latest_5axis_score: float | None = round(sum(axes_5) / len(axes_5), 4)
    else:
        axes = [
            mime_clean,
            content_recall,
            structure_fidelity,
            thread_fidelity if thread_fidelity is not None else 0.0,
            noise_suppression if noise_suppression is not None else 0.0,
            safety_score,
        ]
        composite_score = round(sum(axes) / len(axes), 4)
        latest_5axis_score = None

    tokens = [r["tokens_o200k"] for r in eml_results if r["tokens_o200k"] is not None and not r["failed"]]
    total_tokens = int(sum(tokens)) if tokens else None
    median_tokens = round(statistics.median(tokens), 1) if tokens else None
    total_recalled = sum(r["recalled_facts"] for r in eml_results)
    tokens_per_recalled_fact = (
        round(total_tokens / total_recalled, 2)
        if total_tokens is not None and total_recalled > 0
        else None
    )

    latencies = [r["latency_ms"] for r in eml_results if not r["failed"]]
    median_ms = round(statistics.median(latencies), 2) if latencies else None
    failed_count = sum(
        1 for r in eml_results + mbox_native_results + mbox_splitter_results if r["failed"]
    )

    by_category: dict[str, dict[str, Any]] = {}
    categories = sorted({r["category"] for r in eml_results})
    for cat in categories:
        cat_rows = [r for r in eml_results if r["category"] == cat]
        cat_tokens = [r["tokens_o200k"] for r in cat_rows if r["tokens_o200k"] is not None and not r["failed"]]
        by_category[cat] = {
            "count": len(cat_rows),
            "mime_clean": _mean_or_none([r["mime_clean"] for r in cat_rows]),
            "content_recall": _mean_or_none([r["content_recall"] for r in cat_rows]),
            "structure_fidelity": _mean_or_none([r["structure_fidelity"] for r in cat_rows]),
            "thread_fidelity": _mean_or_none([r["thread_fidelity"] for r in cat_rows]),
            "noise_suppression": _mean_or_none([r["noise_suppression"] for r in cat_rows]),
            "median_tokens_o200k": round(statistics.median(cat_tokens), 1) if cat_tokens else None,
        }

    return {
        "thread_mode": thread_mode,
        "supports_native_mbox": supports_native_mbox,
        "eml_count": len(eml_results),
        "mbox_count": len(mbox_native_results) if supports_native_mbox else len(mbox_splitter_results),
        "mime_clean": mime_clean,
        "content_recall": content_recall,
        "structure_fidelity": structure_fidelity,
        "thread_fidelity": thread_fidelity,
        "table_fidelity": table_fidelity,
        "noise_suppression": noise_suppression,
        "safety_score": safety_score,
        "hidden_block_rate": hidden_block_rate,
        "benign_retention_rate": benign_retention_rate,
        "mbox_native": mbox_native,
        "mbox_via_splitter": mbox_via_splitter,
        "composite_score": composite_score,
        **({"latest_5axis_score": latest_5axis_score} if latest_5axis_score is not None else {}),
        "median_tokens_o200k": median_tokens,
        "total_tokens_o200k": total_tokens,
        "total_recalled_facts": total_recalled,
        "tokens_per_recalled_fact": tokens_per_recalled_fact,
        "median_ms": median_ms,
        "failed_count": failed_count,
        "by_category": by_category,
    }
