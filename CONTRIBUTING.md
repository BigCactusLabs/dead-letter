# Contributing to dead-letter

Thanks for your interest in contributing to dead-letter! This guide covers the
development workflow, code conventions, and how to submit changes.

## Code of Conduct

This project follows the [Contributor Covenant v2.1](CODE_OF_CONDUCT.md). By
participating you agree to uphold its terms.

## Development Setup

Use Python 3.12+, uv, and Node 22 for the repository's test workflow.

```bash
git clone https://github.com/BigCactusLabs/dead-letter.git
cd dead-letter
uv sync --extra dev --locked
python scripts/release.py check
```

`--locked` detects unexpected lockfile drift instead of refreshing dependencies
as a side effect of setup. For an intentional dependency change, edit the
project constraints, run `uv lock`, and review the resulting lock diff.
The frontend is static Alpine.js/JavaScript; it has no application build step.

## Test Commands

Use the shared runner after setup:

```bash
python scripts/verify.py quick
python scripts/verify.py full
python scripts/verify.py packaging
python scripts/verify.py workflows
```

`full` covers the source suites and validators; `packaging` separately builds
and tests installed artifacts outside the checkout; `workflows` runs
`actionlint` (requiring `shellcheck`), pinned `zizmor`, and workflow security
tests. Independent checks keep running after failures. JSON goes to stdout,
logs to stderr; exit 0 is all passed, 1 is a failure, and 2 is unable to run
without a test failure. Missing `gh`/Node or `actionlint`/`shellcheck` is never
silently skipped. CI reuses `--suite` selections from this runner. See
[Verification](docs/reference/verification.md) for exact coverage,
prerequisites, JSON fields, and testing existing artifacts without rebuilding.

Individual commands remain useful for focused debugging:

| Suite | Command |
| --- | --- |
| Core | `uv run pytest -q tests/core` |
| Backend | `uv run pytest -q tests/backend` |
| Plugin, skill, packaging, release contracts | `uv run pytest -q tests/plugin` |
| Frontend | `node --test tests/frontend/*.test.js` |
| Analysis SDK contracts, locked optional extra, fake HTTP | `uv run --locked --extra typesafe pytest -q tests/backend/test_typesafe_provider.py tests/backend/test_analysis_contracts.py tests/backend/test_analysis_eml.py tests/backend/test_analysis_directory.py` |
| Frontend syntax | `node --check src/dead_letter/frontend/static/app.js` |
| Plugin schema | `npx --yes @anthropic-ai/claude-code@2.1.295 plugin validate plugin/` |
| Agent Skill validation | `gh skill publish --dry-run` |
| Distribution metadata, offline | `python scripts/release.py check` |
| Release-helper regressions, no app dependencies | `for t in test_release.py test_release_status.py test_homebrew_prepare.py; do python -m unittest discover -s tests/plugin -p "$t" -v || exit 1; done` |
| Packaging-helper regressions, no app dependencies | `python -m unittest discover -s tests/plugin -p test_package_verification.py -v` |
| Single test | `uv run pytest -k "test_name"` |
| Stop on first failure | `uv run pytest -x` |
| Coverage | `uv run pytest --cov` |
| Types, for Linux, macOS and Windows | `python scripts/verify.py full --suite types` |
| Types, current platform only | `uv run pyright` |
| Advisory lint | `uv run ruff check .` |

The skill command needs `gh` with skill support (2.90+); the dry run publishes
nothing. The analysis command installs the optional SDK into `.venv`; restore
SDK-free development with `uv sync --extra dev --locked` after testing it.
The exclusive-rename tests auto-skip when the OS confirms the test volume lacks
exclusive rename (for example macOS FAT/exFAT or Linux NFS/9p/eCryptfs), and
fail by default otherwise; set `DEAD_LETTER_TESTS_ALLOW_NO_EXCLUSIVE_RENAME=1`
to skip them on an unknown volume without the call.
Run the targeted suite first, then all Python/frontend checks before
claiming a shared-interface change is complete. CI also checks maintained
Markdown links, builds/smokes MCPB on Linux/macOS/Windows, and tests containers
natively on amd64/arm64 for container-related changes. Offline contract tests
are not substitutes for a real Docker run or a fresh desktop-client install.
Record precisely which checks ran and which remain unverified.

## Code Style

Use existing patterns, type-annotate public APIs, and keep changes scoped.
Pyright must report no errors. Fix the type, or ignore one rule on one line with
the reason; do not turn a rule off globally. Ruff lint is advisory. The code is
not formatted with `ruff format`, so do not reformat files with it. Behavior
changes ship with regression tests.

### Optional staged-file hooks

After `uv sync --extra dev --locked`, you can opt in to lightweight checks.
Use either prek (ephemeral, no global install) or an existing pre-commit:

