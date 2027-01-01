"""Fresh MBOX workers and plain-text conversions load only what they use."""

from __future__ import annotations

import ast
import hashlib
import importlib
import inspect
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from dead_letter import _mbox_worker
from dead_letter.core import _hidden_stats, _pipeline, calendar, hidden_text, image_filter, mbox_import, mbox_isolation, mime, render

HTML_MODULES = ("html_to_markdown", "nh3", "selectolax", "dead_letter.core.hidden_text")
OPTIONAL_MODULES = HTML_MODULES
# What the calendar parser replaced; no conversion may load them again.
REMOVED_MODULES = ("icalendar", "dateutil", "tzdata", "zoneinfo")
# Only a .msg file or a TNEF part needs these, and only a TNEF part the last one.
MSG_MODULES = tuple(f"dead_letter.core.{name}" for name in ("_msg", "_mapi", "_rtf", "_tnef"))

PLAIN_EML = (
    b"From: Sender <sender@example.test>\r\nTo: reader@example.test\r\nSubject: Plain\r\n"
    b"Date: Mon, 02 Mar 2026 09:00:00 +0000\r\nMessage-ID: <plain@example.test>\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n\r\nHello from plain text.\r\n"
)
HTML_EML = PLAIN_EML.replace(b"text/plain", b"text/html").replace(
    b"Hello from plain text.",
    b'<p>Hello from <b>HTML</b>.</p><div style="display:none">hidden words</div>',
)
CALENDAR_EML = PLAIN_EML.replace(b"text/plain", b"text/calendar").replace(
    b"Hello from plain text.",
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//EN\r\nBEGIN:VEVENT\r\nUID:1\r\n"
    b"DTSTART:20260302T090000Z\r\nSUMMARY:Planning\r\nEND:VEVENT\r\nEND:VCALENDAR",
)

# A file beside the text, which is no TNEF container whatever its name ends in.
ATTACHMENT_EML = PLAIN_EML.replace(
    b"Content-Type: text/plain; charset=utf-8\r\n\r\nHello from plain text.",
    b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n--b\r\n'
    b"Content-Type: text/plain\r\n\r\nHello from plain text.\r\n--b\r\n"
    b'Content-Type: application/octet-stream; name="data.dat"\r\nContent-Transfer-Encoding: base64\r\n\r\n'
    b"eJ8+IgEA\r\n--b--",
)
# One that holds only its version: without any attribute it would be unreadable.
TNEF_EML = ATTACHMENT_EML.replace(b"data.dat", b"winmail.dat").replace(b"eJ8+IgEA", b"eJ8+IgEAAQaQCAAEAAAAAAABAAEA")

# Helpers the pipeline loads on first use, with the module that defines each.
LAZY_HELPERS = {
    "sanitize_html": "sanitize",
    "may_contain_hidden_html": "hidden_text",
    "strip_hidden_html": "hidden_text",
    "cid_url_target": "image_filter",
    "filter_images_with_remaining_cids": "image_filter",
    "segment_html_conversation": "html_conversation",
    "html_to_markdown": "html",
    "html_has_italic_nodes": "html",
    "unwrap_italic_tags": "html",
    "pre_only_text": "html",
    "_serialize_tree": "html_to_markdown_adapter",
}


def _run_isolated(code: str, *args: str) -> Any:
    """Run ``code`` as a worker is run (``-I -B``); it prints one JSON value."""
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code, *args], capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def _loaded_after(statements: str) -> set[str]:
    return set(_run_isolated(f"import json, sys\n{statements}\nprint(json.dumps(sorted(sys.modules)))"))


def _conversion(raw: bytes, expected: str) -> str:
    return (
        "import dead_letter.core.mbox_import\n"
        "from dead_letter.core import convert_bytes\n"
        f"output = convert_bytes({raw!r})\n"
        "assert output.success, output\n"
        f"assert {expected!r} in output.markdown, output.markdown\n"
    )


@pytest.fixture(scope="module")
def loaded_by() -> dict[str, set[str]]:
    return {
        "import": _loaded_after("import dead_letter.core.mbox_import"),
        "plain": _loaded_after(_conversion(PLAIN_EML, "Hello from plain text.")),
        "html": _loaded_after(_conversion(HTML_EML, "Hello from **HTML**.")),
        "calendar": _loaded_after(_conversion(CALENDAR_EML, "Planning")),
        "attachment": _loaded_after(_conversion(ATTACHMENT_EML, "data.dat")),
    }


@pytest.mark.parametrize("module", OPTIONAL_MODULES)
@pytest.mark.parametrize("scenario", ["import", "plain"])
def test_plain_text_path_does_not_load(loaded_by: dict[str, set[str]], scenario: str, module: str) -> None:
    assert module not in loaded_by[scenario]


