"""Bounded directory execution; sidecars alone decide validated reuse."""

from __future__ import annotations

import asyncio
import math
import os
from pathlib import Path
from typing import Callable

from dead_letter.analysis.contracts import DEFAULT_MODEL, AnalysisError
from dead_letter.analysis.providers._cooldown import CooldownGate
from dead_letter.analysis.providers.typesafe import (
    TypeSafeConfig, TypeSafeProvider, emit_disclosure, preflight,
)
from dead_letter.analysis.sidecar import _attempts_directory, analyze_to_sidecar
from dead_letter.core._pipeline import _iter_source_eml_files

_AUTH = {"provider_authentication_failed", "provider_permission_denied"}
_REJECTED = {"provider_validation_failed", "provider_bad_request"}
_THROTTLED = {
    "provider_rate_limited", "provider_unavailable", "provider_timeout",
    "provider_budget_exceeded", "provider_connection_failed",
}


class _NotStarted(Exception):
    """An item stopped before preflight and any source read; it stays not_started."""


def _path_key(path: Path) -> str:
    return os.path.normcase(str(path)).casefold()


def _is_at_or_inside_by_identity(path: Path, root: Path) -> bool:
    return root.exists() and any(
        ancestor.exists() and os.path.samefile(ancestor, root)
        for ancestor in (path, *path.parents)
    )


def _is_at_or_inside(path: Path, root: Path) -> bool:
    if Path(_path_key(path)).is_relative_to(Path(_path_key(root))):
        return True
    # Existing ancestors provide filesystem identity when spelling or aliases differ.
    return _is_at_or_inside_by_identity(path, root)


def _validate_output_root(source: Path, output: Path) -> None:
    try:
        if (output.exists() or output.is_symlink()) and not output.is_dir():
            raise AnalysisError("analysis_output_invalid")
        resolved = output.resolve()
        if (_is_at_or_inside(output, source) or _is_at_or_inside(resolved, source)
                or _is_at_or_inside_by_identity(source, resolved)):
            raise AnalysisError("analysis_output_inside_source")
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, AnalysisError):
            raise
        raise AnalysisError("analysis_output_invalid") from None


def _resolve_strictly(path: Path) -> Path:
    """Strictly resolve the deepest existing ancestor and append the missing tail."""
    missing = []
    while True:
        try:
            os.lstat(path)
            break
        except FileNotFoundError:
            if path.parent == path:
                raise
            missing.append(path.name)
            path = path.parent
    # Missing components cannot be links; dangling or looping links raise here.
    return path.resolve(strict=True).joinpath(*reversed(missing))


def _reject_source_alias(path: Path, source: Path, *, link_only: bool = False) -> None:
    try:
        if link_only and not path.is_symlink():
            return
        resolved = path.resolve()
    except (OSError, RuntimeError, ValueError):
        return  # Unresolvable links are already refused by containment or sidecar checks.
    if _is_at_or_inside(resolved, source):
        raise AnalysisError("analysis_output_inside_source")


def _contained_parent(target: Path, root: Path, source: Path) -> Path | None:
    """Return the resolved target parent only when it is provably inside root."""
    try:
        parent = _resolve_strictly(target.parent)
    except (OSError, RuntimeError, ValueError):
        _reject_source_alias(target.parent, source)
        return None
    try:
        if _is_at_or_inside(parent, source):
            raise AnalysisError("analysis_output_inside_source")
        resolved_target = parent / target.name
        for path in (resolved_target, _attempts_directory(resolved_target)):
            _reject_source_alias(path, source, link_only=True)
        if root.exists():
            # Identity, not spelling, so case and Unicode normalization cannot mislead.
            inside = any(
                ancestor.exists() and os.path.samefile(ancestor, root)
                for ancestor in (parent, *parent.parents)
            )
        else:
            # Nothing under a missing root can be a link, so spelling decides.
            inside = Path(_path_key(parent)).is_relative_to(Path(_path_key(root)))
    except AnalysisError:
        raise
    except (OSError, RuntimeError, ValueError):
        # Containment that cannot be established is refused.
        return None
    return parent if inside else None


