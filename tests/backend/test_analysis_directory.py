"""Directory contracts with the pinned SDK and fake HTTP; no live inference."""

import asyncio
import errno
import json
import os
import subprocess
import sys
import threading
import traceback
import unicodedata
from pathlib import Path

import pytest

from dead_letter.analysis import (
    AnalysisError, analyze_directory, analyze_eml, analyze_to_sidecar,
)
from dead_letter.analysis import directory, sidecar
from dead_letter.analysis.providers import typesafe
from dead_letter.analysis.providers._cooldown import CooldownGate
from dead_letter.analysis.providers.typesafe import TypeSafeConfig
from dead_letter.backend import cli
from dead_letter.core._pipeline import _iter_source_eml_files
from tests.backend.test_analysis_eml import email_file
from tests.backend.test_typesafe_provider import KEY, body_for, httpx, success


def _suspended_at(task):
    """Each frame a suspended task is awaiting through, outermost first."""
    lines, awaited = [], task.get_coro()
    while awaited is not None:
        frame = next((getattr(awaited, name, None) for name in ("cr_frame", "gi_frame", "ag_frame")
                      if getattr(awaited, name, None) is not None), None)
        if frame is not None:
            lines.append(f"  {frame.f_code.co_filename}:{frame.f_lineno} in {frame.f_code.co_name}")
        awaited = next((getattr(awaited, name, None) for name in ("cr_await", "gi_yieldfrom", "ag_await")
                        if getattr(awaited, name, None) is not None), None)
    return "\n".join(lines) or "  (no suspended frame)"


def _worker_threads():
    """Stack frames of live non-main threads so a stalled fsync/prepare shows up."""
    frames = sys._current_frames()
    main = threading.main_thread().ident
    blocks = []
    for thread in threading.enumerate():
        if thread.ident is None or thread.ident == main:
            continue
        frame = frames.get(thread.ident)
        if frame is None:
            continue
        stack = "".join(traceback.format_stack(frame)).rstrip()
        blocks.append(f"{thread.name} (tid={thread.ident}):\n{stack}")
    return "\n".join(blocks)


async def finishes(run, seconds=30, *, cleanup=()):
    """Await a run that must end without help; a hang fails with where every task waits.

    The limit only guards against a hang. It is far above the normal runtime so a
    stalled shared runner does not fail the test, and a real hang names its await
    and any live worker thread frames.
    """
    task = asyncio.ensure_future(run)
    done, _ = await asyncio.wait({task}, timeout=seconds)
    if done:
        return task.result()
    waiting = "\n".join(f"{other.get_name()}:\n{_suspended_at(other)}"
                        for other in asyncio.all_tasks() if other is not asyncio.current_task())
    threads = _worker_threads()
    detail = f"run still pending after {seconds}s; tasks were suspended at:\n{waiting}"
    if threads:
        detail += f"\nworker threads were at:\n{threads}"
    to_cancel = [task, *(other for other in cleanup if not other.done())]
    for other in to_cancel:
        other.cancel()
    await asyncio.gather(*to_cancel, return_exceptions=True)
    pytest.fail(detail)


@pytest.fixture
def wire(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", KEY)
    monkeypatch.delenv("TYPESAFE_BASE_URL", raising=False)
    calls, clients = [], []
    state = {"handler": success, "calls": calls, "clients": clients}
    original = typesafe._guarded_http_client

    async def handle(request):
        calls.append(request)
        response = state["handler"](request)
        return await response if hasattr(response, "__await__") else response

    def client(*args):
        result = original(*args[:-1], httpx.MockTransport(handle))
        clients.append(result)
        return result

    monkeypatch.setattr(typesafe, "_guarded_http_client", client)
    return state


def tree(tmp_path, names):
    source = tmp_path / "mail"
    source.mkdir()
    for name in names:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        email_file(target.parent, body=f"Please reply about {name}.").rename(target)
    return source, tmp_path / "results"


def run(source, output, **kwargs):
    return asyncio.run(analyze_directory(
        source, output, provider="typesafe", allow_remote=True,
        config=TypeSafeConfig(max_retries=0), on_disclosure=lambda value: None, **kwargs,
    ))


def sequence(wire, statuses):
    pending = iter(statuses)

    def handler(request):
        status = next(pending)
        if status == "timeout":
            raise httpx.ReadTimeout("synthetic private error", request=request)
        if status == "connection":
            raise httpx.ConnectError("synthetic private error", request=request)
        return success(request) if status == 200 else httpx.Response(status, json={"error": "private"})

    wire["handler"] = handler


def test_nested_success_summary_reuse_and_single_preflight(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["a.eml", "nested/b.EML", "nested/c.eml"])
    (source / "ignored.txt").write_text("not mail")
    preflights, disclosures = [], []
    original = directory.preflight

    def check(**kwargs):
        preflights.append(kwargs)
        original(**kwargs)

    def response(request):
        body = body_for(request)
        body["model"] = "jev-observed-version"
        return httpx.Response(200, json=body)

    wire["handler"] = response
    monkeypatch.setattr(directory, "preflight", check)
    result = asyncio.run(analyze_directory(
        source, output, provider="typesafe", allow_remote=True, model="jev-alias",
        on_disclosure=disclosures.append,
    ))
    assert result["schema_version"] == 1
    assert result["status"] == "completed" and result["stop_reason"] is None
    assert result["counts"] == dict(discovered=3, succeeded=3, reused=0, skipped=0, failed=0, not_started=0)
    assert result["observed_models"] == {"jev-observed-version": 3}
    assert result["usage"] == {"input_tokens": 369, "output_tokens": 30}
    assert result["items_with_unknown_usage"] == 0
    assert result["billing_status"] == "unknown"
    assert len(preflights) == 1 and len(disclosures) == 3 and len(wire["calls"]) == 3
    before = {path: path.read_bytes() for path in output.rglob("*.json")}
    assert len(before) == 3
    for item in result["items"]:
        assert item["output"] == Path(item["source"]).with_suffix(".analysis.json").as_posix()
        stored = json.loads((output / item["output"]).read_text())
        assert stored["execution_status"] == "succeeded"
        assert stored["source"]["reference"] == Path(item["source"]).name
    monkeypatch.delenv("TYPESAFE_API_KEY")

    def forbidden(*args, **kwargs):
        pytest.fail("offline reuse attempted SDK/preflight")

    monkeypatch.setattr(directory, "preflight", forbidden)
    monkeypatch.setattr(typesafe.importlib, "import_module", forbidden)
    resumed = run(source, output, model="jev-alias")
    assert resumed["counts"]["reused"] == 3 and resumed["counts"]["succeeded"] == 0
    assert resumed["billing_status"] == "not_attempted"
    assert resumed["observed_models"] == {}
    assert resumed["usage"] == {}
    assert resumed["items_with_unknown_usage"] == 0
    assert {path: path.read_bytes() for path in before} == before
    assert len(wire["calls"]) == 3
    assert all(client.is_closed for client in wire["clients"])


@pytest.mark.parametrize("statuses,reason", [
    ([401], "authentication_failed"), ([403], "authentication_failed"),
    ([422, 400, 422], "request_rejected"),
    ([429, 503, "timeout"], "provider_throttled"),
    (["connection", "timeout", 500], "provider_throttled"),
])
def test_stops_at_threshold_without_batch_retries(tmp_path, wire, statuses, reason):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(7)])
    sequence(wire, statuses)
    result = run(source, output, jobs=1)
    assert result["status"] == "stopped" and result["stop_reason"] == reason
    assert result["counts"]["failed"] == len(statuses)
    assert result["counts"]["not_started"] == 7 - len(statuses)
    assert len(wire["calls"]) == len(statuses)
    assert len(list(output.rglob("*.json"))) == len(statuses)
    for item in result["items"][len(statuses):]:
        assert item["outcome"] == "not_started"
        assert not (output / (item["output"] + ".attempts")).exists()


