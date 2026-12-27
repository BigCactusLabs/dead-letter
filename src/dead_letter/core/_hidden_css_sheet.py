"""HTML <style> sheet extraction, cascade layers, and selector matching."""

from __future__ import annotations

import math
import re
from typing import Any

from selectolax.lexbor import SelectolaxError

from dead_letter.core._hidden_css_tokens import (
    _ASCII_WHITESPACE,
    _CLOSER,
    _COMMENT_END_RE,
    _CSS_ESCAPE_RE,
    _FAMILY_IDENT,
    _PLAIN_TAG_RE,
    _PSEUDO_ELEMENT,
    _SCREEN_QUERIES,
    _SHEET_PROPS,
    _STYLE_BLOCK_UNSAFE_RE,
    _STYLE_CLOSE_RE,
    _STYLE_OPEN_RE,
    _TEXT_ONLY_TAGS,
    _ascii_lower,
    _css_tokens,
    _css_unescape,
    _identifier_text,
    _split_css,
    _split_declarations,
)


# Sheet resolution bounds. Past any of them the sheets are ignored as a whole,
# so a truncated cascade can never strip text a complete one would keep.
_MAX_SHEET_SELECTORS = 2000


_MAX_SELECTOR_LENGTH = 256


# Estimated matching cost, in rough nanoseconds: per selector, elements times
# (a flat per-element check plus the ancestor/sibling choices Lexbor may retry).
_MAX_SHEET_WORK = 200_000_000


_SHEET_ELEMENT_COST = 16


_MAX_SHEET_MATCHES = 100_000


# Declaration text copied to (and parsed for) matching elements, summed over
# every match: one long rule matching many elements must not cost gigabytes.
_MAX_SHEET_DECL_BYTES = 2_000_000


def _starts_in_text(html: str, position: int, target: int) -> bool:
    """Whether markup read from ``position``, which is in text, is back in text at ``target``.

    False when ``target`` is inside a tag, an attribute value or a comment, and
    for any markup on the way whose end is not plain.
    """
    while True:
        position = html.find("<", position)
        if position == target:
            return True
        following = html[position + 1:position + 2]
        if following in ("!", "?"):
            if html.startswith("<!--", position):
                # ``<!-->`` and ``<!--->`` are whole comments.
                end = _COMMENT_END_RE.search(html, position + 4)
                if end is None or end.group() != "-->" or html.startswith((">", "->"), position + 4):
                    return False
                position = end.end()
            elif html.startswith("<![CDATA[", position):
                return False
            else:
                position = html.find(">", position) + 1
        elif following == "/" or (following.isascii() and following.isalpha()):
            tag = _PLAIN_TAG_RE.match(html, position)
            if tag is None or tag.group(1).lower() in _TEXT_ONLY_TAGS:
                return False
            position = tag.end()
        else:
            position += 1  # a "<" in the text
        if not 0 < position <= target:
            return False


def _without_style_sheets(html: str) -> str | None:
    """Reduce ``<style>`` sheets to their unconditional declarations in O(N).

    Returns ``None`` when a ``<style>`` tag or its end is ambiguous or malformed,
    so the caller routes conservatively to the linear DOM walk without quadratic
    copies. What looks like a sheet inside an attribute or a comment would
    otherwise take real attributes out of the scan.
    """
    pieces: list[str] = []
    sheets: list[str] = []
    position = 0
    while True:
        opening = _STYLE_OPEN_RE.search(html, position)
        if opening is None:
            break
        tag = _PLAIN_TAG_RE.match(html, opening.start())
        if tag is None or tag.group(1).lower() != "style" or "<" in tag.group()[1:]:
            return None
        if not _starts_in_text(html, position, opening.start()):
            return None
        close = _STYLE_CLOSE_RE.search(html, tag.end())
        if close is None:
            return None
        inner = html[tag.end():close.start()].replace("\r\n", "\n").replace("\r", "\n").strip(_ASCII_WHITESPACE)
        if inner.startswith("<!--"):
            inner = inner[4:]
        if inner.endswith("-->"):
            inner = inner[:-3]
        if _STYLE_BLOCK_UNSAFE_RE.search(inner) is not None:
            return None
        pieces.append(html[position:opening.start()])
        sheets.append(inner)
        position = close.end()
    if not pieces:
        return html
    pieces.append(html[position:])
    # Unconditional sheet declarations stay in the scan: they can hide text.
    for sheet in sheets:
        rules = _sheet_rules(sheet)
        if rules is None:
            return None
        for _prelude, block in rules:
            declarations = _relevant_declarations(block)
            if declarations:
                pieces.append(_CSS_ESCAPE_RE.sub(_css_unescape, declarations) + ";")
    return " ".join(pieces)


