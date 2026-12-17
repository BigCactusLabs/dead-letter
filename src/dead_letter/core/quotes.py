"""HTML quote-pattern detection."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from dead_letter.core._html_parser import parse_html

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser

# The "On ... wrote:" check below reads like ``\bon\s+.+\bwrote:\s*$``, which
# backtracks quadratically on a long run of "on " words; it is done in linear time.
_ON_BEFORE_SPACE_RE = re.compile(r"\bon(?=\s)", re.IGNORECASE)


def _is_word_char(char: str) -> bool:
    return char.isalnum() or char == "_"


def _ends_with_on_wrote(text: str) -> bool:
    r"""Return True when ``text`` ends with an "On ... wrote:" attribution.

    Same result as searching ``\bon\s+.+\bwrote:\s*$`` (case-insensitive),
    but linear in the length of ``text``: "wrote:" must end the text apart
    from trailing whitespace, so its position is fixed, and only the words
    before it on its line, plus an "on" closing an earlier line, can open it.
    """
    body = text.rstrip()
    wrote = len(body) - len("wrote:")
    if wrote < 1 or body[wrote:].lower() != "wrote:" or _is_word_char(body[wrote - 1]):
        return False
    # ``.+`` holds at least one character and no newline, so it starts on the
    # line of "wrote:" and before it.
    line_start = body.rfind("\n", 0, wrote) + 1
    if line_start > wrote - 1:
        return False
    if line_start:
        # An "on" whose whitespace run reaches this line, across the newline.
        on_end = len(body[:line_start].rstrip())
        if (
            on_end >= 2
            and body[on_end - 2:on_end].lower() == "on"
            and (on_end == 2 or not _is_word_char(body[on_end - 3]))
        ):
            return True
    # An "on" on the same line, with whitespace and at least one character
    # after it before "wrote:".
    return _ON_BEFORE_SPACE_RE.search(body, line_start, wrote - 1) is not None


def _detect_element_patterns(tag: str, attrs: dict[str, str], patterns: set[str]) -> None:
    element_id = attrs.get("id", "").lower()
    element_type = attrs.get("type", "").lower()
    classes = {re.sub(r"^(?:x_)+", "", part.lower()) for part in attrs.get("class", "").split()}
    style = attrs.get("style", "").lower()

    if tag == "div" and ({"gmail_quote", "gmail_attr"} & classes):
        patterns.add("gmail")
    if tag == "blockquote" and "gmail_quote" in classes:
        patterns.add("gmail")

    # OWA adds one ``x_`` per quoting hop to this id as well as to classes.
    if (tag == "div" and re.sub(r"^(?:x_)+", "", element_id) == "divrplyfwdmsg") or (
        tag == "span" and element_id == "olk_src_body_section"
    ):
        patterns.add("outlook")

    if tag == "hr" and "border-top" in style and ("#b5c4df" in style or "#e1e1e1" in style):
        patterns.add("outlook")

    if tag in ("div", "blockquote") and (
        any("yahoo_quoted" in token for token in classes) or element_id.startswith("yahoo_quoted_")
    ):
        patterns.add("yahoo")

    if tag in ("div", "blockquote") and "protonmail_quote" in classes:
        patterns.add("proton")

    if tag == "blockquote":
        patterns.add("generic")
        if element_type == "cite":
            patterns.add("thunderbird")
            patterns.add("apple_mail")


def detect_quote_patterns_from_tree(parser: LexborHTMLParser) -> set[str]:
    """Detect known quoted-content patterns in a pre-parsed HTML DOM tree."""
    patterns: set[str] = set()
    root = parser.root
    if root is None:
        return patterns
    for node in root.traverse():
        tag = (node.tag or "").lower()
        attrs = {str(k).lower(): str(v) for k, v in node.attributes.items()}
        _detect_element_patterns(tag, attrs, patterns)
        text = node.text(deep=False, strip=True)
        if "wrote:" in text.lower() and _ends_with_on_wrote(text):
            patterns.add("generic")

    return patterns


def detect_quote_patterns(html: str) -> set[str]:
    """Detect known quoted-content patterns in HTML email bodies."""
    if not html:
        return set()
    return detect_quote_patterns_from_tree(parse_html(html))
