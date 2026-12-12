"""Benchmark execution orchestrator with isolated --python worker support."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import mailbox
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

from .adapters import ADAPTERS, DEFAULT_REPEAT, NOT_INSTALLED, execute_tasks, get_adapter
from .corpus import DEFAULT_FIXTURES_DIR, FixtureTruth, load_ground_truth
from .scorer import SCORER_VERSION, aggregate_scores, score_eml_fixture, score_mbox_fixture

ADAPTERS_PATH = Path(__file__).resolve().with_name("adapters.py")
DEFAULT_RESULTS_DIR = Path(__file__).resolve().parent / "results"


def get_tiktoken_encoder(encoding_name: str = "o200k_base", *, allow_network: bool = False) -> Any | None:
    """Return a tiktoken encoder if installed and cached locally, else None.

    When ``allow_network`` is False (default), cache misses never attempt HTTP fetches.
    """
    try:
        import tiktoken  # type: ignore[import-not-found]
        import tiktoken.load as _tt_load  # type: ignore[import-not-found]
    except Exception:
        return None

    if allow_network:
        try:
            return tiktoken.get_encoding(encoding_name)
        except Exception:
            return None

    orig_read_file = _tt_load.read_file

    def _offline_read_file(blobpath: str) -> bytes:
        if blobpath.startswith(("http://", "https://")):
            raise RuntimeError(f"Offline tiktoken cache miss for {blobpath}")
        return orig_read_file(blobpath)

    _tt_load.read_file = _offline_read_file
    try:
        return tiktoken.get_encoding(encoding_name)
    except Exception:
        return None
    finally:
        _tt_load.read_file = orig_read_file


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


DEFAULT_WORKER_TIMEOUT_SECONDS = 300.0
_DIAG_TAIL_BYTES = 4096


def _read_tail(path: Path, limit: int = _DIAG_TAIL_BYTES) -> str:
    if not path.exists():
        return ""
    data = path.read_bytes()
    if len(data) > limit:
        data = b"...(truncated)...\n" + data[-limit:]
    return data.decode("utf-8", errors="replace").strip()


def _run_worker(
    engine: str,
    tasks: list[dict[str, Any]],
    python_exe: str | Path | None,
    *,
    timeout_seconds: float = DEFAULT_WORKER_TIMEOUT_SECONDS,
    repeat: int = DEFAULT_REPEAT,
) -> dict[str, Any]:
    if python_exe is None:
        return execute_tasks(engine, tasks, repeat=repeat)

    with tempfile.TemporaryDirectory(prefix="eb-worker-") as td:
        tmp = Path(td)
        manifest_path = tmp / "manifest.json"
        out_path = tmp / "worker_out.json"
        stdout_path = tmp / "worker.stdout"
        stderr_path = tmp / "worker.stderr"
        manifest_path.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8", newline="\n")

        child_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP")
        }
        with stdout_path.open("wb") as out_fh, stderr_path.open("wb") as err_fh:
            try:
                proc = subprocess.run(
                    [
                        str(python_exe),
                        "-I",
                        str(ADAPTERS_PATH),
                        "--worker",
                        "--engine",
                        engine,
                        "--manifest",
                        str(manifest_path),
                        "--out",
                        str(out_path),
                        "--repeat",
                        str(repeat),
                    ],
                    stdout=out_fh,
                    stderr=err_fh,
                    env=child_env,
                    timeout=timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                tail = _read_tail(stderr_path) or _read_tail(stdout_path)
                raise RuntimeError(
                    f"Worker timed out for {engine!r} under {python_exe} after {timeout_seconds:.1f}s"
                    + (f": {tail}" if tail else "")
                ) from exc

        if proc.returncode != 0:
            tail = _read_tail(stderr_path) or _read_tail(stdout_path)
            raise RuntimeError(
                f"Worker failed for {engine!r} under {python_exe} (exit {proc.returncode}): {tail}"
            )
        return json.loads(out_path.read_text(encoding="utf-8"))


def _verify_fixture_digests(fixtures_dir: Path, truths: list[FixtureTruth]) -> None:
    """Verify every fixture exists inside ``fixtures_dir`` and matches its recorded SHA-256."""
    root = fixtures_dir.resolve()
    for t in truths:
        if not t.sha256:
            raise ValueError(f"Missing sha256 digest in ground_truth.json for fixture {t.id!r}")
        path = (root / t.filename).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Fixture path escapes fixtures_dir: {t.filename!r}") from exc
        if not path.is_file():
            raise FileNotFoundError(f"Fixture file missing: {path}")
        actual_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual_sha != t.sha256:
            raise ValueError(
                f"Fixture digest mismatch for {t.filename!r}: expected {t.sha256}, got {actual_sha}"
            )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _score_outputs(
    eml_truths: list[FixtureTruth],
    mbox_truths: list[FixtureTruth],
    outputs: dict[str, dict[str, Any]],
    *,
    thread_mode: str,
    supports_native_mbox: bool,
    splitter_ids: dict[str, list[str]],
    eml_latency: dict[str, float],
    native_latency: dict[str, float],
    splitter_latency: dict[str, float],
    token_count: Callable[[str, dict[str, Any]], int | None],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Score saved task outputs ({ok, output, error} by task id) against ground truth."""
    eml_scores: list[dict[str, Any]] = []
    for t in eml_truths:
        res = outputs[f"eml::{t.id}"]
        out_text = res["output"] if res["ok"] and isinstance(res["output"], str) else ""
        eml_scores.append(
            score_eml_fixture(
                out_text,
                t,
                thread_mode=thread_mode,
                latency_ms=eml_latency[t.id],
                token_count=token_count(t.id, res),
                error=res["error"],
            )
        )

    mbox_native_scores: list[dict[str, Any]] = []
    if supports_native_mbox:
        for t in mbox_truths:
            res = outputs[f"mbox_native::{t.id}"]
            mbox_native_scores.append(
                score_mbox_fixture(
                    res["output"] if res["ok"] else None,
                    t,
                    latency_ms=native_latency[t.id],
                    error=res["error"],
                    mode="native",
                )
            )

    mbox_splitter_scores: list[dict[str, Any]] = []
    if splitter_ids:
        for t in mbox_truths:
            part_ids = splitter_ids[t.id]
            part_docs: list[str] = []
            first_err: str | None = None
            failed_parts = 0
            for tid in part_ids:
                res = outputs[tid]
                if res["ok"] and isinstance(res["output"], str):
                    part_docs.append(res["output"])
                else:
                    failed_parts += 1
                    if first_err is None:
                        first_err = res["error"] or "splitter part conversion failed"
            all_failed = len(part_ids) > 0 and failed_parts == len(part_ids)
            partial_err = (
                f"{failed_parts}/{len(part_ids)} records failed: {first_err}"
                if failed_parts > 0 and not all_failed
                else None
            )
            mbox_splitter_scores.append(
                score_mbox_fixture(
                    part_docs,
                    t,
                    latency_ms=splitter_latency[t.id],
                    error=first_err if all_failed else None,
                    mode="splitter",
                    failed_parts=failed_parts,
                    partial_error=partial_err,
                )
            )

    aggregates = aggregate_scores(
        eml_scores,
        mbox_native_scores,
        mbox_splitter_scores,
        thread_mode=thread_mode,
        supports_native_mbox=supports_native_mbox,
    )
    return eml_scores, mbox_native_scores, mbox_splitter_scores, aggregates


