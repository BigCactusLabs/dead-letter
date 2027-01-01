"""Single construction point for selectolax Lexbor documents."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from selectolax.lexbor import LexborHTMLParser

_FOREIGN_ROOT_RE = re.compile(r"<(?:svg|math)", re.IGNORECASE)
# The serializer writes the text of these tags unescaped in every namespace.
_RAW_TEXT_TAGS = frozenset({"style", "script", "xmp", "iframe", "noembed", "noframes", "plaintext"})
# Elements whose content is HTML again (HTML Standard, "integration point").
_SVG_INTEGRATION_POINTS = frozenset({"foreignobject", "desc", "title"})
_MATH_TEXT_INTEGRATION_POINTS = frozenset({"mi", "mo", "mn", "ms", "mtext"})
# Immediate children of a MathML text integration point that stay in MathML.
_MATH_INTEGRATION_EXCEPTIONS = frozenset({"mglyph", "malignmark"})
_HTML_ENCODINGS = ("text/html", "application/xhtml+xml")


def parse_html(html: str) -> LexborHTMLParser:
    """Parse ``html`` as a full document without Lexbor DOM events.

    Lexbor's default events mutate the tree while parsing (for example,
    cloning the selected ``<option>`` into ``<selectedcontent>``), which would
    duplicate email text. ``WO_EVENTS`` keeps the tree as written.
    """
    from selectolax.lexbor import LexborDocumentOptions, LexborHTMLParser

    return LexborHTMLParser(html, options=LexborDocumentOptions.WO_EVENTS)


def drop_foreign_raw_text(tree: LexborHTMLParser, html: str) -> None:
    """Remove raw-text elements inside SVG or MathML before ``tree`` is serialized.

    In those namespaces ``<style>&lt;img&gt;</style>`` holds text with a
    decoded ``<``. The serializer writes it unescaped, so the next parse would
    turn text no client shows into live links and images. Inert HTML
    ``<template>`` elements are removed too when foreign markup is present,
    because Lexbor keeps template fragments out of ``node.child`` while still
    serializing them. The sanitizer drops these elements with their content
    anyway. ``html`` is the parsed source.
    """
    if tree.root is None or not _FOREIGN_ROOT_RE.search(html):
        return
    dropped: list[Any] = []
    # Each node with the namespace context inherited from its parent:
    # "" (HTML), "svg", "math", "math-text" (child of a MathML text integration
    # point), or "math-annotation-xml" (child of a non-HTML MathML annotation-xml).
    stack: list[tuple[Any, str]] = [(tree.root, "")]
    while stack:
        node, parent_ns = stack.pop()
        tag = (node.tag or "").lower()
        if parent_ns == "":
            own_ns = tag if tag in ("svg", "math") else ""
        elif parent_ns == "math-text":
            if tag in _MATH_INTEGRATION_EXCEPTIONS:
                own_ns = "math"
            elif tag in ("svg", "math"):
                own_ns = tag
            else:
                own_ns = ""
        elif parent_ns == "math-annotation-xml":
            own_ns = "svg" if tag == "svg" else "math"
        else:
            own_ns = parent_ns

        if own_ns and tag in _RAW_TEXT_TAGS:
            dropped.append(node)
            continue
        if not own_ns and tag == "template":
            dropped.append(node)
            continue

        if not own_ns:
            child_ns = ""
        elif own_ns == "svg":
            child_ns = "" if tag in _SVG_INTEGRATION_POINTS else "svg"
        elif tag in _MATH_TEXT_INTEGRATION_POINTS:
            child_ns = "math-text"
        elif tag == "annotation-xml":
            encoding = (node.attributes.get("encoding") or "").lower()
            child_ns = "" if encoding in _HTML_ENCODINGS else "math-annotation-xml"
        else:
            child_ns = "math"

        child = node.child
        while child is not None:
            stack.append((child, child_ns))
            child = child.next
    for node in dropped:
        node.decompose()
