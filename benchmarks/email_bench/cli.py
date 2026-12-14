"""CLI entry points for email-to-markdown-bench."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Sequence

from .adapters import ADAPTERS, DEFAULT_REPEAT
from .charts import (
    expected_chart_files,
    load_results,
    render_charts_and_tables,
    render_markdown_tables,
    update_readme_text,
)
from .corpus import DEFAULT_FIXTURES_DIR, generate_corpus, load_ground_truth
from .qa import add_qa_parser
from .adapters import NOT_INSTALLED
from .runner import (
    DEFAULT_RESULTS_DIR,
    EngineNotInstalledError,
    list_engines,
    rescore_report,
    run_engine,
    serialize_report,
)
from .scorer import score_eml_fixture, score_mbox_fixture
from .sensitivity import analyze, stability_markdown_lines

DEFAULT_CHARTS_DIR = Path(__file__).resolve().parent / "charts"
DEFAULT_README_PATH = Path(__file__).resolve().parent / "README.md"


def _relative_files(root: Path) -> dict[str, Path]:
    """Every regular file under ``root``, keyed by its POSIX relative path."""
    return {path.relative_to(root).as_posix(): path for path in sorted(root.rglob("*")) if path.is_file()}


def _check_generate(out_dir: Path) -> int:
    """Regenerate into a temporary directory and compare file set and raw bytes against ``out_dir``."""
    if not out_dir.is_dir():
        print(f"{out_dir}: fixtures directory does not exist", file=sys.stderr)
        return 2
    try:
        with tempfile.TemporaryDirectory(prefix="email-bench-generate-") as td:
            expected_root = Path(td)
            generate_corpus(expected_root)
            expected = {rel: path.read_bytes() for rel, path in _relative_files(expected_root).items()}
        actual = _relative_files(out_dir)
        problems = 0
        for rel in sorted(set(expected) | set(actual)):
            if rel not in actual:
                print(f"{rel}: missing")
                problems += 1
            elif rel not in expected:
                print(f"{rel}: extra")
                problems += 1
            elif actual[rel].read_bytes() != expected[rel]:
                print(f"{rel}: differs")
                problems += 1
    except OSError as exc:
        print(f"generate --check failed: {exc}", file=sys.stderr)
        return 2
    if problems:
        print(f"{problems} of {len(set(expected) | set(actual))} fixture files differ from a fresh generate in {out_dir}")
        return 1
    print(f"{len(expected)} fixture files in {out_dir} are byte-identical to a fresh generate")
    return 0


def _cmd_generate(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    if args.check:
        return _check_generate(out_dir)
    truths = generate_corpus(out_dir)
    eml_n = sum(1 for t in truths if t.kind == "eml")
    mbox_n = sum(1 for t in truths if t.kind == "mbox")
    print(f"Generated {eml_n} .eml + {mbox_n} .mbox fixtures in {out_dir}")
    return 0


def venv_python(venvs_dir: Path, engine: str) -> Path:
    """Interpreter path of an engine's isolated environment under venvs_dir."""
    if os.name == "nt":
        return venvs_dir / engine / "Scripts" / "python.exe"
    return venvs_dir / engine / "bin" / "python"


def _print_summary(report: dict[str, Any], out_path: Path) -> None:
    agg = report["aggregates"]
    print(
        json.dumps(
            {
                "engine": report["engine"],
                "engine_version": report["engine_version"],
                "out": str(out_path),
                "composite_score": agg["composite_score"],
                **(
                    {"latest_5axis_score": agg["latest_5axis_score"]}
                    if "latest_5axis_score" in agg
                    else {}
                ),
                "headline_ci95": agg["headline_ci95"],
                "safety_score": agg["safety_score"],
                "median_tokens_o200k": agg["median_tokens_o200k"],
                "failed_count": agg["failed_count"],
            },
            indent=2,
        )
    )


def _run_one(args: argparse.Namespace, engine: str, out_path: Path, python_exe: str | None) -> bool:
    """Run one engine and print its summary; False, with nothing written, when it is not installed."""
    outputs_dir = None
    if not args.no_outputs:
        outputs_dir = Path(args.outputs_dir) if args.outputs_dir else out_path.parent / "outputs"
    try:
        report = run_engine(
            engine,
            fixtures_dir=Path(args.fixtures_dir),
            out_path=out_path,
            python_exe=python_exe,
            include_splitter=not args.no_splitter,
            repeat=args.repeat,
            outputs_dir=outputs_dir,
        )
    except EngineNotInstalledError as exc:
        print(f"{exc.engine} is not installed in {exc.interpreter}; nothing written", file=sys.stderr)
        return False
    _print_summary(report, out_path)
    return True