def test_success_resets_throttle_and_first_three_rejection_window(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(10)])
    sequence(wire, [429, 500, 200, 422, 422, 422, 429, 500, "timeout"])
    result = run(source, output, jobs=1)
    assert result["stop_reason"] == "provider_throttled"
    assert result["counts"] == dict(discovered=10, succeeded=1, reused=0, skipped=0, failed=8, not_started=1)
    assert len(wire["calls"]) == 9
    assert result["usage"] == {"input_tokens": 123, "output_tokens": 10}
    assert result["items_with_unknown_usage"] == 8


def test_local_refusals_do_not_change_provider_streak(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(6)])
    output.mkdir()
    corrupt = output / "1.analysis.json"
    corrupt.write_text("corrupt")
    sequence(wire, [429, 500, 503])
    result = run(source, output, jobs=1)
    assert result["stop_reason"] == "provider_throttled"
    assert result["items"][1]["error_code"] == "analysis_output_corrupt"
    assert result["counts"]["failed"] == 4 and result["counts"]["not_started"] == 2
    assert corrupt.read_text() == "corrupt"


def test_mixed_success_skip_failure_and_cli_exit(tmp_path, wire, capsys):
    source, output = tree(tmp_path, ["0.eml", "1.eml", "2.eml"])
    email_file(source, '<div class="gmail_quote"><blockquote>Old request</blockquote></div>', html=True).replace(source / "1.eml")
    sequence(wire, [200, 404])
    code = cli.main(["analyze", str(source), "--output-dir", str(output), "--provider", "typesafe", "--jobs", "1", "--max-retries", "0"])
    result = json.loads(capsys.readouterr().out)
    assert code == 1 and result["status"] == "completed"
    assert result["counts"] == dict(discovered=3, succeeded=1, reused=0, skipped=1, failed=1, not_started=0)
    assert result["items"][1]["error_code"] == "no_authored_text"
    assert len(wire["calls"]) == 2


def test_unknown_usage_and_model_are_not_invented(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])

    def handler(request):
        body = body_for(request)
        body.pop("usage")
        body.pop("model")
        return httpx.Response(200, json=body)

    wire["handler"] = handler
    result = run(source, output)
    assert result["usage"] == {} and result["observed_models"] == {}
    assert result["items_with_unknown_usage"] == 2


def test_case_alias_collision_has_no_execution(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["x.eml", "safe.eml"])
    # Case-insensitive hosts cannot create two distinct case-only source names.
    # Supply the discovery shape a case-sensitive source volume can contain.
    monkeypatch.setattr(directory, "_iter_source_eml_files", lambda root, **_: [source / "x.eml", source / "X.EML", source / "safe.eml"])
    result = run(source, output)
    assert result["counts"]["failed"] == 2 and result["counts"]["succeeded"] == 1
    assert [item["error_code"] for item in result["items"][:2]] == ["analysis_output_collision"] * 2
    assert not (output / "x.analysis.json").exists()
    assert len(wire["calls"]) == 1


def test_discovery_matches_conversion_including_symlinks(tmp_path, wire):
    source, output = tree(tmp_path, ["z.EML", "a/nested.eml"])
    outside = email_file(tmp_path)
    (source / "outside.eml").symlink_to(outside)
    (source / "alias.eml").symlink_to(source / "z.EML")
    (source / "dir-alias").symlink_to(source / "a", target_is_directory=True)
    (source / "broken.eml").symlink_to(source / "missing.eml")
    expected = [path.relative_to(source).as_posix() for path in _iter_source_eml_files(source)]
    result = run(source, output)
    assert [item["source"] for item in result["items"]] == expected
    assert len(expected) == 2 and len(wire["calls"]) == 2


def test_preflight_missing_key_stops_before_source_read(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])
    monkeypatch.delenv("TYPESAFE_API_KEY")
    monkeypatch.setattr(sidecar, "prepare_eml", lambda *a, **k: pytest.fail("source read"))
    result = run(source, output)
    assert result["stop_reason"] == "preflight_failed"
    assert result["counts"]["failed"] == 1 and result["counts"]["not_started"] == 1
    # Either queued item can reach preflight first; the other is never started.
    assert sorted(str(item["error_code"]) for item in result["items"]) == ["None", "typesafe_api_key_missing"]
    assert result["billing_status"] == "not_attempted"
    assert not wire["calls"] and not list(output.rglob("*.json"))


def test_consent_precedes_discovery(tmp_path, monkeypatch):
    monkeypatch.setattr(directory, "_iter_source_eml_files", lambda *a, **k: pytest.fail("discovery"))
    with pytest.raises(AnalysisError, match="^remote_analysis_not_authorized$"):
        asyncio.run(analyze_directory(tmp_path, tmp_path / "out", provider="typesafe"))


@pytest.mark.parametrize("jobs", [0, 17, True, 1.5])
def test_python_jobs_validation(tmp_path, jobs):
    with pytest.raises(AnalysisError, match="^invalid_analysis_jobs$"):
        run(tmp_path, tmp_path / "out", jobs=jobs)


def test_inside_source_rejected_even_through_alias(tmp_path):
    source, _ = tree(tmp_path, ["x.eml"])
    alias = tmp_path / "alias"
    alias.symlink_to(source, target_is_directory=True)
    with pytest.raises(AnalysisError, match="^analysis_output_inside_source$"):
        run(source, alias / "output")


@pytest.mark.parametrize("options,code", [
    ([], "analysis_output_dir_required"),
    (["--output-dir", "OUT", "--output", "single.json"], "invalid_analysis_arguments"),
    (["--output-dir", "OUT", "--dry-run"], "invalid_analysis_arguments"),
    (["--output-dir", "OUT", "--show-state"], "invalid_analysis_arguments"),
    (["--output-dir", "OUT", "--jobs", "0"], "invalid_analysis_jobs"),
    (["--output-dir", "OUT", "--jobs", "17"], "invalid_analysis_jobs"),
    (["--output-dir", "OUT", "--jobs", "many"], "invalid_analysis_jobs"),
])
def test_cli_directory_arguments(tmp_path, options, code, capsys):
    source, output = tree(tmp_path, ["x.eml"])
    options = [str(output) if arg == "OUT" else arg for arg in options]
    assert cli.main(["analyze", str(source), "--provider", "typesafe", *options]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.err)["error_code"] == code and not captured.out
    assert not output.exists()


def test_cli_file_rejects_output_dir(tmp_path, capsys):
    source, output = tree(tmp_path, ["x.eml"])
    assert cli.main(["analyze", str(source / "x.eml"), "--provider", "typesafe", "--output-dir", str(output)]) == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_analysis_arguments"


