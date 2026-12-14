"""Independently authored external corpus track (#343): audit, score, run, render.

The fixtures under ``external/`` were written by third parties for their own
parser and quote-extraction test suites and are vendored unmodified (native
``.eml``/``.mbox``) or wrapped byte-for-byte into a neutral ``.eml`` envelope
(HTML quote markup). Every expectation in ``external/fixtures/ground_truth.json``
is derived from the upstream project's own test assertions, expected-parse JSON
or fixture manifest. Reports carry per-subtrack, per-axis means only: there is
no composite, no headline interval and no safety score on this track.

Pure standard library: ``python -m benchmarks.email_bench external check`` runs
with no third-party package installed.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import statistics
import sys
import tempfile
from types import SimpleNamespace
from typing import Any, Callable

from .adapters import DEFAULT_REPEAT, NOT_INSTALLED, get_adapter
from .runner import (
    EngineNotInstalledError,
    _run_worker,
    _split_mbox_to_temp_dir,
    count_tokens,
    get_tiktoken_encoder,
    serialize_outputs,
    serialize_report,
)
from .scorer import (
    _normalize_for_match,
    _score_thread_fidelity,
    _strip_frontmatter,
    compute_mime_clean,
    score_mbox_fixture,
)

REPORT_SCHEMA = "email-bench-external/1"
CORPUS_SCHEMA = "email-bench-external-corpus/1"
PROVENANCE_SCHEMA = "email-bench-external-provenance/1"
EXTERNAL_SCORER_VERSION = "1"

DEFAULT_EXTERNAL_DIR = Path(__file__).resolve().parent / "external"
BUILTIN_ENGINES = ("dead-letter-structured", "dead-letter-library", "dead-letter-latest", "stdlib-email")

ALLOWED_LICENSES = frozenset({"MIT", "Apache-2.0", "Apache-2.0 OR MIT"})
DISALLOWED_STRINGS = ("riak-users", "lsloan6@nyc.rr.com", "adam@tictail.com", "vandelay.com")
SOURCES = ("mailatlas", "stalwart", "quotequail", "talon")
TRACKS = ("native_eml", "native_mbox", "wrapped_html")
_SHA1_RE = re.compile(r"[0-9a-f]{40}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")

NATIVE_AXES = ("mime_clean", "header_recall", "body_recall", "attachment_recall")
WRAPPED_AXES = ("mime_clean", "reply_recall", "quoted_recall", "turn_separation", "quote_isolation")

GATE_RAW_MIME = "raw_mime_passthrough"
GATE_EMPTY = "empty_output"
GATE_FAILED = "conversion_failed"
GATE_NO_REPLY = "no_reply_recalled"
GATE_NOT_CLEAN = "mime_clean_zero"


# --- Deterministic wrapper ----------------------------------------------------


def wrap_html_as_eml(fixture_id: str, raw_html: bytes) -> bytes:
    """Wrap upstream HTML bytes, unmodified, as a ``text/html`` message with neutral headers.

    The headers share no token with any upstream body, so an engine that prints
    only headers can never earn body or reply credit.
    """
    if not re.fullmatch(r"[a-z0-9_]+", fixture_id):
        raise ValueError(f"invalid fixture id {fixture_id!r}")
    headers = "\n".join(
        (
            "From: External Fixture Sender <sender@external-bench.example>",
            "To: External Fixture Recipient <recipient@external-bench.example>",
            "Date: Mon, 01 Jan 2024 12:00:00 +0000",
            f"Subject: External Quote Fixture {fixture_id}",
            f"Message-ID: <{fixture_id}@external-bench.example>",
            "MIME-Version: 1.0",
            'Content-Type: text/html; charset="utf-8"',
            "Content-Transfer-Encoding: 8bit",
        )
    )
    return headers.encode("ascii") + b"\n\n" + raw_html


def wrapped_subject(fixture_id: str) -> str:
    return f"External Quote Fixture {fixture_id}"


# --- Matching helpers ---------------------------------------------------------

_HEADER_NAMES = ("from", "to", "cc", "bcc", "date", "subject", "reply-to", "message-id", "sent")
_HEADER_LINE_RE = re.compile(
    r"^[ \t]{0,3}(?:[-*+][ \t]+)?(?:\*\*|__)?[ \t]*(?:"
    + "|".join(re.escape(n) for n in _HEADER_NAMES)
    + r")[ \t]*(?:\*\*|__)?[ \t]*:",
    re.IGNORECASE,
)
_TABLE_ROW_RE = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_SEP_RE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")
_HR_RE = re.compile(r"^ {0,3}([-*_])([ \t]*\1){2,}[ \t]*$")
_H1_RE = re.compile(r"^ {0,3}#[ \t]+(.*?)[ \t]*#*[ \t]*$")
_QUOTE_MARKERS_RE = re.compile(r"(?m)^[ \t]{0,3}(?:>[ \t]?)+")
_EMPHASIS_RE = re.compile(r"[*_`]+")
_WS_RE = re.compile(r"\s+")


def _table_first_cell(line: str) -> str:
    cells = line.strip().strip("|").split("|")
    return _EMPHASIS_RE.sub("", cells[0]).strip().casefold() if cells else ""


def strip_rendered_headers(output: str, subject: str | None = None) -> str:
    """Remove YAML frontmatter and the leading rendered header block from ``output``.

    Leading blank lines, ``Name: value`` header lines (plain, bold or list-item
    forms of From/To/Cc/Bcc/Date/Subject/Reply-To/Message-ID/Sent), metadata
    table rows whose first cell names a header (with their header and separator
    rows), thematic breaks, and a ``# Subject`` H1 identical to ``subject`` are
    dropped until the first other line. An output holding only headers becomes
    empty, so it cannot earn body or reply credit.
    """
    text = _strip_frontmatter(output.replace("\r\n", "\n").replace("\r", "\n"))
    lines = text.split("\n")
    subject_norm = _match_norm(subject) if subject else None
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or _HR_RE.match(line) or _HEADER_LINE_RE.match(line):
            i += 1
            continue
        h1 = _H1_RE.match(line)
        if h1 and subject_norm is not None and _match_norm(h1.group(1)) == subject_norm:
            i += 1
            continue
        if _TABLE_ROW_RE.match(line):
            # A leading table is metadata only if one of its rows names a header.
            j = i
            rows: list[str] = []
            while j < len(lines) and _TABLE_ROW_RE.match(lines[j]):
                rows.append(lines[j])
                j += 1
            if any(_table_first_cell(r) in _HEADER_NAMES for r in rows):
                i = j
                continue
        break
    return "\n".join(lines[i:])


def _match_norm(text: str) -> str:
    """Format-neutral form for label matching: quote markers, emphasis and escapes removed."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _QUOTE_MARKERS_RE.sub("", text)
    text = text.replace("\\\n", "\n")
    text = _normalize_for_match(text).replace("\xa0", " ")
    text = _EMPHASIS_RE.sub("", text)
    return _WS_RE.sub(" ", text).strip()


