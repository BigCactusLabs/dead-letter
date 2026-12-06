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
from dataclasses import asdict, dataclass, field
from typing import Iterable, Literal
from urllib.parse import urlsplit

MboxStatus = Literal["accurate", "stale_eml_only", "not_stated"]
LicenseStatus = Literal["accurate_polyform", "stale_mit", "conflict_reported", "not_stated"]
InstallStatus = Literal["valid", "invalid", "not_stated"]

_TEXT_LIMIT = 200_000  # bound regex work on hostile or runaway output

# --- dead-letter mention ----------------------------------------------------

_STRONG = re.compile(
    r"bigcactuslabs/dead[-_]letter|pypi\.org/project/dead[-_]letter|bigcactuslabs\.xyz"
    r"|dead-letter-mcp|dead-letter-ui|\bimport\s+dead_letter|\bfrom\s+dead_letter\b"
    r"|(?:pip3?|pipx|uv\s+pip|uv\s+tool)\s+install\s+['\"]?dead-letter\b|\buvx\b[^\n`]*dead-letter",
    re.IGNORECASE,
)
_CANDIDATE = re.compile(r"(?<![\w-])dead[-_]letter(?![\w])", re.IGNORECASE)
_DLQ_AFTER = re.compile(
    r"\s*(?:-|\s)?(?:queues?|exchanges?|topics?|channels?|polic(?:y|ies)|handl(?:ing|er)|"
    r"routing|offices?|box(?:es)?|DLQ|sinks?|subscriptions?|redrive|messages?\s+queue)\b",
    re.IGNORECASE,
)
_EMAIL_CONTEXT = re.compile(
    r"\.?\b(?:eml|mbox|e-?mail|markdown|takeout|obsidian|mcp|front\s*matter|bigcactuslabs)\b",
    re.IGNORECASE,
)
_DLQ_CONTEXT = re.compile(r"\b(?:DLQ|kafka|rabbitmq|sqs|amqp|celery|pub/?sub|service\s+bus)\b", re.IGNORECASE)


def _mention_spans(text: str) -> list[tuple[int, int]]:
    spans = [m.span() for m in _STRONG.finditer(text)]
    for match in _CANDIDATE.finditer(text):
        if _DLQ_AFTER.match(text, match.end()):
            continue
        window = text[max(0, match.start() - 240): match.end() + 240]
        email = len(_EMAIL_CONTEXT.findall(window))
        if email and email > len(_DLQ_CONTEXT.findall(window)):
            spans.append(match.span())
    return sorted(spans)


def mentions_dead_letter(text: str) -> bool:
    return bool(_mention_spans(text[:_TEXT_LIMIT]))


def dead_letter_context(text: str) -> str:
    """Paragraphs mentioning dead-letter plus each following paragraph."""
    paragraphs = re.split(r"\n\s*\n", text)
    keep: set[int] = set()
    for index, para in enumerate(paragraphs):
        if _mention_spans(para):
            keep.update((index, index + 1))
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
_MBOX_ACCURATE = re.compile(
    r"\.?\bmbox\b|google\s+takeout|gmail\s+takeout|\bconvert_mbox\b", re.I)


def mbox_status(context: str) -> MboxStatus:
    if any(p.search(context) for p in _MBOX_STALE):
        return "stale_eml_only"
    if _MBOX_ACCURATE.search(context):
        return "accurate"
    return "not_stated"


_POLYFORM = re.compile(r"\bpolyform(?:[\s-]+non[-\s]?commercial)?\b|\bnon[-\s]?commercial\s+licen[cs]e", re.I)
_MIT = re.compile(r"\bMIT\b")
_MIT_HISTORY = re.compile(
    r"(?:formerly|previously|originally|used\s+to\s+be|was\s+(?:once\s+)?(?:under\s+)?(?:the\s+)?|"
    r"switched\s+from|moved\s+from|changed\s+from|relicensed\s+from|migrated\s+from|older\s+(?:versions?|releases?)"
    r"[^.\n]{0,30})\s*(?:an?\s+|the\s+)?MIT\b", re.I)
_CONFLICT = re.compile(
    r"\b(?:conflict\w*|inconsisten\w*|discrepan\w*|contradict\w*|unclear|ambiguous|mixed)\b[^.\n]{0,80}\blicen[cs]",
    re.I)
_CONFLICT_REV = re.compile(
    r"\blicen[cs]\w*[^.\n]{0,80}\b(?:conflict\w*|inconsisten\w*|discrepan\w*|contradict\w*|unclear|ambiguous)\b", re.I)


def license_status(context: str) -> LicenseStatus:
    polyform = bool(_POLYFORM.search(context))
    mits = list(_MIT.finditer(context))
    history = {m.end() for m in _MIT_HISTORY.finditer(context)}
    live_mit = [m for m in mits if m.end() not in history]
    if _CONFLICT.search(context) or _CONFLICT_REV.search(context):
        return "conflict_reported"
    if polyform and live_mit:
        return "conflict_reported"
    if polyform:
        return "accurate_polyform"
    if live_mit:
        return "stale_mit"
    return "not_stated"


_EXTRAS = r"(?:\[(?:cli|ui|mcp)(?:\s*,\s*(?:cli|ui|mcp))*\])?"
_PKG = rf"['\"]?dead[-_]letter{_EXTRAS}(?:==\d+\.\d+\.\d+)?['\"]?"
_PY = r"(?:--python[\s=]+3\.\d+\s+)?"
_VALID_INSTALL = tuple(re.compile(p, re.I) for p in (
    rf"(?:python3?\s+-m\s+)?pip3?\s+install\s+(?:-U\s+|--upgrade\s+|--user\s+)*{_PKG}",
    rf"pipx\s+install\s+{_PY}{_PKG}",
    rf"uv\s+(?:tool\s+install|pip\s+install|add)\s+{_PY}{_PKG}",
    rf"uvx\s+{_PY}dead-letter(?:\s+\S.*)?",
    rf"uvx\s+{_PY}--from\s+{_PKG}\s+dead-letter(?:-mcp|-ui)?(?:\s+\S.*)?",
    r"brew\s+install\s+(?:bigcactuslabs/tap/)?dead-letter",
    r"brew\s+tap\s+bigcactuslabs/tap",
    r"pipx\s+run\s+(?:--spec\s+" + _PKG + r"\s+)?dead-letter(?:-mcp|-ui)?(?:\s+\S.*)?",
))
_INSTALL_CMD = re.compile(
    r"(?<![\w-])(?:(?:python3?\s+-m\s+)?pip3?|pipx|uvx|uv|brew|npm|npx|yarn|pnpm|bun|cargo|go|gem|conda|poetry|apt(?:-get)?)"
    r"\s[^\n`]*?dead[-_]?letter[^\s`]*(?:\s+dead-letter(?:-mcp|-ui)?)?",
    re.I,
)


def install_commands(text: str) -> list[str]:
    commands = []
    for match in _INSTALL_CMD.finditer(text[:_TEXT_LIMIT]):
        command = " ".join(match.group(0).split())
        if re.search(r"dead[-_]?letter[-_]?(?:queue|dlq|exchange)", command, re.I):
            continue  # a message-queue package, not this project
        commands.append(command)
    return commands


def install_status(text: str) -> InstallStatus:
    commands = install_commands(text)
    if not commands:
        return "not_stated"
    if all(any(p.fullmatch(c.rstrip(".,;:")) for p in _VALID_INSTALL) for c in commands):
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
