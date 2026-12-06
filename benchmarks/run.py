#!/usr/bin/env python3
"""Token-cost benchmark for dead-letter.

Measures, per email, how many LLM tokens each representation costs:

* **raw**         — the ``.eml`` bytes verbatim (the "just paste the file" ceiling;
                    nobody should do this, but people do).
* **naive-plain** — stdlib ``email`` ``get_body()`` preferring text/plain. The
                    charitable baseline: clean text when a good plain part exists,
                    a useless stub when it doesn't, and attachments always dropped.
* **naive-html**  — the text/html part with tags crudely regex-stripped. What you
                    reach for when the plain part is missing or junk.
* **dead-letter** — the real ``convert()`` output (``default`` preset).

It also records **fidelity checks** per fixture, each ``pass`` / ``fail`` / ``n/a``,
derived from the fixture source itself: ``subject_retained``, ``from_retained``,
``links_retained``, ``tracking_pixel_removed``, ``signature_stripped`` and
``attachment_filenames_retained``. Token count alone understates dead-letter's
value — the naive baselines are sometimes cheaper precisely because they silently
drop content. Any ``fail`` makes the process exit non-zero.

Tokenizer counts are model-relative. We disclose the encoding in every report.

Usage:
    uv run python benchmarks/run.py                  # human-readable + Markdown table
    uv run python benchmarks/run.py --encoding cl100k_base
    uv run python benchmarks/run.py --markdown-only  # just the tables (for the README)
    uv run python benchmarks/run.py --json out.json  # also write provenance + metrics
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import enum
import html
import json
import re
import statistics
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import parseaddr
from html.parser import HTMLParser
from pathlib import Path

# dead-letter core lives in src/; make it importable when run from the repo root.
REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from dead_letter.core import ConvertOptions, ThreadMode, convert  # noqa: E402

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"

# `default` preset stripping, but STRUCTURED thread mode so the dead-letter
# artifact carries the *same information* as the naive baselines (full thread,
# not just the latest reply). This is the fair, apples-to-apples comparison.
# The shipping `LATEST` default would score even lower by dropping quoted
# history — a real saving, but not a same-information one, so we don't claim it.
DEFAULT_OPTIONS = ConvertOptions(
    strip_signatures=True,
    strip_tracking_pixels=True,
    strip_signature_images=True,
    allow_fallback_on_html_error=True,
    allow_html_repair_on_panic=True,
    thread_mode=ThreadMode.STRUCTURED,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")
_BLANKLINES_RE = re.compile(r"\n{3,}")


# --------------------------------------------------------------------------
# Tokenizer
# --------------------------------------------------------------------------

class TokenizerUnavailable(RuntimeError):
    """tiktoken is missing, or its encoding file cannot be loaded (e.g. offline)."""


def get_encoder(encoding: str):
    try:
        import tiktoken  # pyright: ignore[reportMissingImports]
    except ModuleNotFoundError as exc:
        raise TokenizerUnavailable(
            "tiktoken is required. Install the benchmark extra:\n"
            "    uv pip install -e '.[benchmark]'"
        ) from exc
    try:
        return tiktoken.get_encoding(encoding)
    except Exception as exc:  # network failure on first download, unknown name
        raise TokenizerUnavailable(
            f"tiktoken encoding {encoding!r} could not be loaded "
            f"(first use downloads it, so network access is needed once): {exc}"
        ) from exc


def count(enc, text: str) -> int | None:
    """Token count, or ``None`` when no encoder is available."""
    if enc is None:
        return None
    return len(enc.encode(text, disallowed_special=()))


# --------------------------------------------------------------------------
# Baselines
# --------------------------------------------------------------------------

def raw_text(path: Path) -> str:
    # Decode permissively; raw bytes are what a "paste the file" user feeds in.
    return path.read_bytes().decode("utf-8", errors="replace")


def _parse(path: Path) -> EmailMessage:
    return message_from_bytes(path.read_bytes(), policy=policy.default)  # type: ignore[return-value]


def naive_plain(msg: EmailMessage) -> str:
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is None:
        return ""
    content = body.get_content()
    if body.get_content_subtype() == "html":
        content = _strip_html(content)
    return content.strip()


def naive_html(msg: EmailMessage) -> str:
    body = msg.get_body(preferencelist=("html", "plain"))
    if body is None:
        return ""
    content = body.get_content()
    if body.get_content_subtype() == "html":
        content = _strip_html(content)
    return content.strip()


def _strip_html(markup: str) -> str:
    # Deliberately naive: drop scripts/styles, strip tags, unescape, collapse ws.
    markup = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", markup,
                    flags=re.DOTALL | re.IGNORECASE)
    text = _TAG_RE.sub(" ", markup)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _BLANKLINES_RE.sub("\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines())


def attachment_names(msg: EmailMessage) -> list[str]:
    """Collect attachment filenames, keeping duplicates and stopping at attached RFC 822 mail."""
    names: list[str] = []
    stack: list[EmailMessage] = [msg]
    while stack:
        part = stack.pop()
        if part is not msg:
            name = part.get_filename()
            if name:
                names.append(name)
                if part.get_content_type().lower() == "message/rfc822":
                    continue
        if part.is_multipart():
            payload = part.get_payload()
            if isinstance(payload, list):
                stack.extend(reversed(payload))
    return names


def dead_letter_markdown(path: Path, tmp: Path,
                         options: ConvertOptions | None = None) -> tuple[str, bool, str]:
    result = convert(path, output=tmp, options=DEFAULT_OPTIONS if options is None else options)
    if not result.success or result.output is None:
        return "", False, result.error or "conversion failed"
    return Path(result.output).read_text(encoding="utf-8"), True, ""


# --------------------------------------------------------------------------
# Measurement
# --------------------------------------------------------------------------

CHECK_NAMES = (
    "subject_retained",
    "from_retained",
    "links_retained",
    "tracking_pixel_removed",
    "signature_stripped",
    "attachment_filenames_retained",
)
PASS, FAIL, NA = "pass", "fail", "n/a"


class _HtmlFacts(HTMLParser):
    """Collect http(s) anchor targets and 1x1 tracking-pixel image URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.pixels: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "a":
            href = a.get("href", "").strip()
            if re.match(r"https?://", href, re.IGNORECASE):
                self.links.append(href)
        elif tag == "img":
            src = a.get("src", "").strip()
            small = {"0", "1", "0px", "1px"}
            if (re.match(r"https?://", src, re.IGNORECASE)
                    and a.get("width", "").strip() in small
                    and a.get("height", "").strip() in small):
                self.pixels.append(src)


