# Verification

One entry point for local checks and the independent CI suites. This is a thin
stdlib subprocess runner, not a task framework. It never tags, publishes,
updates a marketplace, or edits the Homebrew tap.

## Choose a mode

After `uv sync --extra dev --locked`:

```bash
python scripts/verify.py quick
python scripts/verify.py full
python scripts/verify.py packaging
python scripts/verify.py workflows
```

| Mode | Checks |
| --- | --- |
| `quick` | Core, backend |
| `full` | Core, backend, plugin contracts, pinned plugin schema validator, Agent Skill dry run, Pyright for Linux, macOS and Windows, offline release metadata |
| `packaging` | Build wheel/sdist once, check embedded README metadata and checksums, `twine check --strict`, five isolated installed-package probes |
| `workflows` | `actionlint -color` (requires `shellcheck`), pinned `zizmor==1.30.1`, and `tests/plugin/test_workflow_security.py` |

For a shared-interface or release-preparation change, run `full` **and**
`packaging`. `full` is not an assertion that every possible distribution or
client was tested. MCPB's three-OS matrix, native Docker architectures, docs
links, and fresh GUI-client installation remain separate checks; workflow lint and
security tests run through `workflows` rather than `full`.
Missing a Docker daemon is not a passing container test; record it as unverified.

CI calls the same command definitions rather than copying them into shell:

```bash
python scripts/verify.py full --suite core
python scripts/verify.py full --suite backend
python scripts/verify.py full --suite plugin
python scripts/verify.py full --suite types
```