def _at_prelude(text: str) -> tuple[str, str]:
    """An at-rule's name, lowercased, and what follows it; empty for any other text."""
    text = text.strip(_ASCII_WHITESPACE)
    match = _FAMILY_IDENT.match(text, 1) if text.startswith("@") else None
    if match is None:
        return "", ""
    return _ascii_lower(_identifier_text(match[0])), text[match.end():].lstrip(_ASCII_WHITESPACE)


def _unconditional_at_rule(prelude: str) -> bool:
    """True for ``@media`` whose query list holds a query every screen matches."""
    name, queries = _at_prelude(prelude)
    if name != "media":
        return False
    for query in _split_css(queries, ","):
        # Whitespace right after a hexadecimal escape belongs to the identifier.
        words = [(kind, raw) for kind, raw in _css_tokens(query) if kind != "space"]
        if 1 <= len(words) <= 2 and all(kind == "name" and _FAMILY_IDENT.fullmatch(raw) for kind, raw in words):
            if " ".join(_ascii_lower(_identifier_text(raw)) for _kind, raw in words) in _SCREEN_QUERIES:
                return True
    return False


# CSS-wide keywords, which cannot name a layer.
_RESERVED_LAYER_NAMES = frozenset({"initial", "inherit", "unset", "revert", "revert-layer", "default"})


def _layer_paths(text: str) -> list[list[str]]:
    """The dotted layer names of an ``@layer`` rule; empty when any is invalid."""
    paths: list[list[str]] = []
    for item in _split_css(text, ","):
        item = item.strip(_ASCII_WHITESPACE)
        path: list[str] = []
        position = 0
        while match := _FAMILY_IDENT.match(item, position):
            name = _identifier_text(match[0])
            if _ascii_lower(name) in _RESERVED_LAYER_NAMES:
                return []
            path.append(name)
            position = match.end()
            if item[position:position + 1] != ".":
                break
            position += 1
        if match is None or position != len(item):
            return []
        paths.append(path)
    return paths


class _Layers:
    """Intern layer paths as integer IDs. Children keep their first appearance order."""

    def __init__(self) -> None:
        self.children: list[dict[str | int, int]] = [{}]

    def layer(self, parent: int, path: list[str]) -> int:
        """The layer ``path`` names inside ``parent``; an empty path makes an anonymous one."""
        for part in path or [""]:
            key = part or len(self.children)
            children = self.children[parent]
            if key not in children:
                children[key] = len(self.children)
                self.children.append({})
            parent = children[key]
        return parent

    def ranks(self) -> dict[int, int]:
        """Cascade order: a layer's own rules follow its sublayers, so the root comes last."""
        ranks: dict[int, int] = {}
        stack = [(0, False)]
        while stack:
            node, visited = stack.pop()
            if visited:
                ranks[node] = len(ranks)
            else:
                stack.append((node, True))
                stack.extend((child, False) for child in reversed(self.children[node].values()))
        return ranks


def _names_layer(css: str) -> bool:
    """Whether ``@layer``, or an ``@import`` into a layer, occurs in ``css``."""
    at_rule = previous = ""
    depth = 0
    for kind, raw in _css_tokens(css):
        if kind == "name":
            name = _ascii_lower(_identifier_text(raw))
            if previous == "@":
                at_rule, depth = name, 0
            if name == "layer" and not depth and (previous == "@" or at_rule == "import"):
                return True
        elif kind in (";", "{", "}"):
            at_rule = ""
        else:
            depth += (kind == "(") - (kind == ")")
        previous = kind
    return False


def _layer_statement(statement: str, parent: int | None, layers: _Layers) -> bool:
    """Apply an at-rule without a block; False when it leaves the layer order unknown."""
    kind, names = _at_prelude(statement)
    if kind == "import":
        return not _names_layer(statement)
    if kind == "layer":
        if parent is None:
            return False
        for path in _layer_paths(names):
            layers.layer(parent, path)
    return True


def _sheet_rules(css: str) -> list[tuple[str, str]] | None:
    """Unconditional style rules of one sheet as ``(selector list, declarations)``."""
    rules = _sheet_rules_layered(css, _Layers())
    return None if rules is None else [(selector, declarations) for selector, declarations, _layer in rules]


