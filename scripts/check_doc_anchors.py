"""Validate internal Markdown heading anchors across maintained documentation.

Complements `.github/workflows/docs-link-check.yml`: lychee remaps
`https://github.com/BigCactusLabs/dead-letter/(blob|tree)/main/...` URLs to
local files while stripping `#fragment` suffixes, so broken heading anchors in
both relative links and absolute GitHub `main` links would otherwise pass CI.

Checks ATX headings (`#`..`######`) and explicit `<a id|name="...">` anchors
against inline Markdown links (including links wrapped across lines within a
paragraph) while ignoring fenced code blocks, inline code spans, and GitHub
line-range anchors (`#L10-L20`).
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
MAINTAINED_ROOTS = frozenset({"docs", "plugin", "skills", "mcpb", "docker", ".github"})
MAINTAINED_EXTRAS = frozenset({"benchmarks/README.md"})

# High-traffic public entry bookmarks that external readers, PyPI pages, or
# portable skills depend on even if an internal link changes.
REQUIRED_PUBLIC_ANCHORS: tuple[tuple[str, str], ...] = (
    ("README.md", "-install"),
    ("README.md", "-quick-start"),
    ("README.md", "-mcp-server"),
    ("docs/reference/gmail-takeout.md", "compressed-input"),
    ("docs/reference/gmail-takeout.md", "large-archives-and-failures"),
    ("docs/reference/gmail-takeout.md", "web-local-path-import-0410"),
    ("docs/reference/gmail-takeout.md", "web-browser-upload-0411"),
    ("docs/reference/gmail-takeout.md", "web-resume-a-stopped-import-0411"),
    ("docs/reference/gmail-takeout.md", "mcp-bounded-convert_mbox"),
    ("docs/recipes/demo/README.md", "storyboard"),
    ("docs/recipes/demo/README.md", "reusable-versions"),
    ("docs/recipes/demo/README.md", "captions"),
    ("docs/recipes/demo/README.md", "capture"),
    ("docs/recipes/demo/README.md", "regenerate"),
    ("docs/recipes/takeout-to-obsidian.md", "without-cloning-the-repository"),
    ("docs/recipes/takeout-to-obsidian.md", "what-obsidian-shows"),
)

_GH_MAIN_RE = re.compile(
    r"^https://github\.com/BigCactusLabs/dead-letter/(?:blob|tree)/main/([^#?]*)(?:#([^?]+))?$"
)
_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")
_LINK_TITLE_RE = re.compile(r"""\s+(?:"[^"]*"|'[^']*'|\([^)]*\))\s*$""")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.*?)\s*(?:#+\s*)?$")
_HTML_ANCHOR_RE = re.compile(r"""<a\s+[^>]*(?:id|name)=["']([^"']+)["']""", re.IGNORECASE)
_LINE_ANCHOR_RE = re.compile(r"^L\d+(?:-L\d+)?$")


@dataclass(frozen=True)
class AnchorIssue:
    source: str
    line: int
    raw_target: str
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "line": self.line,
            "target": self.raw_target,
            "reason": self.reason,
        }


def github_slug(heading: str) -> str:
    """Compute the GitHub-Flavored Markdown anchor slug for an ATX heading."""
    text = re.sub(r"`([^`]*)`", r"\1", heading)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = text.strip().lower()
    out: list[str] = []
    for ch in text:
        if ch in (" ", "-"):
            out.append("-")
        else:
            cat = unicodedata.category(ch)
            if cat[0] in ("L", "N", "M") or cat == "Pc":
                out.append(ch)
    return "".join(out)