def test_html_path_loads_html_modules(loaded_by: dict[str, set[str]]) -> None:
    assert set(HTML_MODULES) <= loaded_by["html"]  # the names above are real


@pytest.mark.parametrize("module", [*OPTIONAL_MODULES, *REMOVED_MODULES])
def test_calendar_part_needs_no_other_package(loaded_by: dict[str, set[str]], module: str) -> None:
    assert module not in loaded_by["calendar"]


@pytest.mark.parametrize("module", MSG_MODULES)
def test_eml_conversion_does_not_load_the_msg_reader(loaded_by: dict[str, set[str]], module: str) -> None:
    importlib.import_module(module)  # The name is real.
    assert not any(module in loaded for loaded in loaded_by.values())


def test_tnef_part_loads_its_reader_alone() -> None:
    loaded = _loaded_after(_conversion(TNEF_EML, "body_fallback: none"))
    assert {"dead_letter.core._tnef", "dead_letter.core._mapi"} <= loaded and "dead_letter.core._msg" not in loaded


@pytest.mark.parametrize("module", ["dead_letter.core._cfb", *MSG_MODULES])
def test_msg_reader_imports_only_the_standard_library_and_this_package(module: str) -> None:
    source = importlib.import_module(module).__file__
    assert source is not None
    tree = ast.parse(Path(source).read_text(encoding="utf-8"))
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert names and {name.partition(".")[0] for name in names} <= {*sys.stdlib_module_names, "dead_letter"}


def test_calendar_parser_imports_only_the_standard_library_and_this_package() -> None:
    tree = ast.parse(Path(calendar.__file__).read_text(encoding="utf-8"))
    names = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert names and {name.partition(".")[0] for name in names} <= {*sys.stdlib_module_names, "dead_letter"}