async def analyze_directory(
    source_dir: str | Path, output_dir: str | Path, *, provider: str,
    allow_remote: bool = False, jobs: int = 4,
    profile_name: str = "triage-v1", focus_identity: tuple[str, ...] = (),
    max_context_segments: int = 3, model: str = DEFAULT_MODEL,
    config: TypeSafeConfig | None = None, alias_max_age: float = 86400,
    on_disclosure: Callable[[dict], None] = emit_disclosure,
) -> dict:
    """Analyze each discovered EML independently and return a version 1 summary.

    Output must be outside the source tree. Reuse needs no credentials; fresh
    work shares one lazy preflight. The original CancelledError propagates with
    a dead_letter_summary attribute after workers close.
    """
    if allow_remote is not True:
        raise AnalysisError("remote_analysis_not_authorized")
    if provider != "typesafe":
        raise AnalysisError("unsupported_analysis_provider")
    if type(jobs) is not int or not 1 <= jobs <= 16:
        raise AnalysisError("invalid_analysis_jobs")
    if type(alias_max_age) not in (int, float) or not math.isfinite(alias_max_age) or alias_max_age < 0:
        raise AnalysisError("invalid_alias_max_age")
    try:
        source = Path(source_dir).expanduser().resolve()
        output = Path(output_dir).expanduser().absolute()
        if not source.is_dir():
            raise AnalysisError("invalid_analysis_directory")
        _validate_output_root(source, output)
        try:
            root = _resolve_strictly(output)
        except (OSError, RuntimeError, ValueError):
            raise AnalysisError("analysis_output_invalid") from None
        files = _iter_source_eml_files(source, skip_appledouble=False)
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, AnalysisError):
            raise
        raise AnalysisError("invalid_analysis_directory") from None
    effective = config or TypeSafeConfig.from_environment()
    targets = [output / path.relative_to(source).with_suffix(".analysis.json") for path in files]
    items = [{"source": path.relative_to(source).as_posix(),
              "output": target.relative_to(output).as_posix(),
              "outcome": "not_started", "error_code": None}
             for path, target in zip(files, targets, strict=True)]
    summary = {
        "schema_version": 1, "artifact_type": "directory_analysis",
        "status": "completed", "stop_reason": None,
        "counts": {}, "observed_models": {}, "usage": {},
        "items_with_unknown_usage": 0, "billing_status": "not_attempted", "items": items,
    }
    aliases: dict[str, set[int]] = {}
    attempts: dict[str, set[int]] = {}
    outside = set()
    seen: dict[tuple[int, int], Path] = {}
    known: dict[Path, Path] = {}

    def canonical(path: Path) -> Path:
        """Respell existing prefixes by identity, so NFC/NFD or link aliases share a key.

        Each identity keeps the first-seen *real* spelling: a link alias must not
        hide the resolved ancestry that a reserved `.attempts` key relies on.
        """
        prefix = Path(path.anchor)
        for depth, part in enumerate(path.parts[1:], 2):
            spelled = prefix / part
            if spelled not in known:
                try:
                    found = os.stat(spelled)
                    real = spelled.resolve(strict=True)
                except (OSError, RuntimeError):
                    # Missing or unstattable components keep their spelling;
                    # containment has already refused unresolvable parents.
                    return spelled.joinpath(*path.parts[depth:])
                known[spelled] = seen.setdefault((found.st_dev, found.st_ino), real)
            prefix = known[spelled]
        return prefix

    for index, target in enumerate(targets):
        # Resolve parent aliases as well as case aliases before starting any work.
        names = {str(target)}
        # A symlinked directory in the output tree must not carry writes out of it.
        resolved_parent = _contained_parent(target, root, source)
        if resolved_parent is None:
            outside.add(index)
            continue
        names.add(str(resolved_parent / target.name))
        for name in names:
            aliases.setdefault(_path_key(canonical(Path(name))), set()).add(index)
            # An existing attempts directory may be reached through another spelling.
            attempts_path = _attempts_directory(Path(name))
            attempts.setdefault(_path_key(canonical(attempts_path)), set()).add(index)
    reserved = {key: set(indices) for key, indices in aliases.items()}
    for key, indices in attempts.items():
        reserved.setdefault(key, set()).update(indices)
    collisions = set()
    for key, indices in aliases.items():
        if len(indices) > 1:
            collisions.update(indices)
        for ancestor in Path(key).parents:
            owners = reserved.get(str(ancestor), set())
            if owners and len(owners | indices) > 1:
                collisions.update(owners | indices)
    for index in collisions:
        items[index].update(outcome="failed", error_code="analysis_output_collision")
    for index in outside:
        items[index].update(outcome="failed", error_code="analysis_output_outside_root")
    refused = collisions | outside

    stop = asyncio.Event()
    checked = preflight_failed = False
    workers = []
    first_outcomes = []
    throttle_streak = 0
    counted_cooldowns: set[int] = set()
    gate = CooldownGate()

    def stop_run(reason: str) -> None:
        if not stop.is_set() or reason == "authentication_failed":
            summary["stop_reason"] = reason
        stop.set()

    def check_preflight(*, allow_remote: bool) -> None:
        nonlocal checked, preflight_failed
        if preflight_failed:
            # A concurrent item's preflight failed first: this one read no source.
            raise _NotStarted
        if not checked:
            try:
                preflight(allow_remote=allow_remote)
            except AnalysisError:
                preflight_failed = True
                stop_run("preflight_failed")
                raise
            checked = True

    remote = TypeSafeProvider(effective, _preflight=check_preflight, _gate=gate)
    pending = iter(index for index in range(len(files)) if index not in refused)
    queue: asyncio.Queue[int] = asyncio.Queue(maxsize=jobs)

    def feed_one() -> None:
        index = next(pending, None)
        if index is not None:
            queue.put_nowait(index)

    for _ in range(jobs):
        feed_one()

    def record(index: int, result: dict) -> None:
        nonlocal throttle_streak
        joined = gate.joined(asyncio.current_task())
        sidecar = result.get("sidecar", {})
        reused = sidecar.get("outcome") == "reused"
        attempted = bool(result["attempts"]) and not reused
        attempted = attempted or sidecar.get("discarded_fresh_result", False)
        if attempted:
            summary["billing_status"] = "unknown"
        code = result.get("error_code") or result.get("reason")
        outcome = "reused" if reused else result["execution_status"]
        if outcome == "interrupted":
            outcome = "failed"
        if sidecar.get("outcome") == "write_failed":
            outcome, code = "failed", sidecar["error_code"]
        items[index].update(outcome=outcome, error_code=code)
        fresh_success = result["execution_status"] == "succeeded" and sidecar.get("outcome") == "written"
        if fresh_success:
            returned_model = result["returned_model"]
            if returned_model is not None:
                models = summary["observed_models"]
                models[returned_model] = models.get(returned_model, 0) + 1
            usage = result["usage"]
            if not usage:
                summary["items_with_unknown_usage"] += 1
            for name, value in usage.items():
                summary["usage"][name] = summary["usage"].get(name, 0) + value
        elif attempted:
            summary["items_with_unknown_usage"] += 1
        if not attempted or result["execution_status"] == "interrupted":
            return
        code = result.get("error_code")
        if len(first_outcomes) < 3:
            first_outcomes.append(code)
        if code not in _THROTTLED:
            throttle_streak = 0
        elif code != "provider_rate_limited" or joined is None or joined not in counted_cooldowns:
            throttle_streak += 1
            if code == "provider_rate_limited" and joined is not None:
                counted_cooldowns.add(joined)
        # Otherwise this 429 joined a cooldown that already counted, in any order.
        if code in _AUTH:
            stop_run("authentication_failed")
            for task in workers:
                if task is not asyncio.current_task():
                    task.cancel()
        elif len(first_outcomes) == 3 and all(code in _REJECTED for code in first_outcomes):
            stop_run("request_rejected")
        elif throttle_streak >= 3 or gate.exceeded:
            stop_run("provider_throttled")

    def fail(index: int, exc: Exception) -> None:
        code = exc.code if isinstance(exc, AnalysisError) else "analysis_item_failed"
        items[index].update(outcome="failed", error_code=code)
        if getattr(exc, "discarded_fresh_result", False):
            summary["billing_status"] = "unknown"
            summary["items_with_unknown_usage"] += 1

    async def worker() -> None:
        while not stop.is_set():
            if gate.exceeded:
                # An over-limit Retry-After was observed; start no new message.
                stop_run("provider_throttled")
                return
            try:
                index = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            gate.joined(asyncio.current_task())  # Drop any stale 429 from an earlier item.
            try:
                # Re-check just before the first filesystem touch for this item.
                if _contained_parent(targets[index], root, source) is None:
                    raise AnalysisError("analysis_output_outside_root")
                targets[index].parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                result = await analyze_to_sidecar(
                    files[index], targets[index], provider=provider, allow_remote=True,
                    profile_name=profile_name, focus_identity=focus_identity,
                    max_context_segments=max_context_segments, model=model,
                    config=effective, alias_max_age=alias_max_age, on_disclosure=on_disclosure,
                    _preflight=check_preflight, _provider=remote,
                )
            except asyncio.CancelledError as exc:
                result = getattr(exc, "dead_letter_result", None)
                if result is not None:
                    record(index, result)
                elif isinstance(getattr(exc, "dead_letter_error", None), Exception):
                    # Persistence finished with an error before cancellation propagated.
                    fail(index, exc.dead_letter_error)  # pyright: ignore[reportAttributeAccessIssue]  # Checked above.
                raise
            except _NotStarted:
                pass
            except Exception as exc:
                fail(index, exc)
            else:
                record(index, result)
            finally:
                queue.task_done()
            if not stop.is_set():
                feed_one()
            # Even immediate fake/local completions must allow cancellation and peers.
            await asyncio.sleep(0)

    def finish() -> dict:
        counts = {name: 0 for name in ("succeeded", "reused", "skipped", "failed", "not_started")}
        for item in items:
            counts[item["outcome"]] += 1
        summary["counts"] = {"discovered": len(files), **counts}
        return summary

    try:
        # One wire client serves every worker and closes before this returns or raises.
        async with remote.session(), asyncio.TaskGroup() as group:
            for _ in range(jobs):
                workers.append(group.create_task(worker()))
    except asyncio.CancelledError as exc:
        summary.update(status="interrupted", stop_reason="interrupted")
        setattr(exc, "dead_letter_summary", finish())
        raise
    if stop.is_set():
        summary["status"] = "stopped"
    return finish()