def _sheet_rules_layered(css: str, layers: _Layers) -> list[tuple[str, str, int]] | None:
    """Unconditional style rules as ``(selector list, declarations, layer ID)``.

    One linear pass that skips strings and comments. A rule counts as
    unconditional at the top level, inside a layer, or inside ``@media`` blocks
    that apply to every screen; every other at-rule block is skipped, including
    the rules nested in it. Returns None for a sheet that nests rules inside
    style rules, which this parser does not model, and for one whose layer order
    depends on a condition or an import.
    """
    rules: list[tuple[str, str, int]] = []
    active: list[int | None] = [0]  # the layer of each open block; None inside a skipped one
    stack: list[str] = []
    pieces: list[str] = []
    declaration_start = 0
    custom_block = False
    selector: str | None = None
    between = True
    at_rule = False
    for kind, raw in _css_tokens(css):
        if not stack and selector is None and len(active) == 1 and between and kind in ("<!--", "-->"):
            continue
        if not stack and kind == "{":
            if selector is not None:
                # A custom property can hold a brace block as its value.
                if not custom_block:
                    name, sep, _ = "".join(pieces[declaration_start:]).partition(":")
                    if not sep or not _CSS_ESCAPE_RE.sub(_css_unescape, name.strip(_ASCII_WHITESPACE)).startswith("--"):
                        return None
                    custom_block = True
                pieces.append(raw)
                stack.append("}")
                continue
            declaration_start = 0
            custom_block = False
            prelude = "".join(pieces)
            pieces.clear()
            if prelude.lstrip(_ASCII_WHITESPACE).startswith("@"):
                parent = active[-1]
                name, rest = _at_prelude(prelude)
                if name == "layer":
                    if parent is None:
                        return None
                    paths = _layer_paths(rest) if rest else [[]]
                    active.append(layers.layer(parent, paths[0]) if len(paths) == 1 else None)
                else:
                    active.append(parent if _unconditional_at_rule(prelude) else None)
            else:
                selector = prelude
            between = True
        elif not stack and kind == "}" and (selector is not None or len(active) > 1):
            if selector is not None:
                if active[-1] is not None and selector:
                    rules.append((selector, "".join(pieces), active[-1]))
                selector = None
            elif len(active) > 1:
                active.pop()
            pieces.clear()
            between = True
        elif selector is None and not between and at_rule and not stack and kind == ";":
            if not _layer_statement("".join(pieces), active[-1], layers):
                return None
            pieces.clear()
            between = True
        else:
            if not stack and kind == ";":
                declaration_start = len(pieces) + 1
                custom_block = False
            if kind in _CLOSER:
                stack.append(_CLOSER[kind])
            elif stack and kind == stack[-1]:
                stack.pop()
            if kind not in ("space", "comment"):
                if between:
                    at_rule = kind == "@"
                between = False
            pieces.append(" " if kind == "comment" else raw)
    if selector and active[-1] is not None:
        rules.append((selector, "".join(pieces), active[-1]))
    elif selector is None and at_rule and not between:
        # The end of the sheet closes a statement as ";" does.
        if not _layer_statement("".join(pieces), active[-1], layers):
            return None
    return rules


def _relevant_declarations(block: str) -> str:
    return ";".join(
        part.strip(_ASCII_WHITESPACE) for part in _split_declarations(block)
        if _CSS_ESCAPE_RE.sub(_css_unescape, part.partition(":")[0]).strip(_ASCII_WHITESPACE).lower() in _SHEET_PROPS
    )


def _split_selectors(prelude: str) -> list[str]:
    return _split_css(prelude, ",")


def _normalized_selector(selector: str) -> tuple[str, int]:
    """Collapse inter-token whitespace, preserving literal whitespace in strings and names."""
    pieces: list[str] = []
    length = 0
    space = False
    for kind, raw in _css_tokens(selector):
        if kind in ("space", "comment"):
            space = bool(pieces)
            continue
        if space:
            pieces.append(" ")
            length += 1
            space = False
        pieces.append(raw)
        length += len(_CSS_ESCAPE_RE.sub(_css_unescape, raw)) if kind in ("name", "string") else len(raw)
    return "".join(pieces), length