def test_empty_directory_and_keyless_cli_resume_exit_zero(tmp_path, monkeypatch, wire, capsys):
    source, output = tree(tmp_path, ["x.eml"])
    run(source, output)
    monkeypatch.delenv("TYPESAFE_API_KEY")
    assert cli.main(["analyze", str(source), "--provider", "typesafe", "--output-dir", str(output)]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["reused"] == 1
    empty = tmp_path / "empty"
    empty.mkdir()
    result = run(empty, output)
    assert result["counts"]["discovered"] == 0 and result["status"] == "completed"


def test_external_cancel_preserves_success_and_attempts(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(7)])

    async def scenario():
        active = asyncio.Event()
        blocked = asyncio.Event()
        started = 0

        async def handler(request):
            nonlocal started
            if len(wire["calls"]) == 1:
                return success(request)
            started += 1
            if started == 3:
                active.set()
            await blocked.wait()
            return success(request)

        wire["handler"] = handler
        task = asyncio.create_task(analyze_directory(
            source, output, provider="typesafe", allow_remote=True, jobs=3,
            on_disclosure=lambda value: None,
        ))
        await finishes(active.wait(), cleanup=(task,))
        # Preparation runs in worker threads, so the first sender can be any of 0-2.
        [written] = output.glob("*.analysis.json")
        saved = written.read_bytes()
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert task.cancelled()
        assert type(caught.value) is asyncio.CancelledError
        assert written.read_bytes() == saved
        return caught.value.dead_letter_summary

    result = asyncio.run(scenario())
    assert result["status"] == result["stop_reason"] == "interrupted"
    assert result["counts"] == dict(discovered=7, succeeded=1, reused=0, skipped=0, failed=3, not_started=3)
    assert result["billing_status"] == "unknown"
    assert result["items_with_unknown_usage"] == 3
    started = result["items"][:4]
    assert [item["outcome"] for item in started].count("succeeded") == 1
    for item in started:
        if item["outcome"] != "succeeded":
            assert item["outcome"] == "failed" and item["error_code"] == "analysis_interrupted"
    for item in result["items"][4:]:
        assert item["outcome"] == "not_started" and item["error_code"] is None
    assert all(client.is_closed for client in wire["clients"])
    attempts = list(output.glob("*.attempts/*.json"))
    assert len(attempts) == 3
    for path in attempts:
        raw = path.read_text()
        attempt = json.loads(raw)
        assert attempt["execution_status"] == "interrupted"
        assert attempt["billing_status"] == "unknown" and len(attempt["attempts"]) == 1
        assert "Please reply" not in raw and KEY not in raw
    assert not list(output.rglob("*.tmp"))
    # The completed sidecar passes the same strict resume validator.
    [written] = output.glob("*.analysis.json")
    eml = source / written.name.replace(".analysis.json", ".eml")
    reused = asyncio.run(analyze_to_sidecar(eml, written, provider="typesafe"))
    assert reused["sidecar"]["outcome"] == "reused"
    wire["handler"] = success
    resumed = run(source, output)
    assert resumed["counts"]["reused"] == 1 and resumed["counts"]["succeeded"] == 6
    assert resumed["usage"] == {"input_tokens": 738, "output_tokens": 60}
    assert resumed["observed_models"] == {"jev-1.13.0": 6}


def test_auth_cancels_inflight_and_closes_clients(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(6)])

    async def scenario():
        active = asyncio.Event()
        block = asyncio.Event()
        started = 0

        async def handler(request):
            nonlocal started
            started += 1
            number = started
            if started == 3:
                active.set()
            if number == 1:
                await active.wait()
                return httpx.Response(401, json={"error": "private"})
            await block.wait()
            return success(request)

        wire["handler"] = handler
        return await finishes(analyze_directory(
            source, output, provider="typesafe", allow_remote=True, jobs=3,
            on_disclosure=lambda value: None,
        ))

    result = asyncio.run(scenario())
    assert result["status"] == "stopped" and result["stop_reason"] == "authentication_failed"
    assert result["counts"]["failed"] == 3 and result["counts"]["not_started"] == 3
    assert result["items_with_unknown_usage"] == 3
    # Preparation runs in worker threads, so which queued item sends first can vary.
    assert sorted(item["error_code"] for item in result["items"][:3]) == [
        "analysis_interrupted", "analysis_interrupted", "provider_authentication_failed"]
    assert all(client.is_closed for client in wire["clients"])


def test_cancel_before_http_leaves_no_record(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])

    async def scenario():
        ready = asyncio.Event()
        block = asyncio.Event()
        original = sidecar.analyze_prepared

        async def before_request(*args, **kwargs):
            ready.set()
            await block.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(sidecar, "analyze_prepared", before_request)
        task = asyncio.create_task(analyze_directory(source, output, provider="typesafe", allow_remote=True))
        await finishes(ready.wait(), cleanup=(task,))
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        return caught.value.dead_letter_summary

    result = asyncio.run(scenario())
    assert result["billing_status"] == "not_attempted"
    assert result["counts"]["not_started"] == 2 and result["counts"]["failed"] == 0
    assert all(item["outcome"] == "not_started" and item["error_code"] is None for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


def test_cli_interrupt_prints_partial_summary(tmp_path, monkeypatch, wire, capsys):
    import dead_letter.analysis as analysis
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(5)])

    async def cancelled_run(*args, **kwargs):
        active = asyncio.Event()
        block = asyncio.Event()

        async def handler(request):
            if len(wire["calls"]) == 1:
                return success(request)
            if len(wire["calls"]) == 3:
                active.set()
            await block.wait()
            return success(request)

        wire["handler"] = handler
        task = asyncio.create_task(analyze_directory(*args, **kwargs))
        await finishes(active.wait(), cleanup=(task,))
        task.cancel()
        return await task

    monkeypatch.setattr(analysis, "analyze_directory", cancelled_run)
    assert cli.main(["analyze", str(source), "--provider", "typesafe", "--output-dir", str(output), "--jobs", "2"]) == 130
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "interrupted" and result["counts"]["succeeded"] == 1
    assert all(client.is_closed for client in wire["clients"])


def test_convert_dir_never_imports_analysis_providers(tmp_path):
    source, output = tree(tmp_path, ["x.eml"])
    code = """
import sys
from dead_letter.core import convert_dir
assert all(not name.startswith('dead_letter.analysis.providers') for name in sys.modules)
results = convert_dir(sys.argv[1], output=sys.argv[2])
assert len(results) == 1 and results[0].success
assert all(not name.startswith('dead_letter.analysis.providers') for name in sys.modules)
"""
    completed = subprocess.run([sys.executable, "-c", code, str(source), str(output)], capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("status,reason", [(422, "request_rejected"), (503, "provider_throttled")])
def test_non_auth_stop_allows_inflight_success(tmp_path, wire, status, reason):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(8)])

    async def scenario():
        inflight = asyncio.Event()
        release = asyncio.Event()
        worker_done = asyncio.Event()
        started = 0

        async def handler(request):
            nonlocal started
            started += 1
            number = started
            if number == 1:
                asyncio.current_task().add_done_callback(lambda _: worker_done.set())
            if number == 2:
                inflight.set()
                await release.wait()
                return success(request)
            await inflight.wait()
            return httpx.Response(status, json={"error": "private"})

        wire["handler"] = handler
        task = asyncio.create_task(analyze_directory(
            source, output, provider="typesafe", allow_remote=True, jobs=2,
            config=TypeSafeConfig(max_retries=0), on_disclosure=lambda value: None,
        ))
        # The third sidecar can exist before the worker records the failure.
        # Keep the other request in flight until the failing worker exits.
        await finishes(worker_done.wait(), cleanup=(task,))
        assert len(list(output.glob("*.attempts/*.json"))) == 3
        assert not task.done()
        assert started == 4
        release.set()
        return await finishes(task)

    result = asyncio.run(scenario())
    assert result["stop_reason"] == reason
    assert result["counts"] == dict(discovered=8, succeeded=1, reused=0, skipped=0, failed=3, not_started=4)
    assert all(client.is_closed for client in wire["clients"])


