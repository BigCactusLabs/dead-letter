"""Pre-sanitization image filtering for signature images and tracking pixels."""

from __future__ import annotations

import re
import unicodedata

from selectolax.lexbor import LexborNode

from dead_letter.core._hidden_stats import HiddenTextStats
from dead_letter.core._html_parser import drop_foreign_raw_text, parse_html
from dead_letter.core.hidden_text import (
    matched_sheet_styles,
    strip_hidden_from_tree,
)

from dead_letter.core.types import StrippedImage, StrippedImageCategory

_RE_DIMENSION_ATTR = re.compile(r"^[01]$")
_RE_SIGNATURE_DIMENSION = re.compile(r"^\s*(\d+)(?:px)?\s*$", re.IGNORECASE)
_RE_CSS_DIMENSION = re.compile(
    r"(?<![\w-])(?:width|height)\s*:\s*([01])(?:px)?\s*(?:!important\s*)?(?:;|$)",
    re.IGNORECASE,
)
_RE_CSS_HIDDEN = re.compile(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", re.IGNORECASE)

_SIGNATURE_WRAPPER_SELECTORS = {
    "gmail_signature_wrapper": [
        '[data-smartmail="gmail_signature"]',
        ".gmail_signature",
    ],
    "thunderbird_signature_wrapper": [
        ".moz-signature",
        ".moz-txt-sig",
    ],
    "apple_mail_signature_wrapper": [
        ".Apple-string-attachment",
    ],
    "front_signature_wrapper": [
        ".front-signature",
        '[id$="Signature"]',
    ],
}

_GMAIL_MAIL_SIG_PATTERN = "googleusercontent.com/mail-sig/"
_MAX_SIGNATURE_IMAGE_DIMENSION = 200
_MAX_SIGNATURE_DIMENSION_DIGITS = len(str(_MAX_SIGNATURE_IMAGE_DIMENSION))

_BLOCK_TAGS = frozenset({
    "div", "p", "table", "section", "article", "main", "header", "footer", "nav",
    "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "blockquote",
})

# Checked in this order; the first match names the reason. A tuple keeps the
# reason stable across runs (set order varies with the hash seed).
_SIGNATURE_FILENAME_PATTERNS: tuple[str, ...] = (
    "logo", "banner", "signature", "spacer", "pixel", "separator",
    "facebook", "linkedin", "twitter", "instagram", "youtube", "tiktok", "github",
    "icon", "badge",
)


def cid_url_target(url: str) -> str | None:
    """Return what follows a ``cid:`` scheme written in any letter case, else None.

    Surrounding whitespace around the URL and target is stripped, matching HTML
    URL-attribute parsing and ``_pipeline._CID_URL_START_RE``. URL schemes are
    ASCII case-insensitive (RFC 3986), so ``CID:`` names a part too. The target
    is otherwise returned as written: matching it to a Content-ID, including
    ``%`` decoding (RFC 2392), is left to the caller, which knows the parts.
    """
    stripped = url.strip()
    if len(stripped) >= 4 and stripped[:4].isascii() and stripped[:4].lower() == "cid:":
        return stripped[4:].strip()
    return None


def filter_images(
    html: str,
    *,
    strip_signature_images: bool,
    strip_tracking_pixels: bool,
) -> tuple[str, list[StrippedImage]]:
    """Remove noise images from raw HTML before sanitization.

    Returns the cleaned HTML and a list of stripped image records for diagnostics.
    """
    filtered_html, stripped, _remaining_cids = filter_images_with_remaining_cids(
        html,
        strip_signature_images=strip_signature_images,
        strip_tracking_pixels=strip_tracking_pixels,
    )
    return filtered_html, stripped


def _mark_subtree_covered(root: LexborNode, covered: set[int]) -> None:
    """Record ``mem_id`` for ``root`` and all non-covered element descendants iteratively."""
    stack = [root]
    while stack:
        node = stack.pop()
        node_id = node.mem_id
        if node_id in covered:
            continue
        covered.add(node_id)
        child = node.child
        while child is not None:
            if child.tag and child.tag != "-text":
                stack.append(child)
            child = child.next


def _is_cid_image(img: LexborNode) -> bool:
    return cid_url_target(img.attributes.get("src", "") or "") is not None


def _strip_signature_wrappers(
    tree, stripped: list[StrippedImage], *, preserve_cid_images: bool = False,
) -> None:
    """Strip Layer 1 signature wrappers and Layer 4 subsequent-sibling images in O(N).

    ``preserve_cid_images`` leaves every ``cid:`` image in place.
    """
    covered: set[int] = set()
    visited_siblings: set[int] = set()
    for reason, selectors in _SIGNATURE_WRAPPER_SELECTORS.items():
        for selector in selectors:
            for container in tree.css(selector):
                if container.parent is None:
                    continue
                container_id = container.mem_id
                if container_id in covered:
                    continue

                for img in container.css("img"):
                    if preserve_cid_images and _is_cid_image(img):
                        continue
                    stripped.append(StrippedImage(
                        category=StrippedImageCategory.SIGNATURE_IMAGE,
                        reason=reason,
                        reference=img.attributes.get("src", "") or "",
                    ))
                    img.decompose()
                _mark_subtree_covered(container, covered)

                # Layer 4: strip images that are subsequent siblings of the wrapper.
                sibling = container.next
                while sibling is not None:
                    sibling_id = sibling.mem_id
                    # If a prior container already walked past this sibling, it
                    # also walked all following siblings up to the next block stop.
                    if sibling_id in visited_siblings:
                        break
                    if sibling.tag == "img" and not (preserve_cid_images and _is_cid_image(sibling)):
                        stripped.append(StrippedImage(
                            category=StrippedImageCategory.SIGNATURE_IMAGE,
                            reason="structural_boundary_extension",
                            reference=sibling.attributes.get("src", "") or "",
                        ))
                        next_sib = sibling.next
                        sibling.decompose()
                        sibling = next_sib
                        continue
                    if sibling.tag and sibling.tag != "-text":
                        if sibling.tag in _BLOCK_TAGS:
                            text_content = sibling.text(separator="", strip=True)
                            if text_content:
                                break
                        for nested_img in sibling.css("img"):
                            if preserve_cid_images and _is_cid_image(nested_img):
                                continue
                            stripped.append(StrippedImage(
                                category=StrippedImageCategory.SIGNATURE_IMAGE,
                                reason="structural_boundary_extension",
                                reference=nested_img.attributes.get("src", "") or "",
                            ))
                            nested_img.decompose()
                        _mark_subtree_covered(sibling, covered)
                    visited_siblings.add(sibling_id)
                    sibling = sibling.next


def filter_images_with_remaining_cids(
    html: str,
    *,
    strip_signature_images: bool,
    strip_tracking_pixels: bool,
    hidden_text_stats: HiddenTextStats | None = None,
    preserve_cid_images: bool = False,
) -> tuple[str, list[StrippedImage], set[str]]:
    """Remove noise images and also report surviving ``cid:`` reference targets.

    When both flags are false, filtering is skipped and ``remaining_cids`` is empty.
    When ``hidden_text_stats`` is given, hidden text is stripped from the same
    parsed tree after image filtering, so the HTML is parsed only once.
    ``preserve_cid_images`` exempts ``cid:`` images from signature-image
    stripping, for a caller that embeds them and then deletes the only other
    copy. Remote images and hidden text are filtered as usual.
    """
    if not strip_signature_images and not strip_tracking_pixels:
        return html, [], set()

    tree = parse_html(html)
    # Only node deletions follow matching. No new DOM node can reuse a matched address.
    sheet_styles = matched_sheet_styles(tree) if hidden_text_stats is not None else None
    stripped: list[StrippedImage] = []
    to_remove: list = []

    # Layer 1: strip images inside signature wrappers and decompose immediately.
    # Decomposing before the main loop ensures these nodes don't appear in
    # subsequent tree.css("img") calls (selectolax returns different Python
    # objects per query, so id()-based dedup doesn't work; mem_id tracks DOM identity).
    if strip_signature_images:
        _strip_signature_wrappers(tree, stripped, preserve_cid_images=preserve_cid_images)

    remaining_cids: set[str] = set()
    for img in tree.css("img"):

        src = img.attributes.get("src", "") or ""
        alt = img.attributes.get("alt", "") or ""

        target = cid_url_target(src)
        if strip_signature_images and not (preserve_cid_images and target is not None):
            reason = _detect_signature_image(img, src, alt)
            if reason is not None:
                stripped.append(StrippedImage(
                    category=StrippedImageCategory.SIGNATURE_IMAGE,
                    reason=reason,
                    reference=src,
                ))
                to_remove.append(img)
                continue

        if strip_tracking_pixels:
            reason = _detect_tracking_pixel(img, src)
            if reason is not None:
                stripped.append(StrippedImage(
                    category=StrippedImageCategory.TRACKING_PIXEL,
                    reason=reason,
                    reference=src,
                ))
                to_remove.append(img)
                continue

        if target is not None:
            remaining_cids.add(target)

    for node in to_remove:
        node.decompose()

    changed = bool(stripped)
    if hidden_text_stats is not None:
        if strip_hidden_from_tree(tree, hidden_text_stats, sheet_styles):
            changed = True
            # Recompute surviving CIDs after hidden subtrees are removed so a
            # stripped image whose only other copy lived inside hidden HTML is
            # not falsely kept as referenced.
            remaining_cids = {
                target
                for img in tree.css("img")
                if (target := cid_url_target(img.attributes.get("src", "") or "")) is not None
            }

    if not changed:
        # Like strip_hidden_html: serializing again could only lose detail, such
        # as the first line break of a pre.
        return html, stripped, remaining_cids

    drop_foreign_raw_text(tree, html)
    # Without a hidden-text pass, keep a non-empty <head> (for example <title>
    # when strip_hidden_text=False) so changed and unchanged paths agree.
    if hidden_text_stats is None and tree.head is not None and tree.head.child is not None:
        html_out = tree.html or ""
    else:
        body = tree.body
        html_out = (body.html if body else tree.html) or ""
    if not html_out:
        remaining_cids.clear()
    return html_out, stripped, remaining_cids


def _detect_signature_image(img: LexborNode, src: str, alt: str) -> str | None:
    """Return detection reason if img is a signature image (Layers 2-3), else None."""
    # Layer 2: Gmail proxy URL.
    if _GMAIL_MAIL_SIG_PATTERN in src:
        return "gmail_mail_sig_url"

    # Layer 3: Small, filename-like signature image matching.
    if not _has_plausible_signature_size(img):
        return None

    filename = src.rsplit("/", 1)[-1].split("?", 1)[0].split("#", 1)[0]
    tokens = set(re.findall(r"[a-z0-9]+", f"{filename} {alt}".lower()))
    for pattern in _SIGNATURE_FILENAME_PATTERNS:
        if pattern in tokens:
            return f"filename_pattern:{pattern}"

    return None


def _dimension_at_most_limit(raw_digits: str) -> bool:
    start = 0
    length = len(raw_digits)
    while start < length and unicodedata.digit(raw_digits[start], -1) == 0:
        start += 1
    digits = raw_digits[start:] or "0"
    return len(digits) <= _MAX_SIGNATURE_DIMENSION_DIGITS and int(digits) <= _MAX_SIGNATURE_IMAGE_DIMENSION


def _has_plausible_signature_size(img: LexborNode) -> bool:
    dimensions = [
        img.attributes.get("width", "") or "",
        img.attributes.get("height", "") or "",
    ]
    if not any(dimensions):
        return True

    return any(
        _dimension_at_most_limit(match.group(1))
        for dimension in dimensions
        if (match := _RE_SIGNATURE_DIMENSION.match(dimension))
    )


def _detect_tracking_pixel(img: LexborNode, src: str) -> str | None:
    """Return detection reason if img is a tracking pixel, else None."""
    # Safeguard: never strip CID references via tracking pixel detection.
    if cid_url_target(src) is not None:
        return None

    # Heuristic 1: dimension check (HTML attributes).
    width_attr = img.attributes.get("width", "") or ""
    height_attr = img.attributes.get("height", "") or ""
    width_match = bool(width_attr and _RE_DIMENSION_ATTR.match(width_attr))
    height_match = bool(height_attr and _RE_DIMENSION_ATTR.match(height_attr))
    if width_match and height_match:
        return "dimension_heuristic"
    if (width_match and not height_attr) or (height_match and not width_attr):
        return "dimension_heuristic"

    # Heuristic 1: dimension check (inline CSS).
    style = img.attributes.get("style", "") or ""
    if style:
        css_dims = _RE_CSS_DIMENSION.findall(style)
        if len(css_dims) >= 2:
            return "dimension_heuristic"
        if css_dims:
            other_attr = width_attr or height_attr
            if other_attr and _RE_DIMENSION_ATTR.match(other_attr):
                return "dimension_heuristic"

    # Heuristic 2: hidden images.
    if style and _RE_CSS_HIDDEN.search(style):
        return "hidden_image"

    return None