def extract_anchors(markdown_text: str) -> set[str]:
    """Return all ATX heading slugs and explicit HTML anchors in Markdown."""
    anchors: set[str] = set()
    counts: dict[str, int] = {}
    fence_char: str | None = None
    fence_len = 0

    for line in markdown_text.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                fence_char = None
                fence_len = 0
                continue
        if fence_char is not None:
            continue

        for html_match in _HTML_ANCHOR_RE.finditer(line):
            anchors.add(html_match.group(1))

        heading_match = _HEADING_RE.match(line)
        if heading_match:
            base = github_slug(heading_match.group(1))
            seen = counts.get(base, 0)
            counts[base] = seen + 1
            anchors.add(base if seen == 0 else f"{base}-{seen}")

    return anchors


def strip_inline_code(text: str) -> str:
    """Replace backtick-delimited inline code spans with spaces, keeping length/newlines."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i] == "`":
            j = i
            while j < n and text[j] == "`":
                j += 1
            ticks = text[i:j]
            end = text.find(ticks, j)
            if end != -1:
                segment = text[i : end + len(ticks)]
                out.append("".join("\n" if ch == "\n" else " " for ch in segment))
                i = end + len(ticks)
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def strip_fenced_blocks(markdown_text: str) -> str:
    """Replace fenced code block lines with empty lines to preserve line numbers."""
    out_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in markdown_text.splitlines():
        fence_match = _FENCE_RE.match(line)
        if fence_match:
            marker = fence_match.group(1)
            if fence_char is None:
                fence_char = marker[0]
                fence_len = len(marker)
                out_lines.append("")
                continue
            if marker[0] == fence_char and len(marker) >= fence_len and line.strip() == marker:
                fence_char = None
                fence_len = 0
                out_lines.append("")
                continue
        out_lines.append("" if fence_char is not None else line)

    return "\n".join(out_lines)


def inventory_maintained_markdown(root: Path = ROOT) -> list[Path]:
    """List tracked Markdown files matching `.github/workflows/docs-link-check.yml`."""
    output = subprocess.check_output(
        ["git", "ls-files", "*.md"], cwd=root, text=True
    )
    selected: list[Path] = []
    for rel in output.splitlines():
        if (
            "/" not in rel
            or rel.split("/", 1)[0] in MAINTAINED_ROOTS
            or rel in MAINTAINED_EXTRAS
        ):
            path = root / rel
            if path.is_file():
                selected.append(path)
    return selected


def load_files_from(list_file: Path, *, root: Path = ROOT) -> list[Path]:
    """Load newline-separated Markdown file paths relative to `root`."""
    paths: list[Path] = []
    for raw in list_file.read_text(encoding="utf-8").splitlines():
        item = raw.strip()
        if not item:
            continue
        candidate = Path(item)
        resolved = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if resolved.is_file():
            paths.append(resolved)
    return paths


def _clean_link_target(raw: str) -> str:
    target = " ".join(raw.strip().split())
    target = _LINK_TITLE_RE.sub("", target).strip()
    if target.startswith("<") and target.endswith(">"):
        target = target[1:-1]
    return target


def _line_starts(text: str) -> list[int]:
    starts = [0]
    for idx, ch in enumerate(text):
        if ch == "\n":
            starts.append(idx + 1)
    return starts


def check_files(
    files: list[Path],
    *,
    root: Path = ROOT,
    required_anchors: tuple[tuple[str, str], ...] = (),
) -> tuple[int, list[AnchorIssue]]:
    """Validate all anchored internal and GitHub-main links in `files`."""
    root_resolved = root.resolve()
    anchor_cache: dict[Path, set[str]] = {}
    issues: list[AnchorIssue] = []
    checked = 0

    def get_anchors(path: Path) -> set[str]:
        if path not in anchor_cache:
            anchor_cache[path] = extract_anchors(path.read_text(encoding="utf-8"))
        return anchor_cache[path]

    def display_path(path: Path) -> str:
        try:
            return path.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            return path.as_posix()

    for md_path in files:
        rel_source = display_path(md_path)
        raw_text = md_path.read_text(encoding="utf-8")
        sanitized = strip_inline_code(strip_fenced_blocks(raw_text))
        starts = _line_starts(sanitized)

        for match in _LINK_RE.finditer(sanitized):
            if "\n\n" in match.group(0):
                continue
            lineno = bisect_right(starts, match.start())
            raw = _clean_link_target(match.group(1))
            gh_match = _GH_MAIN_RE.match(raw)
            if gh_match:
                path_part = unquote(gh_match.group(1))
                fragment = gh_match.group(2)
                if not fragment:
                    continue
                target = (
                    (root_resolved / path_part).resolve()
                    if path_part
                    else (root_resolved / "README.md").resolve()
                )
            elif re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw):
                continue
            else:
                if "#" not in raw:
                    continue
                path_part, fragment = raw.split("#", 1)
                if not fragment:
                    continue
                path_part = unquote(path_part)
                target = (
                    md_path.resolve()
                    if not path_part
                    else (md_path.parent / path_part).resolve()
                )

            decoded_fragment = unquote(fragment)
            if _LINE_ANCHOR_RE.match(decoded_fragment):
                continue

            checked += 1
            if not target.exists():
                issues.append(
                    AnchorIssue(rel_source, lineno, raw, "target path does not exist")
                )
                continue
            if target.is_dir():
                target = target / "README.md"
            if not target.is_file():
                issues.append(
                    AnchorIssue(rel_source, lineno, raw, "target is not a file")
                )
                continue
            if target.suffix.lower() != ".md":
                continue
            if decoded_fragment not in get_anchors(target):
                issues.append(
                    AnchorIssue(
                        rel_source,
                        lineno,
                        raw,
                        f"anchor #{decoded_fragment} not found in {display_path(target)}",
                    )
                )

    for rel_file, required_slug in required_anchors:
        checked += 1
        target = (root_resolved / rel_file).resolve()
        if not target.is_file():
            issues.append(
                AnchorIssue(
                    "<required-public-anchors>",
                    0,
                    f"{rel_file}#{required_slug}",
                    "required public anchor file missing",
                )
            )
            continue
        if required_slug not in get_anchors(target):
            issues.append(
                AnchorIssue(
                    "<required-public-anchors>",
                    0,
                    f"{rel_file}#{required_slug}",
                    f"required public anchor #{required_slug} missing in {rel_file}",
                )
            )

    return checked, issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        default=ROOT,
        help="Repository root directory (default: checkout root)",
    )
    parser.add_argument(
        "--files",
        type=Path,
        nargs="*",
        help="Explicit Markdown files to check instead of git-tracked maintained docs",
    )
    parser.add_argument(
        "--files-from",
        type=Path,
        default=None,
        help="Read newline-separated Markdown paths from a file (matches docs-link-check.yml)",
    )
    parser.add_argument(
        "--skip-required-anchors",
        action="store_true",
        help="Do not enforce REQUIRED_PUBLIC_ANCHORS (useful with --files)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON summary to stdout",
    )
    args = parser.parse_args(argv)

    root = args.root.resolve()
    if args.files_from is not None:
        files = load_files_from(args.files_from, root=root)
    elif args.files:
        files = [p.resolve() for p in args.files]
    else:
        files = inventory_maintained_markdown(root)
    required = () if args.skip_required_anchors else REQUIRED_PUBLIC_ANCHORS
    checked, issues = check_files(files, root=root, required_anchors=required)

    if args.as_json:
        print(
            json.dumps(
                {
                    "files": len(files),
                    "checked_anchors": checked,
                    "errors": len(issues),
                    "issues": [issue.to_dict() for issue in issues],
                },
                indent=2,
            )
        )
    elif issues:
        for issue in issues:
            loc = f"{issue.source}:{issue.line}" if issue.line else issue.source
            print(f"FAIL: {loc}: {issue.raw_target} ({issue.reason})", file=sys.stderr)
    else:
        print(
            f"PASS: checked {checked} anchored links across {len(files)} Markdown files; 0 errors"
        )

    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