def _label_pattern(label: str) -> re.Pattern[str] | None:
    norm = _match_norm(label)
    if not norm:
        return None
    return re.compile(r"(?<!\w)" + re.escape(norm) + r"(?!\w)")


def contains_label(haystack_norm: str, label: str) -> bool:
    """True when ``label`` occurs in an already ``_match_norm``-ed haystack as a whole-word run."""
    pattern = _label_pattern(label)
    return bool(pattern and pattern.search(haystack_norm))


def label_contained_in(label: str, others: list[str]) -> bool:
    """True when ``label`` occurs, as a whole-word run, inside any of ``others``."""
    return any(contains_label(_match_norm(o), label) for o in others)


def _body_entry_found(norm: str, entry: Any) -> bool:
    if isinstance(entry, str):
        return contains_label(norm, entry)
    # {"any_of": [[...], [...]]}: a multipart/alternative body is satisfied by either rendering.
    return any(all(contains_label(norm, t) for t in group) for group in entry["any_of"])


def _entry_label(entry: Any) -> str:
    if isinstance(entry, str):
        return entry
    return " | ".join(" + ".join(group) for group in entry["any_of"])


_INLINE_EMPHASIS_RE = re.compile(r"(\*{1,3}|_{1,3})(?=\S)([^\n]*?\S)\1")


def strip_inline_emphasis(text: str) -> str:
    """Drop paired ``*``/``_`` emphasis markers on every line that is not a thematic break."""
    return "\n".join(
        line if _HR_RE.match(line) else _INLINE_EMPHASIS_RE.sub(r"\2", line) for line in text.split("\n")
    )


def _fraction(found: int, total: int) -> float:
    return round(found / total, 4)


# --- Per-fixture scoring ------------------------------------------------------


def _base_row(truth: dict[str, Any], *, latency_ms: float, token_count: int | None, error: str | None) -> dict[str, Any]:
    return {
        "id": truth["id"],
        "source": truth["source"],
        "track": truth["track"],
        "failed": error is not None,
        "error": error,
        "latency_ms": round(latency_ms, 3),
        "tokens_o200k": token_count,
    }