def test_sdk_retry_and_long_retry_after_remain_provider_owned(tmp_path, monkeypatch, wire):
    import time
    source, output = tree(tmp_path, ["0.eml", "1.eml"])
    waits, skipped = [], [0.0]

    async def record_wait(seconds):
        # The shared cooldown is observed and skipped, not slept, here.
        waits.append(seconds)
        skipped[0] += seconds

    monkeypatch.setattr(directory, "CooldownGate", lambda: CooldownGate(
        clock=lambda: time.monotonic() + skipped[0], sleep=record_wait, random=lambda: 0.0))
    sequence(wire, [500, 200, 200])
    result = asyncio.run(analyze_directory(
        source, output, provider="typesafe", allow_remote=True, jobs=1,
        config=TypeSafeConfig(max_retries=1), on_disclosure=lambda value: None,
    ))
    assert result["counts"]["succeeded"] == 2 and len(wire["calls"]) == 3
    assert json.loads((output / "0.analysis.json").read_text())["retry_count"] == 1
    wire["handler"] = lambda request: httpx.Response(429, headers={"retry-after": "45"}, json={})
    result = asyncio.run(analyze_directory(
        source, tmp_path / "limited", provider="typesafe", allow_remote=True, jobs=1,
        config=TypeSafeConfig(budget_seconds=45, max_retries=2), on_disclosure=lambda value: None,
    ))
    assert len(wire["calls"]) == 5
    assert all(item["error_code"] == "provider_rate_limited" for item in result["items"])
    # Not an SDK retry: the second message waits for the first one's Retry-After.
    assert len(waits) == 1 and 44 < waits[0] <= 45
    for path in (tmp_path / "limited").glob("*.attempts/*.json"):
        assert json.loads(path.read_text())["retry_count"] == 0


def test_preflight_sdk_version_failure_is_once_and_safe(tmp_path, monkeypatch, wire, capsys):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])
    checks = []

    def version(name):
        checks.append(name)
        return "0.0.0"

    monkeypatch.setattr(typesafe, "version", version)
    assert cli.main(["analyze", str(source), "--provider", "typesafe", "--output-dir", str(output)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["stop_reason"] == "preflight_failed"
    # Either queued item can reach preflight first; the other is never started.
    assert sorted(str(item["error_code"]) for item in result["items"]) == [
        "None", "unsupported_typesafe_sdk_version"]
    assert checks == ["typesafe-sdk"] and not wire["calls"]


def test_attempt_write_error_cannot_swallow_cancellation(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml"])

    async def scenario():
        ready = asyncio.Event()
        block = asyncio.Event()

        async def handler(request):
            ready.set()
            await block.wait()
            return success(request)

        def cannot_write(*args):
            raise OSError("synthetic private detail")

        wire["handler"] = handler
        monkeypatch.setattr(sidecar, "_record_attempt", cannot_write)
        task = asyncio.create_task(analyze_directory(source, output, provider="typesafe", allow_remote=True))
        await finishes(ready.wait(), cleanup=(task,))
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert task.cancelled()
        return caught.value.dead_letter_summary

    result = asyncio.run(scenario())
    assert result["status"] == "interrupted"
    assert result["billing_status"] == "unknown"
    assert result["items"][0]["error_code"] == "analysis_output_write_failed"
    assert all(client.is_closed for client in wire["clients"])
    assert "synthetic private detail" not in json.dumps(result)


@pytest.mark.parametrize("mode", ["directory", "single"])
def test_cli_sigint_subprocess_prints_partial_summary(tmp_path, mode):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(5)])
    code = """
import asyncio
import os
import signal
import sys
from dead_letter.analysis.providers import typesafe
from dead_letter.backend.analysis_cli import main
from tests.backend.test_typesafe_provider import KEY, httpx, success
os.environ['TYPESAFE_API_KEY'] = KEY
os.environ.pop('TYPESAFE_BASE_URL', None)
original = typesafe._guarded_http_client
calls = 0
single = sys.argv[3] == 'single'
async def handler(request):
    global calls
    calls += 1
    if calls == 1 and not single:
        return success(request)
    if single or calls == 3:
        asyncio.get_running_loop().call_soon(signal.raise_signal, signal.SIGINT)
    await asyncio.Event().wait()
def client(*args):
    return original(*args[:-1], httpx.MockTransport(handler))
typesafe._guarded_http_client = client
if single:
    from pathlib import Path
    output = Path(sys.argv[2])
    output.mkdir()
    args = [str(Path(sys.argv[1]) / '0.eml'), '--output', str(output / '0.analysis.json'), '--provider', 'typesafe']
else:
    args = [sys.argv[1], '--output-dir', sys.argv[2], '--provider', 'typesafe', '--jobs', '2']
sys.exit(main(args))
"""
    completed = subprocess.run(
        [sys.executable, "-c", code, str(source), str(output), mode],
        capture_output=True, text=True, timeout=30,
    )
    assert completed.returncode == 130, completed.stderr
    if mode == "single":
        assert not completed.stdout
        assert json.loads(completed.stderr.splitlines()[-1])["error_code"] == "analysis_interrupted"
        attempts = list(output.glob("*.attempts/*.json"))
        assert len(attempts) == 1
        result = json.loads(attempts[0].read_text())
        assert result["execution_status"] == "interrupted" and result["billing_status"] == "unknown"
        assert not (output / "0.analysis.json").exists()
    else:
        result = json.loads(completed.stdout)
        assert result["status"] == "interrupted"
        assert result["counts"] == dict(discovered=5, succeeded=1, reused=0, skipped=0, failed=2, not_started=2)
        assert len(list(output.glob("*.attempts/*.json"))) == 2
    assert not list(output.rglob("*.tmp"))


def test_invalid_target_symlink_is_local_refusal(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])
    output.mkdir()
    target = output / "0.analysis.json"
    target.symlink_to(target.name)
    result = run(source, output, jobs=1)
    assert result["status"] == "completed"
    assert result["counts"]["failed"] == result["counts"]["succeeded"] == 1
    assert result["items"][0]["error_code"] == "analysis_output_invalid"
    assert target.is_symlink() and len(wire["calls"]) == 1


def test_resolved_parent_alias_collision(tmp_path, wire):
    source, output = tree(tmp_path, ["a/x.eml", "b/x.eml"])
    (output / "a").mkdir(parents=True)
    (output / "b").symlink_to(output / "a", target_is_directory=True)
    result = run(source, output)
    assert result["counts"]["failed"] == 2
    assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