def _splitter_total_ms(split_ms: float, part_results: list[dict[str, Any]]) -> float:
    total_ms = split_ms
    for res in part_results:
        total_ms += float(res["latency_ms"])
    return total_ms


def serialize_report(report: dict[str, Any]) -> str:
    """Serialize a report exactly as run_engine writes it."""
    return json.dumps(report, indent=2, ensure_ascii=False) + "\n"


def serialize_outputs(payload: dict[str, Any]) -> bytes:
    """Serialize a saved-outputs file: sorted keys and a trailing newline."""
    return (json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


class EngineNotInstalledError(RuntimeError):
    """The engine's version probe reported "not-installed" in the interpreter that ran it."""

    def __init__(self, engine: str, interpreter: str) -> None:
        super().__init__(f"{engine} is not installed in {interpreter}")
        self.engine = engine
        self.interpreter = interpreter


def run_engine(
    engine: str,
    *,
    fixtures_dir: Path = DEFAULT_FIXTURES_DIR,
    out_path: Path | None = None,
    python_exe: str | Path | None = None,
    include_splitter: bool = True,
    encoding_name: str = "o200k_base",
    worker_timeout_seconds: float = DEFAULT_WORKER_TIMEOUT_SECONDS,
    repeat: int = DEFAULT_REPEAT,
    outputs_dir: Path | None = None,
) -> dict[str, Any]:
    """Run a benchmark engine across all corpus fixtures and write JSON results.

    When outputs_dir is given, every task's raw output is saved to
    <outputs_dir>/<out_path.stem>.json (<outputs_dir>/<engine>.json when
    out_path is None) so the report can be re-scored later. Raises
    EngineNotInstalledError, writing nothing, when the worker's version probe
    reports the engine as not installed.
    """
    spec = get_adapter(engine)
    gt_file = fixtures_dir / "ground_truth.json"
    corpus_sha256 = _sha256_file(gt_file)
    _manifest, truths = load_ground_truth(fixtures_dir)
    _verify_fixture_digests(fixtures_dir, truths)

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

    splitter_ids: dict[str, list[str]] = {}
    split_ms_by_id: dict[str, float] = {}
    with tempfile.TemporaryDirectory(prefix="eb-splitter-") as split_td:
        if include_splitter and not spec.supports_native_mbox:
            split_root = Path(split_td)
            for mbox_idx, t in enumerate(mbox_truths):
                part_paths, split_ms = _split_mbox_to_temp_dir(
                    fixtures_dir / t.filename,
                    split_root / f"mbox_{mbox_idx:03d}",
                )
                task_ids: list[str] = []
                for idx, part_path in enumerate(part_paths):
                    tid = f"mbox_split::{t.id}::{idx:05d}"
                    task_ids.append(tid)
                    tasks.append({"id": tid, "kind": "eml", "path": str(part_path)})
                splitter_ids[t.id] = task_ids
                split_ms_by_id[t.id] = split_ms

        worker_payload = _run_worker(
            engine,
            tasks,
            python_exe,
            timeout_seconds=worker_timeout_seconds,
            repeat=repeat,
        )

    if worker_payload["engine_version"] == NOT_INSTALLED:
        raise EngineNotInstalledError(spec.name, str(python_exe) if python_exe is not None else sys.executable)

    by_task_id = {item["id"]: item for item in worker_payload["results"]}
    outputs = {
        tid: {"ok": item["ok"], "output": item["output"], "error": item["error"]}
        for tid, item in by_task_id.items()
    }
    encoder = get_tiktoken_encoder(encoding_name)

    eml_scores, mbox_native_scores, mbox_splitter_scores, aggregates = _score_outputs(
        eml_truths,
        mbox_truths,
        outputs,
        thread_mode=spec.thread_mode,
        supports_native_mbox=spec.supports_native_mbox,
        splitter_ids=splitter_ids,
        eml_latency={t.id: float(by_task_id[f"eml::{t.id}"]["latency_ms"]) for t in eml_truths},
        native_latency={
            t.id: float(by_task_id[f"mbox_native::{t.id}"]["latency_ms"])
            for t in mbox_truths
            if spec.supports_native_mbox
        },
        splitter_latency={
            fid: _splitter_total_ms(split_ms_by_id[fid], [by_task_id[tid] for tid in tids])
            for fid, tids in splitter_ids.items()
        },
        token_count=lambda _fid, res: (
            count_tokens(encoder, res["output"] if isinstance(res["output"], str) else "")
            if res["ok"]
            else None
        ),
    )
    for row in eml_scores:
        row["latency_ms_min"] = float(by_task_id[f"eml::{row['id']}"]["latency_ms_min"])

    report: dict[str, Any] = {
        "schema_version": 2,
        "scorer_version": SCORER_VERSION,
        "engine": spec.name,
        "display_name": spec.display_name,
        "license": spec.license,
        "thread_mode": spec.thread_mode,
        "supports_native_mbox": spec.supports_native_mbox,
        "config": spec.config,
        "requires": list(spec.requires),
        "engine_version": worker_payload["engine_version"],
        "python_version": worker_payload["python_version"],
        "platform": worker_payload["platform"],
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tokenizer": encoding_name if encoder is not None else None,
        "latency": {"repeat": repeat, "warmup": True, "stat": "median"},
        "corpus_sha256": corpus_sha256,
    }

    if outputs_dir is not None:
        outputs_payload = {
            "schema_version": 1,
            "engine": spec.name,
            "engine_version": worker_payload["engine_version"],
            "corpus_sha256": corpus_sha256,
            "outputs": outputs,
        }
        data = serialize_outputs(outputs_payload)
        outputs_dir.mkdir(parents=True, exist_ok=True)
        outputs_name = out_path.stem if out_path is not None else spec.name
        (outputs_dir / f"{outputs_name}.json").write_bytes(data)
        report["outputs_sha256"] = hashlib.sha256(data).hexdigest()

    report["aggregates"] = aggregates
    report["fixtures"] = {
        "eml": eml_scores,
        "mbox_native": mbox_native_scores,
        "mbox_via_splitter": mbox_splitter_scores,
    }

    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialize_report(report), encoding="utf-8", newline="\n")

    return report


