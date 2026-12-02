"""HTML quote-pattern detection."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from dead_letter.core._html_parser import parse_html

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser

_ON_WROTE_RE = re.compile(r"\bon\s+.+\bwrote:\s*$", re.IGNORECASE)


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
        if "wrote:" in text.lower() and _ON_WROTE_RE.search(text):
            patterns.add("generic")

    return patterns


def detect_quote_patterns(html: str) -> set[str]:
    """Detect known quoted-content patterns in HTML email bodies."""
    if not html:
        return set()
    return detect_quote_patterns_from_tree(parse_html(html))