@pytest.mark.parametrize("api", ["eml", "sidecar"])
@pytest.mark.parametrize("timeout_kind", ["timeout", "wait_for"])
def test_outer_timeout_preserves_single_message_semantics(tmp_path, wire, api, timeout_kind):
    source, output = tree(tmp_path, ["0.eml"])
    output.mkdir()
    cancellations = []

    async def scenario():
        async def handler(request):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                cancellations.append(exc)
                raise

        wire["handler"] = handler
        options = dict(provider="typesafe", allow_remote=True, on_disclosure=lambda value: None)
        call = (analyze_eml(source / "0.eml", **options) if api == "eml" else
                analyze_to_sidecar(source / "0.eml", output / "0.analysis.json", **options))
        with pytest.raises(TimeoutError) as caught:
            if timeout_kind == "timeout":
                async with asyncio.timeout(0.2):
                    await call
            else:
                await asyncio.wait_for(call, 0.2)
        assert caught.value.__cause__ is cancellations[0]
        assert type(cancellations[0]) is asyncio.CancelledError
        assert cancellations[0].dead_letter_result["execution_status"] == "interrupted"

    asyncio.run(scenario())
    assert len(wire["calls"]) == 1 and all(client.is_closed for client in wire["clients"])
    attempts = list(output.glob("*.attempts/*.json"))
    assert len(attempts) == (1 if api == "sidecar" else 0)
    if attempts:
        result = json.loads(attempts[0].read_text())
        assert result["execution_status"] == "interrupted"
        assert result["billing_status"] == "unknown"
    assert not (output / "0.analysis.json").exists()
    assert not list(output.rglob("*.tmp"))


def test_cancel_in_taskgroup_body_is_original_cancelled_error(tmp_path, wire):
    source, _ = tree(tmp_path, ["0.eml"])
    cancellations = []

    async def scenario():
        ready = asyncio.Event()

        async def handler(request):
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                cancellations.append(exc)
                raise

        async def body():
            async with asyncio.TaskGroup():
                await analyze_eml(source / "0.eml", provider="typesafe", allow_remote=True,
                                  on_disclosure=lambda value: None)

        wire["handler"] = handler
        task = asyncio.create_task(body())
        await finishes(ready.wait(), cleanup=(task,))
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        assert task.cancelled()
        assert type(caught.value) is asyncio.CancelledError
        assert caught.value is cancellations[0]

    asyncio.run(scenario())
    assert all(client.is_closed for client in wire["clients"])