def _html_facts(msg: EmailMessage) -> _HtmlFacts:
    facts = _HtmlFacts()
    body = msg.get_body(preferencelist=("html",))
    if body is not None:
        facts.feed(body.get_content())
    return facts


def signature_lines(msg: EmailMessage) -> list[str]:
    """Lines of an RFC 3676 ``-- `` signature block in the plain part ([] if none)."""
    body = msg.get_body(preferencelist=("plain",))
    if body is None:
        return []
    lines = body.get_content().splitlines()
    for idx, line in enumerate(lines):
        if line == "-- ":
            block = []
            for follow in lines[idx + 1:]:
                if not follow.strip():
                    break
                block.append(follow.strip())
            return block
    return []


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def fidelity_checks(msg: EmailMessage, dl_text: str, ok: bool) -> dict[str, str]:
    """Named pass/fail/n-a checks, with expectations derived from the source."""
    out_norm = _norm(dl_text)
    out_lines = {_norm(line) for line in dl_text.splitlines()}
    checks: dict[str, str] = {}

    def verdict(applicable: bool, passed: bool) -> str:
        if not applicable:
            return NA
        return PASS if (ok and passed) else FAIL

    subject = _norm(str(msg.get("Subject", "")))
    checks["subject_retained"] = verdict(bool(subject), subject in out_norm)

    address = parseaddr(str(msg.get("From", "")))[1].lower()
    checks["from_retained"] = verdict(bool(address), address in dl_text.lower())

    facts = _html_facts(msg)
    links = sorted(set(facts.links))
    checks["links_retained"] = verdict(
        bool(links), all(link in dl_text or html.escape(link) in dl_text for link in links)
    )
    pixels = sorted(set(facts.pixels))
    checks["tracking_pixel_removed"] = verdict(
        bool(pixels), all(px not in dl_text for px in pixels)
    )

    sig = signature_lines(msg)
    checks["signature_stripped"] = verdict(
        bool(sig), all(_norm(line) not in out_lines for line in sig)
    )

    names = attachment_names(msg)
    checks["attachment_filenames_retained"] = verdict(
        bool(names), all(n in dl_text for n in names)
    )
    return checks