def rescore_report(report_path: Path, outputs_path: Path, fixtures_dir: Path = DEFAULT_FIXTURES_DIR) -> dict[str, Any]:
    """Recompute a report's scores from its saved outputs with the current scorer.

    Engine metadata, the timestamp, latencies and stored token counts are kept;
    token counts are recounted only when the tiktoken encoder is available.
    Raises ValueError when the outputs file's SHA-256 differs from the report's
    outputs_sha256, when the report has none, when the outputs' corpus_sha256
    differs from the fixtures dir's ground truth, or when the report's
    corpus_sha256 or engine_version differs from the saved outputs'.
    """
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    expected_sha = report.get("outputs_sha256")
    if not expected_sha:
        raise ValueError(f"{report_path}: report has no outputs_sha256; it cannot be re-scored")
    outputs_bytes = Path(outputs_path).read_bytes()
    actual_sha = hashlib.sha256(outputs_bytes).hexdigest()
    if actual_sha != expected_sha:
        raise ValueError(
            f"{outputs_path}: outputs SHA-256 {actual_sha} does not match the report's {expected_sha}"
        )
    saved = json.loads(outputs_bytes.decode("utf-8"))
    if saved.get("engine") != report.get("engine"):
        raise ValueError(f"{outputs_path}: outputs engine {saved.get('engine')!r} != report engine {report.get('engine')!r}")
    for field in ("corpus_sha256", "engine_version"):
        if report.get(field) != saved.get(field):
            raise ValueError(
                f"{report_path}: report {field} {report.get(field)!r} does not match "
                f"the saved outputs' {saved.get(field)!r}"
            )
    corpus_sha256 = _sha256_file(Path(fixtures_dir) / "ground_truth.json")
    if saved.get("corpus_sha256") != corpus_sha256:
        raise ValueError(
            f"{outputs_path}: outputs corpus_sha256 {saved.get('corpus_sha256')} does not match "
            f"{fixtures_dir} ({corpus_sha256})"
        )

    _manifest, truths = load_ground_truth(Path(fixtures_dir))
    eml_truths = [t for t in truths if t.kind == "eml"]
    mbox_truths = [t for t in truths if t.kind == "mbox"]
    outputs: dict[str, dict[str, Any]] = saved["outputs"]
    stored = report["fixtures"]
    stored_eml = {row["id"]: row for row in stored["eml"]}
    stored_native = {row["id"]: row for row in stored["mbox_native"]}
    stored_split = {row["id"]: row for row in stored["mbox_via_splitter"]}

    splitter_ids: dict[str, list[str]] = {}
    if stored_split:
        for t in mbox_truths:
            prefix = f"mbox_split::{t.id}::"
            splitter_ids[t.id] = sorted(
                (tid for tid in outputs if tid.startswith(prefix)),
                key=lambda tid: int(tid[len(prefix):]),
            )

    encoding_name = report.get("tokenizer") or "o200k_base"
    encoder = get_tiktoken_encoder(encoding_name)

    def _tokens(fid: str, res: dict[str, Any]) -> int | None:
        if encoder is None:
            return stored_eml[fid]["tokens_o200k"]
        if not res["ok"]:
            return None
        return count_tokens(encoder, res["output"] if isinstance(res["output"], str) else "")

    eml_scores, mbox_native_scores, mbox_splitter_scores, aggregates = _score_outputs(
        eml_truths,
        mbox_truths,
        outputs,
        thread_mode=report["thread_mode"],
        supports_native_mbox=report["supports_native_mbox"],
        splitter_ids=splitter_ids,
        eml_latency={t.id: float(stored_eml[t.id]["latency_ms"]) for t in eml_truths},
        native_latency={fid: float(row["latency_ms"]) for fid, row in stored_native.items()},
        splitter_latency={fid: float(row["latency_ms"]) for fid, row in stored_split.items()},
        token_count=_tokens,
    )
    for row in eml_scores:
        if "latency_ms_min" in stored_eml[row["id"]]:
            row["latency_ms_min"] = stored_eml[row["id"]]["latency_ms_min"]

    # Metadata is kept in place; the scorer version is (re)stamped right after schema_version.
    new_report: dict[str, Any] = {}
    for key, value in report.items():
        if key in ("aggregates", "fixtures", "scorer_version"):
            continue
        new_report[key] = value
        if key == "schema_version":
            new_report["scorer_version"] = SCORER_VERSION
    new_report.setdefault("scorer_version", SCORER_VERSION)
    if encoder is not None:
        new_report["tokenizer"] = encoding_name
    new_report["aggregates"] = aggregates
    new_report["fixtures"] = {
        "eml": eml_scores,
        "mbox_native": mbox_native_scores,
        "mbox_via_splitter": mbox_splitter_scores,
    }
    return new_report


def list_engines() -> list[str]:
    """Return registered adapter keys."""
    return list(ADAPTERS.keys())