def test_outer_wait_for_directory_keeps_completed_sidecars(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml", "2.eml"])
    probe = asyncio.new_event_loop()
    probe.close()

    class HeldClock(type(probe)):
        # The loop clock stands still until item 1's request is on the wire, so
        # wait_for's deadline cannot pass while item 0 or item 1 is still preparing.
        released = False

        def __init__(self):
            self.held_at = None
            super().__init__()

        def time(self):
            now = super().time()
            if self.released:
                return now + 3600
            if self.held_at is None:
                self.held_at = now
            return self.held_at

    async def scenario():
        async def handler(request):
            if len(wire["calls"]) == 1:
                return success(request)
            asyncio.get_running_loop().released = True
            await asyncio.Event().wait()

        wire["handler"] = handler
        with pytest.raises(TimeoutError) as caught:
            await asyncio.wait_for(analyze_directory(
                source, output, provider="typesafe", allow_remote=True, jobs=1,
                on_disclosure=lambda value: None,
            ), 0.2)
        assert type(caught.value.__cause__) is asyncio.CancelledError
        return caught.value.__cause__.dead_letter_summary

    result = asyncio.run(scenario(), loop_factory=HeldClock)
    assert len(wire["calls"]) == 2
    assert result["status"] == "interrupted"
    assert result["counts"] == dict(discovered=3, succeeded=1, reused=0, skipped=0, failed=1, not_started=1)
    saved = (output / "0.analysis.json").read_bytes()
    reused = asyncio.run(analyze_to_sidecar(source / "0.eml", output / "0.analysis.json", provider="typesafe"))
    assert reused["sidecar"]["outcome"] == "reused"
    assert (output / "0.analysis.json").read_bytes() == saved
    assert all(client.is_closed for client in wire["clients"])


@pytest.mark.parametrize("parent", ["x.analysis.json", "x.analysis.json.attempts"])
@pytest.mark.parametrize("reverse", [False, True])
def test_prefix_collision_refuses_both_before_scheduling(tmp_path, monkeypatch, wire, parent, reverse):
    source, output = tree(tmp_path, ["x.eml", f"{parent}/y.eml"])
    files = _iter_source_eml_files(source)
    monkeypatch.setattr(directory, "_iter_source_eml_files", lambda root, **_: list(reversed(files)) if reverse else files)
    result = run(source, output)
    assert result["counts"]["failed"] == 2 and result["status"] == "completed"
    assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
    assert not output.exists() and not wire["calls"]


def test_prefix_collision_through_resolved_parent_alias(tmp_path, wire):
    source, output = tree(tmp_path, ["a/x.eml", "b/y.eml"])
    reserved = output / "a" / "x.analysis.json.attempts"
    reserved.mkdir(parents=True)
    (output / "b").symlink_to(reserved, target_is_directory=True)
    result = run(source, output)
    assert result["counts"]["failed"] == 2
    assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


def normalization_aliases(output):
    """Link a and b to one directory through NFC and NFD spellings when the host allows it."""
    nfc = output / unicodedata.normalize("NFC", "r\u00e9al")
    nfd = output / unicodedata.normalize("NFD", nfc.name)
    nfc.mkdir(parents=True)
    insensitive = nfd.exists() and os.path.samefile(nfc, nfd)
    if not insensitive:
        nfd.mkdir()
    (output / "a").symlink_to(nfc, target_is_directory=True)
    (output / "b").symlink_to(nfd, target_is_directory=True)
    return nfc, insensitive


def test_normalization_alias_collision_follows_filesystem_identity(tmp_path, wire):
    source, output = tree(tmp_path, ["a/x.eml", "b/x.eml"])
    real, insensitive = normalization_aliases(output)
    result = run(source, output)
    if insensitive:
        # One physical destination: refuse both before any provider request.
        assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
        assert not wire["calls"] and not list(output.rglob("*.json"))
    else:
        # Distinct directories on a normalization-sensitive filesystem.
        assert [item["outcome"] for item in result["items"]] == ["succeeded"] * 2
        assert len(wire["calls"]) == 2


def test_normalization_alias_reaches_existing_attempts(tmp_path, wire):
    source, output = tree(tmp_path, ["a/x.eml", "b/x.analysis.json.attempts/y.eml"])
    real, insensitive = normalization_aliases(output)
    if not insensitive:
        pytest.skip("filesystem is normalization-sensitive")
    (real / "x.analysis.json.attempts").mkdir()
    result = run(source, output)
    assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


@pytest.mark.parametrize("link", ["a", "z"])
def test_link_into_existing_attempts_collides_in_either_discovery_order(tmp_path, wire, link):
    # output/<link> -> output/x.analysis.json.attempts/sub; the alias spelling must not
    # hide the reserved .attempts ancestor whichever item canonicalizes first.
    source, output = tree(tmp_path, [f"{link}/y.eml", "x.eml"])
    sub = output / "x.analysis.json.attempts" / "sub"
    sub.mkdir(parents=True)
    (output / link).symlink_to(sub, target_is_directory=True)
    result = run(source, output)
    # Discovery is sorted, so the link name decides which item canonicalizes first.
    expected = [f"{link}/y.eml", "x.eml"] if link == "a" else ["x.eml", f"{link}/y.eml"]
    assert [item["source"] for item in result["items"]] == expected
    assert all(item["error_code"] == "analysis_output_collision" for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


@pytest.mark.parametrize("tail", ["out", "existing/out"])
def test_case_alias_output_inside_source_is_rejected(tmp_path, wire, tail):
    source, _ = tree(tmp_path, ["0.eml"])
    alias = source.with_name(source.name.upper())
    if not alias.exists():
        pytest.skip("case-alias regression requires a case-insensitive filesystem")
    assert alias.samefile(source)
    (source / "existing").mkdir()
    output = alias / tail
    with pytest.raises(AnalysisError, match="^analysis_output_inside_source$"):
        run(source, output)
    assert not output.exists() and not wire["calls"]


@pytest.mark.parametrize("kind", ["file", "symlink_file", "symlink_loop"])
def test_output_root_invalid_is_argument_error_before_work(tmp_path, wire, capsys, kind):
    source, output = tree(tmp_path, ["0.eml"])
    if kind == "file":
        output.write_text("preserve")
    elif kind == "symlink_file":
        target = tmp_path / "target"
        target.write_text("preserve")
        output.symlink_to(target)
    else:
        output.symlink_to(output.name)
    before = set(tmp_path.rglob("*"))
    with pytest.raises(AnalysisError, match="^analysis_output_invalid$"):
        run(source, output)
    assert cli.main(["analyze", str(source), "--provider", "typesafe", "--output-dir", str(output)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and json.loads(captured.err)["error_code"] == "analysis_output_invalid"
    assert set(tmp_path.rglob("*")) == before and not wire["calls"]
    if kind != "symlink_loop":
        assert output.read_text() == "preserve"


@pytest.mark.parametrize("value", ["1_6", "+4", " 4", "4 ", "٤", "", "0", "17"])
def test_jobs_accepts_only_ascii_digits_in_range(tmp_path, capsys, value):
    source, output = tree(tmp_path, ["0.eml"])
    assert cli.main(["analyze", str(source), "--provider", "typesafe", "--output-dir", str(output), "--jobs", value]) == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_analysis_jobs"
    assert not output.exists()


@pytest.mark.parametrize("value", ["4", "99", "1_6"])
def test_file_input_rejects_jobs(tmp_path, capsys, value):
    source, output = tree(tmp_path, ["0.eml"])
    assert cli.main(["analyze", str(source / "0.eml"), "--provider", "typesafe", "--jobs", value]) == 2
    assert json.loads(capsys.readouterr().err)["error_code"] == "invalid_analysis_arguments"
    assert not output.exists()


def test_cancel_before_prepare_or_reuse_is_not_started(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml", "1.eml"])

    async def scenario():
        ready = asyncio.Event()
        original = directory.analyze_to_sidecar

        async def before_source(*args, **kwargs):
            ready.set()
            await asyncio.Event().wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(directory, "analyze_to_sidecar", before_source)
        task = asyncio.create_task(analyze_directory(source, output, provider="typesafe", allow_remote=True))
        await finishes(ready.wait(), cleanup=(task,))
        task.cancel()
        with pytest.raises(asyncio.CancelledError) as caught:
            await task
        return caught.value.dead_letter_summary

    result = asyncio.run(scenario())
    assert result["counts"]["not_started"] == 2 and result["counts"]["failed"] == 0
    assert all(item["outcome"] == "not_started" and item["error_code"] is None for item in result["items"])
    assert not wire["calls"] and not list(output.rglob("*.json"))


def test_discarded_fresh_success_is_reused_with_unknown_usage(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml"])
    prior_output = tmp_path / "prior"
    run(source, prior_output)
    stored = json.loads((prior_output / "0.analysis.json").read_text())
    original = sidecar._publish
    target = output / "0.analysis.json"

    def race(path, result):
        if path == target:
            original(path, stored)
        original(path, result)

    monkeypatch.setattr(sidecar, "_publish", race)
    result = run(source, output)
    assert result["counts"]["reused"] == 1 and result["counts"]["succeeded"] == 0
    assert result["billing_status"] == "unknown" and result["items_with_unknown_usage"] == 1
    assert result["usage"] == {} and result["observed_models"] == {}
    assert len(wire["calls"]) == 2
    assert json.loads(target.read_text()) == stored


def test_unpublished_fresh_success_has_unknown_usage(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["0.eml"])

    def cannot_write(*args):
        raise OSError("private synthetic detail")

    monkeypatch.setattr(sidecar, "_publish", cannot_write)
    result = run(source, output)
    assert result["items"][0]["error_code"] == "analysis_output_write_failed"
    assert result["usage"] == {} and result["observed_models"] == {}
    assert result["items_with_unknown_usage"] == 1 and result["billing_status"] == "unknown"


def test_non_throttle_failure_resets_throttle_streak(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(4)])
    sequence(wire, [429, 503, 404, 429])
    result = run(source, output, jobs=1)
    assert result["status"] == "completed" and result["stop_reason"] is None
    assert result["counts"]["failed"] == 4 and result["counts"]["not_started"] == 0
    assert result["items"][2]["error_code"] == "provider_not_found"
    assert len(wire["calls"]) == 4


def test_out_of_root_symlinked_subdirectory_is_refused(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "nested/x.eml", "safe/y.eml"])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    output.mkdir()
    (output / "nested").symlink_to(outside, target_is_directory=True)
    result = run(source, output, jobs=1)
    assert result["status"] == "completed"
    assert result["counts"] == dict(discovered=3, succeeded=2, reused=0, skipped=0, failed=1, not_started=0)
    assert result["items"][1]["error_code"] == "analysis_output_outside_root"
    assert result["items"][0]["outcome"] == result["items"][2]["outcome"] == "succeeded"
    assert len(wire["calls"]) == 2
    assert list(outside.iterdir()) == []


def test_nested_out_of_root_symlink_is_refused(tmp_path, wire):
    source, output = tree(tmp_path, ["a/b/c/x.eml", "a/y.eml"])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (output / "a").mkdir(parents=True)
    (output / "a" / "b").symlink_to(outside, target_is_directory=True)
    result = run(source, output)
    assert [item["error_code"] for item in result["items"]] == ["analysis_output_outside_root", None]
    assert result["counts"]["failed"] == result["counts"]["succeeded"] == 1
    assert len(wire["calls"]) == 1
    assert list(outside.iterdir()) == []


def test_symlink_swapped_in_after_scheduling_is_refused(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "z/x.eml"])
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    def handler(request):
        # The first item's request runs after scheduling and before item two starts.
        link = output / "z"
        if not link.is_symlink():
            link.symlink_to(outside, target_is_directory=True)
        return success(request)

    wire["handler"] = handler
    result = run(source, output, jobs=1)
    assert [item["error_code"] for item in result["items"]] == [None, "analysis_output_outside_root"]
    assert result["counts"]["failed"] == result["counts"]["succeeded"] == 1
    assert result["status"] == "completed" and result["stop_reason"] is None
    assert len(wire["calls"]) == 1
    assert list(outside.iterdir()) == []


def test_outside_root_refused_at_scheduling_despite_early_stop(tmp_path, wire):
    source, output = tree(tmp_path, ["0.eml", "z/x.eml"])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    output.mkdir()
    (output / "z").symlink_to(outside, target_is_directory=True)
    sequence(wire, [401])
    result = run(source, output, jobs=1)
    assert result["status"] == "stopped" and result["stop_reason"] == "authentication_failed"
    assert [item["error_code"] for item in result["items"]] == [
        "provider_authentication_failed", "analysis_output_outside_root"]
    assert result["counts"]["failed"] == 2 and result["counts"]["not_started"] == 0
    assert len(wire["calls"]) == 1 and list(outside.iterdir()) == []


def test_outside_existing_sidecar_is_never_read(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["z/x.eml", "y.eml"])
    run(source, tmp_path / "seed")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    planted = outside / "x.analysis.json"
    planted.write_bytes((tmp_path / "seed" / "z" / "x.analysis.json").read_bytes())
    before = planted.read_bytes(), planted.stat().st_mtime_ns
    output.mkdir()
    (output / "z").symlink_to(outside, target_is_directory=True)
    touched = []
    for name in ("_reuse", "_target_exists", "_probe_directory", "_validate_destination"):
        original = getattr(sidecar, name)

        def spy(path, *args, _original=original, **kwargs):
            touched.append(Path(path))
            return _original(path, *args, **kwargs)

        monkeypatch.setattr(sidecar, name, spy)
    wire["calls"].clear()
    result = run(source, output)
    assert [item["error_code"] for item in result["items"]] == [None, "analysis_output_outside_root"]
    assert (planted.read_bytes(), planted.stat().st_mtime_ns) == before
    assert sorted(path.name for path in outside.iterdir()) == ["x.analysis.json"]
    assert touched and not any("z" in path.relative_to(output).parts for path in touched)
    assert len(wire["calls"]) == 1


def test_in_root_symlinked_subdirectory_is_allowed(tmp_path, wire):
    source, output = tree(tmp_path, ["link/x.eml"])
    (output / "real").mkdir(parents=True)
    (output / "link").symlink_to(output / "real", target_is_directory=True)
    result = run(source, output)
    assert result["items"][0]["outcome"] == "succeeded"
    assert (output / "real" / "x.analysis.json").is_file()


def test_symlinked_output_root_is_allowed(tmp_path, wire):
    source, _ = tree(tmp_path, ["a/x.eml"])
    real = tmp_path / "real-results"
    real.mkdir()
    output = tmp_path / "linked-results"
    output.symlink_to(real, target_is_directory=True)
    result = run(source, output)
    assert result["items"][0]["outcome"] == "succeeded"
    assert (real / "a" / "x.analysis.json").is_file()


def test_unresolvable_parent_fails_closed(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, ["bad/x.eml", "good/y.eml"])
    original = directory._resolve_strictly

    def resolve(path):
        if path.name == "bad":
            raise OSError(errno.ENAMETOOLONG, "synthetic")
        return original(path)

    monkeypatch.setattr(directory, "_resolve_strictly", resolve)
    result = run(source, output)
    assert [item["error_code"] for item in result["items"]] == ["analysis_output_outside_root", None]
    assert len(wire["calls"]) == 1 and not (output / "bad").exists()


def test_dangling_symlink_parent_component_is_refused(tmp_path, wire):
    source, output = tree(tmp_path, ["d/e/x.eml"])
    missing = tmp_path / "missing"
    output.mkdir()
    (output / "d").symlink_to(missing, target_is_directory=True)
    result = run(source, output)
    assert result["items"][0]["error_code"] == "analysis_output_outside_root"
    assert not wire["calls"] and not missing.exists()


def test_differently_normalized_in_root_link_is_allowed(tmp_path, wire):
    source, _ = tree(tmp_path, ["link/x.eml"])
    output = tmp_path / unicodedata.normalize("NFC", "r\u00e9sults")
    (output / "real").mkdir(parents=True)
    spelled = tmp_path / unicodedata.normalize("NFD", output.name) / "real"
    if str(spelled) == str(output / "real") or not spelled.exists():
        pytest.skip("filesystem is normalization-sensitive")
    (output / "link").symlink_to(spelled, target_is_directory=True)
    result = run(source, output)
    assert result["items"][0]["outcome"] == "succeeded"
    assert (output / "real" / "x.analysis.json").is_file()


def test_directory_run_shares_one_closed_wire_client(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(5)])
    result = run(source, output, jobs=2)
    assert result["counts"]["succeeded"] == 5 and len(wire["calls"]) == 5
    assert len(wire["clients"]) == 1 and wire["clients"][0].is_closed
    sequence(wire, [401])
    result = run(source, tmp_path / "denied", jobs=2)
    assert result["stop_reason"] == "authentication_failed"
    assert len(wire["clients"]) == 2 and all(client.is_closed for client in wire["clients"])


def test_concurrent_rate_limit_burst_counts_once_toward_throttle(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(6)])

    async def scenario():
        arrived = []
        together = asyncio.Event()

        async def handler(request):
            arrived.append(request)
            if len(arrived) > 3:
                return success(request)
            if len(arrived) == 3:
                together.set()
            await together.wait()
            return httpx.Response(429, headers={"retry-after-ms": "50"}, json={"error": "private"})

        wire["handler"] = handler
        return await finishes(analyze_directory(
            source, output, provider="typesafe", allow_remote=True, jobs=3,
            config=TypeSafeConfig(max_retries=0), on_disclosure=lambda value: None,
        ))

    result = asyncio.run(scenario())
    # Three 429s that all predate one cooldown are one throttle event, not three.
    assert result["status"] == "completed" and result["stop_reason"] is None
    assert result["counts"]["failed"] == 3 and result["counts"]["succeeded"] == 3
    assert sorted(item["error_code"] for item in result["items"] if item["outcome"] == "failed") == [
        "provider_rate_limited"] * 3


def test_retry_after_beyond_cap_stops_as_throttled(tmp_path, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(3)])
    responses = iter([httpx.Response(429, headers={"retry-after": "121"}, json={})])
    wire["handler"] = lambda request: next(responses, None) or success(request)
    result = run(source, output, jobs=1)
    assert result["status"] == "stopped" and result["stop_reason"] == "provider_throttled"
    assert result["counts"]["failed"] == 1 and result["counts"]["not_started"] == 2
    assert len(wire["calls"]) == 1