def _cmd_run(args: argparse.Namespace) -> int:
    if args.repeat < 1:
        print("--repeat must be at least 1", file=sys.stderr)
        return 2
    if not args.all:
        out_path = Path(args.out) if args.out else DEFAULT_RESULTS_DIR / f"{args.engine}.json"
        return 0 if _run_one(args, args.engine, out_path, args.python) else 2

    if not args.venvs_dir:
        print("--all requires --venvs-dir DIR", file=sys.stderr)
        return 2
    if args.out or args.python:
        print("--all writes <results-dir>/<engine>.json and picks interpreters itself; drop --out/--python", file=sys.stderr)
        return 2
    venvs_dir = Path(args.venvs_dir)
    results_dir = Path(args.results_dir)
    plan: list[tuple[str, str | None]] = []
    missing: list[tuple[str, Path]] = []
    unavailable: list[str] = []
    for engine in list_engines():
        spec = ADAPTERS[engine]
        if not spec.requires:
            # Built-ins run in this interpreter, which may still lack the engine.
            if spec.version_fn() == NOT_INSTALLED:
                unavailable.append(engine)
            else:
                plan.append((engine, None))
            continue
        py = venv_python(venvs_dir, engine)
        if py.exists():
            plan.append((engine, str(py)))
        else:
            missing.append((engine, py))
    for engine in unavailable:
        print(
            f"{engine} is not installed in {sys.executable}; built-in engines run in the harness "
            "interpreter, so run from the repository's `uv sync --extra dev --locked` environment",
            file=sys.stderr,
        )
    if missing:
        for engine, py in missing:
            print(f"missing environment for {engine}: {py} not found", file=sys.stderr)
        names = " ".join(f"--engine {engine}" for engine, _py in missing)
        print(
            f"Create them with: email-bench setup-venvs --venvs-dir {venvs_dir} {names}",
            file=sys.stderr,
        )
    if unavailable or missing:
        return 2
    for engine, py in plan:
        if not _run_one(args, engine, results_dir / f"{engine}.json", py):
            return 2
    return 0


def _cmd_setup_venvs(args: argparse.Namespace) -> int:
    venvs_dir = Path(args.venvs_dir)
    engines = args.engine or [name for name in list_engines() if ADAPTERS[name].requires]
    for engine in engines:
        if engine not in ADAPTERS:
            print(f"Unknown engine {engine!r}", file=sys.stderr)
            return 2
        if not ADAPTERS[engine].requires:
            print(f"{engine} runs in the harness interpreter and needs no environment", file=sys.stderr)
            return 2
    uv = shutil.which("uv")
    base: str | None = None
    if not uv and any(not venv_python(venvs_dir, engine).exists() for engine in engines):
        base = shutil.which(f"python{args.python}")
        if base is None:
            if f"{sys.version_info.major}.{sys.version_info.minor}" != args.python:
                print(
                    f"uv is not on PATH and neither is python{args.python}; the current interpreter "
                    f"{sys.executable} is Python {sys.version_info.major}.{sys.version_info.minor}",
                    file=sys.stderr,
                )
                return 2
            base = sys.executable
    constraints_dir = Path(args.constraints_dir) if args.constraints_dir else None
    for engine in engines:
        env_dir = venvs_dir / engine
        py = venv_python(venvs_dir, engine)
        requires = list(ADAPTERS[engine].requires)
        constraint_args: list[str] = []
        if constraints_dir is not None:
            constraints = constraints_dir / f"{engine}.txt"
            if constraints.is_file():
                constraint_args = ["-c", str(constraints)]
            else:
                print(f"{engine}: no {constraints}; installing unconstrained", file=sys.stderr)
        if uv:
            commands: list[list[str]] = []
            if not py.exists():
                commands.append([uv, "venv", "--python", args.python, str(env_dir)])
            commands.append([uv, "pip", "install", "--python", str(py), *constraint_args, *requires])
        else:
            commands = []
            if not py.exists():
                assert base is not None
                commands.append([base, "-m", "venv", str(env_dir)])
            commands.append([str(py), "-m", "pip", "install", *constraint_args, *requires])
        print(f"setting up {engine} in {env_dir}", file=sys.stderr)
        for cmd in commands:
            try:
                subprocess.run(cmd, check=True)
            except (OSError, subprocess.CalledProcessError) as exc:
                print(f"{engine}: {' '.join(cmd)} failed: {exc}", file=sys.stderr)
                return 1
    return 0