`--suite` is repeatable and also accepts `metadata`. Core/backend/plugin/types
run as independent CI jobs, so a failure in one cannot hide the result of another. `core` and `backend` each run on Python 3.12, the oldest
supported version, 3.14, which the Homebrew formula uses, and 3.15, the newest
release; the other jobs use 3.12. A local run tests only the Python in the
synced environment. The `test` status is an aggregate that requires those four
jobs plus `packaging` and `email-bench-windows`. The `pst` job is not part of it
(see [Native PST package](#native-pst-package)). CI jobs also run [source-import
provenance](ci-provenance.md) and a synthetic MBOX audit outside `verify.py`.

Individual commands remain listed in [Contributing](../../CONTRIBUTING.md).
Source Python checks use `uv run --locked --no-sync pytest -n auto --dist=worksteal`:
setup is explicit, suites parallelize across available CPU cores via
`pytest-xdist` work stealing so slow modules do not strand idle workers, and
a verification run does not silently refresh the development environment.
When a run includes both pytest and non-pytest checks (`plugin-schema`,
`agent-skills`, the three `pyright-*`
checks, `release-metadata`), the lightweight non-pytest checks run concurrently
alongside pytest while preserving canonical output order.

The `types` suite runs the locked Pyright over `src` once each for Linux, macOS,
and Windows. Pyright otherwise assumes the platform it runs on, so platform-only
calls would pass on one machine and fail on another. It needs Node, and
downloads a copy when none is on `PATH`.

Schema/skill checks need Node/npm and `gh` with skill support (2.90+).
Packaging resolves build/runtime dependencies and pinned `twine==7.0.0`, running
the five isolated profile probes up to four at a time while keeping
deterministic output order; it can require network access for installation. Runtime probes use
synthetic local mail and make no live provider requests.

## Native PST package

`packages/dead-letter-pst` is a separate Rust package, so no `verify.py` mode
covers it. It has its own script, which needs `cargo` (Rust 1.83 or later), `uv`
and `uvx`:

```bash
python scripts/smoke_pst_package.py
python scripts/smoke_pst_package.py --skip-wheel   # Rust tests only
python scripts/smoke_pst_package.py --skip-cargo   # wheel only
```

| Checks | What runs |
| --- | --- |
| `cargo-test` | `cargo test --locked` on the package |
| `wheel-build`, `package-build` | The native wheel with an exact maturin release, and the `dead-letter` wheel of this checkout, both into a temporary directory |
| `wheel-smoke-constraints`, `-venv`, `-install` | Both wheels in a fresh venv outside the checkout, with dependency versions from `uv.lock` |
| `wheel-smoke-native` | The exports, the listing of `Empty.pst`, and `ost_unsupported` for an `.ost` header |
| `wheel-smoke-convert` | `convert_pst()` on `Empty.pst` through its worker process |
| `wheel-smoke-tests` | `tests/core/test_pst*.py`, including the tests that are skipped without the native package; `--no-run-pst-tests` leaves them out |

`--maturin-version` selects another exact release and `--python` another
interpreter. Output and exit codes follow [Machine-readable
results](#machine-readable-results), with the extra status `skipped` for
`--skip-cargo` and `--skip-wheel` (`--no-run-pst-tests` omits the pytest check
entry). After a failed build or install, the checks that depend
on it are `could-not-run`.

A local run tests only its own platform and Python, and uses the crates, maturin
and packages already in the local caches, downloading what is missing. It leaves
the repository's `.venv` alone; Rust build output stays in the ignored
`packages/dead-letter-pst/target/`. A run with a `--skip-*` flag is not a full pass.

In CI, the `pst` job of [`ci.yml`](../../.github/workflows/ci.yml) runs the
script without flags on Linux with Python 3.12 and the Rust toolchain of the
runner image. No CI job builds the wheel on macOS or Windows. The job is not in
`test.needs`, so a failure shows on the pull request but does not fail the `test`
status: the package pulls `outlook-pst` from a pinned Git commit, and the job
stays independent until it has completed a green run on origin. Releases do not
use it.

## Workflow syntax and security

The separate [workflow-lint job](../../.github/workflows/workflow-lint.yml)
runs on every pull request and pushes to `main` / `feat/**`, without path
filters or publication credentials. It uses **actionlint 1.7.12** for Actions
syntax, expressions, action inputs, and embedded shell checks, plus
**zizmor 1.30.1** with its intended CI **regular** persona. These tools
complement the repository-specific workflow tests; they do not replace them.

From the repository root, with actionlint 1.7.12 and ShellCheck installed, run
the three checks through the shared runner:

```bash
python scripts/verify.py workflows
```

The runner checks that both `actionlint` and `shellcheck` are on `PATH` before
executing `actionlint -color` (marking `actionlint` as `could-not-run` if
either is absent, since `actionlint` otherwise skips ShellCheck integration),
then runs pinned `zizmor==1.30.1 --persona=regular` and
`tests/plugin/test_workflow_security.py` even if an earlier check fails.

A local missing tool is **not tested**, not a clean audit.
Zizmor's online checks use `GH_TOKEN` for GitHub metadata; keep it read-only.
An offline/unauthenticated audit is not equivalent to the authenticated CI
check of pinned action refs. Do not use `--no-exit-codes` or SARIF output as
the sole enforcement command: SARIF reporting disables finding-based exits.

CI verifies actionlint's Linux amd64 archive SHA-256 before extraction. The
version and hash are adjacent in the workflow and covered by regression tests;
update them together from the upstream release asset. Zizmor's PyPI version
is exact. Existing action executables remain SHA-pinned; use exact release
version comments rather than moving-major comments that become misleading.

### Credential and cache boundaries

Every checkout explicitly disables credential persistence. Plugin validation
uses the default read token instead of `RELEASE_PAT`. The existing token-presence
check and marketplace checkout still use the release token, but neither leaves
it in Git configuration. The two plugin pushes obtain their step-owned token
through a command-scoped `gh auth git-credential` helper; no global Git auth
setup or token-bearing command argument is needed. Pushes remain non-forced,
and tag, ancestry, version, and PyPI-readiness checks stay in place.

Package release Node setup disables implicit package-manager caching. Package
release uv setup and the reusable container publishing job disable uv caching.
Ordinary development CI can still cache dependencies.

The credential regressions use a synthetic token and only Git's `fill` /
`approve` protocol operations, never a network push. One runs with a fake CLI;
one exercises the actual `gh` when available, using isolated config directories
and checking that no token or credential configuration was persisted. The
actual-CLI test is explicitly skipped on machines without `gh`. Neither test
proves that the real release token has sufficient remote scopes.

### Suppressions

There is **no `zizmor.yml` suppression file**. One inline exception is attached
to `release.yml`'s `build-container` **job-level** `uses` declaration:
`self-repository`. GitHub documents that this existing `./.github/workflows/...`
form resolves from the same commit as the caller, just like the newer `$/`
form. It is not a local step action loaded from mutable workspace files.
Do not copy the exception to step-level local actions.

Every future ignore requires a rule-specific YAML comment with a concrete
reason and review of `test_workflow_security.py`; directory-wide security
exemptions are not the default. Remove the exception when a separately validated
migration adopts the newer syntax. Regular persona filtering is tool policy,
not a repository-owned suppression list or a claim that all risks are absent.

Primary references, reviewed September 19, 2026:
[actionlint release](https://github.com/rhysd/actionlint/releases/tag/v1.7.12),
[zizmor usage and exit codes](https://docs.zizmor.sh/usage/),
[zizmor audits](https://docs.zizmor.sh/audits/),
[GitHub same-commit workflow reuse](https://docs.github.com/en/actions/how-tos/reuse-automations/reuse-workflows),
and [GitHub CLI credential helper](https://github.com/cli/cli/blob/0cf1092493af067646fc5f3db9421c6a6ec9c938/pkg/cmd/auth/gitcredential/helper.go).

## Machine-readable results

The runner sends subprocess logs to stderr and exactly one JSON document to
stdout. Independent checks continue after a failure:

```bash
python scripts/verify.py full > verification.json
```

`schema_version: 1` includes the mode, each check's name/status/command where
available, counts, and `exit_code`. Per-check statuses are `passed`, `failed`,
and `could-not-run`. A missing executable, unsupported `gh skill` command,
or launch error is not reported as a failed test or a pass. A process that
runs and exits nonzero, or exceeds its timeout, is a failure; consult stderr
for network, dependency, or assertion details.

Exit **0** means all selected checks passed; **1** means at least one failed;
**2** means checks could not run but none failed. Invalid CLI usage also exits
2 through argparse. Do not discard the exit code when capturing JSON. An
invalid build/metadata prerequisite blocks installs of that artifact, with
those probes explicitly reported as `could-not-run` rather than passed.

## Packaged-install boundary

The default packaging mode uses a temporary build directory and deletes it
on exit. To test an existing recorded build without rebuilding or changing
its checksum evidence:

```bash
python scripts/verify.py packaging \
  --dist-dir build/package/dist \
  --checksums build/package/SHA256SUMS
```

The release build job creates that pair with `uv build` and
`scripts/package_artifacts.py record`. `verify` rejects tampering, missing or
extra distributions, version/name mismatches, duplicate metadata headers,
non-Markdown descriptions, missing ownership markers, relative links/logos,
and differing wheel/sdist README bodies. It reads archives without extracting
or importing them. Keep `SHA256SUMS` outside the distribution directory.

Each wheel profile gets its own clean venv: core only, `cli`, `mcp`, and
`benchmark`. A further venv installs the sdist as core, checking that it can
build/install independently too.
The installer receives a direct
local artifact URL, not a package name that could resolve to PyPI. Transitive
dependencies may still resolve from package indexes.

Probes run with isolated Python (`-I`) from an empty working directory
outside the repository, with host Python/project path overrides removed.
They verify the imported path is inside that venv and `direct_url.json`
identifies the exact artifact, rejecting editable or index-substituted
installs. Set `TMPDIR` outside the checkout when overriding the system default.

All profiles exercise CLI help and synthetic conversion, entrypoint metadata,
and source preservation. Core (from both wheel and sdist) verifies optional
stacks (including `mcp`, `anyio`, and `yaml`) did not leak in, runs `dead-letter doctor --json`
(with `cli_extras` and `mcp_extras` skipped), checks that launching
`dead-letter-mcp` fails closed on stderr with an install hint, and runs
`convert_mbox(..., resume=True)` twice to verify `_engine_fingerprint()` has no
hidden non-core dependencies. The `mcp` profile runs a bounded MCP stdio
session, conversion, Skills-over-MCP checks, and `doctor --json` (`mcp_extras`
`ok`); the `cli` profile exercises `watchfiles` and verifies `doctor --json`
reports `cli_extras` `ok` and `mcp_extras` `skip` even with `anyio` present;
`benchmark` exercises a tokenizer without remote vocabulary downloads. A stdio
handshake is not a GUI install test.

Core, from both the wheel and the sdist, also converts the synthetic message
with `convert_bytes()` while Python's `socket` entry points (`socket`, `connect`,
`connect_ex`, `sendto`, `create_connection`, `getaddrinfo`) raise. Any call to
them fails the probe, also when conversion handles the error itself.

The README remains hand-written. Its logo and outbound repository links are
absolute so PyPI does not interpret them relative to a project page. The
renderability check runs on **built metadata**, not just README source.

See [Publishing](publishing.md) for artifact handoff, approval, and recovery.