def test_retry_after_delays_the_next_message(tmp_path, wire):
    import time
    source, output = tree(tmp_path, ["0.eml", "1.eml"])
    sent = []

    def handler(request):
        sent.append(time.monotonic())
        if len(sent) == 1:
            return httpx.Response(429, headers={"retry-after-ms": "300"}, json={})
        return success(request)

    wire["handler"] = handler
    result = run(source, output, jobs=1)
    assert result["counts"]["failed"] == 1 and result["counts"]["succeeded"] == 1
    assert sent[1] - sent[0] >= 0.3


def test_over_limit_retry_after_stops_dequeuing_before_its_item_records(tmp_path, monkeypatch, wire):
    import time
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(5)])
    output.mkdir()
    (output / "1.analysis.json").write_text("corrupt")  # A local-only completion.
    limited = threading.Event()

    def handler(request):
        if not limited.is_set():
            limited.set()
            return httpx.Response(429, headers={"retry-after": "121"}, json={})
        return success(request)

    reuse, record_attempt = sidecar._reuse, sidecar._record_attempt

    def reuse_after_limit(*args):
        assert limited.wait(30)  # The local refusal completes after the over-limit 429.
        return reuse(*args)

    def slow_record(*args):
        time.sleep(0.3)  # The over-limit item records late; its peer keeps running.
        return record_attempt(*args)

    wire["handler"] = handler
    monkeypatch.setattr(sidecar, "_reuse", reuse_after_limit)
    monkeypatch.setattr(sidecar, "_record_attempt", slow_record)
    result = run(source, output, jobs=2)
    assert result["status"] == "stopped" and result["stop_reason"] == "provider_throttled"
    # No worker dequeues a new message once the over-limit wait was observed.
    assert len(wire["calls"]) == 1
    assert [item["error_code"] for item in result["items"][:2]] == [
        "provider_rate_limited", "analysis_output_corrupt"]
    assert result["counts"]["not_started"] == 3