def _cmd_rescore(args: argparse.Namespace) -> int:
    results_dir = Path(args.results_dir)
    outputs_dir = Path(args.outputs_dir) if args.outputs_dir else results_dir / "outputs"
    fixtures_dir = Path(args.fixtures_dir)
    differs: list[str] = []
    errors = 0
    seen = 0
    for report_path in sorted(results_dir.glob("*.json")):
        try:
            current = json.loads(report_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"{report_path.name}: unreadable: {exc}", file=sys.stderr)
            errors += 1
            continue
        if not isinstance(current, dict) or "aggregates" not in current or "engine" not in current:
            continue
        seen += 1
        # Each report <name>.json is paired with <outputs-dir>/<name>.json.
        name = report_path.stem
        try:
            new_report = rescore_report(report_path, outputs_dir / report_path.name, fixtures_dir)
        except (OSError, ValueError, KeyError) as exc:
            print(f"{report_path.name}: cannot rescore: {exc}", file=sys.stderr)
            errors += 1
            continue
        new_text = serialize_report(new_report)
        # Raw bytes, not universal newlines, so CRLF corruption counts as drift.
        if new_text == report_path.read_bytes().decode("utf-8"):
            print(f"{name}: unchanged")
            continue
        differs.append(name)
        if args.check:
            print(f"{name}: differs")
        else:
            report_path.write_text(new_text, encoding="utf-8", newline="\n")
            print(f"{name}: rewritten")
    if seen == 0:
        print(f"No reports found in {results_dir}", file=sys.stderr)
        return 2
    if errors:
        return 2
    return 1 if (args.check and differs) else 0


def _cmd_score_file(args: argparse.Namespace) -> int:
    fixtures_dir = Path(args.fixtures_dir)
    _manifest, truths = load_ground_truth(fixtures_dir)
    by_id = {t.id: t for t in truths}
    if args.fixture not in by_id:
        print(f"Unknown fixture {args.fixture!r}. Available: {', '.join(sorted(by_id))}", file=sys.stderr)
        return 2
    truth = by_id[args.fixture]
    text = Path(args.input).read_text(encoding="utf-8")
    if truth.kind == "eml":
        scored = score_eml_fixture(text, truth, thread_mode=args.thread_mode)
    else:
        scored = score_mbox_fixture(text, truth, mode="native")
    print(json.dumps(scored, indent=2, ensure_ascii=False))
    return 0


def _check_render(results_dir: Path, charts_dir: Path, readme: Path | None) -> int:
    """Compare in-memory charts (and README block) against disk as UTF-8 LF bytes; write nothing."""
    try:
        reports = load_results(results_dir)
    except (OSError, ValueError) as exc:
        print(f"{results_dir}: unreadable reports: {exc}", file=sys.stderr)
        return 2
    if not reports:
        print(f"No reports found in {results_dir}", file=sys.stderr)
        return 2
    expected: dict[Path, str] = {charts_dir / name: text for name, text in expected_chart_files(reports).items()}
    if readme is not None:
        try:
            content = readme.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"{readme}: unreadable: {exc}", file=sys.stderr)
            return 2
        updated = update_readme_text(content, render_markdown_tables(reports))
        if updated is None:
            print(f"{readme}: missing SCORECARD markers", file=sys.stderr)
            return 2
        expected[readme] = updated
    problems = 0
    for path, text in expected.items():
        try:
            actual = path.read_bytes()
        except FileNotFoundError:
            print(f"{path}: missing")
            problems += 1
            continue
        except OSError as exc:
            print(f"{path}: unreadable: {exc}", file=sys.stderr)
            return 2
        if actual == text.encode("utf-8"):
            print(f"{path.name}: unchanged")
        else:
            print(f"{path.name}: differs")
            problems += 1
    if charts_dir.is_dir():
        for stale in sorted(set(charts_dir.glob("*.svg")) - set(expected)):
            print(f"{stale.name}: extra (not produced by render)")
            problems += 1
    return 1 if problems else 0


