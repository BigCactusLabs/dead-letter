"""Modular, subprocess-capable email-to-Markdown comparator adapters.

External libraries are lazy-imported inside their respective adapters so missing
packages never break core imports. This file can also be executed directly as a
standalone worker script under any target Python interpreter via:

    python path/to/adapters.py --worker --engine <name> --manifest <in.json> --out <out.json>
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.message import EmailMessage
from html.parser import HTMLParser
import importlib.metadata
import json
import mailbox
import os
from pathlib import Path
import platform
import statistics
import tempfile
import time
from typing import Any


@dataclass(frozen=True, slots=True)
class AdapterSpec:
    """Metadata and conversion hooks for a single benchmarked engine.

    config names, on one line, every non-default option the adapter passes to
    the engine ("defaults" when it passes none). requires lists the pip
    requirement strings for the engine's isolated environment; built-in engines
    that run in the harness interpreter have none.
    """

    name: str
    display_name: str
    license: str
    supports_native_mbox: bool
    thread_mode: str  # "latest" | "full" | "none"
    version_fn: Callable[[], str]
    convert_eml: Callable[[Path], str]
    convert_mbox: Callable[[Path], list[str] | str | dict[str, Any]] | None = None
    config: str = "defaults"
    requires: tuple[str, ...] = ()


NOT_INSTALLED = "not-installed"
"""What an engine's version_fn returns when the engine cannot be found."""


def _pkg_version(dist_name: str, module_name: str | None = None) -> str:
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        if module_name:
            try:
                mod = __import__(module_name)
                return str(getattr(mod, "__version__", "unknown"))
            except Exception:
                pass
        return NOT_INSTALLED


# ---------------------------------------------------------------------------
# Built-in adapters (dead-letter + stdlib-email)
# ---------------------------------------------------------------------------


def _dead_letter_version() -> str:
    ver = _pkg_version("dead-letter", "dead_letter")
    if ver == NOT_INSTALLED:
        return ver
    try:
        import dead_letter

        pkg_file = getattr(dead_letter, "__file__", None)
        if pkg_file:
            p = Path(pkg_file).resolve()
            # Editable / source-tree import sits under <repo>/src/dead_letter/__init__.py
            if p.parent.name == "dead_letter" and p.parent.parent.name == "src":
                if (p.parent.parent.parent / "pyproject.toml").is_file():
                    return f"{ver}+source"
    except Exception:
        pass
    return ver


def _dead_letter_options(thread_mode_name: str, *, preset: bool = True):
    """Return ConvertOptions for a dead-letter row.

    With preset=False they are the library defaults apart from the thread mode:
    the cleanup of the "default" preset, with HTML recovery off. With preset=True
    they equal the MCP server's "default" options: the same cleanup, named here
    so that the row does not depend on the library defaults, and HTML recovery on.
    """
    from dead_letter.core import ConvertOptions, ThreadMode

    mode = ThreadMode.LATEST if thread_mode_name == "latest" else ThreadMode.STRUCTURED
    if not preset:
        return ConvertOptions(thread_mode=mode)
    return ConvertOptions(
        strip_signatures=True,
        strip_tracking_pixels=True,
        strip_signature_images=True,
        allow_fallback_on_html_error=True,
        allow_html_repair_on_panic=True,
        thread_mode=mode,
    )


_DEAD_LETTER_PRESET_CONFIG = (
    "MCP default preset: strip_signatures=True, strip_tracking_pixels=True, "
    "strip_signature_images=True, allow_fallback_on_html_error=True, "
    "allow_html_repair_on_panic=True"
)


def _dead_letter_convert_eml(path: Path, *, thread_mode_name: str, preset: bool = True) -> str:
    # dead_letter.core has no public in-memory conversion, so this writes to a temp file.
    from dead_letter.core import convert

    opts = _dead_letter_options(thread_mode_name, preset=preset)
    with tempfile.TemporaryDirectory(prefix="eb-dl-eml-") as td:
        out_path = Path(td) / "output.md"
        result = convert(path, output=out_path, options=opts)
        if not result.success or result.output is None:
            raise RuntimeError(result.error or "dead-letter conversion failed")
        return Path(result.output).read_text(encoding="utf-8")