def test_rate_limit_cooldowns_recorded_out_of_order_each_count(tmp_path, monkeypatch, wire):
    source, output = tree(tmp_path, [f"{i}.eml" for i in range(5)])
    observed = {cooldown: threading.Event() for cooldown in (1, 2, 3)}
    counted = {cooldown: threading.Event() for cooldown in (1, 2, 3)}
    record_order = []

    class Gate(CooldownGate):
        def observe(self, *args):
            cooldown = super().observe(*args)
            if cooldown in observed:
                observed[cooldown].set()
            return cooldown

        def joined(self, owner):
            # The run reads the joined cooldown once per item, as it counts it.
            cooldown = super().joined(owner)
            if cooldown is not None:
                record_order.append(cooldown)
                counted[cooldown].set()
            return cooldown

    def handler(request):
        if len(wire["calls"]) <= 3:
            return httpx.Response(429, headers={"retry-after-ms": "0"}, json={})
        return success(request)

    prepare, record_attempt, publish = sidecar.prepare_eml, sidecar._record_attempt, sidecar._publish

    def staggered_prepare(path, **kwargs):
        if Path(path).name == "1.eml":
            # Item 1 sends only after item 0's 429 began cooldown 1, so it starts cooldown 2.
            assert observed[1].wait(30)
        return prepare(path, **kwargs)

    # Records arrive as cooldown 2, then 1, then 3, then any success.
    after = {"0": counted[2], "2": counted[1], "3": counted[3], "4": counted[3]}

    def staggered(write):
        def persist(target, result):
            event = after.get(target.name.split(".")[0])
            if event is not None:
                assert event.wait(30)
            return write(target, result)
        return persist

    wire["handler"] = handler
    monkeypatch.setattr(directory, "CooldownGate", Gate)
    monkeypatch.setattr(sidecar, "prepare_eml", staggered_prepare)
    monkeypatch.setattr(sidecar, "_record_attempt", staggered(record_attempt))
    monkeypatch.setattr(sidecar, "_publish", staggered(publish))
    result = run(source, output, jobs=2)
    assert record_order == [2, 1, 3]
    # Three distinct cooldowns are three throttle events, whatever their record order.
    assert result["status"] == "stopped" and result["stop_reason"] == "provider_throttled"
    assert [item["error_code"] for item in result["items"][:3]] == ["provider_rate_limited"] * 3
    assert result["counts"]["not_started"] == 1


@pytest.mark.parametrize("order", ["natural", "reversed"])
def test_alias_retention_keeps_the_real_files_sidecar_path(tmp_path, monkeypatch, wire, order):
    from dead_letter.core import _pipeline

    source, output = tree(tmp_path, ["second/message.eml"])
    (source / "first" / "deep").mkdir(parents=True)
    (source / "first" / "deep" / "alias.eml").symlink_to(source / "second" / "message.eml")
    if order == "reversed":
        real_walk = _pipeline._iter_tree_entries

        def reversed_walk(root):
            yield from reversed(list(real_walk(root)))

        monkeypatch.setattr(_pipeline, "_iter_tree_entries", reversed_walk)
    result = run(source, output)
    assert [(item["source"], item["output"]) for item in result["items"]] == [
        ("second/message.eml", "second/message.analysis.json"),
    ]
    assert (output / "second" / "message.analysis.json").is_file()
    assert not (output / "first").exists()
    assert len(wire["calls"]) == 1


def test_missing_key_never_opens_dot_underscore_file(tmp_path, monkeypatch, wire):
    from dead_letter.core import _pipeline, mime

    source, output = tree(tmp_path, ["._real.eml"])
    real_dot = (source / "._real.eml").resolve()
    monkeypatch.delenv("TYPESAFE_API_KEY")

    real_os_open = os.open
    probe_calls = []
    opened_paths = []

    def spy_probe(path):
        probe_calls.append(Path(path))
        return mime.is_appledouble_sidecar(path)

    def spy_os_open(path, *args, **kwargs):
        opened_paths.append(Path(path).resolve())
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(mime, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(os, "open", spy_os_open)

    result = run(source, output)
    assert result["stop_reason"] == "preflight_failed"
    assert result["counts"]["failed"] == 1 and result["counts"]["not_started"] == 0
    assert result["items"][0]["error_code"] == "typesafe_api_key_missing"
    assert probe_calls == []
    assert real_dot not in opened_paths
    assert not wire["calls"]


def test_outside_root_dot_underscore_file_is_never_opened(tmp_path, monkeypatch, wire):
    from dead_letter.core import _pipeline, mime

    source, output = tree(tmp_path, ["escaped/._real.eml", "safe.eml"])
    real_dot = (source / "escaped" / "._real.eml").resolve()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    output.mkdir()
    (output / "escaped").symlink_to(outside, target_is_directory=True)

    real_os_open = os.open
    probe_calls = []
    opened_paths = []

    def spy_probe(path):
        probe_calls.append(Path(path))
        return mime.is_appledouble_sidecar(path)

    def spy_os_open(path, *args, **kwargs):
        opened_paths.append(Path(path).resolve())
        return real_os_open(path, *args, **kwargs)

    monkeypatch.setattr(_pipeline, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(mime, "is_appledouble_sidecar", spy_probe)
    monkeypatch.setattr(os, "open", spy_os_open)

    result = run(source, output)
    assert [item["error_code"] for item in result["items"]] == ["analysis_output_outside_root", None]
    assert result["counts"]["failed"] == 1 and result["counts"]["succeeded"] == 1
    assert probe_calls == []
    assert real_dot not in opened_paths
    assert len(wire["calls"]) == 1
    assert list(outside.iterdir()) == []


def test_finishes_reports_async_and_thread_stacks_on_timeout():
    release = threading.Event()
    started = threading.Event()

    def blocked_in_thread():
        started.set()
        release.wait(30)

    async def scenario():
        blocker = asyncio.create_task(asyncio.to_thread(blocked_in_thread))
        companion = asyncio.create_task(asyncio.Event().wait())
        while not started.is_set():
            await asyncio.sleep(0.005)
        try:
            with pytest.raises(pytest.fail.Exception) as caught:
                await finishes(asyncio.Event().wait(), seconds=0.05, cleanup=(companion,))
            message = str(caught.value)
            assert "tasks were suspended at:" in message
            assert "worker threads were at:" in message
            assert "blocked_in_thread" in message
            assert companion.cancelled()
        finally:
            release.set()
            await blocker

    asyncio.run(scenario())