def score_native_eml(
    output: str,
    truth: dict[str, Any],
    *,
    latency_ms: float = 0.0,
    token_count: int | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Score one native third-party ``.eml`` conversion (axes in NATIVE_AXES)."""
    row = _base_row(truth, latency_ms=latency_ms, token_count=token_count, error=error)
    headers: dict[str, str] = truth["required_headers"]
    bodies: list[Any] = truth["required_body_texts"]
    attachments: list[str] = truth["required_attachments"]
    output = output if error is None else ""
    mc = compute_mime_clean(output)
    gates: list[str] = []
    if error is not None:
        gates.append(GATE_FAILED)
    elif not output.strip():
        gates.append(GATE_EMPTY)
    if mc.raw_mime_passthrough:
        gates.append(GATE_RAW_MIME)
    zeroed = bool(gates)

    full_norm = _match_norm(output)
    headers_missed = [
        f"{field}: {value}"
        for field, value in headers.items()
        if _match_norm(value).casefold() not in full_norm.casefold()
    ]
    body_norm = _match_norm(strip_rendered_headers(output, headers.get("subject")))
    body_missed = [_entry_label(e) for e in bodies if not _body_entry_found(body_norm, e)]
    attachments_missed = [a for a in attachments if not contains_label(full_norm, a)]

    def _axis(total: int, missed: int) -> float | None:
        if total == 0:
            return None
        return 0.0 if zeroed else _fraction(total - missed, total)

    row.update(
        {
            "mime_clean": mc.score,
            "header_recall": _axis(len(headers), len(headers_missed)),
            "body_recall": _axis(len(bodies), len(body_missed)),
            "attachment_recall": _axis(len(attachments), len(attachments_missed)),
            "misses": {
                "headers_missed": headers_missed,
                "body_missed": body_missed,
                "attachments_missed": attachments_missed,
                "artifacts": list(mc.artifacts),
                "gates": gates,
            },
        }
    )
    return row


def _longest(labels: list[str]) -> str:
    return max(labels, key=lambda s: (len(_match_norm(s)), -labels.index(s)))


def distinctive_quoted_texts(truth: dict[str, Any]) -> list[str]:
    """Quoted lines that do not also occur, whole-word, inside an upstream reply line."""
    replies = truth["upstream_reply_texts"]
    return [q for q in truth["upstream_quoted_texts"] if not label_contained_in(q, replies)]


def _speaker_found(norm: str, speaker: str) -> bool:
    variants = [speaker.strip()]
    if "<" in speaker and ">" in speaker:
        name, addr = speaker.split("<", 1)
        variants += [name.strip(), addr.rstrip(">").strip()]
    folded = norm.casefold()
    return any(v and _match_norm(v).casefold() in folded for v in variants)


def score_wrapped_html(
    output: str,
    truth: dict[str, Any],
    *,
    thread_mode: str,
    latency_ms: float = 0.0,
    token_count: int | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Score one wrapped upstream HTML reply/forward (axes in WRAPPED_AXES)."""
    row = _base_row(truth, latency_ms=latency_ms, token_count=token_count, error=error)
    replies: list[str] = truth["upstream_reply_texts"]
    quoted: list[str] = truth["upstream_quoted_texts"]
    speaker: str = truth["upstream_quoted_speaker"]
    output = output if error is None else ""
    mc = compute_mime_clean(output)
    gates: list[str] = []
    if error is not None:
        gates.append(GATE_FAILED)
    elif not output.strip():
        gates.append(GATE_EMPTY)
    if mc.raw_mime_passthrough:
        gates.append(GATE_RAW_MIME)
    zeroed = bool(gates)

    body = strip_rendered_headers(output, truth["subject"])
    norm = _match_norm(body)
    reply_missed = [r for r in replies if not contains_label(norm, r)]
    quoted_missed = [q for q in quoted if not contains_label(norm, q)]
    reply_recall = None if not replies else (0.0 if zeroed else _fraction(len(replies) - len(reply_missed), len(replies)))

    latest = thread_mode == "latest"
    quoted_recall: float | None = None
    turn_separation: float | None = None
    quote_isolation: float | None = None
    quoted_leaked: list[str] = []
    speaker_missed: list[str] = []
    if not latest or truth["message_kind"] == "forward":
        if quoted:
            quoted_recall = 0.0 if zeroed else _fraction(len(quoted) - len(quoted_missed), len(quoted))
        if speaker and not _speaker_found(norm, speaker):
            speaker_missed.append(speaker)
    if not latest and replies and quoted:
        if zeroed:
            turn_separation = 0.0
        else:
            thread_truth = SimpleNamespace(
                required_thread_facts=[SimpleNamespace(fact=_longest(quoted), speaker=speaker)],
                required_latest_facts=[_longest(replies)],
                required_headers={},
            )
            ts = _score_thread_fidelity(strip_inline_emphasis(body), thread_truth, thread_mode="full", raw_mime_passthrough=False)
            turn = ts.turns[0]
            turn_separation = round(float(turn["r"]) * float(turn["s"]), 4)
    if latest and truth["message_kind"] == "reply":
        distinctive = distinctive_quoted_texts(truth)
        quoted_leaked = [q for q in distinctive if contains_label(norm, q)]
        if distinctive:
            if zeroed:
                quote_isolation = 0.0
            elif not reply_recall or not mc.score:
                # Dropping everything is not isolation: no reply recalled, no credit.
                quote_isolation = 0.0
                gates.append(GATE_NO_REPLY if not reply_recall else GATE_NOT_CLEAN)
            else:
                quote_isolation = _fraction(len(distinctive) - len(quoted_leaked), len(distinctive))

    row.update(
        {
            "message_kind": truth["message_kind"],
            "mime_clean": mc.score,
            "reply_recall": reply_recall,
            "quoted_recall": quoted_recall,
            "turn_separation": turn_separation,
            "quote_isolation": quote_isolation,
            "misses": {
                "reply_missed": reply_missed,
                "quoted_missed": quoted_missed if quoted_recall is not None else [],
                "quoted_leaked": quoted_leaked,
                "speaker_missed": speaker_missed,
                "artifacts": list(mc.artifacts),
                "gates": gates,
            },
        }
    )
    return row


def _mbox_truth(truth: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(
        id=truth["id"],
        category=truth["source"],
        expected_message_count=truth["expected_message_count"],
        required_message_markers=list(truth["required_message_markers"]),
    )


# --- Aggregates ---------------------------------------------------------------


def _mean(values: list[float | None]) -> tuple[float | None, int]:
    present = [v for v in values if v is not None]
    if not present:
        return None, 0
    return round(sum(present) / len(present), 4), len(present)


def _axis_block(rows: list[dict[str, Any]], axes: tuple[str, ...]) -> dict[str, Any]:
    block: dict[str, Any] = {
        "fixture_count": len(rows),
        "failed_count": sum(1 for r in rows if r["failed"]),
    }
    for axis in axes:
        mean, n = _mean([r[axis] for r in rows])
        block[axis] = mean
        block[f"{axis}_n"] = n
    return block


def aggregate_external(
    native_rows: list[dict[str, Any]],
    wrapped_rows: list[dict[str, Any]],
    mbox_native_rows: list[dict[str, Any]],
    mbox_splitter_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Per-subtrack and per-source axis means; ``None`` where no fixture applies."""
    by_source: dict[str, Any] = {}
    for src in SOURCES:
        n_rows = [r for r in native_rows if r["source"] == src]
        w_rows = [r for r in wrapped_rows if r["source"] == src]
        if n_rows:
            by_source[src] = _axis_block(n_rows, NATIVE_AXES)
        elif w_rows:
            by_source[src] = _axis_block(w_rows, WRAPPED_AXES)
    eml_rows = native_rows + wrapped_rows
    tokens = sorted(r["tokens_o200k"] for r in eml_rows if r["tokens_o200k"] is not None)
    latencies = sorted(r["latency_ms"] for r in eml_rows if not r["failed"])
    mbox_ids = sorted({r["id"] for r in mbox_native_rows} | {r["id"] for r in mbox_splitter_rows})
    return {
        "native_eml": _axis_block(native_rows, NATIVE_AXES),
        "wrapped_html": _axis_block(wrapped_rows, WRAPPED_AXES),
        "by_source": by_source,
        "native_mbox": {
            "fixture_count": len(mbox_ids),
            "mbox_native": _mean([r["mbox_score"] for r in mbox_native_rows])[0],
            "mbox_splitter": _mean([r["mbox_score"] for r in mbox_splitter_rows])[0],
        },
        "median_tokens_o200k": statistics.median(tokens) if tokens else None,
        "latency": {"median_ms": round(statistics.median(latencies), 3) if latencies else None},
    }


# --- Loading ------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_external_truth(external_dir: Path = DEFAULT_EXTERNAL_DIR) -> list[dict[str, Any]]:
    data = json.loads((external_dir / "fixtures" / "ground_truth.json").read_text(encoding="utf-8"))
    if data.get("schema") != CORPUS_SCHEMA:
        raise ValueError(f"ground_truth.json schema {data.get('schema')!r} != {CORPUS_SCHEMA!r}")
    return list(data["fixtures"])


def load_provenance(external_dir: Path = DEFAULT_EXTERNAL_DIR) -> dict[str, Any]:
    data = json.loads((external_dir / "PROVENANCE.json").read_text(encoding="utf-8"))
    if data.get("schema") != PROVENANCE_SCHEMA:
        raise ValueError(f"PROVENANCE.json schema {data.get('schema')!r} != {PROVENANCE_SCHEMA!r}")
    return data


def _fixture_path(external_dir: Path, truth: dict[str, Any]) -> Path:
    root = (external_dir / "fixtures").resolve()
    path = (root / truth["filename"]).resolve()
    path.relative_to(root)
    return path


def _verify_digests(external_dir: Path, truths: list[dict[str, Any]]) -> None:
    for t in truths:
        path = _fixture_path(external_dir, t)
        actual = _sha256(path.read_bytes())
        if actual != t["sha256"]:
            raise ValueError(f"{t['filename']}: SHA-256 {actual} != ground truth {t['sha256']}")


# --- Run / rescore ------------------------------------------------------------


def _score_all(
    truths: list[dict[str, Any]],
    outputs: dict[str, dict[str, Any]],
    *,
    thread_mode: str,
    supports_native_mbox: bool,
    splitter_ids: dict[str, list[str]],
    latency: Callable[[str], float],
    tokens: Callable[[str, dict[str, Any]], int | None],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
    native_rows: list[dict[str, Any]] = []
    wrapped_rows: list[dict[str, Any]] = []
    for t in truths:
        if t["track"] == "native_mbox":
            continue
        tid = f"eml::{t['id']}"
        res = outputs[tid]
        text = res["output"] if res["ok"] and isinstance(res["output"], str) else ""
        kwargs = {"latency_ms": latency(tid), "token_count": tokens(t["id"], res), "error": res["error"] if not res["ok"] else None}
        if t["track"] == "native_eml":
            native_rows.append(score_native_eml(text, t, **kwargs))
        else:
            wrapped_rows.append(score_wrapped_html(text, t, thread_mode=thread_mode, **kwargs))

    mbox_truths = [t for t in truths if t["track"] == "native_mbox"]
    mbox_native: list[dict[str, Any]] = []
    if supports_native_mbox:
        for t in mbox_truths:
            tid = f"mbox_native::{t['id']}"
            res = outputs[tid]
            mbox_native.append(
                score_mbox_fixture(
                    res["output"] if res["ok"] else None,
                    _mbox_truth(t),
                    latency_ms=latency(tid),
                    error=res["error"],
                    mode="native",
                )
            )
    mbox_split: list[dict[str, Any]] = []
    for t in mbox_truths:
        if t["id"] not in splitter_ids:
            continue
        docs: list[str] = []
        failed = 0
        first_err: str | None = None
        for tid in splitter_ids[t["id"]]:
            res = outputs[tid]
            if res["ok"] and isinstance(res["output"], str):
                docs.append(res["output"])
            else:
                failed += 1
                first_err = first_err or res["error"] or "splitter part conversion failed"
        ids = splitter_ids[t["id"]]
        all_failed = bool(ids) and failed == len(ids)
        mbox_split.append(
            score_mbox_fixture(
                docs,
                _mbox_truth(t),
                latency_ms=sum(latency(tid) for tid in ids),
                error=first_err if all_failed else None,
                mode="splitter",
                failed_parts=failed,
                partial_error=f"{failed}/{len(ids)} records failed: {first_err}" if failed and not all_failed else None,
            )
        )
    fixtures = {
        "native_eml": native_rows,
        "wrapped_html": wrapped_rows,
        "mbox_native": mbox_native,
        "mbox_via_splitter": mbox_split,
    }
    return fixtures, aggregate_external(native_rows, wrapped_rows, mbox_native, mbox_split)


def run_external_engine(
    engine: str,
    *,
    external_dir: Path = DEFAULT_EXTERNAL_DIR,
    python_exe: str | Path | None = None,
    include_splitter: bool = True,
    repeat: int = DEFAULT_REPEAT,
    write: bool = True,
) -> dict[str, Any]:
    """Convert every external fixture with ``engine``; write results/<engine>.json and outputs."""
    spec = get_adapter(engine)
    gt_bytes = (external_dir / "fixtures" / "ground_truth.json").read_bytes()
    corpus_sha256 = _sha256(gt_bytes)
    truths = load_external_truth(external_dir)
    _verify_digests(external_dir, truths)

    tasks: list[dict[str, Any]] = [
        {"id": f"eml::{t['id']}", "kind": "eml", "path": str(_fixture_path(external_dir, t))}
        for t in truths
        if t["track"] != "native_mbox"
    ]
    mbox_truths = [t for t in truths if t["track"] == "native_mbox"]
    if spec.supports_native_mbox:
        tasks += [
            {"id": f"mbox_native::{t['id']}", "kind": "mbox", "path": str(_fixture_path(external_dir, t))}
            for t in mbox_truths
        ]
    splitter_ids: dict[str, list[str]] = {}
    split_ms: dict[str, float] = {}
    with tempfile.TemporaryDirectory(prefix="eb-external-split-") as td:
        if include_splitter and not spec.supports_native_mbox:
            for idx, t in enumerate(mbox_truths):
                parts, ms = _split_mbox_to_temp_dir(_fixture_path(external_dir, t), Path(td) / f"mbox_{idx:03d}")
                ids = [f"mbox_split::{t['id']}::{i:05d}" for i in range(len(parts))]
                tasks += [{"id": tid, "kind": "eml", "path": str(p)} for tid, p in zip(ids, parts)]
                splitter_ids[t["id"]] = ids
                split_ms[t["id"]] = ms
        payload = _run_worker(engine, tasks, python_exe, repeat=repeat)
    if payload["engine_version"] == NOT_INSTALLED:
        raise EngineNotInstalledError(spec.name, str(python_exe) if python_exe is not None else sys.executable)

    by_id = {item["id"]: item for item in payload["results"]}
    outputs = {tid: {"ok": it["ok"], "output": it["output"], "error": it["error"]} for tid, it in by_id.items()}
    latencies = {tid: float(it["latency_ms"]) for tid, it in by_id.items()}
    for fid, ids in splitter_ids.items():
        if ids:
            latencies[ids[0]] += split_ms[fid]
    encoder = get_tiktoken_encoder("o200k_base")
    fixtures, aggregates = _score_all(
        truths,
        outputs,
        thread_mode=spec.thread_mode,
        supports_native_mbox=spec.supports_native_mbox,
        splitter_ids=splitter_ids,
        latency=lambda tid: latencies[tid],
        tokens=lambda _fid, res: (
            count_tokens(encoder, res["output"] if isinstance(res["output"], str) else "") if res["ok"] else None
        ),
    )
    outputs_bytes = serialize_outputs(
        {
            "schema_version": 1,
            "engine": spec.name,
            "engine_version": payload["engine_version"],
            "corpus_sha256": corpus_sha256,
            "outputs": outputs,
            "latency_ms": latencies,
        }
    )
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "external_scorer_version": EXTERNAL_SCORER_VERSION,
        "engine": spec.name,
        "display_name": spec.display_name,
        "license": spec.license,
        "thread_mode": spec.thread_mode,
        "supports_native_mbox": spec.supports_native_mbox,
        "config": spec.config,
        "engine_version": payload["engine_version"],
        "python_version": payload["python_version"],
        "platform": payload["platform"],
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tokenizer": "o200k_base" if encoder is not None else None,
        "latency": {"repeat": repeat, "warmup": True, "stat": "median"},
        "corpus_sha256": corpus_sha256,
        "outputs_sha256": _sha256(outputs_bytes),
        "aggregates": aggregates,
        "fixtures": fixtures,
    }
    if write:
        results_dir = external_dir / "results"
        (results_dir / "outputs").mkdir(parents=True, exist_ok=True)
        (results_dir / "outputs" / f"{spec.name}.json").write_bytes(outputs_bytes)
        (results_dir / f"{spec.name}.json").write_text(serialize_report(report), encoding="utf-8", newline="\n")
    return report


def rescore_external_report(report_path: Path, outputs_path: Path, external_dir: Path = DEFAULT_EXTERNAL_DIR) -> dict[str, Any]:
    """Recompute a report from its saved outputs; stored latencies and token counts are kept.

    Raises ValueError when the outputs' SHA-256, engine, engine_version or
    corpus_sha256 disagree with the report or with the current ground truth.
    """
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if report.get("schema") != REPORT_SCHEMA:
        raise ValueError(f"{report_path}: schema {report.get('schema')!r} != {REPORT_SCHEMA!r}")
    outputs_bytes = Path(outputs_path).read_bytes()
    if _sha256(outputs_bytes) != report.get("outputs_sha256"):
        raise ValueError(f"{outputs_path}: SHA-256 does not match the report's outputs_sha256")
    saved = json.loads(outputs_bytes.decode("utf-8"))
    for field in ("engine", "engine_version", "corpus_sha256"):
        if saved.get(field) != report.get(field):
            raise ValueError(f"{report_path}: {field} {report.get(field)!r} != saved outputs' {saved.get(field)!r}")
    corpus_sha256 = _sha256((external_dir / "fixtures" / "ground_truth.json").read_bytes())
    if saved["corpus_sha256"] != corpus_sha256:
        raise ValueError(f"{outputs_path}: corpus_sha256 does not match {external_dir}/fixtures/ground_truth.json")
    truths = load_external_truth(external_dir)
    outputs: dict[str, dict[str, Any]] = saved["outputs"]
    latencies: dict[str, float] = {k: float(v) for k, v in saved["latency_ms"].items()}
    splitter_ids: dict[str, list[str]] = {}
    for t in truths:
        prefix = f"mbox_split::{t['id']}::"
        ids = sorted((tid for tid in outputs if tid.startswith(prefix)), key=lambda tid: int(tid[len(prefix):]))
        if ids:
            splitter_ids[t["id"]] = ids
    stored_tokens = {
        row["id"]: row["tokens_o200k"]
        for key in ("native_eml", "wrapped_html")
        for row in report["fixtures"][key]
    }
    fixtures, aggregates = _score_all(
        truths,
        outputs,
        thread_mode=report["thread_mode"],
        supports_native_mbox=report["supports_native_mbox"],
        splitter_ids=splitter_ids,
        latency=lambda tid: latencies[tid],
        tokens=lambda fid, _res: stored_tokens.get(fid),
    )
    new_report = {k: v for k, v in report.items() if k not in ("aggregates", "fixtures")}
    new_report["external_scorer_version"] = EXTERNAL_SCORER_VERSION
    new_report["aggregates"] = aggregates
    new_report["fixtures"] = fixtures
    return new_report


def load_external_reports(external_dir: Path = DEFAULT_EXTERNAL_DIR) -> list[dict[str, Any]]:
    reports = []
    for path in sorted((external_dir / "results").glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("schema") == REPORT_SCHEMA:
            reports.append(data)
    order = {name: i for i, name in enumerate(BUILTIN_ENGINES)}
    return sorted(reports, key=lambda r: (order.get(r["engine"], len(order)), r["engine"]))


# --- README rendering ---------------------------------------------------------


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.3f}"
    return str(value)


def _md_cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _code(text: str) -> str:
    return "`" + text.replace("`", "'") + "`"


def render_external_readme(external_dir: Path = DEFAULT_EXTERNAL_DIR) -> str:
    """Deterministic README for the external track, built from provenance, labels and reports."""
    prov = load_provenance(external_dir)
    truths = load_external_truth(external_dir)
    reports = load_external_reports(external_dir)
    by_track: dict[str, int] = {track: 0 for track in TRACKS}
    for t in truths:
        by_track[t["track"]] += 1
    out: list[str] = []
    w = out.append
    w("# External Corpus (Independently Authored Fixtures)")
    w("")
    w("<!-- Generated by `python -m benchmarks.email_bench external render`; do not edit by hand. -->")
    w("")
    w(
        f"This track scores the same engines on {len(truths)} fixtures written by third parties for their own "
        "parser and quote-extraction test suites, not by the dead-letter authors: "
        f"{by_track['native_eml']} native `.eml` and {by_track['native_mbox']} native `.mbox` "
        f"vendored byte-for-byte, and {by_track['wrapped_html']} upstream HTML reply/forward bodies wrapped "
        "byte-for-byte in a neutral `.eml` envelope. Every expectation is derived from the upstream "
        "project's own test assertions, expected-parse JSON or fixture manifest, and every fixture's commit, "
        "path, license and SHA-256 are recorded in [`PROVENANCE.json`](PROVENANCE.json)."
    )
    w("")
    w(
        "It reports per-subtrack, per-axis means only. There is **no composite score, no headline interval "
        "and no safety score** here: the fixtures were not written to test hidden-text safety, and they are "
        "too few and too uneven to rank engines on one number. An axis with no applicable fixture is shown "
        "as `—`, never as `0` or `1`."
    )
    w("")
    w("## Sources")
    w("")
    w("| Source | Repository | Commit | License | Fixtures |")
    w("| --- | --- | --- | --- | ---: |")
    for name in SOURCES:
        src = prov["sources"][name]
        count = sum(1 for t in truths if t["source"] == name)
        w(f"| {name} | <{src['repository']}> | `{src['commit']}` | {src['license']} | {count} |")
    w("")
    w("License texts are in [`LICENSES/`](LICENSES/) and attributions in [`NOTICE`](NOTICE).")
    w("")
    w("## Results")
    w("")
    if not reports:
        w("No reports yet. Run `python -m benchmarks.email_bench external run --builtins`.")
        w("")
    else:
        native_n = by_track["native_eml"]
        wrapped_n = by_track["wrapped_html"]
        w(f"### E1: Native `.eml` ({native_n} fixtures)")
        w("")
        w("| Engine | Version | MIME clean | Header recall | Body recall | Attachment recall | Failed |")
        w("| --- | --- | ---: | ---: | ---: | ---: | ---: |")
        for r in reports:
            a = r["aggregates"]["native_eml"]
            cells = [f"{_fmt(a[x])} (n={a[x + '_n']})" for x in NATIVE_AXES]
            w(f"| {r['display_name']} | `{r['engine_version']}` | " + " | ".join(cells) + f" | {a['failed_count']} |")
        w("")
        w(f"### E2: Wrapped HTML Quote Markup ({wrapped_n} fixtures)")
        w("")
        w("| Engine | Thread mode | MIME clean | Reply recall | Quoted recall | Turn separation | Quote isolation | Failed |")
        w("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        for r in reports:
            a = r["aggregates"]["wrapped_html"]
            cells = [f"{_fmt(a[x])} (n={a[x + '_n']})" for x in WRAPPED_AXES]
            w(f"| {r['display_name']} | {r['thread_mode']} | " + " | ".join(cells) + f" | {a['failed_count']} |")
        w("")
        w(
            "Quote isolation applies only to latest-message engines on replies; quoted recall applies to "
            "full-thread engines and, for latest-message engines, to forwards only."
        )
        w("")
        w("### By Source")
        w("")
        w("| Engine | Source | Axes (mean, n) |")
        w("| --- | --- | --- |")
        for r in reports:
            for src, block in r["aggregates"]["by_source"].items():
                axes = NATIVE_AXES if "header_recall" in block else WRAPPED_AXES
                parts = [f"{x} {_fmt(block[x])} (n={block[x + '_n']})" for x in axes if block[x + "_n"]]
                w(f"| {r['display_name']} | {src} | " + "; ".join(parts) + " |")
        w("")
        w("### Native `.mbox`")
        w("")
        w("| Engine | Native mbox score | Splitter mbox score |")
        w("| --- | ---: | ---: |")
        for r in reports:
            m = r["aggregates"]["native_mbox"]
            w(f"| {r['display_name']} | {_fmt(m['mbox_native'])} | {_fmt(m['mbox_splitter'])} |")
        w("")
        w("### Case-Level Misses")
        w("")
        w(
            "Every fixture on which an engine lost credit on any axis, with the upstream-derived strings it "
            "missed (or, for quote isolation, leaked) and any gate that withheld credit."
        )
        w("")
        w("| Engine | Fixture | Lost on | Missed / leaked |")
        w("| --- | --- | --- | --- |")
        any_miss = False
        for r in reports:
            for track, axes in (("native_eml", NATIVE_AXES), ("wrapped_html", WRAPPED_AXES)):
                for row in r["fixtures"][track]:
                    lost = [f"{x} {_fmt(row[x])}" for x in axes if row[x] is not None and row[x] < 1.0]
                    if not lost:
                        continue
                    any_miss = True
                    details = [
                        f"{key}: " + ", ".join(_code(v) for v in values)
                        for key, values in row["misses"].items()
                        if values
                    ]
                    w(
                        f"| {r['display_name']} | `{row['id']}` | {', '.join(lost)} | "
                        + _md_cell("; ".join(details) or "—")
                        + " |"
                    )
        if not any_miss:
            w("| — | — | — | — |")
        w("")
        w("Committed runs:")
        w("")
        for r in reports:
            w(
                f"- {r['display_name']} (`{r['engine']}` `{r['engine_version']}`, Python {r['python_version']}, "
                f"{r['platform']}, {r['timestamp_utc']})"
            )
        w("")
    w("## Fixtures")
    w("")
    w("| Fixture | Track | Source | Upstream path | Labels from |")
    w("| --- | --- | --- | --- | --- |")
    for entry in prov["fixtures"]:
        truth = next(t for t in truths if t["id"] == entry["id"])
        w(
            f"| `{entry['id']}` | {entry['track']} | {entry['source']} | `{entry['upstream_path']}` | "
            + _md_cell(truth["label_source"])
            + " |"
        )
    w("")
    w("## How Labels Are Derived")
    w("")
    w(
        "- **Stalwart** (`stalwartlabs/mail-parser`): `required_body_texts` are the decoded `text_body`/`html_body` "
        "part texts in the upstream expected-parse `NAME.json` (visible text of HTML parts), including the body of "
        "a nested `message/rfc822` message; when the text and HTML bodies differ (`multipart/alternative`) either "
        "rendering satisfies the label. Headers are required only when present in the upstream `.eml`; attachment "
        "names come from the JSON's `Content-Disposition`/`Content-Type` parameters."
    )
    w(
        "- **MailAtlas**: visible prose lines of the message bodies (forward boilerplate and footer links are not "
        "required, as the upstream manifest marks them for cleanup), the `Subject` and `From` address, and the "
        "inline image named in the manifest. The `.mbox` expects the message count and first body line of each "
        "message in the archive."
    )
    w(
        "- **Quotequail** (`closeio/quotequail`): `upstream_reply_texts` and `upstream_quoted_texts` are the visible "
        "text lines of `html_top` and `html` in `tests/test_unwrap_html.py` (or the `*_unwrapped*.html` snapshots "
        "it compares against); the speaker is its `from` value and the kind its `type`."
    )
    w(
        "- **Talon** (`mailgun/talon`): the reply is the text `extract_reply_and_check` asserts "
        "(`Hi. I am fine.`, `Thanks,`, `Alex`); the quoted lines are the visible text after the quote attribution "
        "or header block in the same upstream file."
    )
    w("")
    w("## Scoring")
    w("")
    w(
        "Scoring lives in [`../external.py`](../external.py) and reuses `scorer.compute_mime_clean` and the main "
        "track's Markdown block-structure separation logic. Labels match as whole-word runs after whitespace, "
        "HTML-entity, Markdown-escape, emphasis and blockquote-marker normalization. Body and reply labels are "
        "matched only after YAML frontmatter and the leading rendered header block (`From:`/`To:`/`Date:`/"
        "`Subject:` lines in any bold or list form, metadata tables, and a `# Subject` heading) are removed, so an "
        "engine that prints only headers earns no body credit. Raw MIME passthrough, empty output and conversion "
        "failure score `0` on every applicable recall axis."
    )
    w("")
    w(
        "- **E1:** `mime_clean`, `header_recall`, `body_recall`, `attachment_recall` (each `—` when the fixture "
        "has no such label)."
    )
    w(
        "- **E2, full-thread engines:** `reply_recall`, `quoted_recall`, and `turn_separation` (fixtures with both "
        "reply and quoted text): the separation credit the main track's Thread axis gives the quoted turn, anchored "
        "on the longest upstream reply line and the longest upstream quoted line."
    )
    w(
        "- **E2, latest-message engines:** `reply_recall`; on replies, `quote_isolation` is the fraction of quoted "
        "lines absent from the output (lines that also occur in the reply are not counted), and is `0` unless some "
        "reply text was recalled and the output is MIME-clean; on forwards, `quoted_recall` checks that the "
        "forwarded content survived."
    )
    w("")
    w("## Excluded Candidates")
    w("")
    for ex in prov["excluded_candidates"]:
        w(f"- **{ex['source']}** ({ex['license']}): {ex['reason']}")
    w("")
    w("## Reproduce")
    w("")
    w("```sh")
    w("python -m benchmarks.email_bench external check            # offline audit, pure stdlib")
    w("python -m benchmarks.email_bench external rescore --check  # rescore committed outputs")
    w("uv run python -m benchmarks.email_bench external run --builtins")
    w("python -m benchmarks.email_bench external render")
    w("```")
    w("")
    w("## Limits")
    w("")
    w(
        "- The fixtures are small, upstream test inputs, not a sample of real mail; several Stalwart bodies are one "
        "word. Short labels (`x`, `foo`) can also match unrelated output text."
    )
    w(
        "- Labels are string presence/absence checks. The downstream question-answering track planned in "
        "[#343](https://github.com/BigCactusLabs/dead-letter/issues/343) remains open."
    )
    w("- Comparator engines are not run on this track yet; only the built-in engines are committed.")
    w("")
    return "\n".join(out)


# --- Offline audit ------------------------------------------------------------


def _is_lf_only(data: bytes) -> bool:
    return b"\r" not in data


def check_external(external_dir: Path = DEFAULT_EXTERNAL_DIR) -> list[str]:
    """Every problem found by the offline audit (empty when the external track is consistent)."""
    problems: list[str] = []
    p = problems.append
    try:
        prov = load_provenance(external_dir)
        truths = load_external_truth(external_dir)
    except (OSError, ValueError, KeyError) as exc:
        return [f"cannot load external metadata: {exc}"]
    notice = (external_dir / "NOTICE").read_text(encoding="utf-8") if (external_dir / "NOTICE").is_file() else ""
    if not notice:
        p("NOTICE: missing or empty")

    # 1. Provenance entries.
    listed_fixtures: set[str] = set()
    listed_upstream: set[str] = set()
    license_files_used: set[str] = set()
    for name, src in prov["sources"].items():
        if not _SHA1_RE.fullmatch(src.get("commit", "")):
            p(f"source {name}: commit is not a 40-character SHA")
        if src.get("license") not in ALLOWED_LICENSES:
            p(f"source {name}: license {src.get('license')!r} not allowed")
        if src.get("repository", "") not in notice or src.get("commit", "") not in notice:
            p(f"source {name}: repository/commit not mentioned in NOTICE")
    for e in prov["fixtures"]:
        fid = e.get("id", "?")
        src = prov["sources"].get(e.get("source"))
        if src is None:
            p(f"{fid}: unknown source {e.get('source')!r}")
            continue
        if e.get("commit") != src["commit"] or not _SHA1_RE.fullmatch(e.get("commit", "")):
            p(f"{fid}: commit {e.get('commit')!r} invalid or differs from source")
        if e.get("license") not in ALLOWED_LICENSES or e.get("license") != src["license"]:
            p(f"{fid}: license {e.get('license')!r} invalid or differs from source")
        if e.get("track") not in TRACKS:
            p(f"{fid}: unknown track {e.get('track')!r}")
        for lf in e.get("license_files", []):
            license_files_used.add(lf)
            if not lf.startswith("LICENSES/") or not (external_dir / lf).is_file():
                p(f"{fid}: license file {lf} missing")
        if not e.get("license_files"):
            p(f"{fid}: no license file")
        if e.get("upstream_path", "") not in notice:
            p(f"{fid}: upstream path not mentioned in NOTICE")
        if not e.get("origin_evidence"):
            p(f"{fid}: no origin_evidence")
        fixture_rel = e.get("fixture", "")
        listed_fixtures.add(fixture_rel)
        fpath = external_dir / fixture_rel
        if not fixture_rel.startswith("fixtures/") or not fpath.is_file():
            p(f"{fid}: fixture {fixture_rel} missing")
            continue
        fbytes = fpath.read_bytes()
        if _sha256(fbytes) != e.get("fixture_sha256"):
            p(f"{fid}: fixture_sha256 mismatch")
        if e.get("track") == "wrapped_html":
            up_rel = e.get("upstream_copy", "")
            listed_upstream.add(up_rel)
            upath = external_dir / up_rel
            if not up_rel.startswith("upstream/") or not upath.is_file():
                p(f"{fid}: upstream copy {up_rel} missing")
                continue
            ubytes = upath.read_bytes()
            if _sha256(ubytes) != e.get("upstream_sha256"):
                p(f"{fid}: upstream_sha256 mismatch")
            if wrap_html_as_eml(fid, ubytes) != fbytes:
                p(f"{fid}: fixture is not wrap_html_as_eml(upstream copy)")
        elif _sha256(fbytes) != e.get("upstream_sha256"):
            p(f"{fid}: native fixture differs from upstream bytes (upstream_sha256)")

    # 2. No unlisted fixture/upstream/license files.
    for sub, listed in (("fixtures", listed_fixtures | {"fixtures/ground_truth.json"}), ("upstream", listed_upstream)):
        root = external_dir / sub
        if root.is_dir():
            for path in sorted(root.rglob("*")):
                rel = path.relative_to(external_dir).as_posix()
                if path.is_file() and rel not in listed:
                    p(f"{rel}: not listed in PROVENANCE.json")
    for path in sorted((external_dir / "LICENSES").glob("*")):
        rel = path.relative_to(external_dir).as_posix()
        if rel not in license_files_used:
            p(f"{rel}: license file not referenced by any fixture")

    # 3. Ground truth matches provenance 1:1; no disallowed strings.
    prov_by_id = {e["id"]: e for e in prov["fixtures"]}
    truth_ids = [t["id"] for t in truths]
    if len(set(truth_ids)) != len(truth_ids):
        p("ground_truth.json: duplicate fixture ids")
    if set(truth_ids) != set(prov_by_id):
        p(f"ground_truth.json ids differ from PROVENANCE.json: {sorted(set(truth_ids) ^ set(prov_by_id))}")
    for t in truths:
        e = prov_by_id.get(t["id"])
        if e is None:
            continue
        if f"fixtures/{t['filename']}" != e["fixture"] or t["sha256"] != e["fixture_sha256"]:
            p(f"{t['id']}: ground truth filename/sha256 differ from PROVENANCE.json")
        if t["source"] != e["source"] or t["track"] != e["track"]:
            p(f"{t['id']}: ground truth source/track differ from PROVENANCE.json")
        if not t.get("label_source"):
            p(f"{t['id']}: no label_source")
        if t["track"] == "wrapped_html":
            if t["message_kind"] not in ("reply", "forward"):
                p(f"{t['id']}: message_kind {t['message_kind']!r}")
            if t["subject"] != wrapped_subject(t["id"]):
                p(f"{t['id']}: subject does not match the wrapper")
    scanned = [external_dir / "fixtures" / "ground_truth.json", external_dir / "PROVENANCE.json"]
    scanned += [external_dir / e["fixture"] for e in prov["fixtures"] if (external_dir / e["fixture"]).is_file()]
    scanned += sorted((external_dir / "upstream").rglob("*.html")) if (external_dir / "upstream").is_dir() else []
    for path in scanned:
        data = path.read_bytes().decode("utf-8", errors="replace").casefold()
        for bad in DISALLOWED_STRINGS:
            # PROVENANCE.json names the strings that caused exclusions; fixtures and labels must not contain them.
            if bad in data and path.name != "PROVENANCE.json":
                p(f"{path.relative_to(external_dir).as_posix()}: contains disallowed string {bad!r}")

    # 4. LF line endings for metadata.
    meta = [external_dir / "PROVENANCE.json", external_dir / "NOTICE", external_dir / "README.md"]
    meta += [external_dir / "fixtures" / "ground_truth.json"]
    meta += sorted((external_dir / "LICENSES").glob("*"))
    meta += sorted((external_dir / "results").rglob("*.json")) if (external_dir / "results").is_dir() else []
    for path in meta:
        if path.is_file() and not _is_lf_only(path.read_bytes()):
            p(f"{path.relative_to(external_dir).as_posix()}: has CR line endings")

    # 5. Reports rescore byte-identically.
    results_dir = external_dir / "results"
    report_paths = sorted(results_dir.glob("*.json")) if results_dir.is_dir() else []
    if not report_paths:
        p("results/: no committed reports")
    for rp in report_paths:
        op = results_dir / "outputs" / rp.name
        try:
            fresh = serialize_report(rescore_external_report(rp, op, external_dir))
        except (OSError, ValueError, KeyError) as exc:
            p(f"results/{rp.name}: cannot rescore: {exc}")
            continue
        if fresh.encode("utf-8") != rp.read_bytes():
            p(f"results/{rp.name}: differs from a rescore of its saved outputs")
    if results_dir.is_dir():
        for op in sorted((results_dir / "outputs").glob("*.json")):
            if not (results_dir / op.name).is_file():
                p(f"results/outputs/{op.name}: no matching report")

    # 6. README is the fresh render.
    try:
        expected = render_external_readme(external_dir).encode("utf-8")
        if (external_dir / "README.md").read_bytes() != expected:
            p("README.md: differs from `external render`")
    except (OSError, ValueError, KeyError) as exc:
        p(f"README.md: cannot render: {exc}")
    return problems
