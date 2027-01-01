"""Package exports resolve on first use, so imports stay cheap."""

from __future__ import annotations

import importlib
import subprocess
import sys

import pytest

import dead_letter
import dead_letter.core

HEAVY_MODULES = (
    "dead_letter.core._pipeline",
    "mailparser",
    "nh3",
    "html_to_markdown",
    "selectolax",
    "yaml",
    "asyncio",
)

CORE_EXPORTS = {
    "ArchiveLimits": "mbox_archive",
    "AttachmentExtractionBudgets": "attachment_extract",
    "AttachmentExtractor": "attachment_extract",
    "AttachmentExtractorCommand": "attachment_extract",
    "frame_untrusted_attachment_text": "attachment_extract",
    "PstItemResult": "pst",
    "PstResult": "pst",
    "convert_maildir": "maildir",
    "convert_mbox": "mbox_import",
    "convert_mbox_archive": "mbox_archive",
    "convert_pst": "pst",
    "AddressEntry": "types",
    "BundleResult": "types",
    "ConversionOutput": "types",
    "ConvertOptions": "types",
    "ConvertResult": "types",
    "EmailMetadata": "types",
    "ThreadMode": "types",
    "ThreadOrder": "types",
    "convert": "_pipeline",
    "convert_bytes": "_pipeline",
    "convert_dir": "_pipeline",
    "convert_stream": "_pipeline",
    "convert_to_bundle": "_pipeline",
    "iter_convert_dir": "_pipeline",
    "iter_convert_maildir": "maildir",
}


def _run_fresh(code: str) -> str:
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


@pytest.mark.parametrize(
    "statement",
    [
        "import dead_letter",
        "import dead_letter.core",
        "import dead_letter.backend.cli; dead_letter.backend.cli.build_parser()",
        "from dead_letter.core.types import ConvertOptions",
        "from dead_letter import ConvertOptions, ThreadMode",
        "from dead_letter import ConversionOutput, ConvertOptions",
        "from dead_letter import ConvertOptions; ConvertOptions.from_preset('clean')",
        "from dead_letter import AttachmentExtractor, AttachmentExtractorCommand as Command; "
        "AttachmentExtractor({'application/pdf': Command(('pdftotext', '{input}', '-'))})",
    ],
)
def test_import_does_not_load_the_pipeline(statement: str) -> None:
    code = f"{statement}\nimport sys\nprint([name for name in {HEAVY_MODULES!r} if name in sys.modules])"
    assert _run_fresh(code) == "[]"


def test_core_attribute_resolves_after_a_plain_package_import() -> None:
    code = (
        "import sys, dead_letter\n"
        "assert 'dead_letter.core' not in sys.modules\n"
        "assert dead_letter.core is sys.modules['dead_letter.core']\n"
        "assert callable(dead_letter.core.convert)\n"
    )
    _run_fresh(code)


def test_submodule_import_from_the_core_package() -> None:
    code = (
        "from dead_letter.core import mbox_resume\n"
        "import sys\n"
        "assert mbox_resume is sys.modules['dead_letter.core.mbox_resume']\n"
    )
    _run_fresh(code)


def test_star_imports_provide_every_export() -> None:
    code = (
        "import dead_letter, dead_letter.core as core\n"
        "for module in (dead_letter, core):\n"
        "    names = {}\n"
        "    exec(f'from {module.__name__} import *', names)\n"
        "    assert set(module.__all__) <= names.keys()\n"
    )
    _run_fresh(code)


def test_core_exports_match_their_defining_modules() -> None:
    assert set(dead_letter.core.__all__) == CORE_EXPORTS.keys()
    for name, module in CORE_EXPORTS.items():
        defining = importlib.import_module(f"dead_letter.core.{module}")
        value = getattr(dead_letter.core, name)
        assert value is getattr(defining, name)
        assert value.__module__ == defining.__name__
        assert vars(dead_letter.core)[name] is value  # cached


def test_package_exports_match_core() -> None:
    assert "core" not in dead_letter.__all__
    for name in dead_letter.__all__:
        value = getattr(dead_letter, name)
        if name == "__version__":
            assert isinstance(value, str)
        else:
            assert value is getattr(dead_letter.core, name)
            assert vars(dead_letter)[name] is value  # cached


def test_in_memory_and_streaming_api_is_exported_at_the_top_level() -> None:
    assert {"ConversionOutput", "convert_bytes", "convert_stream", "iter_convert_dir"} <= set(dead_letter.__all__)


@pytest.mark.parametrize("module", [dead_letter, dead_letter.core])
def test_dir_lists_every_export(module) -> None:
    assert set(module.__all__) <= set(dir(module))


@pytest.mark.parametrize("module", [dead_letter, dead_letter.core])
def test_unknown_attribute_raises(module) -> None:
    with pytest.raises(AttributeError, match=f"module '{module.__name__}' has no attribute 'missing'"):
        module.missing
