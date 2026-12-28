"""HTML normalization stage for conversion pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field

from dead_letter.core._html_parser import parse_html
from dead_letter.core.html_to_markdown_adapter import convert_html_to_markdown
from dead_letter.core.quotes import detect_quote_patterns_from_tree
from dead_letter.core.sanitize import sanitize_html


@dataclass(slots=True)
class HtmlConversionResult:
    markdown: str
    quote_patterns: set[str]
    raw_html: str | None
    warnings: list[dict[str, str]] = field(default_factory=list)
    used_text_fallback: bool = False


def html_to_markdown(
    html: str,
    *,
    include_raw_html: bool = False,
    already_sanitized: bool = False,
    detect_quotes: bool = True,
) -> HtmlConversionResult:
    """Sanitize then convert HTML body to markdown while collecting quote hints."""
    cleaned = html if already_sanitized else sanitize_html(html)
    patterns: set[str] = set()
    markdown = ""
    warnings: list[dict[str, str]] = []
    fallback_flag: list[bool] = []
    if cleaned:
        if detect_quotes:
            # Parse once: detect quotes on the unmutated DOM, then flatten deep HTML if needed.
            tree = parse_html(cleaned)
            patterns = detect_quote_patterns_from_tree(tree)
            markdown = convert_html_to_markdown(
                cleaned,
                warnings=warnings,
                parsed_tree=tree,
                fallback_used=fallback_flag,
            )
        else:
            markdown = convert_html_to_markdown(
                cleaned,
                warnings=warnings,
                fallback_used=fallback_flag,
            )

    return HtmlConversionResult(
        markdown=markdown,
        quote_patterns=patterns,
        raw_html=cleaned if include_raw_html else None,
        warnings=warnings,
        used_text_fallback=bool(fallback_flag),
    )


def html_has_italic_nodes(html: str, *, already_sanitized: bool = False) -> bool:
    cleaned = html if already_sanitized else sanitize_html(html)
    if not cleaned:
        return False
    return parse_html(cleaned).css_first("i") is not None


def unwrap_italic_tags(html: str, *, already_sanitized: bool = False) -> str:
    cleaned = html if already_sanitized else sanitize_html(html)
    if not cleaned:
        return ""

    parser = parse_html(cleaned)
    for node in list(parser.css("i")):
        node.unwrap()
    return parser.html or ""


# Elements that may enclose a body's single pre without changing what it is.
# Lexbor always builds html, head and body; mail clients wrap the pre in div.
_PRE_WRAPPER_TAGS = frozenset({"html", "head", "body", "div"})
_HTML_WHITESPACE = " \t\n\r\f"


def pre_only_text(html: str) -> str | None:
    """Text of a body that is only one ``pre`` element of text, else None.

    Such a body is a plain-text message in an HTML wrapper. It qualifies when
    the document has exactly one ``pre``, the ``pre`` holds character data
    only, every other element encloses it and is ``html``, ``head``, ``body``
    or ``div``, all text outside it is whitespace, and its own text is not.
    Comments are ignored. One pass over the tree.
    """
    if not html or "<pre" not in html.lower():
        return None
    root = parse_html(html).root
    if root is None:
        return None
    pre = None
    wrappers = 0
    parts: list[str] = []
    for node in root.traverse(include_text=True):
        tag = node.tag
        if tag == "-comment":
            continue
        if tag == "-text":
            parent = node.parent
            text = node.text_content or ""
            if parent is not None and parent.tag == "pre":
                parts.append(text)
            elif text.strip(_HTML_WHITESPACE):
                return None
        elif tag == "pre":
            if pre is not None:
                return None
            pre = node
        elif tag in _PRE_WRAPPER_TAGS:
            wrappers += 1
        else:
            return None
    if pre is None:
        return None
    ancestors = 0
    parent = pre.parent
    while parent is not None and parent.tag in _PRE_WRAPPER_TAGS:
        ancestors += 1
        parent = parent.parent
    # The empty head is the one wrapper that does not enclose the pre.
    if parent is None or parent.tag != "-document" or wrappers != ancestors + 1:
        return None
    text = "".join(parts)
    return text if text.strip() else None