def _selector_shape(selector: str) -> str:
    """One word per identifier, one placeholder per attribute. Keep syntactic punctuation."""
    pieces: list[str] = []
    depth = 0
    for kind, raw in _css_tokens(selector):
        if kind == "[":
            if not depth:
                pieces.append("[a]")
            depth += 1
        elif depth:
            depth -= kind == "]"
        elif kind == "name":
            name = _CSS_ESCAPE_RE.sub(_css_unescape, raw).lower()
            pieces.append(name if name.isascii() and re.fullmatch(r"[\w-]+", name) else "a")
        elif kind in ("comment", "space"):
            pieces.append(" ")
        elif kind in ("url", "string"):
            pieces.append("a")
        else:
            pieces.append(raw)
    return "".join(pieces)


def _specificity(selector: str) -> tuple[int, int, int]:
    return _selector_specificity(_selector_shape(selector))


def _selector_specificity(text: str) -> tuple[int, int, int]:
    ids = classes = types = 0
    i = 0
    tokens = re.findall(r"[-\w]+|\s+|.", text)
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if token in (".", "#", "["):
            ids += token == "#"
            classes += token != "#"
            i += 2 if token == "[" else 1
        elif token == ":" and i < len(tokens):
            name = tokens[i]
            i += 1
            if i >= len(tokens) or tokens[i] != "(":
                classes += 1
                continue
            start = i + 1
            depth = 1
            of = None
            i = start
            while i < len(tokens) and depth:
                if depth == 1 and tokens[i] == "of" and of is None and i > start and tokens[i - 1].isspace():
                    of = i + 1
                depth += (tokens[i] == "(") - (tokens[i] == ")")
                i += 1
            classes += name not in ("is", "not", "has", "where", "matches", "-webkit-any", "-moz-any")
            if name in ("nth-child", "nth-last-child") and of is not None:
                start = of
            elif name not in ("is", "not", "has", "matches", "-webkit-any", "-moz-any"):
                continue
            inner = "".join(tokens[start:i - 1])
            a, b, c = max(_selector_specificity(part) for part in _split_selectors(inner))
            ids += a
            classes += b
            types += c
        elif re.fullmatch(r"[-\w]+", token):
            types += 1
    return ids, classes, types


def _backtracking_combinators(selector: str) -> tuple[int, int]:
    shape = _selector_shape(selector)
    text = re.sub(r"\s*([>+~,()])\s*", r"\1", shape.strip(_ASCII_WHITESPACE))
    return len(re.findall(r"\s+", text)) + text.count(":has("), text.count("~")


def _tree_span(tree: Any) -> tuple[int, int]:
    """Maximum element depth and maximum child count, in one iterative walk."""
    root = tree.root
    if root is None:
        return 0, 0
    max_depth = 1
    max_children = 0
    stack: list[tuple[Any, int]] = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
        children = 0
        child = node.child
        while child is not None:
            tag = child.tag
            if tag and tag[0] != "-" and tag[0] != "!":
                children += 1
                stack.append((child, depth + 1))
            child = child.next
        if children > max_children:
            max_children = children
    return max_depth, max_children


def _sheet_context(parent: Any, contexts: dict[int, str]) -> str:
    """Cache ancestor contexts so adjacent sheets in a deep tree share the walk."""
    path = []
    while parent is not None and parent.mem_id not in contexts:
        path.append(parent)
        parent = parent.parent
    context = contexts[parent.mem_id] if parent is not None else "html"
    for node in reversed(path):
        tag = node.tag
        if context == "template" or tag == "template":
            context = "template"
        elif tag == "math":
            context = "math"
        elif tag == "svg" or (context == "math" and (
            tag in ("mi", "mo", "mn", "ms", "mtext") or (
                tag == "annotation-xml" and (node.attributes.get("encoding") or "").lower()
                in ("text/html", "application/xhtml+xml")
            )
        )):
            context = "html"
        contexts[node.mem_id] = context
    return context


# An element's sheet declarations: the text of its one matching rule, or each
# matching rule's layer rank and text in cascade order.
SheetStyles = dict[int, str | tuple[tuple[int, str], ...]]