@dataclass
class Row:
    name: str
    category: str
    raw: int | None
    naive_plain: int | None
    naive_html: int | None
    dead_letter: int | None     # -1 when conversion failed; None without a tokenizer
    attachments: int            # count of real attachments in the source
    att_kept_dl: bool           # attachment name present in dead-letter output
    att_kept_naive: bool        # attachment name present in either naive baseline
    error: str = ""
    raw_bytes: int = 0
    dl_chars: int = 0
    checks: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.dead_letter is not None and self.dead_letter < 0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "category": self.category,
            "tokens": {
                "raw": self.raw,
                "naive_plain": self.naive_plain,
                "naive_html": self.naive_html,
                "dead_letter": self.dead_letter,
            },
            "raw_bytes": self.raw_bytes,
            "dead_letter_chars": self.dl_chars,
            "attachments": self.attachments,
            "fidelity": dict(self.checks),
            "error": self.error,
        }


def _resolve_encoder(encoding):
    """Accept an encoding name, an encoder object, or None (no token counts)."""
    if isinstance(encoding, str):
        return get_encoder(encoding)
    return encoding


def measure(path: Path, enc, tmp: Path, options: ConvertOptions | None = None) -> Row:
    options = DEFAULT_OPTIONS if options is None else options
    category = path.stem.split("__", 1)[0]
    msg = _parse(path)
    np_text = naive_plain(msg)
    nh_text = naive_html(msg)
    dl_text, ok, err = dead_letter_markdown(path, tmp, options)

    names = attachment_names(msg)
    att_kept_dl = bool(names) and all(n in dl_text for n in names)
    att_kept_naive = bool(names) and all(
        (n in np_text) or (n in nh_text) for n in names
    )

    raw = raw_text(path)
    return Row(
        name=path.stem,
        category=category,
        raw=count(enc, raw),
        naive_plain=count(enc, np_text),
        naive_html=count(enc, nh_text),
        dead_letter=(count(enc, dl_text) if ok else -1) if enc is not None
        else (None if ok else -1),
        attachments=len(names),
        att_kept_dl=att_kept_dl,
        att_kept_naive=att_kept_naive,
        error=err,
        raw_bytes=path.stat().st_size,
        dl_chars=len(dl_text),
        checks=fidelity_checks(msg, dl_text, ok),
    )


def run_rows(fixtures_dir: Path = FIXTURES_DIR, encoding="o200k_base",
             options: ConvertOptions | None = None) -> list[Row]:
    """Measure every ``*.eml`` in ``fixtures_dir``. ``encoding`` may be a name,
    an encoder object, or ``None`` (fidelity checks only, token counts null)."""
    enc = _resolve_encoder(encoding)
    paths = sorted(Path(fixtures_dir).glob("*.eml"))
    with tempfile.TemporaryDirectory() as td:
        return [measure(p, enc, Path(td), options) for p in paths]


def evaluate_fixture(path: Path, encoding="o200k_base",
                     options: ConvertOptions | None = None) -> dict:
    """Metrics and fidelity checks for one fixture, as a JSON-ready dict."""
    enc = _resolve_encoder(encoding)
    with tempfile.TemporaryDirectory() as td:
        return measure(Path(path), enc, Path(td), options).to_dict()


