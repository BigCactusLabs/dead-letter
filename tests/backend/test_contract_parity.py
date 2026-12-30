from __future__ import annotations

from pathlib import Path
import re


def test_docs_do_not_reference_removed_contract_fields() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    doc_files = [
        repo_root / "README.md",
        repo_root / "docs/reference/v4-runtime-contracts.md",
        repo_root / "docs/reference/contracts-core.md",
        repo_root / "docs/reference/contracts-cli.md",
        repo_root / "docs/reference/contracts-mcp.md",
    ]
    legacy_patterns = [
        re.compile(r"\bstrip_decorative\b"),
        re.compile(r"\bembed_mode\b"),
        # `output_path` was removed from the convert option shape, but it is a
        # live parameter of the MCP `convert_eml` tool. Ban only the request or
        # response key form, not the MCP tool parameter named in prose.
        re.compile(r'"output_path"'),
        re.compile(r"/api/ingest\b"),
        re.compile(r"\bmanaged_root\b"),
        re.compile(r"\badjacent_to_source\b"),
        re.compile(r"\bdead-letter-exports\b"),
        re.compile(r"\bdeleteStagedAfterSuccess\b"),
        re.compile(r"`me`"),
        re.compile(r'"me"\s*:'),
        re.compile(r"--me\b"),
    ]

    offenders: list[str] = []
    for doc_file in doc_files:
        content = doc_file.read_text(encoding="utf-8")
        for pattern in legacy_patterns:
            for match in pattern.finditer(content):
                line_no = content.count("\n", 0, match.start()) + 1
                offenders.append(f"{doc_file.relative_to(repo_root)}:{line_no}: {pattern.pattern}")

    assert offenders == []


def test_canonical_docs_do_not_reference_pre_restructure_source_paths() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    doc_files = [
        repo_root / "README.md",
        repo_root / "docs/reference/v4-runtime-contracts.md",
        repo_root / "docs/reference/contracts-core.md",
        repo_root / "docs/reference/contracts-cli.md",
        repo_root / "docs/reference/contracts-mcp.md",
        repo_root / "docs/reference/quality-diagnostics.md",
        repo_root / "docs/brand/style-guide.md",
    ]
    stale_patterns = [
        re.compile(r"\bsrc/frontend\b"),
        re.compile(r"\bsrc/backend\b"),
        re.compile(r"\bsrc/core\b"),
    ]

    offenders: list[str] = []
    for doc_file in doc_files:
        content = doc_file.read_text(encoding="utf-8")
        for pattern in stale_patterns:
            for match in pattern.finditer(content):
                line_no = content.count("\n", 0, match.start()) + 1
                offenders.append(f"{doc_file.relative_to(repo_root)}:{line_no}: {pattern.pattern}")

    assert offenders == []