def matched_sheet_styles(
    tree: Any,
    *,
    max_selectors: int | None = None,
    max_work: int | None = None,
    max_matches: int | None = None,
    normalizer: Any = None,
) -> SheetStyles:
    """Map element ``mem_id`` to its sheet declarations in cascade order.

    Selector matching is Lexbor's, so combinators, attribute selectors and
    static pseudo-classes resolve as written; dynamic pseudo-classes match
    nothing and pseudo-element selectors are skipped (they style generated
    boxes, not the element's text). A rule with a selector Lexbor cannot parse
    is dropped whole, as a browser drops it. Returns ``{}`` when a sheet nests
    rules, when the order of its cascade layers is conditional, or when any work
    bound is exceeded (the aggregate declaration bytes included). Declarations
    retain their original escape sequences.
    """
    selector_limit = _MAX_SHEET_SELECTORS if max_selectors is None else max_selectors
    work_limit = _MAX_SHEET_WORK if max_work is None else max_work
    match_limit = _MAX_SHEET_MATCHES if max_matches is None else max_matches
    normalize = _normalized_selector if normalizer is None else normalizer
    layers = _Layers()
    conditional_layers = False
    rules: list[tuple[list[str], str, int]] = []
    selector_count = 0
    contexts: dict[int, str] = {}
    preferred = None
    for sheet in tree.css("style"):
        attrs = sheet.attributes
        mime = attrs.get("type")
        if mime and not (mime.isascii() and mime.lower() == "text/css"):
            continue
        if _sheet_context(sheet.parent, contexts) != "html":
            continue
        title = attrs.get("title")
        if title:
            preferred = preferred or title
            if title != preferred:
                continue
        media = sheet.attributes.get("media")
        css = sheet.text(deep=True, separator="")
        if not css:
            continue
        if media and not _unconditional_at_rule("@media " + media):
            conditional_layers = conditional_layers or _names_layer(css)
            continue
        parsed = _sheet_rules_layered(css, layers)
        if parsed is None:
            return {}
        for prelude, block, layer in parsed:
            declarations = _relevant_declarations(block)
            if not declarations:
                continue
            raw_selectors = _split_selectors(prelude)
            available = selector_limit - selector_count
            if len(raw_selectors) > available:
                # Empty lists void only this rule. Pseudo-elements use no match budget.
                if all(s.strip(_ASCII_WHITESPACE) and not s.lstrip(_ASCII_WHITESPACE).startswith("}")
                       for s in raw_selectors):
                    for raw_selector in raw_selectors:
                        if ":" not in raw_selector or not _PSEUDO_ELEMENT.search(_selector_shape(raw_selector)):
                            available -= 1
                            if available < 0:
                                return {}
            normalized = [normalize(selector) for selector in raw_selectors]
            if any(length > _MAX_SELECTOR_LENGTH for _, length in normalized):
                return {}  # skipping one rule could drop the override that reveals text
            selectors = [selector for selector, _ in normalized]
            if not all(selectors) or any(s.startswith("}") for s in selectors):
                continue  # an empty selector voids the rule
            selectors = [s for s in selectors if not _PSEUDO_ELEMENT.search(_selector_shape(s))]
            if not selectors:
                continue
            selector_count += len(selectors)
            if selector_count > selector_limit:
                return {}
            rules.append((selectors, declarations, layer))
    if not rules or (conditional_layers and any(layer for _selectors, _declarations, layer in rules)):
        return {}

    elements = len(tree.css("*"))
    span: tuple[int, int] | None = None
    work = 0
    for selectors, _declarations, _layer in rules:
        for selector in selectors:
            retries = 0
            descendants, siblings = _backtracking_combinators(selector)
            if descendants or siblings:
                if span is None:
                    span = _tree_span(tree)
                retries = max(1, math.comb(span[0], descendants)) * max(1, math.comb(span[1], siblings))
            work += elements * (_SHEET_ELEMENT_COST + retries)
            if work > work_limit:
                return {}

    ranks = layers.ranks()
    matched: dict[int, list[tuple[tuple[int, int, int, int, int], str]]] = {}
    matches = 0
    declaration_bytes = 0
    for order, (selectors, declarations, layer) in enumerate(rules):
        found: list[tuple[tuple[int, int, int, int, int], Any]] = []
        try:
            for selector in selectors:
                key = (ranks[layer], *_specificity(selector), order)
                found.extend((key, node) for node in tree.css(selector))
        except SelectolaxError:
            continue  # one unparseable selector voids the whole rule
        matches += len(found)
        # Bound the total declaration bytes represented by the matches.
        declaration_bytes += len(found) * len(declarations.encode("utf-8"))
        if matches > match_limit or declaration_bytes > _MAX_SHEET_DECL_BYTES:
            return {}
        for key, node in found:
            matched.setdefault(node.mem_id, []).append((key, declarations))
    return {
        mem_id: items[0][1] if len(items) == 1 else tuple((key[0], declarations) for key, declarations in sorted(items))
        for mem_id, items in matched.items()
    }