def run_all(fixtures_dir: Path = FIXTURES_DIR, encoding="o200k_base",
            options: ConvertOptions | None = None) -> list[dict]:
    return [r.to_dict() for r in run_rows(fixtures_dir, encoding, options)]


# --------------------------------------------------------------------------
# Provenance / JSON
# --------------------------------------------------------------------------

def _git(*args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
            timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _jsonable(value):
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def options_dict(options: ConvertOptions) -> dict:
    return _jsonable(dataclasses.asdict(options))


def _dl_version() -> str | None:
    try:
        from importlib.metadata import version
        return version("dead-letter")
    except Exception:
        return getattr(sys.modules.get("dead_letter"), "__version__", None)


def build_report(rows: list[Row], encoding: str,
                 options: ConvertOptions | None = None) -> dict:
    options = DEFAULT_OPTIONS if options is None else options
    status = _git("status", "--porcelain", "--untracked-files=no")
    return {
        "git_sha": _git("rev-parse", "HEAD"),
        "git_dirty": None if status is None else bool(status),
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "dead_letter_version": _dl_version(),
        "encoding": encoding,
        "options": options_dict(options),
        "fixtures": [r.to_dict() for r in rows],
    }


def write_json(path: Path, rows: list[Row], encoding: str,
               options: ConvertOptions | None = None) -> dict:
    report = build_report(rows, encoding, options)
    Path(path).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def failed_checks(rows: list[Row]) -> list[tuple[str, str]]:
    return [(r.name, c) for r in rows for c, v in r.checks.items() if v == FAIL]


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------

def _med(values: list[int]) -> int:
    return int(statistics.median(values)) if values else 0


def _pct_reduction(frm: int, to: int) -> str:
    if frm <= 0:
        return "—"
    return f"{(1 - to / frm) * 100:.0f}%"


def markdown_table(rows: list[Row], encoding: str) -> str:
    cats: dict[str, list[Row]] = {}
    for r in rows:
        cats.setdefault(r.category, []).append(r)

    out: list[str] = []
    out.append("| Category | N | Raw `.eml` | Naive (plain) | Naive (HTML) | "
               "dead-letter | vs raw | Attachments kept |")
    out.append("|---|---:|---:|---:|---:|---:|---:|:--:|")

    all_raw, all_np, all_nh, all_dl = [], [], [], []
    for cat in sorted(cats):
        rs = [r for r in cats[cat] if not r.failed]
        if not rs:
            continue
        raw_m = _med([r.raw for r in rs])
        np_m = _med([r.naive_plain for r in rs])
        nh_m = _med([r.naive_html for r in rs])
        dl_m = _med([r.dead_letter for r in rs])
        all_raw += [r.raw for r in rs]
        all_np += [r.naive_plain for r in rs]
        all_nh += [r.naive_html for r in rs]
        all_dl += [r.dead_letter for r in rs]

        att_total = sum(1 for r in rs if r.attachments)
        if att_total:
            kept = sum(1 for r in rs if r.attachments and r.att_kept_dl)
            att_cell = f"{kept}/{att_total}"
        else:
            att_cell = "n/a"

        out.append(
            f"| {cat} | {len(rs)} | {raw_m:,} | {np_m:,} | {nh_m:,} | "
            f"{dl_m:,} | {_pct_reduction(raw_m, dl_m)} | {att_cell} |"
        )

    out.append(
        f"| **all** | **{len(all_dl)}** | **{_med(all_raw):,}** | "
        f"**{_med(all_np):,}** | **{_med(all_nh):,}** | **{_med(all_dl):,}** | "
        f"**{_pct_reduction(_med(all_raw), _med(all_dl))}** | — |"
    )

    note = (
        f"\n_Tokenizer: `{encoding}` (tiktoken). Counts are model-relative; "
        "absolute numbers shift across tokenizers but the ratios hold. "
        "Medians shown per category. Corpus is synthetic-but-representative — "
        "see `benchmarks/fixtures/generate.py`._"
    )
    return "\n".join(out) + "\n" + note


def human_report(rows: list[Row]) -> str:
    lines = ["", "Per-email detail:", ""]
    w = max(len(r.name) for r in rows)
    lines.append(f"  {'fixture'.ljust(w)}   raw   nv-pl  nv-htm   dead-letter  att")
    for r in sorted(rows, key=lambda x: (x.category, x.name)):
        if r.failed:
            lines.append(f"  {r.name.ljust(w)}  ERROR: {r.error}")
            continue
        att = "—"
        if r.attachments:
            att = "kept" if r.att_kept_dl else "LOST"
        lines.append(
            f"  {r.name.ljust(w)}  {r.raw:>6,} {r.naive_plain:>6,} "
            f"{r.naive_html:>6,}  {r.dead_letter:>10,}  {att}"
        )
    cheaper = [r for r in rows if not r.failed and min(r.naive_plain, r.naive_html) < r.dead_letter]
    lines += [
        "",
        f"Naive baseline cheaper than dead-letter in {len(cheaper)}/{len(rows)} "
        "fixtures (naive baselines drop structure, metadata and attachments).",
    ]
    # Retention headline.
    with_att = [r for r in rows if r.attachments]
    if with_att:
        dl_keep = sum(1 for r in with_att if r.att_kept_dl)
        nv_keep = sum(1 for r in with_att if r.att_kept_naive)
        lines += [
            "",
            f"Attachment retention: dead-letter {dl_keep}/{len(with_att)}, "
            f"naive {nv_keep}/{len(with_att)}.",
        ]
    return "\n".join(lines)


_CHECK_LABELS = {
    "subject_retained": "subject",
    "from_retained": "from",
    "links_retained": "links",
    "tracking_pixel_removed": "pixel",
    "signature_stripped": "sig",
    "attachment_filenames_retained": "attach",
}


def fidelity_table(rows: list[Row]) -> str:
    """Compact per-fixture fidelity matrix (pass / FAIL / n/a)."""
    head = "| Fixture | " + " | ".join(_CHECK_LABELS[c] for c in CHECK_NAMES) + " |"
    out = [head, "|---|" + ":--:|" * len(CHECK_NAMES)]
    for r in sorted(rows, key=lambda x: (x.category, x.name)):
        cells = [("**FAIL**" if r.checks.get(c) == FAIL else r.checks.get(c, NA))
                 for c in CHECK_NAMES]
        out.append(f"| {r.name} | " + " | ".join(cells) + " |")
    passed = sum(1 for r in rows for v in r.checks.values() if v == PASS)
    failed = sum(1 for r in rows for v in r.checks.values() if v == FAIL)
    out.append(f"\n_Fidelity checks: {passed} pass, {failed} fail "
               "(`n/a` = not applicable to that fixture)._")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--encoding", default="o200k_base",
                    help="tiktoken encoding (default: o200k_base, GPT-4o-class)")
    ap.add_argument("--fixtures", type=Path, default=FIXTURES_DIR)
    ap.add_argument("--markdown-only", action="store_true",
                    help="print only the Markdown tables (for pasting into the README)")
    ap.add_argument("--json", type=Path, default=None, metavar="PATH",
                    help="also write provenance + per-fixture metrics as JSON")
    args = ap.parse_args(argv)

    try:
        enc = get_encoder(args.encoding)
    except TokenizerUnavailable as exc:
        sys.exit(str(exc))
    if not list(args.fixtures.glob("*.eml")):
        sys.exit(f"No .eml fixtures in {args.fixtures}. Run generate.py first.")

    rows = run_rows(args.fixtures, enc)
    if args.json is not None:
        write_json(args.json, rows, args.encoding)

    table = markdown_table(rows, args.encoding)
    fid = fidelity_table(rows)
    if args.markdown_only:
        print(table + "\n\n" + fid)
    else:
        print(f"dead-letter token-cost benchmark  ({len(rows)} emails, {args.encoding})")
        print("=" * 72)
        print(table)
        print()
        print(fid)
        print(human_report(rows))

    bad = failed_checks(rows)
    if bad:
        print("\nFIDELITY FAILURES: " + ", ".join(f"{n}:{c}" for n, c in bad),
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