def _dead_letter_convert_mbox(path: Path, *, thread_mode_name: str, preset: bool = True) -> list[str]:
    from dead_letter.core.mbox_import import convert_mbox

    opts = _dead_letter_options(thread_mode_name, preset=preset)
    docs: list[str] = []
    with tempfile.TemporaryDirectory(prefix="eb-dl-mbox-") as td:
        out_dir = Path(td) / "mbox_out"
        out_dir.mkdir(parents=True, exist_ok=True)
        for item in convert_mbox(path, output=out_dir, options=opts):
            if not item.success or item.output is None:
                err_msg = (item.error or {}).get("message") or "mbox record conversion failed"
                raise RuntimeError(f"{item.source}: {err_msg}")
            docs.append(Path(item.output).read_text(encoding="utf-8"))
    return docs


class _StdlibHtmlExtractor(HTMLParser):
    """Minimal Python stdlib HTML-to-text extractor (skips script/style)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style"):
            self._skip_depth += 1
        elif t in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "pre"):
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t in ("p", "div", "li", "tr", "h1", "h2", "h3", "h4", "table", "pre"):
            self._chunks.append("\n")
        elif t in ("td", "th"):
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def text(self) -> str:
        lines = [line.strip() for line in "".join(self._chunks).splitlines()]
        return "\n".join(line for line in lines if line)


def _stdlib_extract_message(msg: EmailMessage) -> str:
    subject = str(msg.get("Subject") or "").strip()
    sender = str(msg.get("From") or "").strip()
    date = str(msg.get("Date") or "").strip()

    body_text = ""
    part = msg.get_body(preferencelist=("html", "plain"))
    if part is not None:
        raw_content = part.get_content()
        if isinstance(raw_content, bytes):
            raw_content = raw_content.decode("utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            parser = _StdlibHtmlExtractor()
            parser.feed(str(raw_content))
            parser.close()
            body_text = parser.text()
        else:
            body_text = str(raw_content).strip()

    header_lines = []
    if subject:
        header_lines.append(f"Subject: {subject}")
    if sender:
        header_lines.append(f"From: {sender}")
    if date:
        header_lines.append(f"Date: {date}")
    header_block = "\n".join(header_lines)
    if header_block and body_text:
        return f"{header_block}\n\n{body_text}"
    return header_block or body_text


def _stdlib_email_convert_eml(path: Path) -> str:
    msg = message_from_bytes(path.read_bytes(), policy=policy.default)
    assert isinstance(msg, EmailMessage)
    return _stdlib_extract_message(msg)


def _stdlib_email_convert_mbox(path: Path) -> list[str]:
    docs: list[str] = []
    mbox = mailbox.mbox(str(path))
    try:
        for key in mbox.keys():
            msg = message_from_bytes(mbox.get_bytes(key), policy=policy.default)
            assert isinstance(msg, EmailMessage)
            docs.append(_stdlib_extract_message(msg))
    finally:
        mbox.close()
    return docs


# ---------------------------------------------------------------------------
# External comparator adapters (lazy-imported)
# ---------------------------------------------------------------------------


def _html2text_convert_eml(path: Path) -> str:
    import html2text  # type: ignore[import-not-found]

    msg = message_from_bytes(path.read_bytes(), policy=policy.default)
    assert isinstance(msg, EmailMessage)
    subject = str(msg.get("Subject") or "").strip()
    sender = str(msg.get("From") or "").strip()
    part = msg.get_body(preferencelist=("html", "plain"))
    body_md = ""
    if part is not None:
        raw_content = part.get_content()
        if isinstance(raw_content, bytes):
            raw_content = raw_content.decode("utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            conv = html2text.HTML2Text()
            conv.body_width = 0
            conv.ignore_links = False
            body_md = conv.handle(str(raw_content)).strip()
        else:
            body_md = str(raw_content).strip()
    headers = "\n".join(line for line in (f"# {subject}" if subject else "", f"From: {sender}" if sender else "") if line)
    return f"{headers}\n\n{body_md}".strip() if headers else body_md


_CACHED_MARKITDOWN: Any = None


def _markitdown_convert_eml(path: Path) -> str:
    global _CACHED_MARKITDOWN
    from markitdown import MarkItDown  # type: ignore[import-not-found]

    if _CACHED_MARKITDOWN is None:
        _CACHED_MARKITDOWN = MarkItDown()
    result = _CACHED_MARKITDOWN.convert(str(path))
    return str(getattr(result, "text_content", "") or "")


_CACHED_DOCLING: Any = None


def _docling_convert_eml(path: Path) -> str:
    global _CACHED_DOCLING
    from docling.document_converter import DocumentConverter  # type: ignore[import-not-found]

    if _CACHED_DOCLING is None:
        _CACHED_DOCLING = DocumentConverter()
    result = _CACHED_DOCLING.convert(str(path))
    return str(result.document.export_to_markdown() or "")


def _unstructured_convert_eml(path: Path) -> str:
    os.environ.setdefault("DO_NOT_TRACK", "1")
    os.environ.setdefault("UNSTRUCTURED_DISABLE_NOTICE", "1")
    from unstructured.partition.email import partition_email  # type: ignore[import-not-found]

    try:
        elements = partition_email(filename=str(path), include_headers=True)
    except TypeError:
        elements = partition_email(filename=str(path))
    try:
        from unstructured.staging.base import elements_to_md  # type: ignore[import-not-found]

        return str(elements_to_md(elements) or "")
    except Exception:
        return "\n\n".join(str(el) for el in elements if str(el).strip())


def _xberg_extract(path: Path) -> list[str] | str:
    import xberg  # type: ignore[import-not-found]

    if hasattr(xberg, "ExtractInput") and hasattr(xberg, "extract"):
        inp = xberg.ExtractInput(kind="uri", uri=str(path))
        config = xberg.ExtractionConfig(output_format="markdown") if hasattr(xberg, "ExtractionConfig") else None
        coro = xberg.extract(inp, config) if config is not None else xberg.extract(inp)
        output = asyncio.run(coro)
        results = getattr(output, "results", None) or []
        if len(results) > 1:
            return [str(getattr(item, "content", "") or "") for item in results]
        if results:
            return str(getattr(results[0], "content", "") or "")
        return ""
    if hasattr(xberg, "extract_file_sync"):
        result = xberg.extract_file_sync(str(path))
        return str(getattr(result, "content", "") or "")
    raise RuntimeError("Unsupported xberg Python API surface")


def _xberg_convert_eml(path: Path) -> str:
    res = _xberg_extract(path)
    return "\n\n".join(res) if isinstance(res, list) else res


def _opendockit_extract(path: Path) -> str:
    import opendockit  # type: ignore[import-not-found]

    if hasattr(opendockit, "convert_file"):
        result = opendockit.convert_file(str(path))
    elif hasattr(opendockit, "convert"):
        result = opendockit.convert(path.read_bytes(), path.name)
    else:
        raise RuntimeError("Unsupported opendockit Python API surface")
    return str(getattr(result, "text", getattr(result, "markdown", result)) or "")


def _docling_version() -> str:
    v = _pkg_version("docling")
    if v != NOT_INSTALLED:
        return v
    return _pkg_version("docling-slim", "docling")


def _ezmd_convert_eml(path: Path) -> str:
    import ezmd  # type: ignore[import-not-found]

    result = ezmd.convert(str(path))
    return str(getattr(result, "markdown", result) or "")


def _ezmd_convert_mbox(path: Path) -> dict[str, Any] | str:
    import ezmd  # type: ignore[import-not-found]

    result = ezmd.convert(str(path))
    md = str(getattr(result, "markdown", result) or "")
    msg_count: int | None = None
    fm = getattr(result, "frontmatter", None)
    if isinstance(fm, dict):
        extra = fm.get("extra")
        if isinstance(extra, dict) and isinstance(extra.get("messages"), int):
            msg_count = extra["messages"]
    if msg_count is None:
        doc = getattr(result, "document", None)
        meta = getattr(doc, "metadata", None)
        extra = getattr(meta, "extra", None)
        if isinstance(extra, dict) and isinstance(extra.get("messages"), int):
            msg_count = extra["messages"]
    if msg_count is not None:
        return {"text": md, "message_count": msg_count}
    return md


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

ADAPTERS: dict[str, AdapterSpec] = {
    "dead-letter-latest": AdapterSpec(
        name="dead-letter-latest",
        display_name="dead-letter (latest, MCP preset)",
        license="Apache-2.0",
        supports_native_mbox=True,
        thread_mode="latest",
        version_fn=_dead_letter_version,
        convert_eml=lambda p: _dead_letter_convert_eml(p, thread_mode_name="latest"),
        convert_mbox=lambda p: _dead_letter_convert_mbox(p, thread_mode_name="latest"),
        config=f"{_DEAD_LETTER_PRESET_CONFIG}; thread_mode=latest (library default)",
    ),
    "dead-letter-structured": AdapterSpec(
        name="dead-letter-structured",
        display_name="dead-letter (MCP preset)",
        license="Apache-2.0",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=_dead_letter_version,
        convert_eml=lambda p: _dead_letter_convert_eml(p, thread_mode_name="structured"),
        convert_mbox=lambda p: _dead_letter_convert_mbox(p, thread_mode_name="structured"),
        config=f"{_DEAD_LETTER_PRESET_CONFIG}; thread_mode=structured",
    ),
    "dead-letter-library": AdapterSpec(
        name="dead-letter-library",
        display_name="dead-letter (library defaults, full thread)",
        license="Apache-2.0",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=_dead_letter_version,
        convert_eml=lambda p: _dead_letter_convert_eml(p, thread_mode_name="structured", preset=False),
        convert_mbox=lambda p: _dead_letter_convert_mbox(p, thread_mode_name="structured", preset=False),
        config=(
            "thread_mode=structured (the library default is latest); "
            "every other option at its ConvertOptions default"
        ),
    ),
    "stdlib-email": AdapterSpec(
        name="stdlib-email",
        display_name="stdlib email",
        license="PSF-2.0",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=lambda: platform.python_version(),
        convert_eml=_stdlib_email_convert_eml,
        convert_mbox=_stdlib_email_convert_mbox,
    ),
    "stdlib-html2text": AdapterSpec(
        name="stdlib-html2text",
        display_name="stdlib + html2text",
        license="GPL-3.0-or-later",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: _pkg_version("html2text", "html2text"),
        convert_eml=_html2text_convert_eml,
        convert_mbox=None,
        config="body_width=0",
        requires=("html2text>=2024.2.26",),
    ),
    "markitdown": AdapterSpec(
        name="markitdown",
        display_name="MarkItDown",
        license="MIT",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: _pkg_version("markitdown", "markitdown"),
        convert_eml=_markitdown_convert_eml,
        convert_mbox=None,
        requires=("markitdown>=0.1.0",),
    ),
    "docling": AdapterSpec(
        name="docling",
        display_name="Docling",
        license="MIT",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=_docling_version,
        convert_eml=_docling_convert_eml,
        convert_mbox=None,
        requires=("docling-slim[format-email]>=2.156.0",),
    ),
    "unstructured": AdapterSpec(
        name="unstructured",
        display_name="Unstructured",
        license="Apache-2.0",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: _pkg_version("unstructured", "unstructured"),
        convert_eml=_unstructured_convert_eml,
        convert_mbox=None,
        config="partition_email(include_headers=True); output via elements_to_md",
        requires=("unstructured>=0.16.0", "python-dateutil>=2.8.0"),
    ),
    "xberg": AdapterSpec(
        name="xberg",
        display_name="Xberg",
        license="MIT",
        supports_native_mbox=False,
        thread_mode="full",
        version_fn=lambda: _pkg_version("xberg", "xberg"),
        convert_eml=_xberg_convert_eml,
        convert_mbox=None,
        config="output_format='markdown'",
        requires=("xberg>=1.5.0",),
    ),
    "opendockit": AdapterSpec(
        name="opendockit",
        display_name="OpenDocKit",
        license="MIT",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=lambda: _pkg_version("opendockit", "opendockit"),
        convert_eml=_opendockit_extract,
        convert_mbox=_opendockit_extract,
        requires=("opendockit>=0.1.0",),
    ),
    "ezmd": AdapterSpec(
        name="ezmd",
        display_name="ezmd",
        license="Apache-2.0",
        supports_native_mbox=True,
        thread_mode="full",
        version_fn=lambda: _pkg_version("ezmd", "ezmd"),
        convert_eml=_ezmd_convert_eml,
        convert_mbox=_ezmd_convert_mbox,
        requires=("ezmd>=0.1.0",),
    ),
}


def get_adapter(name: str) -> AdapterSpec:
    """Look up a registered adapter by key."""
    if name not in ADAPTERS:
        available = ", ".join(sorted(ADAPTERS))
        raise KeyError(f"Unknown engine {name!r}. Available: {available}")
    return ADAPTERS[name]


DEFAULT_REPEAT = 5


def _run_task(spec: AdapterSpec, engine: str, kind: str, path: Path) -> str | list[str] | dict[str, Any]:
    if kind == "eml":
        return spec.convert_eml(path)
    if kind == "mbox":
        if spec.convert_mbox is None:
            raise RuntimeError(f"Engine {engine!r} does not natively support .mbox")
        return spec.convert_mbox(path)
    raise ValueError(f"Unsupported task kind: {kind!r}")


def execute_tasks(engine: str, tasks: list[dict[str, Any]], repeat: int = DEFAULT_REPEAT) -> dict[str, Any]:
    """Execute a manifest of conversion tasks inside the current Python process.

    One untimed warm-up conversion of the first eml task runs first. Each eml
    task is then timed ``repeat`` times: latency_ms is the median and
    latency_ms_min the minimum. mbox tasks are timed once. A task whose first
    attempt raises is recorded as failed without further attempts; a later
    attempt that raises also marks the task failed.
    """
    if repeat < 1:
        raise ValueError(f"repeat must be >= 1, got {repeat}")
    spec = get_adapter(engine)
    results: list[dict[str, Any]] = []

    first_eml = next((t for t in tasks if str(t["kind"]) == "eml"), None)
    if first_eml is not None:
        try:
            spec.convert_eml(Path(first_eml["path"]))
        except Exception:
            pass  # The timed attempt records the failure.

    for task in tasks:
        task_id = str(task["id"])
        kind = str(task["kind"])
        path = Path(task["path"])
        attempts = repeat if kind == "eml" else 1
        timings: list[float] = []
        out: str | list[str] | dict[str, Any] | None = None
        error: str | None = None
        for attempt in range(attempts):
            started = time.perf_counter()
            try:
                value = _run_task(spec, engine, kind, path)
            except Exception as exc:
                timings.append((time.perf_counter() - started) * 1000.0)
                error = f"{type(exc).__name__}: {exc}"
                break
            timings.append((time.perf_counter() - started) * 1000.0)
            if attempt == 0:
                out = value
        if error is not None:
            failed_ms = round(timings[-1], 3)
            results.append({
                "id": task_id,
                "kind": kind,
                "ok": False,
                "output": None,
                "latency_ms": failed_ms,
                "latency_ms_min": failed_ms,
                "error": error,
            })
        else:
            results.append({
                "id": task_id,
                "kind": kind,
                "ok": True,
                "output": out,
                "latency_ms": round(statistics.median(timings), 3),
                "latency_ms_min": round(min(timings), 3),
                "error": None,
            })

    return {
        "engine": spec.name,
        "engine_version": spec.version_fn(),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "results": results,
    }


def _worker_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated subprocess adapter worker.")
    parser.add_argument("--worker", action="store_true", required=True)
    parser.add_argument("--engine", required=True)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--repeat", type=int, default=DEFAULT_REPEAT)
    args = parser.parse_args(argv)

    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    payload = execute_tasks(args.engine, manifest["tasks"], repeat=args.repeat)
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(_worker_main())
