"""CLI entry points for email-to-markdown-bench."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from .charts import render_charts_and_tables
from .corpus import DEFAULT_FIXTURES_DIR, generate_corpus, load_ground_truth
from .runner import DEFAULT_RESULTS_DIR, list_engines, run_engine
from .scorer import score_eml_fixture, score_mbox_fixture

DEFAULT_CHARTS_DIR = Path(__file__).resolve().parent / "charts"
DEFAULT_README_PATH = Path(__file__).resolve().parent / "README.md"


def _cmd_generate(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    truths = generate_corpus(out_dir)
    eml_n = sum(1 for t in truths if t.kind == "eml")
    mbox_n = sum(1 for t in truths if t.kind == "mbox")
    print(f"Generated {eml_n} .eml + {mbox_n} .mbox fixtures in {out_dir}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    fixtures_dir = Path(args.fixtures_dir)
    out_path = Path(args.out) if args.out else DEFAULT_RESULTS_DIR / f"{args.engine}.json"
    report = run_engine(
        args.engine,
        fixtures_dir=fixtures_dir,
        out_path=out_path,
        python_exe=args.python,
        include_splitter=not args.no_splitter,
    )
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
                "safety_score": agg["safety_score"],
                "median_tokens_o200k": agg["median_tokens_o200k"],
                "failed_count": agg["failed_count"],
            },
            indent=2,
        )
    )
    return 0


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


def _cmd_render(args: argparse.Namespace) -> int:
    readme = Path(args.readme) if args.update_readme else None
    _reports, markdown_tables = render_charts_and_tables(
        Path(args.results_dir),
        Path(args.charts_dir),
        readme_path=readme,
    )
    print(markdown_tables, end="")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="email-bench",
        description="Standalone email-to-Markdown and safety benchmark harness.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate deterministic corpus fixtures and ground_truth.json.")
    p_gen.add_argument("--out-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_gen.set_defaults(func=_cmd_generate)

    p_run = sub.add_parser("run", help="Run a benchmark engine across all fixtures.")
    p_run.add_argument("--engine", required=True, choices=list_engines())
    p_run.add_argument("--python", default=None, help="Optional isolated Python interpreter for the engine.")
    p_run.add_argument("--fixtures-dir", default=str(DEFAULT_FIXTURES_DIR))
    p_run.add_argument("--out", default=None, help="Output JSON path (default: results/<engine>.json).")
    p_run.add_argument("--no-splitter", action="store_true", help="Skip mailbox.mbox splitter scoring.")
    p_run.set_defaults(func=_cmd_run)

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
    p_render.set_defaults(func=_cmd_render)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
