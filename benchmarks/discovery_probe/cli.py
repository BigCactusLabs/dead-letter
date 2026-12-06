"""Command line for the discovery probe. Dry-run is the default."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Sequence, TextIO

from . import providers
from .prompts import GROUPS, PROMPTS, SYSTEM_PROMPT, SYSTEM_PROMPT_SHA256, prompts_digest, prompts_for
from .report import build_report, compare_reports, render_markdown, validate_report
from .scorer import score_response

# Rough per-request USD envelope (tokens plus search tool fees). Rerun the
# arithmetic against current price lists before relying on it.
COST_PER_REQUEST = {True: (0.02, 0.06), False: (0.005, 0.02)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m benchmarks.discovery_probe",
        description="Manual, opt-in probe of whether AI assistants recommend dead-letter. "
                    "Without --live nothing touches the network.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="print the plan and exit (default)")
    mode.add_argument("--live", action="store_true", help="call provider APIs (costs money)")
    mode.add_argument("--render", metavar="RESULTS_JSON", type=Path, help="print a Markdown summary")
    mode.add_argument("--compare", nargs=2, metavar=("BEFORE_JSON", "AFTER_JSON"), type=Path,
                      help="print a Markdown before/after comparison")
    parser.add_argument("--engines", default="openai,anthropic",
                        help=f"comma-separated: {', '.join(providers.ENGINES)} (gemini is refused)")
    parser.add_argument("--runs", type=int, default=5, help="runs per prompt per arm (default 5)")
    parser.add_argument("--groups", help=f"comma-separated subset of: {', '.join(GROUPS)}")
    parser.add_argument("--include-no-search-control", action="store_true",
                        help="add a search-off arm for each engine")
    parser.add_argument("--effort", default="medium", help="reasoning effort for openai/anthropic")
    parser.add_argument("--max-output-tokens", type=int, default=4096)
    for engine, spec in providers.SPECS.items():
        parser.add_argument(f"--{engine}-model", default=spec.default_model,
                            help=f"pinned model for {engine} (default {spec.default_model})")
    parser.add_argument("--out", type=Path,
                        help="where to write the JSON report (default: a new file in the system temp dir)")
    return parser


def _configs(args: argparse.Namespace) -> list[providers.ProviderConfig]:
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    if not engines:
        raise ValueError("no engines selected")
    configs = []
    for engine in dict.fromkeys(providers.get_spec(e).engine for e in engines):
        model = getattr(args, f"{engine}_model")
        arms = (True, False) if args.include_no_search_control else (True,)
        for search in arms:
            configs.append(providers.ProviderConfig(
                engine, model, search, args.effort, args.max_output_tokens))
    return configs


def _plan(args: argparse.Namespace, configs, prompts, out: TextIO) -> None:
    per_arm = len(prompts) * args.runs
    low = sum(COST_PER_REQUEST[c.search_enabled][0] for c in configs) * per_arm
    high = sum(COST_PER_REQUEST[c.search_enabled][1] for c in configs) * per_arm
    print("dead-letter discovery probe — DRY RUN (no network calls)", file=out)
    print(f"System prompt SHA-256: {SYSTEM_PROMPT_SHA256}", file=out)
    print(f"System prompt: {SYSTEM_PROMPT}", file=out)
    print("", file=out)
    print(f"Prompt matrix ({len(prompts)} prompts):", file=out)
    for prompt in prompts:
        print(f"  [{prompt.group}] {prompt.id}: {prompt.text}", file=out)
    print("", file=out)
    print("Arms:", file=out)
    for c in configs:
        spec = providers.get_spec(c.engine)
        print(f"  {c.engine} model={c.model} effort={c.effort or 'n/a'} "
              f"search={'on' if c.search_enabled else 'off'} key=${spec.key_env}", file=out)
    print("", file=out)
    print(f"Runs per prompt: {args.runs}", file=out)
    print(f"Requests: {len(configs)} arms x {len(prompts)} prompts x {args.runs} runs = "
          f"{len(configs) * per_arm}", file=out)
    print(f"Estimated cost: ${low:.2f}-${high:.2f} (rough; check current pricing)", file=out)
    print("Run with --live to execute.", file=out)


def _default_out() -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return Path(tempfile.gettempdir()) / f"dead-letter-discovery-probe-{stamp}.json"


def run_live(configs, prompts, runs: int, *, env: Mapping[str, str] | None,
             transport: providers.HttpTransport, err: TextIO,
             now: datetime | None = None) -> dict:
    keys = {c.engine: providers.api_key_for(c.engine, env) for c in configs}
    results = []
    total = len(configs) * len(prompts) * runs
    done = 0
    for config in configs:
        for prompt in prompts:
            for run in range(runs):
                done += 1
                row = {"prompt_id": prompt.id, "group": prompt.group,
                       "expects_discovery": prompt.expects_discovery,
                       "expected_facts": list(prompt.expected_facts),
                       "run_index": run, **config.provenance()}
                try:
                    response = providers.query(config, prompt.text, system_prompt=SYSTEM_PROMPT,
                                               api_key=keys[config.engine], transport=transport)
                except providers.ProviderError as exc:
                    row.update(ok=False, error=str(exc), text=None, search_ran=None,
                               provider_citations=[], provider_retrieved_urls=[],
                               response_model=None, score=None)
                else:
                    row.update(ok=True, error=None, text=response.text, search_ran=response.search_ran,
                               provider_citations=list(response.citations),
                               provider_retrieved_urls=list(response.retrieved_urls),
                               response_model=response.model,
                               score=score_response(response.text, response.citations).to_dict())
                results.append(row)
                print(f"[{done}/{total}] {config.engine} search={'on' if config.search_enabled else 'off'} "
                      f"{prompt.id}#{run} {'ok' if row['ok'] else row['error']}", file=err)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return build_report(timestamp_utc=stamp, system_prompt=SYSTEM_PROMPT,
                        system_prompt_sha256=SYSTEM_PROMPT_SHA256,
                        prompts_sha256=prompts_digest(prompts),
                        prompt_ids=[p.id for p in prompts],
                        engines=[c.provenance() for c in configs], runs_per_prompt=runs,
                        results=results)


def _load(path: Path) -> dict:
    return validate_report(json.loads(path.read_text(encoding="utf-8")))


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: providers.HttpTransport | None = None,
         stdout: TextIO | None = None, stderr: TextIO | None = None) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    args = _parser().parse_args(argv)
    try:
        if args.render:
            out.write(render_markdown(_load(args.render)))
            return 0
        if args.compare:
            out.write(compare_reports(_load(args.compare[0]), _load(args.compare[1]))["markdown"])
            return 0
        if args.runs < 1:
            raise ValueError("--runs must be at least 1")
        groups = tuple(g.strip() for g in args.groups.split(",")) if args.groups else None
        prompts = prompts_for(groups) if groups else PROMPTS
        configs = _configs(args)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=err)
        return 2
    if not args.live:
        _plan(args, configs, prompts, out)
        return 0
    missing = sorted({providers.get_spec(c.engine).key_env for c in configs
                      if not providers.api_key_for(c.engine, env)})
    if missing:
        print(f"error: missing API key environment variable(s): {', '.join(missing)}", file=err)
        return 2
    target = args.out or _default_out()
    report = run_live(configs, prompts, args.runs, env=env,
                      transport=transport or providers.urllib_transport, err=err)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    out.write(render_markdown(report))
    print(f"wrote {target}", file=err)
    return 0
