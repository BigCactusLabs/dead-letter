"""Benchmark execution orchestrator with isolated --python worker support."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import mailbox
from pathlib import Path
import subprocess
import tempfile
import time
from typing import Any

from .adapters import ADAPTERS, execute_tasks, get_adapter
from .corpus import DEFAULT_FIXTURES_DIR, FixtureTruth, load_ground_truth
from .scorer import aggregate_scores, score_eml_fixture, score_mbox_fixture

ADAPTERS_PATH = Path(__file__).resolve().with_name("adapters.py")
DEFAULT_RESULTS_DIR = Path(__file__).resolve().parent / "results"


def get_tiktoken_encoder(encoding_name: str = "o200k_base") -> Any | None:
    """Return a tiktoken encoder if installed and cached locally, else None."""
    try:
        import tiktoken  # type: ignore[import-not-found]

        return tiktoken.get_encoding(encoding_name)
    except Exception:
        return None


def count_tokens(encoder: Any | None, text: str | None) -> int | None:
    """Count tokens using ``disallowed_special=()`` for untrusted email text."""
    if encoder is None or text is None:
        return None
    return len(encoder.encode(text, disallowed_special=()))


def _split_mbox_to_temp_dir(mbox_path: Path, target_dir: Path) -> tuple[list[Path], float]:
    """Split an .mbox archive into temporary .eml files using stdlib mailbox.mbox."""
    target_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    emls: list[Path] = []
    mbox = mailbox.mbox(str(mbox_path))
    try:
        for idx, raw_bytes in enumerate(mbox.itervalues()):
            # mailbox.mbox.itervalues() returns Message objects by default; read raw bytes cleanly.
            out_file = target_dir / f"msg_{idx:05d}.eml"
            out_file.write_bytes(raw_bytes.as_bytes() if hasattr(raw_bytes, "as_bytes") else bytes(raw_bytes))
            emls.append(out_file)
    finally:
        mbox.close()
    split_ms = (time.perf_counter() - started) * 1000.0
    return emls, split_ms


def _run_worker(
    engine: str,
    tasks: list[dict[str, Any]],
    python_exe: str | Path | None,
) -> dict[str, Any]:
    if python_exe is None:
        return execute_tasks(engine, tasks)

    with tempfile.TemporaryDirectory(prefix="eb-worker-") as td:
        tmp = Path(td)
        manifest_path = tmp / "manifest.json"
        out_path = tmp / "worker_out.json"
        manifest_path.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            [
                str(python_exe),
                str(ADAPTERS_PATH),
                "--worker",
                "--engine",
                engine,
                "--manifest",
                str(manifest_path),
                "--out",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Worker failed for {engine!r} under {python_exe} (exit {proc.returncode}): "
                f"{proc.stderr.strip() or proc.stdout.strip()}"
            )
        return json.loads(out_path.read_text(encoding="utf-8"))


def run_engine(
    engine: str,
    *,
    fixtures_dir: Path = DEFAULT_FIXTURES_DIR,
    out_path: Path | None = None,
    python_exe: str | Path | None = None,
    include_splitter: bool = True,
    encoding_name: str = "o200k_base",
) -> dict[str, Any]:
    """Run a benchmark engine across all corpus fixtures and write JSON results."""
    spec = get_adapter(engine)
    gt_file = fixtures_dir / "ground_truth.json"
    corpus_sha256 = hashlib.sha256(gt_file.read_bytes()).hexdigest()
    _manifest, truths = load_ground_truth(fixtures_dir)

    eml_truths: list[FixtureTruth] = [t for t in truths if t.kind == "eml"]
    mbox_truths: list[FixtureTruth] = [t for t in truths if t.kind == "mbox"]

    tasks: list[dict[str, Any]] = [
        {"id": f"eml::{t.id}", "kind": "eml", "path": str((fixtures_dir / t.filename).resolve())}
        for t in eml_truths
    ]
    if spec.supports_native_mbox:
        for t in mbox_truths:
            tasks.append({
                "id": f"mbox_native::{t.id}",
                "kind": "mbox",
                "path": str((fixtures_dir / t.filename).resolve()),
            })

    splitter_map: dict[str, tuple[list[str], float]] = {}
    with tempfile.TemporaryDirectory(prefix="eb-splitter-") as split_td:
        if include_splitter and not spec.supports_native_mbox:
            split_root = Path(split_td)
            for t in mbox_truths:
                part_paths, split_ms = _split_mbox_to_temp_dir(
                    fixtures_dir / t.filename,
                    split_root / t.id,
                )
                task_ids: list[str] = []
                for idx, part_path in enumerate(part_paths):
                    tid = f"mbox_split::{t.id}::{idx:05d}"
                    task_ids.append(tid)
                    tasks.append({"id": tid, "kind": "eml", "path": str(part_path)})
                splitter_map[t.id] = (task_ids, split_ms)

        worker_payload = _run_worker(engine, tasks, python_exe)

    by_task_id = {item["id"]: item for item in worker_payload["results"]}
    encoder = get_tiktoken_encoder(encoding_name)

    eml_scores: list[dict[str, Any]] = []
    for t in eml_truths:
        res = by_task_id[f"eml::{t.id}"]
        out_text = res["output"] if res["ok"] and isinstance(res["output"], str) else ""
        tok_count = count_tokens(encoder, out_text) if res["ok"] else None
        eml_scores.append(
            score_eml_fixture(
                out_text,
                t,
                thread_mode=spec.thread_mode,
                latency_ms=float(res["latency_ms"]),
                token_count=tok_count,
                error=res["error"],
            )
        )

    mbox_native_scores: list[dict[str, Any]] = []
    if spec.supports_native_mbox:
        for t in mbox_truths:
            res = by_task_id[f"mbox_native::{t.id}"]
            mbox_native_scores.append(
                score_mbox_fixture(
                    res["output"] if res["ok"] else None,
                    t,
                    latency_ms=float(res["latency_ms"]),
                    error=res["error"],
                    mode="native",
                )
            )

    mbox_splitter_scores: list[dict[str, Any]] = []
    if splitter_map:
        for t in mbox_truths:
            part_ids, split_ms = splitter_map[t.id]
            part_docs: list[str] = []
            total_ms = split_ms
            first_err: str | None = None
            for tid in part_ids:
                res = by_task_id[tid]
                total_ms += float(res["latency_ms"])
                if res["ok"] and isinstance(res["output"], str):
                    part_docs.append(res["output"])
                else:
                    if first_err is None:
                        first_err = res["error"] or "splitter part conversion failed"
                    part_docs.append("")
            mbox_splitter_scores.append(
                score_mbox_fixture(
                    part_docs,
                    t,
                    latency_ms=total_ms,
                    error=first_err if all(not by_task_id[tid]["ok"] for tid in part_ids) else None,
                    mode="splitter",
                )
            )

    aggregates = aggregate_scores(
        eml_scores,
        mbox_native_scores,
        mbox_splitter_scores,
        thread_mode=spec.thread_mode,
        supports_native_mbox=spec.supports_native_mbox,
    )

    report = {
        "schema_version": 1,
        "engine": spec.name,
        "display_name": spec.display_name,
        "license": spec.license,
        "thread_mode": spec.thread_mode,
        "supports_native_mbox": spec.supports_native_mbox,
        "engine_version": worker_payload["engine_version"],
        "python_version": worker_payload["python_version"],
        "platform": worker_payload["platform"],
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tokenizer": encoding_name if encoder is not None else None,
        "corpus_sha256": corpus_sha256,
        "aggregates": aggregates,
        "fixtures": {
            "eml": eml_scores,
            "mbox_native": mbox_native_scores,
            "mbox_via_splitter": mbox_splitter_scores,
        },
    }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    return report


def list_engines() -> list[str]:
    """Return registered adapter keys."""
    return list(ADAPTERS.keys())