def test_worker_script_converts_without_parent_or_optional_modules(tmp_path: Path) -> None:
    source = tmp_path / "input.eml"
    source.write_bytes(PLAIN_EML)
    digest = hashlib.sha256(PLAIN_EML).hexdigest()
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "record": {"index": 1, "envelope_offset": 0, "message_offset": 0, "end_offset": len(PLAIN_EML),
                   "sha256": digest, "path": str(source)},
        "archive_name": "mail.mbox", "archive": None, "options": {}, "bundles": False, "unescape": "preserve",
    }), encoding="utf-8")
    (tmp_path / "artifacts").mkdir()
    code = (
        "import json, runpy, sys\n"
        "script = sys.argv.pop(1)\n"
        "try:\n"
        "    runpy.run_path(script, run_name='__main__')\n"
        "except SystemExit as exc:\n"
        "    assert exc.code == 0, exc.code\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    loaded = set(_run_isolated(code, str(Path(_mbox_worker.__file__).resolve()), str(request)))
    receipt = json.loads((tmp_path / "receipt.json").read_text(encoding="utf-8"))
    assert receipt["success"] is True and receipt["sha256"] == digest
    artifact, = (tmp_path / "artifacts").glob("*.md")
    assert "Hello from plain text." in artifact.read_text(encoding="utf-8")
    unwanted = {*OPTIONAL_MODULES, *MSG_MODULES, "dead_letter.core.mbox_isolation"}
    assert not loaded & unwanted


def test_worker_top_level_imports_only_the_standard_library() -> None:
    tree = ast.parse(Path(_mbox_worker.__file__).read_text(encoding="utf-8"))
    names = {alias.name for node in tree.body if isinstance(node, ast.Import) for alias in node.names}
    names |= {node.module or "" for node in tree.body if isinstance(node, ast.ImportFrom)}
    assert names and {name.partition(".")[0] for name in names} <= sys.stdlib_module_names


def test_worker_and_parent_agree_on_the_receipt_limit() -> None:
    assert _mbox_worker.MAX_RECEIPT_BYTES == mbox_isolation.MAX_RECEIPT_BYTES


def test_hidden_text_stats_is_one_class() -> None:
    for module in (hidden_text, _pipeline, calendar, image_filter, mime, render):
        assert module.HiddenTextStats is _hidden_stats.HiddenTextStats


def test_deferred_names_stay_module_attributes() -> None:
    assert mbox_import.MboxBudgetError is mbox_isolation.MboxBudgetError
    assert mbox_import.WorkerBudgets is mbox_isolation.WorkerBudgets
    with pytest.raises(AttributeError, match="has no attribute 'missing'"):
        mbox_import.missing


@pytest.mark.parametrize(
    ("exc_expr", "expected_status", "expected_watch_seen"),
    [
        ("ImportError('missing native ext')", 1, False),
        ("OSError(errno.ENOMEM, 'cannot allocate memory')", 1, False),
        ("MemoryError('out of memory')", _mbox_worker.EXIT_MEMORY_LIMIT, True),
    ],
)
def test_worker_deferred_import_failures_preserve_failure_classification(
    tmp_path: Path, exc_expr: str, expected_status: int, expected_watch_seen: bool,
) -> None:
    source = tmp_path / "html.eml"
    source.write_bytes(HTML_EML)
    digest = hashlib.sha256(HTML_EML).hexdigest()
    request = tmp_path / "request.json"
    request.write_text(json.dumps({
        "record": {"index": 1, "envelope_offset": 0, "message_offset": 0, "end_offset": len(HTML_EML),
                   "sha256": digest, "path": str(source)},
        "archive_name": "mail.mbox", "archive": None, "options": {"dry_run": True}, "bundles": False,
        "unescape": "preserve",
    }), encoding="utf-8")
    (tmp_path / "artifacts").mkdir()
    code = (
        "import errno, json, sys\n"
        "from pathlib import Path\n"
        "from dead_letter import _mbox_worker\n"
        "class FailSelectolax:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'selectolax' or fullname.startswith('selectolax.'):\n"
        f"            raise {exc_expr}\n"
        "        return None\n"
        "sys.meta_path.insert(0, FailSelectolax())\n"
        "watch = _mbox_worker._MemoryErrorWatch()\n"
        "with watch:\n"
        "    try:\n"
        "        status = _mbox_worker.run(Path(sys.argv[1]), budgets={'memory_mib': 512}, watch=watch)\n"
        "    except (MemoryError, _mbox_worker._MemoryLimit):\n"
        "        status = _mbox_worker.EXIT_MEMORY_LIMIT\n"
        "    except Exception:\n"
        "        status = 1\n"
        "print(json.dumps({'status': status, 'watch_seen': watch.seen, 'receipt': (Path(sys.argv[1]).parent / 'receipt.json').exists()}))\n"
    )
    outcome = _run_isolated(code, str(request))
    assert outcome["status"] == expected_status
    assert outcome["watch_seen"] is expected_watch_seen
    assert outcome["receipt"] is False


@pytest.mark.parametrize(("name", "module"), LAZY_HELPERS.items())
def test_lazy_helper_matches_its_target(name: str, module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same signature, and every argument reaches the target's module attribute."""
    helper = getattr(_pipeline, name)
    owner = importlib.import_module(f"dead_letter.core.{module}")
    signature = inspect.signature(getattr(owner, name))
    assert inspect.signature(helper) == signature
    positional = {inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD}
    arguments = {parameter: object() for parameter in signature.parameters}
    args = [arguments[p.name] for p in signature.parameters.values() if p.kind in positional]
    kwargs = {p.name: arguments[p.name] for p in signature.parameters.values() if p.kind not in positional}
    seen: list[dict[str, Any]] = []
    result = object()

    def record(*call_args: Any, **call_kwargs: Any) -> object:
        seen.append(dict(signature.bind(*call_args, **call_kwargs).arguments))
        return result

    monkeypatch.setattr(owner, name, record)
    assert helper(*args, **kwargs) is result
    assert seen == [arguments]


@pytest.mark.parametrize(
    "name", ["segment_html_conversation", "html_to_markdown", "html_has_italic_nodes", "unwrap_italic_tags"],
)
def test_default_aliases_are_the_helpers(name: str) -> None:
    # _call_with_optional_flags compares them by identity; the profiler patches both.
    assert getattr(_pipeline, f"_DEFAULT_{name.upper()}") is getattr(_pipeline, name)


def test_helper_replaced_before_first_use_is_called() -> None:
    code = (
        "import json\n"
        "from dead_letter.core import _pipeline, convert_bytes\n"
        "calls = []\n"
        "def spy(name, original):\n"
        "    def call(*args, **kwargs):\n"
        "        calls.append(name)\n"
        "        return original(*args, **kwargs)\n"
        "    return call\n"
        "names = ('may_contain_hidden_html', 'filter_images_with_remaining_cids', 'sanitize_html',\n"
        "         'segment_html_conversation', 'html_to_markdown', 'extract_calendar_events')\n"
        "for name in names:\n"
        "    setattr(_pipeline, name, spy(name, getattr(_pipeline, name)))\n"
        f"assert convert_bytes({HTML_EML!r}).success\n"
        "print(json.dumps(sorted(set(names) - set(calls))))\n"
    )
    assert _run_isolated(code) == []