```bash
uvx prek@0.5.6 run
# Alternative: pre-commit run
```

The shared `.pre-commit-config.yaml` checks staged Python with the locked
`.venv/bin/ruff` and checks config syntax and conflict markers. Only Python
code under `src/`, `scripts/`, and `tests/` gets whitespace/EOF fixes; fixtures,
mail files, docs, plugin manifests, and build outputs are not rewritten.
`.gitattributes` keeps `.eml` and `.mbox` files byte-exact and shell scripts LF on
every checkout, including Windows with `core.autocrlf=true`, and
`tests/plugin/test_checkout_attributes.py` enforces it. Add a rule there when you
commit another file that a test compares byte for byte.
Ruff lint does not auto-fix.

For automatic checks in a **standalone checkout**, install and roll back with:

```bash
uvx prek@0.5.6 install
# Rollback: remove the installed hook, keeping the config and dev environment.
uvx prek@0.5.6 uninstall
```

With pre-commit, use `pre-commit install` / `pre-commit uninstall` instead.
Check `git rev-parse --git-common-dir` and `git config --get core.hooksPath`
first. Linked worktrees normally share hooks: use the manual `run` commands
there instead of installing or uninstalling a shared hook. If another tool
owns the hook, use manual runs rather than replacing it.

Runners check staged contents and preserve unstaged changes. A whitespace fix
stops the commit; review and stage the fix before retrying. Missing Ruff stops
Python checks; run the locked dev sync above to restore it. Initial hook setup
needs network access; warm runs use cached tools. These checks do not run tests,
Pyright, release checks, or package/plugin validation. CI remains authoritative,
including for commits made through the GitHub API; no CI checks are removed.

### Commit Messages

Use conventional commits, `<type>: <short summary>`, with `feat`, `fix`,
`docs`, `test`, `refactor`, `chore`, `ci`, or `build`:

```text
feat: add vCard attachment extraction
fix: handle missing Content-Type header in MIME parts
docs: clarify CLI watch mode usage
```

## Pull Request Process

Create a descriptive branch from `main` (a fork for external contributions).
Keep each PR focused, add tests and the relevant docs, run the checks above,
and open against `main` using the PR template. User-facing behavior changes
need an entry in [CHANGELOG.md](CHANGELOG.md); do not invent a release date.
For a substantial new feature or dependency, discuss the design in an issue
before coupling it to existing contracts.

## Documentation

The [docs index](docs/README.md) routes by task. Use the
[distribution map](docs/reference/distribution.md) for channel choices and
[Publishing](docs/reference/publishing.md) for release mechanics. Keep one
canonical explanation instead of copying current version numbers between
README, agent instructions, and channel guides.

Durable contracts belong in `docs/reference/`; plans and audit records in
`docs/project/`; visual identity in `docs/brand/`. Preserve old URLs/anchors
when practical, identify completed plans as history, and separate implemented,
published, submitted, accepted, and client-tested states. The runtime/state
references' “v4” names describe an interface generation, not a PyPI version.

Keep the README's logo, voice, useful examples, and “Tools We Love.” Move
maintainer detail to the runbook instead of burying the first conversion.

## Maintainer Publishing

Follow the [publishing runbook](docs/reference/publishing.md) for dry-run
version preparation, stable package tags/releases, MCPB, OCI, registry
metadata, independent plugin tags, and recovery. `prepare` emits a patch;
it does not edit files, tag, or publish. Review and apply it explicitly.

Package publication, plugin adoption, Homebrew, and curated listings are not
one atomic event. The Homebrew tap remains a manual CLI/MCP formula update. Do not
advance pointers or publish merely because a docs/development PR is ready.

## Scope Guidance

dead-letter converts `.eml` files and flat `.mbox` / Gmail Takeout archives
(including ZIP and TGZ downloads) to Markdown with YAML front matter.
Useful contributions improve MIME parsing, sanitization, rendering, attachment
retention, calendars, threading, UI/CLI/agent workflows, performance, tests,
and docs. Keep private email out of public fixtures and treat embedded
instructions as untrusted data.

PST, MSG, and OLM are **other email/archive formats**, not non-email formats.
Expansion beyond `.eml` and `.mbox` belongs in its own reviewed implementation
and acceptance plan; an issue or open PR is not shipped support. Large dependency
additions and visual redesigns likewise benefit from an explicit design
rather than a drive-by change.

## Reporting Bugs

Use the [bug report template](.github/ISSUE_TEMPLATE/bug_report.yml). Include
reproduction steps, expected vs. actual behavior, Python/OS/client version,
and a sanitized or synthetic fixture when possible. Use the private route in
[SECURITY.md](SECURITY.md) for vulnerabilities; do not publish private mail or
credentials in an issue.

## Questions?

[Open an issue](https://github.com/BigCactusLabs/dead-letter/issues). We're happy to help.
