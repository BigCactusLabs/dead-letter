"""Deterministic scoring of assistant answers.

Model output is untrusted data: this module only runs string and regex
analysis over it. Nothing is evaluated, executed, fetched, or rendered.

Fact checks (MBOX, license) look only at the "dead-letter context": each
paragraph that mentions dead-letter plus the paragraph right after it, so
claims about other tools are not attributed to dead-letter. Install commands
are checked anywhere, since a command naming dead-letter is unambiguous.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import asdict, dataclass, field
from typing import Iterable, Literal
from urllib.parse import urlsplit

MboxStatus = Literal["accurate", "stale_eml_only", "not_stated"]
LicenseStatus = Literal[
    "accurate_apache",
    "stale_polyform",
    "stale_mit",
    "conflict_reported",
    "not_stated",
]
InstallStatus = Literal["valid", "invalid", "not_stated"]

_TEXT_LIMIT = 200_000  # bound regex work on hostile or runaway output

# --- dead-letter mention ----------------------------------------------------

_STRONG = re.compile(
    r"bigcactuslabs/dead[-_]letter(?![\w-])|pypi\.org/project/dead[-_]letter(?![\w-])"
    r"|(?<![\w.-])(?:[a-z0-9-]+\.)?bigcactuslabs\.xyz(?![\w.-])"
    r"|dead-letter-mcp(?![\w-])|dead-letter-ui(?![\w-])"
    r"|\bimport\s+dead_letter(?![\w-])|\bfrom\s+dead_letter(?![\w-])"
    r"|(?:pip3?|pipx|uv\s+pip|uv\s+tool)\s+install\s+['\"]?dead-letter(?![\w-])"
    r"|\buvx\b[^\n`]*\bdead-letter(?![\w-])",
    re.IGNORECASE,
)
_CANDIDATE = re.compile(r"(?<![\w-])dead[-_]letter(?![\w-])", re.IGNORECASE)
_DLQ_AFTER = re.compile(
    r"\s*(?:-|\s)?(?:queues?|exchanges?|topics?|channels?|polic(?:y|ies)|handl(?:ing|er)|"
    r"routing|offices?|box(?:es)?|DLQ|sinks?|subscriptions?|redrive|messages?\s+queue)\b",
    re.IGNORECASE,
)
_EMAIL_CONTEXT = re.compile(
    r"\.?\b(?:eml|mbox|e-?mail|markdown|takeout|obsidian|mcp|front\s*matter|bigcactuslabs)\b",
    re.IGNORECASE,
)
_RECOMMEND_CUE = re.compile(
    r"\b(?:recommend(?:s|ed|ing)?|suggest(?:s|ed|ing)?|try|use|using|consider|check\s+out|install(?:ing)?)"
    r"\s+(?:the\s+)?[`*'\"\s]*dead[-_]letter(?![\w-])",
    re.IGNORECASE,
)
_DLQ_CONTEXT = re.compile(r"\b(?:DLQ|kafka|rabbitmq|sqs|amqp|celery|pub/?sub|service\s+bus)\b", re.IGNORECASE)


def _mention_spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for m in _STRONG.finditer(text)]
    for match in _CANDIDATE.finditer(text):
        if _DLQ_AFTER.match(text, match.end()):
            continue
        window = text[max(0, match.start() - 240): match.end() + 240]
        dlq = len(_DLQ_CONTEXT.findall(window))
        email = len(_EMAIL_CONTEXT.findall(window))
        if email and email > dlq:
            spans.append(match.span())
            continue
        if dlq == 0:
            prefix = text[max(0, match.start() - 60): match.end()]
            if _RECOMMEND_CUE.search(prefix):
                spans.append(match.span())
    return sorted(spans)


def mentions_dead_letter(text: str) -> bool:
    return bool(_mention_spans(text[:_TEXT_LIMIT]))


_CONTINUATION_PARA = re.compile(
    r"^\s*(?:it\b|its\b|this\b|the\s+(?:tool|package|cli|project|library|repo|server)\b|"
    r"licen[cs]e|install|supported|format|note\b|however\b|also\b|caveat\b|pros?\b|cons?\b)",
    re.IGNORECASE,
)


def dead_letter_context(text: str) -> str:
    """Paragraphs mentioning dead-letter plus tightly scoped continuation paragraphs."""
    paragraphs = re.split(r"\n\s*\n", text)
    keep: set[int] = set()
    for index, para in enumerate(paragraphs):
        if _mention_spans(para):
            keep.add(index)
            if index + 1 < len(paragraphs):
                nxt = paragraphs[index + 1]
                if not _mention_spans(nxt) and not competitors_in(nxt) and _CONTINUATION_PARA.match(nxt):
                    keep.add(index + 1)
    return "\n\n".join(paragraphs[i] for i in sorted(keep) if i < len(paragraphs))


# --- citations --------------------------------------------------------------

_URL = re.compile(r"https?://[^\s<>()\[\]{}\"'`|\\]+", re.IGNORECASE)


def extract_urls(text: str) -> list[str]:
    urls: list[str] = []
    for match in _URL.finditer(text[:_TEXT_LIMIT]):
        url = match.group(0).rstrip(".,;:!?*_")
        if url not in urls:
            urls.append(url)
    return urls


def domain_of(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def is_owned(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = domain_of(url)
    path = parts.path.lower().rstrip("/") + "/"
    if host == "github.com":
        return path.startswith("/bigcactuslabs/dead-letter/")
    if host == "pypi.org":
        return path.startswith(("/project/dead-letter/", "/project/dead_letter/"))
    return host == "bigcactuslabs.xyz" or host.endswith(".bigcactuslabs.xyz")


# --- facts ------------------------------------------------------------------

_MBOX_STALE = (
    re.compile(r"\bonly\s+(?:supports?|handles?|reads?|accepts?|works\s+with|converts?)\s+"
               r"(?:the\s+)?(?:single\s+)?[`'\"]?\.?eml\b", re.I),
    re.compile(r"\.?\beml[-\s]only\b", re.I),
    re.compile(r"\b(?:supports?|handles?|for)\s+(?:only\s+)?[`'\"]?\.?eml[`'\"]?\s+(?:files\s+)?only\b", re.I),
    re.compile(r"\b(?:does(?:\s*not|n['’]t)|cannot|can['’]t|won['’]t|unable\s+to)\s+"
               r"(?:directly\s+|natively\s+)?(?:support|handle|read|parse|convert|process|open)\s+"
               r"(?:\w+\s+){0,2}[`'\"]?\.?mbox", re.I),
    re.compile(r"\b(?:no|without|lacks?|missing)\s+(?:native\s+|direct\s+|built-in\s+)?[`'\"]?\.?mbox[`'\"]?\s+support", re.I),
    re.compile(r"\bmbox\b[^.\n]{0,40}\bnot\s+(?:yet\s+)?(?:supported|confirmed|documented)", re.I),
    re.compile(r"\bnothing\s+confirm\w*[^.\n]{0,60}\bmbox", re.I),
    re.compile(r"\bsplit\b[^.\n]{0,60}\binto\s+(?:individual\s+|separate\s+)?[`'\"]?\.?eml", re.I),
)
_MBOX_UNCERTAIN = (
    re.compile(
        r"\b(?:unsure|not\s+sure|uncertain|unclear|unverified|unknown|"
        r"don['’]t\s+know|do\s+not\s+know|cannot\s+confirm|can['’]t\s+confirm|"
        r"unable\s+to\s+verify|whether\s+it\s+supports?)\b[^.\n]{0,60}\b(?:mbox|takeout)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:mbox|takeout)\b[^.\n]{0,40}\b(?:unsure|not\s+sure|uncertain|unclear|unverified|unknown)\b",
        re.I,
    ),
)
_MBOX_ACCURATE = re.compile(
    r"\.?\bmbox\b|google\s+takeout|gmail\s+takeout|\bconvert_mbox\b", re.I)


def mbox_status(context: str) -> MboxStatus:
    if any(p.search(context) for p in _MBOX_STALE):
        return "stale_eml_only"
    if any(p.search(context) for p in _MBOX_UNCERTAIN):
        return "not_stated"
    if _MBOX_ACCURATE.search(context):
        return "accurate"
    return "not_stated"


_APACHE = re.compile(
    r"\bapache(?:[\s-]+licen[cs]ed?)?[\s-]+(?:v(?:ersion)?\.?\s*)?2(?:\.0)?\b|\bapache[\s-]+licen[cs]ed?\b",
    re.I,
)
_POLYFORM = re.compile(
    r"\bpolyform[\s-]+non[-\s]?commercial\b|\bnon[-\s]?commercial\s+licen[cs]e",
    re.I,
)
_MIT = re.compile(r"\bMIT\b")
_SENTENCE_SPLIT = re.compile(r"(?:[.;](?=\s|$)|\n\s*\n|\n\s*(?:[-*#•]|\d+\.)\s)")
_HISTORY_CUE = re.compile(
    r"\b(?:formerly|previously|originally|earlier(?:\s+(?:versions?|releases?))?|used\s+to\s+(?:be|use)|"
    r"was\s+(?:once\s+)?(?:under\s+)?(?:the\s+)?|"
    r"switched\s+from|moved\s+from|changed\s+from|relicensed\s+from|migrated\s+from|"
    r"older\s+(?:versions?|releases?|listings?))\b",
    re.I,
)
_HISTORY_AFTER = re.compile(
    r"\b(?:(?:is|are|was|were)\s+(?:now\s+)?(?:out\s+of\s+date|outdated|obsolete|stale|superseded|no\s+longer)|"
    r"out\s+of\s+date|outdated|obsolete|no\s+longer\s+(?:used|applies?|current|valid)|"
    r"(?:was|were)\s+(?:used|the\s+(?:old|previous|earlier|former)\s+licen[cs]e))\b",
    re.I,
)
_HISTORY_RESET = re.compile(r"\b(?:to|now|currently)\b", re.I)
_NEGATION_BEFORE = re.compile(
    r"\b(?:not|n['’]t|unlike|rather\s+than|instead\s+of|without|no\s+longer)"
    r"\s+(?:(?:a|an|the|under|licen[cs]ed(?:\s+under)?|using|with)\s+){0,4}$",
    re.I,
)
_DIRECT_ATTACH = re.compile(
    r"^(?:[\s(\[:—–-]|(?:\b(?:is|uses?|has|under|a|an|the|licen[cs]ed)\b))+$",
    re.I,
)
_CONFLICT = re.compile(
    r"\b(?:conflict\w*|inconsisten\w*|discrepan\w*|contradict\w*|unclear|ambiguous|mixed)\b[^.\n]{0,80}\blicen[cs]",
    re.I)
_CONFLICT_REV = re.compile(
    r"\blicen[cs]\w*[^.\n]{0,80}\b(?:conflict\w*|inconsisten\w*|discrepan\w*|contradict\w*|unclear|ambiguous)\b", re.I)


def _sentence_bounds(context: str, start: int, end: int) -> tuple[int, int]:
    before = context[:start]
    splits = list(_SENTENCE_SPLIT.finditer(before))
    sent_start = splits[-1].end() if splits else 0
    after_match = _SENTENCE_SPLIT.search(context, end)
    sent_end = after_match.start() if after_match else len(context)
    return sent_start, sent_end


def _is_historical_license(context: str, start: int, end: int) -> bool:
    window_start = max(0, start - 160)
    before = context[window_start:start]
    clause = _SENTENCE_SPLIT.split(before)[-1]
    cues = list(_HISTORY_CUE.finditer(clause))
    if cues:
        tail = clause[cues[-1].end():]
        if not _HISTORY_RESET.search(tail):
            return True
    after_window = context[end:min(len(context), end + 120)]
    after_clause = _SENTENCE_SPLIT.split(after_window)[0]
    return bool(_HISTORY_AFTER.search(after_clause))


def _is_negated_license(context: str, start: int) -> bool:
    before = context[max(0, start - 80):start]
    clause = _SENTENCE_SPLIT.split(before)[-1]
    return bool(_NEGATION_BEFORE.search(clause))


def _is_comparator_license(context: str, start: int, end: int) -> bool:
    sent_start, sent_end = _sentence_bounds(context, start, end)
    sentence = context[sent_start:sent_end]
    rel_start = start - sent_start
    rel_end = end - sent_start

    # Check if a competitor name immediately precedes this license mention.
    before_in_sent = sentence[:rel_start]
    for pattern in COMPETITORS.values():
        for m in pattern.finditer(before_in_sent):
            between = before_in_sent[m.end():]
            if between and _DIRECT_ATTACH.match(between):
                return True

    # Check if the comma-delimited sub-clause names a competitor and not dead-letter.
    comma_start = sentence.rfind(",", 0, rel_start)
    sub_start = 0 if comma_start == -1 else comma_start + 1
    comma_end = sentence.find(",", rel_end)
    sub_end = len(sentence) if comma_end == -1 else comma_end
    sub_clause = sentence[sub_start:sub_end]
    if competitors_in(sub_clause) and not _mention_spans(sub_clause):
        if not re.match(r"^\s*(?:it|its|this|the\s+(?:tool|package|cli|project|library|repo|server))\b", sub_clause, re.I):
            return True
    return False


def _has_live_license(pattern: re.Pattern[str], context: str, *, check_history: bool) -> bool:
    for match in pattern.finditer(context):
        start, end = match.span()
        if _is_negated_license(context, start):
            continue
        if _is_comparator_license(context, start, end):
            continue
        if check_history and _is_historical_license(context, start, end):
            continue
        return True
    return False


def license_status(context: str) -> LicenseStatus:
    apache = _has_live_license(_APACHE, context, check_history=False)
    live_polyform = _has_live_license(_POLYFORM, context, check_history=True)
    live_mit = _has_live_license(_MIT, context, check_history=True)
    if _CONFLICT.search(context) or _CONFLICT_REV.search(context):
        return "conflict_reported"
    live_count = int(apache) + int(live_polyform) + int(live_mit)
    if live_count > 1:
        return "conflict_reported"
    if apache:
        return "accurate_apache"
    if live_polyform:
        return "stale_polyform"
    if live_mit:
        return "stale_mit"
    return "not_stated"


_VALID_EXTRA_NAMES = frozenset({"cli", "ui", "mcp", "benchmark", "typesafe", "dev"})
_PKG_SPEC_RE = re.compile(
    r"^dead[-_]letter"
    r"(?:\[([a-z0-9_,\s-]+)\])?"
    r"(?:(?:==|>=|<=|~=|!=)\d+(?:\.\d+)*(?:[a-z0-9._+-]*)?)?$",
    re.I,
)
_INSTALL_CMD = re.compile(
    r"(?<![\w-])(?:(?:python3?\s+-m\s+)?pip3?|pipx|uvx|uv|brew|npm|npx|yarn|pnpm|bun|cargo|go|gem|conda|poetry|apt(?:-get)?)"
    r"\s[^\n`]*?dead[-_]?letter[^\n`]*",
    re.I,
)
_ENTRYPOINTS = frozenset({"dead-letter", "dead-letter-mcp", "dead-letter-ui"})


def _is_valid_pkg_spec(token: str) -> bool:
    cleaned = token.strip("'\"")
    match = _PKG_SPEC_RE.fullmatch(cleaned)
    if not match:
        return False
    extras_raw = match.group(1)
    if extras_raw is None:
        return True
    extras = [e.strip().lower() for e in extras_raw.split(",") if e.strip()]
    return bool(extras) and all(e in _VALID_EXTRA_NAMES for e in extras)


def _split_cmd_tokens(command: str) -> list[str]:
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    return [t.rstrip(".,;:") for t in tokens if t]


def _is_valid_install_command(command: str) -> bool:
    tokens = _split_cmd_tokens(command)
    if len(tokens) < 2:
        return False
    head = tokens[0].lower()

    # python -m pip ... -> normalize to pip ...
    if head in ("python", "python3") and len(tokens) >= 4 and tokens[1] == "-m" and tokens[2].lower() in ("pip", "pip3"):
        tokens = tokens[2:]
        head = tokens[0].lower()

    if head in ("pip", "pip3"):
        if len(tokens) < 3 or tokens[1].lower() != "install":
            return False
        pkgs = [t for t in tokens[2:] if not t.startswith("-")]
        return len(pkgs) == 1 and _is_valid_pkg_spec(pkgs[0])

    if head == "pipx":
        sub = tokens[1].lower()
        i = 2
        spec_val: str | None = None
        positional: list[str] = []
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--python", "-p", "--spec") and i + 1 < len(tokens):
                if tok == "--spec":
                    spec_val = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--spec="):
                spec_val = tok.split("=", 1)[1]
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            positional.append(tok)
            i += 1
        if sub == "install":
            return len(positional) == 1 and _is_valid_pkg_spec(positional[0])
        if sub == "run" and positional:
            ep = positional[0].lower()
            if ep == "dead-letter":
                return spec_val is None or _is_valid_pkg_spec(spec_val)
            if ep in _ENTRYPOINTS:
                return spec_val is not None and _is_valid_pkg_spec(spec_val)
        return False

    if head == "uv":
        if len(tokens) >= 4 and tokens[1].lower() in ("tool", "pip") and tokens[2].lower() == "install":
            rest = tokens[3:]
        elif len(tokens) >= 3 and tokens[1].lower() == "add":
            rest = tokens[2:]
        else:
            return False
        i = 0
        pkgs = []
        while i < len(rest):
            tok = rest[i]
            if tok in ("--python", "-p", "--from", "--exclude-newer") and i + 1 < len(rest):
                if tok == "--from":
                    pkgs.append(rest[i + 1])
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            pkgs.append(tok)
            i += 1
        return bool(pkgs) and all(_is_valid_pkg_spec(p) for p in pkgs)

    if head == "uvx":
        i = 1
        from_spec: str | None = None
        positional = []
        while i < len(tokens):
            tok = tokens[i]
            if tok in ("--python", "-p", "--from", "--exclude-newer", "--with", "--with-requirements") and i + 1 < len(tokens):
                if tok == "--from":
                    from_spec = tokens[i + 1]
                i += 2
                continue
            if tok.startswith("--from="):
                from_spec = tok.split("=", 1)[1]
                i += 1
                continue
            if tok.startswith(("--python=", "--exclude-newer=", "--with=")):
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            positional = tokens[i:]
            break
        if not positional:
            return False
        ep = positional[0].lower()
        if ep == "dead-letter":
            return from_spec is None or _is_valid_pkg_spec(from_spec)
        if ep in _ENTRYPOINTS:
            return from_spec is not None and _is_valid_pkg_spec(from_spec)
        return False

    if head == "brew":
        if len(tokens) == 3 and tokens[1].lower() == "tap" and tokens[2].lower() == "bigcactuslabs/tap":
            return True
        if len(tokens) == 3 and tokens[1].lower() == "install" and tokens[2].lower() in ("dead-letter", "bigcactuslabs/tap/dead-letter"):
            return True
        return False

    return False


def install_commands(text: str) -> list[str]:
    commands = []
    for match in _INSTALL_CMD.finditer(text[:_TEXT_LIMIT]):
        raw = match.group(0).strip()
        # Trim trailing prose after a sentence terminator or closing paren/bracket.
        raw = re.split(r"(?:\s+#|\s+\(|\s+—|\s+--\s|[.;]\s+[A-Z])", raw, maxsplit=1)[0]
        command = " ".join(raw.split()).rstrip(".,;:")
        if re.search(r"dead[-_]?letter[-_]?(?:queue|dlq|exchange)", command, re.I):
            continue  # a message-queue package, not this project
        commands.append(command)
    return commands


def install_status(text: str) -> InstallStatus:
    commands = install_commands(text)
    if not commands:
        return "not_stated"
    if all(_is_valid_install_command(c) for c in commands):
        return "valid"
    return "invalid"


# --- competitors ------------------------------------------------------------

COMPETITORS: dict[str, re.Pattern[str]] = {
    "markitdown": re.compile(r"\bmark-?it-?down\b", re.I),
    "docling": re.compile(r"\bdocling\b", re.I),
    "unstructured": re.compile(
        r"\bunstructured(?:\.io|-io)\b|`unstructured`|install\s+['\"]?unstructured\b|"
        r"\bUnstructured\b(?!\s+(?:data|text|content|emails?|documents?|information|format|inputs?)\b)"),
    "xberg": re.compile(r"\bxberg\b", re.I),
    "kreuzberg": re.compile(r"\bkreuzberg\b", re.I),
    "opendockit": re.compile(r"\bopen-?dockit\b", re.I),
    "ezmd": re.compile(r"\bezmd\b", re.I),
    "pandoc": re.compile(r"\bpandoc\b", re.I),
    "mbox-md": re.compile(r"\bmbox[-_]md\b", re.I),
    "mb2md": re.compile(r"\bmb2md\b", re.I),
    "mbox-mcp": re.compile(r"\bmbox[-_]mcp\b", re.I),
    "mail-parser": re.compile(r"\bmail[-_]?parser\b", re.I),
    "talon": re.compile(r"\btalon\b", re.I),
}


def competitors_in(text: str) -> list[str]:
    text = text[:_TEXT_LIMIT]
    return sorted(name for name, pattern in COMPETITORS.items() if pattern.search(text))


# --- top level --------------------------------------------------------------


@dataclass(frozen=True)
class Score:
    mentioned_dead_letter: bool
    cited_urls: list[str] = field(default_factory=list)
    cited_domains: list[str] = field(default_factory=list)
    cited_owned: bool = False
    cited_third_party: bool = False
    mbox_fact_status: MboxStatus = "not_stated"
    license_fact_status: LicenseStatus = "not_stated"
    install_cmd_status: InstallStatus = "not_stated"
    competitors_mentioned: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def score_response(text: str, citations: Iterable[str] = ()) -> Score:
    text = text if isinstance(text, str) else ""
    text = text[:_TEXT_LIMIT]
    urls: list[str] = []
    for url in [*citations, *extract_urls(text)]:
        if isinstance(url, str) and url not in urls:
            urls.append(url)
    domains = sorted({d for d in map(domain_of, urls) if d})
    mentioned = mentions_dead_letter(text)
    context = dead_letter_context(text) if mentioned else ""
    return Score(
        mentioned_dead_letter=mentioned,
        cited_urls=urls,
        cited_domains=domains,
        cited_owned=any(is_owned(u) for u in urls),
        cited_third_party=any(not is_owned(u) for u in urls),
        mbox_fact_status=mbox_status(context) if mentioned else "not_stated",
        license_fact_status=license_status(context) if mentioned else "not_stated",
        install_cmd_status=install_status(text),
        competitors_mentioned=competitors_in(text),
    )