def _cmd_render(args: argparse.Namespace) -> int:
    readme = Path(args.readme) if args.update_readme else None
    if args.check:
        return _check_render(Path(args.results_dir), Path(args.charts_dir), readme)
    _reports, markdown_tables = render_charts_and_tables(
        Path(args.results_dir),
        Path(args.charts_dir),
        readme_path=readme,
    )
    print(markdown_tables, end="")
    return 0


def _cmd_sensitivity(args: argparse.Namespace) -> int:
    """Print the rank-stability analysis of the full-thread reports; write nothing."""
    results_dir = Path(args.results_dir)
    try:
        reports = load_results(results_dir)
    except (OSError, ValueError) as exc:
        print(f"{results_dir}: unreadable reports: {exc}", file=sys.stderr)
        return 2
    if not reports:
        print(f"No reports found in {results_dir}", file=sys.stderr)
        return 2
    try:
        analysis = analyze(reports)
    except (ValueError, KeyError, TypeError) as exc:
        print(f"{results_dir}: cannot analyze rank stability: {exc}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(analysis, indent=2))
    else:
        print("\n".join(stability_markdown_lines(analysis)))
    return 0


def _missing_external_dir(external_dir: Path) -> bool:
    """Print actionable guidance and return True when the external corpus directory is absent.

    The external track is not packaged in the wheel (like results/ and charts/),
    so an installed ``email-bench`` outside a checkout has no default directory.
    """
    if external_dir.is_dir():
        return False
    print(
        f"{external_dir} not found; the external corpus track lives in a repository checkout "
        "(or pass --external-dir DIR)",
        file=sys.stderr,
    )
    return True


def _cmd_external_check(args: argparse.Namespace) -> int:
    from .external import check_external

    external_dir = Path(args.external_dir)
    if _missing_external_dir(external_dir):
        return 2
    problems = check_external(external_dir)
    for problem in problems:
        print(problem)
    if problems:
        print(f"{len(problems)} problem(s) in {external_dir}")
        return 1
    print(f"{external_dir}: provenance, licenses, labels, reports and README are consistent")
    return 0


def _cmd_external_run(args: argparse.Namespace) -> int:
    from .external import BUILTIN_ENGINES, run_external_engine

    if args.repeat < 1:
        print("--repeat must be at least 1", file=sys.stderr)
        return 2
    if _missing_external_dir(Path(args.external_dir)):
        return 2
    plan: list[tuple[str, str | None]] = []
    if args.engine:
        plan = [(args.engine, args.python)]
    elif args.builtins:
        plan = [(engine, None) for engine in BUILTIN_ENGINES]
    else:
        if not args.venvs_dir:
            print("--all requires --venvs-dir DIR", file=sys.stderr)
            return 2
        for engine in list_engines():
            if not ADAPTERS[engine].requires:
                plan.append((engine, None))
                continue
            py = venv_python(Path(args.venvs_dir), engine)
            if not py.exists():
                print(f"missing environment for {engine}: {py} not found", file=sys.stderr)
                return 2
            plan.append((engine, str(py)))
    for engine, py in plan:
        try:
            report = run_external_engine(
                engine,
                external_dir=Path(args.external_dir),
                python_exe=py,
                include_splitter=not args.no_splitter,
                repeat=args.repeat,
            )
        except EngineNotInstalledError as exc:
            print(f"{exc.engine} is not installed in {exc.interpreter}; nothing written", file=sys.stderr)
            return 2
        agg = report["aggregates"]
        print(
            json.dumps(
                {
                    "engine": report["engine"],
                    "engine_version": report["engine_version"],
                    "native_eml": agg["native_eml"],
                    "wrapped_html": agg["wrapped_html"],
                    "native_mbox": agg["native_mbox"],
                },
                indent=2,
            )
        )
    return 0


def _cmd_external_rescore(args: argparse.Namespace) -> int:
    from .external import rescore_external_report

    external_dir = Path(args.external_dir)
    if _missing_external_dir(external_dir):
        return 2
    results_dir = external_dir / "results"
    reports = sorted(results_dir.glob("*.json"))
    if not reports:
        print(f"No reports found in {results_dir}", file=sys.stderr)
        return 2
    differs = 0
    for report_path in reports:
        try:
            new_report = rescore_external_report(report_path, results_dir / "outputs" / report_path.name, external_dir)
        except (OSError, ValueError, KeyError) as exc:
            print(f"{report_path.name}: cannot rescore: {exc}", file=sys.stderr)
            return 2
        text = serialize_report(new_report)
        if text.encode("utf-8") == report_path.read_bytes():
            print(f"{report_path.stem}: unchanged")
            continue
        differs += 1
        if args.check:
            print(f"{report_path.stem}: differs")
        else:
            report_path.write_text(text, encoding="utf-8", newline="\n")
            print(f"{report_path.stem}: rewritten")
    return 1 if (args.check and differs) else 0


def _cmd_external_render(args: argparse.Namespace) -> int:
    from .external import render_external_readme

    external_dir = Path(args.external_dir)
    if _missing_external_dir(external_dir):
        return 2
    readme = external_dir / "README.md"
    try:
        text = render_external_readme(external_dir)
    except (OSError, ValueError, KeyError) as exc:
        print(f"cannot render {readme}: {exc}", file=sys.stderr)
        return 2
    if args.check:
        if readme.is_file() and readme.read_bytes() == text.encode("utf-8"):
            print(f"{readme.name}: unchanged")
            return 0
        print(f"{readme.name}: differs")
        return 1
    readme.write_text(text, encoding="utf-8", newline="\n")
    print(f"{readme}: written")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="email-bench",
        description="Standalone email-to-Markdown and safety benchmark harness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate deterministic corpus fixtures and ground_truth.json.")
    p_gen.add_argument("--out-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_gen.add_argument(
        "--check",
        action="store_true",
        help="Write nothing to --out-dir; exit 1 if any file is missing, extra, or not byte-identical.",
    )
    p_gen.set_defaults(func=_cmd_generate)

    p_run = sub.add_parser("run", help="Run a benchmark engine across all fixtures.")
    which = p_run.add_mutually_exclusive_group(required=True)
    which.add_argument("--engine", choices=list_engines())
    which.add_argument(
        "--all",
        action="store_true",
        help="Run every registered engine; comparators use --venvs-dir DIR/<engine>.",
    )
    p_run.add_argument("--venvs-dir", default=None, help="Directory of per-engine environments (with --all).")
    p_run.add_argument(
        "--results-dir",
        default=str(DEFAULT_RESULTS_DIR),
        help="Report directory for --all (default: results/).",
    )
    p_run.add_argument("--python", default=None, help="Optional isolated Python interpreter for the engine.")
    p_run.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_run.add_argument("--out", default=None, help="Output JSON path (default: results/<engine>.json).")
    p_run.add_argument("--no-splitter", action="store_true", help="Skip mailbox.mbox splitter scoring.")
    p_run.add_argument(
        "--repeat",
        type=int,
        default=DEFAULT_REPEAT,
        help=f"Timed runs per .eml after one warm-up; latency is the median (default {DEFAULT_REPEAT}).",
    )
    p_run.add_argument(
        "--outputs-dir",
        default=None,
        help="Where to save raw outputs for re-scoring (default: outputs/ beside the report).",
    )
    p_run.add_argument("--no-outputs", action="store_true", help="Do not save raw outputs.")
    p_run.set_defaults(func=_cmd_run)

    p_setup = sub.add_parser(
        "setup-venvs",
        help="Create per-engine environments and install their requirements (network).",
    )
    p_setup.add_argument("--venvs-dir", required=True)
    p_setup.add_argument(
        "--engine",
        action="append",
        default=None,
        help="Engine to set up (repeatable; default: every comparator).",
    )
    p_setup.add_argument("--python", default="3.12", help="Python version for new environments (default 3.12).")
    p_setup.add_argument(
        "--constraints-dir",
        default=None,
        help="Install each engine with DIR/<engine>.txt as a pip constraints file when it exists.",
    )
    p_setup.set_defaults(func=_cmd_setup_venvs)

    p_rescore = sub.add_parser("rescore", help="Re-score reports from their saved outputs with the current scorer.")
    p_rescore.add_argument("--results-dir", default=str(DEFAULT_RESULTS_DIR))
    p_rescore.add_argument(
        "--outputs-dir",
        default=None,
        help="Saved outputs directory (default: outputs/ inside --results-dir).",
    )
    p_rescore.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_rescore.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; list engines whose report differs and exit 1 if any do.",
    )
    p_rescore.set_defaults(func=_cmd_rescore)

    p_score = sub.add_parser("score-file", help="Score one converted Markdown file against a fixture.")
    p_score.add_argument("--fixture", required=True, help="Fixture id from ground_truth.json.")
    p_score.add_argument("--input", required=True, help="Path to converted Markdown output.")
    p_score.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_score.add_argument("--thread-mode", default="full", choices=("latest", "full", "none"))
    p_score.set_defaults(func=_cmd_score_file)

    p_render = sub.add_parser("render", help="Render SVG charts and Markdown comparison tables.")
    p_render.add_argument("--results-dir", default=str(DEFAULT_RESULTS_DIR))
    p_render.add_argument("--charts-dir", default=str(DEFAULT_CHARTS_DIR))
    p_render.add_argument("--update-readme", action="store_true", help="Update SCORECARD block in README.md.")
    p_render.add_argument("--readme", default=str(DEFAULT_README_PATH))
    p_render.add_argument(
        "--check",
        action="store_true",
        help="Write nothing; exit 1 if any chart (or, with --update-readme, the README) differs as UTF-8 LF bytes.",
    )
    p_render.set_defaults(func=_cmd_render)

    p_sens = sub.add_parser(
        "sensitivity",
        help="Print how the full-thread ranking changes under other axis weightings (writes nothing).",
    )
    p_sens.add_argument("--results-dir", default=str(DEFAULT_RESULTS_DIR))
    p_sens.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="markdown (default) prints the README section; json prints every count, rank and interval.",
    )
    p_sens.set_defaults(func=_cmd_sensitivity)

    default_external = str(Path(__file__).resolve().parent / "external")
    p_ext = sub.add_parser(
        "external",
        help="Independently authored external corpus track: audit, run, rescore, render.",
    )
    ext_sub = p_ext.add_subparsers(dest="external_command", required=True)
    p_ext_check = ext_sub.add_parser(
        "check",
        help="Offline audit: provenance, licenses, fixture bytes, labels, LF endings, rescore and README (writes nothing).",
    )
    p_ext_check.add_argument("--external-dir", default=default_external)
    p_ext_check.set_defaults(func=_cmd_external_check)
    p_ext_run = ext_sub.add_parser("run", help="Run engines on the external corpus and write results/.")
    ext_which = p_ext_run.add_mutually_exclusive_group(required=True)
    ext_which.add_argument("--engine", choices=list_engines())
    ext_which.add_argument("--builtins", action="store_true", help="Run the four built-in engines in this interpreter.")
    ext_which.add_argument("--all", action="store_true", help="Run every engine; comparators use --venvs-dir DIR/<engine>.")
    p_ext_run.add_argument("--venvs-dir", default=None)
    p_ext_run.add_argument("--python", default=None, help="Optional isolated interpreter for --engine.")
    p_ext_run.add_argument("--external-dir", default=default_external)
    p_ext_run.add_argument("--repeat", type=int, default=DEFAULT_REPEAT)
    p_ext_run.add_argument("--no-splitter", action="store_true", help="Skip mailbox.mbox splitter scoring.")
    p_ext_run.set_defaults(func=_cmd_external_run)
    p_ext_rescore = ext_sub.add_parser("rescore", help="Re-score external reports from their saved outputs.")
    p_ext_rescore.add_argument("--external-dir", default=default_external)
    p_ext_rescore.add_argument("--check", action="store_true", help="Write nothing; exit 1 if any report differs.")
    p_ext_rescore.set_defaults(func=_cmd_external_rescore)
    p_ext_render = ext_sub.add_parser("render", help="Render external/README.md from provenance, labels and reports.")
    p_ext_render.add_argument("--external-dir", default=default_external)
    p_ext_render.add_argument("--check", action="store_true", help="Write nothing; exit 1 if README.md differs.")
    p_ext_render.set_defaults(func=_cmd_external_render)

    add_qa_parser(sub)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
