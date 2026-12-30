# Publishing

The maintainer runbook for package releases, Claude plugin releases, and
channel recovery. For user-facing installation choices, use the
[distribution map](distribution.md).

## Policy

Release preparation is reviewable source work. Tagging, GitHub release
publication, marketplace updates, and Homebrew changes are separate,
intentional maintainer actions. An agent doing development or a docs audit
must not infer permission to perform them.

| Event | Effect |
| --- | --- |
| Push `vX.Y.Z` | Creates a package source tag; does **not** itself publish to PyPI |
| Publish a stable GitHub release for `vX.Y.Z` | Read-only source preflight → build once → packaged-install/README gate → upload those exact bytes to PyPI → install readiness → MCPB and OCI → resolved MCP Registry metadata |
| Push `plugin-vX.Y.Z` | Plugin checks → exact PyPI pin available → marketplace PR/merge → compatibility `release` branch |
| Publish a plugin GitHub release or a prerelease | Package publication jobs are skipped |
| Edit the Homebrew tap | Separate maintainer-owned CLI/MCP formula update |

Only stable `X.Y.Z` package releases are supported by the publication gate.
Do not sneak a prerelease, build suffix, or plugin tag into that channel. Add
a separately reviewed prerelease policy before expanding it. Plugin asset
versions are independent of package versions; see [the model below](#plugin-versioning-model).

PyPI and the MCP Registry use job-scoped OIDC. The existing `release` GitHub
environment remains the PyPI boundary. PR checks never receive publication
credentials. The registry publisher is pinned to a reviewed version and
archive checksum in the workflow; upgrade both together, not `latest`.

Do not enroll the plugin in a community marketplace that tracks `main` HEAD:
plugin assets merge to `main` before their tag. A catalog's automation must
not bypass this repo's release-only contract, so recheck its update policy
before submitting.

## Prepare The Release

Start from a reviewed working branch such as `chore/release-X.Y.Z`. Do not
name it `release/...`: the repository already has a `release` branch, and the
remote rejects `release/...` as a directory/file conflict. Choose the next
package version explicitly; the helper does not choose a version, create tags,
or publish a package. Python 3.12+ is sufficient for the offline commands:

```bash
python scripts/release.py check

VERSION=X.Y.Z # replace with the intended next stable package version
python scripts/release.py prepare "$VERSION" > /tmp/dead-letter-release.patch
git apply --check /tmp/dead-letter-release.patch
# Review the patch before this deliberate source edit:
git apply /tmp/dead-letter-release.patch
uv lock --check
```

`prepare` prints a patch and changes **no files**. `git apply` applies it only
after review. It updates the project and import versions, the editable root
lock record, PyPI/MCPB registry metadata, bundle metadata and exact dependency,
ARD entries, and promotes non-empty `## [Unreleased]` notes in `CHANGELOG.md`
to `## [X.Y.Z] - YYYY-MM-DD` (use `--date YYYY-MM-DD` for an explicit planned
date, or `--no-changelog` to omit the changelog hunk). It fails closed if
`## [Unreleased]` has no entries so release notes are never fabricated from a
version bump. It never changes the plugin: the plugin's `uv.lock` can only
resolve a package that is already on PyPI (see [Plugin Release](#plugin-release)).
Dependency versions and checksums in `uv.lock` are not refreshed by this
operation. Dependency changes require their own reviewed lock update.

`prepare` does not edit MCP tool lists. `mcpb/manifest.json` lists exactly the
tools of the package version the bundle pins, and
`tests/plugin/test_mcpb_bundle.py` (`TOOL_HISTORY` / `shipped_tools_for`)
resolves the shipped tool set from version breakpoints, so routine releases
that do not add or remove MCP tools need no test edit. The release that first
ships a new tool must add it to `mcpb/manifest.json`, move it from
`UNRELEASED_TOOLS` to a new version breakpoint in `TOOL_HISTORY`, and add it
to `PUBLISHED_TOOLS` in `scripts/smoke_mcpb.py`.

The helper rejects version reuse/rollback. Until a later plugin release adopts
the new package, the different exact plugin pin is a warning, not a
package-release failure; record the deferral.

Review the promoted `## [X.Y.Z] - YYYY-MM-DD` entry in `CHANGELOG.md` before
merging; do not fabricate release notes from a version bump. Keep the PyPI
ownership marker in README. The source `server.json` retains a zero MCPB hash
and no OCI entry: those values are **build-time placeholders**, not
publishable metadata.

Run the source and packaged-install checks before merging:

```bash
python scripts/release.py check --tag "v$VERSION"
uv sync --extra dev --locked
python scripts/verify.py full
python scripts/verify.py packaging
```

[Verification](verification.md) defines what each mode covers and its JSON
outcomes. CI also runs the three-OS MCPB smoke, native amd64/arm64 container
checks for container-related paths, the docs link check, and the
`release-check` metadata job; all must pass. None of them is a GUI client
installation test.

Merge the reviewed preparation PR, wait for its checks, and record the exact
main-branch commit to release. Do not replace that recorded SHA with whatever
`main` happens to point at later.

## Packaged-artifact gate

Source tests are necessary but cannot prove that a wheel contains its static
resources or installs without development dependencies. Release jobs therefore
form a strict chain: `preflight` → `build` → `test-package` → `publish`.

`build` creates one wheel and one sdist with `uv build`, validates their embedded
name/version/Markdown README metadata, and records SHA-256 checksums outside
the distribution directory. Both files and `SHA256SUMS` travel together in the
run-scoped `python-package-<commit>` Actions artifact. The release summary
records the checksums even when a downstream job fails. Preserve this evidence
in the completion ledger before the artifact's 30-day retention expires.

`test-package` downloads that artifact and calls `verify.py packaging` with
`--dist-dir` and `--checksums`, which prohibit rebuilding: pinned
`twine check --strict` on the real metadata, then isolated wheel and sdist
installs probed outside the checkout. [Verification](verification.md#packaged-install-boundary)
lists the profiles and what each probe checks.

`publish` has no checkout, dependency setup, or build step. It downloads the
same artifact, verifies its checksums again, then passes only the distribution
directory to the PyPI publisher under the existing environment/OIDC boundary.
It cannot silently build different bytes after the tests.

Use **rerun failed jobs**, retaining the successful build artifact. Do not
rerun a successful build or overwrite its artifact name to recover a downstream
failure. Missing/expired evidence requires an explicit maintainer recovery,
not an untested rebuild labeled as the original package. MCPB and OCI retain
their separate post-PyPI build/smoke contracts; this gate does not claim those
channels directly embed the tested wheel or constitute fresh GUI tests.

## Publish To PyPI

Use `scripts/release.py cut` with the exact 40-character commit SHA from the
merged preparation PR. By default it prints a verified dry-run plan and makes
no local or remote writes; `--publish` executes the tag, push, and GitHub
release creation:

```bash
VERSION=X.Y.Z
RELEASE_SHA=FULL_40_CHARACTER_REVIEWED_MAIN_COMMIT

# Dry-run plan (fetches origin main/--tags, verifies metadata, ancestry, and changelog links):
python scripts/release.py cut "$VERSION" --commit "$RELEASE_SHA"

# Execute tag, push, and GitHub release creation:
python scripts/release.py cut "$VERSION" --commit "$RELEASE_SHA" --publish
```

`cut` reads all synchronized metadata files and `CHANGELOG.md` directly from
`"$RELEASE_SHA"` via `git show` (so local working-tree state cannot leak into
the release), verifies `origin` fetch/push URLs and `origin/main` ancestry,
rejects existing local or remote tags, extracts the dated
`## [X.Y.Z] - YYYY-MM-DD` changelog section without drafting new prose,
rewrites its repo-relative links (`](docs/...)`, `](README.md)`, `](plugin/...)`)
to absolute `https://github.com/BigCactusLabs/dead-letter/blob/vX.Y.Z/...` URLs
after confirming each target exists in `"$RELEASE_SHA"`, writes the notes to a
temporary file outside the repository, creates and pushes the annotated
`vX.Y.Z` tag, and publishes the GitHub release titled `dead-letter X.Y.Z` with
`--verify-tag --latest`.

To inspect or regenerate the rewritten release notes standalone (for example,
to recover if `gh release create` failed after `vX.Y.Z` was already pushed):

```bash
python scripts/release.py release-notes "$VERSION" --commit "$RELEASE_SHA" \
  --output /absolute/path/outside-the-repo/release-notes.md
```

`--output` refuses any path inside the repository checkout.

Do not reuse or move an existing release tag. The workflow checks the tag
namespace, every version relationship, dated changelog, tag-to-commit
identity, main ancestry, source tests, and the packaged-artifact gate **before**
PyPI publication. Publishing a GitHub release does not mean every downstream
channel has succeeded: inspect the workflow's channel summary and individual
job steps. `python scripts/release.py status --version X.Y.Z` is the read-only
way to check every channel after a release; PyPI is only reported verified when
the run's original `SHA256SUMS` is supplied with `--checksums`. See
[Reconcile what actually shipped](#reconcile-what-actually-shipped).

The package upload includes PyPI attestations. Confirm the intended sdist and
wheel are available, then exercise the published version with synthetic mail.
A successful upload can precede availability on the simple index used by
installers. The separate, read-only `pypi-ready` job uses the same bounded
helper as plugin publication, checking the JSON API, unyanked distribution
availability, and simple index before MCPB, container, or registry work starts:

```bash
python scripts/release.py wait-pypi "$VERSION"
```

If `publish` succeeds but `pypi-ready` fails, rerun **failed jobs**. The
readiness retry does not re-upload the successful package. The readiness gate
also protects the container's comparison against the exact PyPI tool schemas;
it must not be removed just because a local container build needs no PyPI
release. Avoid duplicating readiness checks in separate shell loops.

The separate `client-installs` workflow is not part of the release gate. Its
`published-launcher` (each OS) and `cline-registration` jobs launch the latest
*public* PyPI package and compare its tools against `PUBLISHED_TOOLS`. They run
on `workflow_dispatch` and on PRs and `main` pushes that touch client-install,
submission, or discovery files, including `server.json`, so every release
preparation PR triggers them. When a release adds or changes MCP tools, they
fail on that PR and on `main` until the version reaches PyPI; after
`wait-pypi` succeeds, rerun their failed jobs on the release commit. Their uv
caches are keyed on the OS and `server.json`, so the first passing run after a
release starts cold.

Use a maintainer-authorized CLI/session for the release event. A release
created by another workflow's default `GITHUB_TOKEN` generally does not start
a new release-triggered workflow; do not add an unattended tag/release bot
without designing its authorization and event chain.

## MCP Registry Publish (Automatic)

The registry job waits for successful PyPI readiness, MCPB, and OCI jobs. It
stamps the bundle's actual SHA-256 and URL, sets the PyPI launcher's
`--exclude-newer` from the maximum artifact `upload_time_iso_8601` in that
version's PyPI JSON (the first whole UTC minute strictly after the last upload,
formatted as `YYYY-MM-DDTHH:MM:00Z`),
and adds the tested OCI index digest. It archives
`dead-letter-server-X.Y.Z.json` plus its checksum, then publishes
using GitHub OIDC. The archived manifest is the exact input to the publisher,
not proof that registry publication succeeded; verify the registry's exact version.

The committed `server.json` is a source template: `prepare` leaves its
`--exclude-newer` value alone, and the release workflow overwrites it along
with the bundle hash. **Never manually publish it with a zero bundle hash or
invent an OCI digest.** Older releases such as `0.3.1` have no archived
resolved manifest.

For a registry-only recovery, prefer rerunning the failed registry job with
its successful upstream outputs. For a maintainer-authorized manual recovery,
download the matching archived manifest and sidecar into an isolated working
directory, verify the checksum, inspect the package version, bundle URL/hash,
and OCI digest against the successful run, and use that file as `server.json`
with the workflow's pinned/checksummed publisher. Do not overwrite an existing
registry version to hide a mismatch. For older releases without an archive,
recover the exact original artifact/digest evidence from the successful jobs;
absence of that evidence is not permission to reconstruct guessed metadata.

Ownership depends on the README/PyPI MCP marker and repository identity. The
initial publication was `0.2.4`; do not treat pre-marker releases as
backfillable simply because today's template is valid. Aggregators and
curated directories can lag or require separate review.

## MCPB Bundle (Automatic)

The source lives in `mcpb/`; `scripts/build_mcpb.py` validates matching versions
and packages the exact published Python dependency. `scripts/smoke_mcpb.py`
checks a real stdio session before upload; the live tool list must equal the
bundle manifest's. CI's `--local-source` bundles are local test artifacts, not
release downloads; their runtime may expose unreleased tools beyond the
manifest, which the smoke reports but does not fail.

The release attaches the `.mcpb` and `.sha256` sidecar. On retry, a published
bundle is downloaded and smoke-tested again instead of rebuilt: a published
sidecar must match it, and a missing sidecar is regenerated from the published
bundle. Asset upload (`release.py upload-assets`) compares existing bytes
first: identical assets are reused; different bytes fail closed. Never repair
a published registry hash with `--clobber`.

A CLI smoke test is distinct from opening the extension in a named Claude
Desktop version on macOS/Windows. Record fresh install, restart/update,
five-tool discovery, conversion, and source preservation separately. First
launch can download Python/dependencies; an exact direct dependency pin alone
does not freeze every transitive dependency.

## Container Image (Automatic)

The optional reusable [container workflow](../../.github/workflows/container.yml)
tests native Linux amd64/arm64, publishes a run-specific candidate, verifies
both platform child digests and PyPI tool-schema parity, proves anonymous
pull access, and only then promotes the tested index digest to `X.Y.Z`.
There is no `latest` alias. The registry advertises that digest, not a mutable
candidate name. See [Containers](containers.md) for mount safety, provenance,
platform tests, and Docker Catalog submission requirements.

The GHCR package has been public since `0.3.1`; the workflow still verifies
anonymous access on each release. GHCR publication is not Docker Catalog
acceptance.

Rebuilding can change attestation/index digests even with unchanged source.
Rerun failed jobs, not successful publication jobs. Never overwrite a different
existing version digest to make a retry pass.

## PyPI propagation lag

`build-mcpb` (through `uv lock` in `build_mcpb.py`) and the container
`publish` job (through `--compare-pypi` in `smoke_container.py`) resolve
`dead-letter[mcp]==X.Y.Z` from PyPI. Both can encounter transient
`"no version of dead-letter[mcp]==X.Y.Z"` CDN propagation lag right after
`pypi-ready` passes (observed on 0.4.0, 0.4.5, 0.4.8, and 0.4.13). Both
scripts now retry bounded transient PyPI resolution lag automatically (never
retrying `--local-source` builds, syntax errors, or post-MCP schema/tool
mismatches); `release.py wait-pypi --check-uv` also lets local checks verify
uncached `uv` resolution. If lag outlasts the built-in retries, nothing is
uploaded or promoted and `publish-mcp` waits for both — wait a few minutes,
then rerun **failed jobs** without rebuilding.

## Update The Homebrew Tap

The Homebrew formula in `BigCactusLabs/homebrew-tap` ships the CLI and MCP
server (`depends_on arch: :arm64` and `depends_on macos: :sequoia`). Package
publication in this repository still does not push cross-repo credentials to the
tap; instead, `BigCactusLabs/homebrew-tap` automates formula and bottle updates
using its own `GITHUB_TOKEN`:

1. **`bump-dead-letter.yml`** (every 6 hours at `:00`, plus `workflow_dispatch`
   and `repository_dispatch`): checks PyPI for a newer stable `dead-letter`
   wheel with a published non-draft `vX.Y.Z` GitHub Release (and fails closed if
   `dead-letter-X.Y.Z` already exists without an open bump PR), resolves exact
   `dead-letter[mcp]` (for `0.6.0+`; bare `dead-letter` for `0.4.7`–`0.5.x`)
   wheels targeting `macosx_15_0_arm64` via `scripts/bump_dead_letter.py`
   (isolated `pip download --only-binary=:all:`, no 24-hour Homebrew resolver
   wait, rejecting unrelated optional `cli`/`benchmark`/dev packages — update
   `scripts/bump_dead_letter.py` in the tap repository before releasing `0.6.0`
   so it resolves the `[mcp]` extra),
   builds and embeds the `arm64_sequoia` `bottle do` block (`brew install
   --build-bottle`, `brew bottle --json --no-rebuild`, `brew bottle --merge
   --write --no-commit --no-all-checks`), verifies style, strict audit, clean
   bottle pours, native extensions, synthetic `.eml` conversion, and
   `dead-letter-mcp` stdio on both `macos-15` and `macos-26`, pushes the branch,
   publishes release `dead-letter-X.Y.Z` with `SHA256SUMS` targeting that
   commit SHA (verifying anonymous HTTPS download + SHA-256), and opens **one**
   already-bottled PR so `main` never sits unbottled between two PRs.
2. **`bottle-dead-letter.yml`** (on `push` to `main`, every 6 hours at `:30`,
   `pull_request`, or `workflow_dispatch`): safety-net path for manual
   unbottled PRs and runner-capacity timeouts. It skips `push` and scheduled
   runs whenever `Formula/dead-letter.rb` already has an `arm64_sequoia:`
   bottle entry (or an open `chore/bottle-dead-letter-*` PR), and otherwise
   builds and pour-verifies the `arm64_sequoia` bottle on `macos-15` and
   `macos-26`, publishes `dead-letter-X.Y.Z` (or `dead-letter-X.Y.Z-rebuild.R`
   if a prior bottle block such as an interim OS-specific bottle is already
   present) with `SHA256SUMS`, verifies anonymous HTTPS download + SHA-256, and
   opens the bottle PR. `cancel-in-progress` applies only to `pull_request`
   runs so `main` builds and publishes are never cancelled by retries.

All tap PRs remain maintainer-reviewed and manually merged. When preparing or
verifying manually on a local Apple-silicon Mac, use the helpers below.

In a local checkout of `BigCactusLabs/homebrew-tap` (installed as `BigCactusLabs/tap`),
update `Formula/dead-letter.rb` to the exact released pure-Python wheel URL and
SHA-256 from PyPI (`dead_letter-X.Y.Z-py3-none-any.whl`, matching the original
build checksums; `release.py status` continues to recognize historical `.tar.gz`
sdist formulas). Review its dependency resources; do not accidentally add the
optional `watchfiles` extra or unrelated development packages. MCP and its
dependency subtree (`dead-letter[mcp]` from `0.6.0` on) must remain included,
and `dead-letter-mcp` must be retained
(the formula's `test do` block asserts that entrypoint exists and reads
`doctor --json` without requiring exit 0; `doctor` through 0.5.0 could report
optional UI and inbox checks as errors, while later versions report a missing
`cli` extra as `skip` and `mcp_extras` as `ok`).
Releases before 0.6.0 also install a `dead-letter-ui` entrypoint, which the
formula removes with `rm bin/"dead-letter-ui"`. Releases 0.6.0 and later no
longer ship it, so `homebrew-prepare` drops that line, which would fail the
install, and keeps `refute_path_exists bin/"dead-letter-ui"` in `test do`.

`scripts/release.py homebrew-prepare` can also generate the formula change
locally and open a draft tap PR when original build checksums are available. It
never merges: a maintainer still reviews the generated diff, runs the manual
`brew` install and test steps below, and records the tap commit in the release
checklist.

### Prepare a Homebrew update

The tap remains **manual and Apple-silicon-specific** (`depends_on arch: :arm64`
and `depends_on macos: :sequoia`). Preparation is
not publication. Existing Python, architecture, installer, and test logic must
survive resource regeneration. A valid new release and original build checksums
are prerequisites; this helper does not backfill evidence for historical builds.

#### 1. Inspect the plan, with no local or remote writes

```bash
VERSION=X.Y.Z
EVIDENCE=/absolute/path/to/original-build/SHA256SUMS
python scripts/release.py homebrew-prepare \
  --version "$VERSION" --checksums "$EVIDENCE"
```

The plan uses PyPI's exact released wheel URL/hash only after cross-checking the
complete published wheel/sdist pair against the original build. It prints argv
arrays for `brew bump-formula-pr --write-only --no-audit --python-package-name=<pkg>`
and the `brew update-python-resources --package-name=<pkg>` fallback, where
`<pkg>` is `dead-letter[mcp]` for `0.6.0+` and `dead-letter` for `<0.6.0`.
It never passes `--commit`, `--python-extra-packages` / other optional extras,
or an ignore-errors option to Homebrew.
`--no-audit` is needed because Homebrew 7 audits the intermediate formula, whose
sdist resources can fail audit before the helper swaps
in wheels (observed with Homebrew 7.0.7 on September 30, 2026). The final
formula goes through `brew style`, `brew audit --strict`, and the native install
checklist.
When the formula has a `pyyaml` resource (pulled in via `dead-letter[mcp]` /
`mcp[skills]` for `0.6.0` and later, or core before `0.6.0`), the helper adds
`depends_on "libyaml"` because Homebrew's `ResourceRequiresDependencies` style
cop requires it, even though the PyYAML wheel bundles libyaml.

Homebrew's Python resource resolver excludes PyPI uploads from the last
24 hours (`--uploaded-prior-to=P1D`). The plan remains available during this
delay and includes `homebrew_earliest_prepare_utc`, calculated from the
target wheel's PyPI upload timestamp and shown in UTC. Missing or invalid upload
timestamps stop the helper because it cannot establish that time.

#### 2. Generate the formula diff on a native Apple-silicon Mac

Use the installed tap checkout and a dedicated, clean local preparation branch.
No staged, unstaged, or untracked work may be present. The tap's declared Python
must already be installed; preparation checks its native architecture/version.
Wait until the plan's earliest preparation time before running `--write`.
An earlier attempt stops before running subprocesses or changing the tap and
reports the exact UTC retry time. The resource-updater fallback uses the same
Homebrew resolver, so it does not avoid this delay. Passing the age check does
not guarantee that dependency resolution will succeed.

```bash
TAP=$(brew --repo BigCactusLabs/tap)
git -C "$TAP" switch -c "prepare/dead-letter-$VERSION"
REVIEW=/absolute/path/outside-the-tap/new-review-directory
python scripts/release.py homebrew-prepare \
  --version "$VERSION" --checksums "$EVIDENCE" \
  --tap "$TAP" --output-dir "$REVIEW" --write
```

`--write` refuses main, another repository, an unexpected installed tap path,
same-version rewrites, rollbacks, symlinked formulas, and reused review directories.
It asks Homebrew to regenerate resources (`--python-package-name=dead-letter[mcp]`
for `0.6.0` and later, where MCP lives in the optional `[mcp]` extra;
`dead-letter` for `0.4.7`–`0.5.x`). When the bump leaves the resource
blocks unchanged, it invokes the dedicated resource updater explicitly.
Preparation removes the old `rm bin/"dead-letter-mcp"` line. It keeps
`rm bin/"dead-letter-ui"` for versions before 0.6.0 and removes that line for
0.6.0 and later, where the entrypoint no longer exists;
`refute_path_exists bin/"dead-letter-ui"` stays in `test do` either way.
Evidence checks allow MCP removal for versions before 0.4.7, reject it for
0.4.7 and later, require `mcp`, `anyio`, and `pyyaml` resources for 0.6.0 and later, and
reject unrelated optional resources such as FastAPI and watchfiles. `uvicorn`
is installed through MCP; its `standard` extra remains optional. The locked MCP
graph uses `httpx2`, not `httpx`.

Homebrew emits source archives, but the tap deliberately uses wheels,
including native binaries; switching to sdists would change its build and
toolchain requirements. The helper therefore downloads wheels for
**Homebrew's resolved exact versions** with the declared Homebrew Python's
isolated `pip download --only-binary=:all: --no-deps --platform macosx_15_0_arm64 --python-version <py> --implementation cp`,
checks each against its PyPI URL and hash, and validates its platform tag
against the tap's macOS floor (default `sequoia`, macOS 15), so preparing on a
newer macOS cannot break Sequoia users or `macos-15` bottle builds. No
dependency sdist build hooks run. A missing compatible wheel stops preparation
rather than adding Rust/build requirements or keeping stale resources. Any
prior-version `bottle do ... end` block is stripped so stale bottle checksums
do not carry forward.

A successful run changes only `Formula/dead-letter.rb` and writes three review
files outside the tap: `formula.patch`, `preparation.json` (base commit and
patch/formula SHA-256), and `pr-body.md`. `brew style` runs; installation,
conversion, and `brew test` are **not** claimed. On failure the helper restores
the formula only when it still matches this invocation's recorded output,
including output a Homebrew command wrote before exiting nonzero; unrelated or
concurrent edits are left for inspection. Inspect the tap and any partial
review packet before rerunning. A failed public `brew` command reports its
last nonempty stderr line, with known credentials and common token patterns
redacted, control characters removed, and length limited; with empty stderr
it says to inspect locally. Output from other commands and authenticated
operations stays hidden.

#### 3. Review, then explicitly open a draft PR

Read the diff and checklist. The separate remote-write phase requires the exact
patch hash from the packet and refuses edits made after preparation:

```bash
python scripts/release.py homebrew-prepare \
  --version "$VERSION" --checksums "$EVIDENCE" \
  --tap "$TAP" --output-dir "$REVIEW" \
  --open-pr --reviewed-diff-sha256 REVIEWED_PATCH_SHA256
```

This phase commits the reviewed formula, pushes the preparation branch without
force, and opens a **draft** PR against `BigCactusLabs/homebrew-tap` `main`. It uses
normal Git/GitHub CLI authorization only in this explicit phase. No auto-merge,
release/tag command, or tap-main update is used. If commit/push/PR creation fails
partway, inspect which write succeeded; do not blindly rerun or reset history.

The PR checklist leaves native source installation, `brew test`, synthetic email
conversion/source preservation, MCP `initialize`/`tools/list`, and
absence of the `dead-letter-ui` entrypoint unchecked.
Merge remains a maintainer action. Status reports a different valid tap version
as deferred until its main-branch formula adopts the requested package.

### Manual install and test

On a native Apple-silicon Mac, run the acceptance checklist through
`homebrew-verify`:

```bash
python scripts/release.py homebrew-verify --version "$VERSION" --markdown
```

`homebrew-verify` runs `brew fetch --build-from-source`, `brew style`,
`brew audit --strict`, `brew install` (or `brew reinstall` automatically when
already installed), `brew test`, `brew linkage --test`, `dead-letter doctor --json`
(verifying exit `0` plus `core_dependencies` and `mcp_extras` `ok` for `0.6.0+`,
and accepting legacy nonzero exit for `<0.6.0`), confirms `dead-letter-ui` is absent, verifies
`dead-letter-mcp` responds to MCP `initialize` and `tools/list` with the
published tools, and converts a synthetic `.eml` fixture while asserting
source preservation. `--markdown` emits a checked checklist ready to paste
into the tap PR (use `--skip-install` to re-verify an already-installed formula
without rebuilding). Record the tap commit and version in the release
checklist. A successful Python release does not update the tap.

### Optional arm64 bottle publication (two-PR manual flow)

Once the source formula PR is merged to `BigCactusLabs/homebrew-tap` `main`, an
`arm64_sequoia` bottle can be built on a clean `macos-15` runner (Homebrew
automatically pours an `arm64_sequoia` bottle on macOS 15, 26, and 27),
uploaded to a public GitHub Release on `BigCactusLabs/homebrew-tap`
(`dead-letter-X.Y.Z`, or `dead-letter-X.Y.Z_N` for formula revision `N`, or
`dead-letter-X.Y.Z[-rebuild.R]` with `rebuild R` for a same-version bottle fix —
never overwriting published assets). Upload the `brew bottle` output file
(`local_filename`, double-hyphen `dead-letter--...`) under the JSON's
single-hyphen `filename` (`dead-letter-...`), verify anonymous download and
SHA-256, and add the `bottle do ... end` block via a second reviewed PR.
`release.py status` statically parses any `bottle do ... end` block and verifies
its GitHub Release tag, asset URL/size, and SHA-256 bytes against the formula,
reporting missing or mismatched bottles as `conflicting`. (Immutability of the
tap release is enforced at publication time, not by `status`.)

## Plugin Release

The normal plugin release adopts an already-published exact package version.
A plugin-only instruction/command update can keep the prior exact package
pin. Both cases require a new plugin asset version and reviewed main commit.

Adopt a package in a PR after it is on PyPI. `prepare-plugin` prints a patch
for the plugin version and the exact `plugin/pyproject.toml` dependency
(`dead-letter[mcp]==X.Y.Z` for `0.6.0` and later; `dead-letter==X.Y.Z` for
historical `<0.6.0` pins). From plugin `0.5.1` onward, `plugin/.mcp.json` runs
the shipped lock through `uv run --frozen --isolated --project ${CLAUDE_PLUGIN_ROOT} dead-letter-mcp`
with `DEAD_LETTER_MCP_DISABLE_SKILLS=1` and no `UV_PROJECT_ENVIRONMENT`
(Claude Desktop's `PluginMcpHostConfig` rejects `UV_PROJECT_ENVIRONMENT` as a
reserved variable name, which broke `0.4.16`–`0.5.0` in Cowork). Then regenerate
the lock with `--upgrade` to select a fresh transitive set, which needs network
access, and smoke-test that set:

```bash
python scripts/release.py wait-pypi "$PACKAGE_VERSION"
python scripts/release.py prepare-plugin "$PLUGIN_VERSION" --pin "$PACKAGE_VERSION" > /tmp/plugin.patch
git apply /tmp/plugin.patch
uv lock --upgrade --directory plugin
python3 scripts/smoke_plugin_launcher.py
python scripts/release.py check
```

`check` fails until `plugin/uv.lock` locks the same PyPI version as the
project, the launcher uses the exact frozen `--isolated` form, and `env` sets
only `DEAD_LETTER_MCP_DISABLE_SKILLS=1`. For a plugin-only
release, run `prepare-plugin` with the current pin, then relock with `--upgrade`
and smoke-test the selected dependencies as above.

```bash
PLUGIN_VERSION=A.B.C
PLUGIN_SHA=FULL_40_CHARACTER_REVIEWED_MAIN_COMMIT

# Dry-run plan (verifies plugin metadata, lock pin, origin/main ancestry, and absent tag):
python scripts/release.py cut-plugin "$PLUGIN_VERSION" --commit "$PLUGIN_SHA"

# Verify PyPI readiness for the pinned package, then tag and push plugin-vA.B.C:
python scripts/release.py cut-plugin "$PLUGIN_VERSION" --commit "$PLUGIN_SHA" --publish
```

`cut-plugin` reads all plugin metadata directly from `"$PLUGIN_SHA"` via
`git show`, checks `origin/main` ancestry and tag absence, and on `--publish`
runs `wait-pypi` against the commit's exact `plugin/pyproject.toml` pin before
creating and pushing the annotated `plugin-vA.B.C` tag.

The workflow serializes pointer changes, validates the tag and peeled commit,
and rejects a commit behind the compatibility `release` branch **before**
editing the marketplace. It checks the exact package pin on both PyPI JSON
and simple indexes, then updates marketplace `version`, `source.ref`, and
`source.sha` together through a PR. Finally it fast-forwards `release` without
force. Annotated tags use their commit SHA, not a tag-object SHA.

Do not queue a burst of plugin tags: GitHub concurrency is not a durable FIFO
queue. Wait for each pointer update and record the result. A concurrent manual
branch update can still cause the final non-forced push to stop safely.

`RELEASE_PAT` must be configured on dead-letter with access to both repositories:
Contents read/write and Workflows write for dead-letter; Contents and Pull
requests read/write for `bigcactuslabs-plugins`. Keep the existing repository
approval/protection model. Do not print, commit, or replace credentials as a
release shortcut. A future GitHub App migration is separate work.

After the marketplace update, use [the plugin update instructions](../../plugin/README.md)
and [manual tests](../../plugin/TESTING.md) in **both** Claude Code and Cowork.
They retain separate installed copies. Matching source/pins does not prove
matching client caches or successful runtime resolution.

### Claude directory listing

The Claude directory (claude.ai/directory/manage) tracks the `release`
branch, plugin path `plugin`. Each `plugin-vX.Y.Z` that moves `release`
becomes a new directory version, and every version is held for a human
reviewer because the server launches a registry package. The README and
`plugin.json` on `release` are what the listing shows, so listing copy ships
only with a plugin release.

- **The directory does not gate plugin tags (maintainer decision,
  2026-11-18).** A re-check on 2026-11-18 refused 0.4.13 (`fb8f48a`): local
  MCP servers, and files other than Markdown, text, JSON, YAML, and common
  images, are accepted only from Verified organizations, and this
  organization is not one. No application path for Verified status is
  documented; see
  [anthropics/claude-plugins-official#7024](https://github.com/anthropics/claude-plugins-official/issues/7024).
  The submission stays open and unlisted. The earlier rule to wait for the
  review before the next plugin tag no longer applies.
- The same re-check also asked for `--locked` before the script name in
  the `uv run` launcher. The scanner's locked-launch grammar is otherwise
  unpublished; the local stdio smoke says nothing about it.
- Re-run **Validate** in the portal on the exact `release` commit before
  submitting; results are per commit.
- If a version ever reaches a human reviewer, do not move `release` while
  it is there. The tracked branch cannot change during review, and a pushed
  version can queue behind the held one.
- An approved version is not live until someone clicks **Publish**.
- The directory policy requires telling Anthropic about material changes
  after listing: tool or capability descriptions, data practices, or
  connected endpoints. A new package pin can count. Batch pin bumps instead
  of shipping one plugin release per package patch.
- For a stalled review, use **Get help** or **Contact Anthropic** in the
  portal before emailing directory@anthropic.com.

The `bigcactuslabs-plugins` marketplace above is separate from the directory.
Anthropic's `claude-plugins-official` marketplace takes no portal
submissions.

## Plugin Versioning Model

| Field | Meaning | Relationship |
| --- | --- | --- |
| `pyproject.toml` / `vX.Y.Z` | Python package release | All package, MCPB, and ARD sync points match |
| `plugin/.claude-plugin/plugin.json` / `plugin-vA.B.C` | Plugin assets and instructions | Independent, increasing sequence |
| `plugin/.mcp.json` | Frozen `--isolated` launcher for the shipped lock with MCP skills disabled | Exact command/args/env checked (`--frozen --isolated`, `DEAD_LETTER_MCP_DISABLE_SKILLS=1`, no `UV_PROJECT_ENVIRONMENT`); no package pin in the launcher |
| `plugin/pyproject.toml`, `plugin/uv.lock` | Exact published package pin and locked runtime | Same exact pin; may deliberately lag; relock with `uv lock --upgrade --directory plugin` |
| Marketplace `version`, `source.ref`, `source.sha` | What plugin clients resolve | Same plugin release and peeled commit |
| Community catalog source SHA | Third-party accepted snapshot | Separate review and update policy |

Do not solve version drift by forcing these independent concepts to be equal.
Do not leave a plugin pin floating. Document adoption or deferral at release.

## Release completion and recovery

Keep one ledger in the release notes/issue, not duplicate version claims in
several docs:

| Check | Record |
| --- | --- |
| Source | Package tag, exact commit, CI run, dated changelog |
| Python build | Wheel/sdist filenames and SHA-256, build artifact/run, packaged-install and README outcomes |
| PyPI | Version, sdist/wheel availability on both indexes, attestation, fixture result |
| MCPB | Asset/checksum, stdio smoke; GUI client/OS results separately |
| OCI | Index digest, both platforms, anonymous pull, provenance |
| Registry | Resolved manifest checksum and actual published version |
| Plugin | Asset tag/commit, exact package pin, marketplace PR; or explicit deferral |
| Homebrew | Formula version, tap commit, test result; or explicit deferral |
| Discovery | Hosted ARD catalog updated in the site repository ([Agent Discovery](agent-discovery.md#the-ard-catalog)); submission/listing URL and status, tested client/version; no inferred acceptance |

For partial failure, first identify the last successful external write. A red
job is not proof that nothing was published. Retry a failed downstream job
with the existing artifacts; do not rerun PyPI blindly, move tags, rewrite
checksums, or replace OCI digests. If the marketplace merged but the final
branch push failed, inspect both pointers and ancestry before retrying. A
new forward plugin version can select an older known-good exact package pin;
that is preferable to silently rewinding release history. Missing evidence or
conflicting published bytes calls for an explicit maintainer recovery/new
release, not automatic deletion.

## Reconcile what actually shipped

The `status` and `homebrew-prepare` helpers operate on an explicitly selected
stable package version, not the checkout's current version. They never select a
new version, create a package/plugin tag, publish a package, or merge a PR. Run
them from the reviewed source checkout.

```bash
python scripts/release.py status --version X.Y.Z
python scripts/release.py status --version X.Y.Z --from-run --markdown
python scripts/release.py status --version X.Y.Z --json \
  --checksums /absolute/path/to/original-build/SHA256SUMS \
  --oci-digest sha256:REPLACE_WITH_RECORDED_64_CHARACTER_INDEX_DIGEST
```

`--checksums` is the original wheel/sdist manifest produced by the build-once
release gate, recovered from its Actions artifact or retained release ledger.
It must contain the target version's wheel and sdist with their original SHA-256
values. **Do not regenerate it from the current checkout or from PyPI**: comparing
PyPI to itself would not establish that the tested build was published.

`--from-run [RUN_ID]` downloads the run-scoped
`python-package-<commit>/SHA256SUMS` artifact from the `release.yml` workflow
run (auto-discovering the run for `vX.Y.Z` when `RUN_ID` is omitted) into a
temporary directory; `--checksums` remains available when passing a local
`SHA256SUMS` file directly. `--markdown` renders the 9-row completion ledger
table above populated from the verified/deferred channel evidence.

Without that evidence, available PyPI files and a matching tap cannot become
`verified`. Older releases, including ones that predate the build-once gate,
may never have had the new evidence assets. Their absence is reported, not
silently reconstructed or treated as proof of a broken original release.

`--oci-digest` accepts the index digest recorded by the release workflow. When
omitted, status can use the OCI digest from the release's downloaded,
checksummed resolved server manifest. It never uses the current GHCR tag as
its own expected value. A supplied ledger digest that disagrees with the
archived manifest is a conflict.

| Channel | Evidence checked |
| --- | --- |
| PyPI | Exact version, complete wheel/sdist pair, unyanked state, advertised SHA-256 versus original build evidence |
| GitHub release | Stable published release; MCPB and `dead-letter-server-X.Y.Z.json` plus both sidecars; actual downloaded bytes versus sidecars; manifest identity, runtime pin, bundle URL/hash |
| GHCR | Anonymous pull-token/index GET; manifest bytes versus digest header; recorded index digest; amd64 and arm64 platform entries |
| MCP Registry | Exact version endpoint, active record, complete package records versus the checksummed archived manifest; never `latest` |
| Plugin marketplace | Snapshot of marketplace `main`, plugin manifest, exact runtime pin, peeled plugin tag, and compatibility `release` branch; runtime package exists on PyPI |
| Homebrew | Snapshot of tap `main`, literal CLI/MCP formula metadata, wheel/sdist URL/hash versus PyPI and original build evidence, plus GitHub Release bottle asset SHA-256 verification when bottled |
| Hosted ARD (`hosted-ard`) | `https://bigcactuslabs.xyz/.well-known/ard.json` dead-letter MCP server and portable skill entries (ignoring unrelated site entries): matching version, tag-pinned `SKILL.md`, resolved `dead-letter-server-X.Y.Z.json`, registry/PyPI/install metadata; reports a valid older hosted version as `deferred` |

Status is a metadata and checksum reconciliation, **not** a fresh installation,
GUI test, image-layer pull, or replay of release CI. Sidecars establish internal
consistency, not independent cryptographic attestation of the publisher.

### Results and recovery

Each channel includes `status`, `detail`, `next_action`, and bounded selected
`evidence`. JSON also includes `schema_version: 1`, target `version`, UTC
`checked_at`, counts, and `exit_code`. An `unable-to-verify` channel records the failure
class and message under `evidence` so a parser defect is distinguishable from
an endpoint outage. GitHub returns HTTP 404 for resources the caller cannot
access, so `missing` on a GitHub-hosted channel can also mean lost access.

| Status | Meaning |
| --- | --- |
| `verified` | All checks for this channel's documented scope passed |
| `missing` | Exact resource returned 404, or an authoritative inventory omitted a required file/entry |
| `deferred` | A valid independently adopted plugin runtime or manual tap is on another package version |
| `conflicting` | Evidence contradicts the expected identity, hash, pin, or pointer relationship |
| `unable-to-verify` | Network/authentication failure, malformed evidence, unsupported layout, or required original evidence unavailable |

Exit **0** means every channel is `verified` or `deferred`; **1** means at least
one channel is `missing`, `conflicting`, or `unable-to-verify`. Invalid argument
syntax exits 2; invalid local evidence is rejected before network access and uses
the release helper's error exit 1. Do not discard the exit code when capturing JSON.

Independent plugin asset numbering is not a conflict. A different *existing*
exact runtime pin is deferred; a nonexistent or entirely yanked runtime is a
conflict. Pointer/hash disagreement remains a conflict even when adoption is
independent. A stale tap with a mismatching sdist is not hidden as deferred.

PyPI partial releases whose earliest available upload is older than 14 days get
**needs new version**, not retry guidance. Missing/unparseable timestamps do not
produce an invented upload window. PyPI currently has no definitive closed-state
API: a younger release is not a promise that another upload will be accepted.

GitHub immutable releases with missing assets are not repairable by appending
assets. Do not enable immutability on the present publish-then-attach pipeline;
see the [sequence redesign](../project/immutable-release-sequencing.md).

### Network and authority boundary

The status path uses bounded HTTPS GETs to fixed provider/repository identities,
with a 15-second socket timeout and 64 MiB response ceiling. There is no automatic
retry, repair, disk evidence cache, or shell command. Repeated channel reads reuse
in-memory results/errors for this invocation. Asset redirects are HTTPS and
host-allowlisted. Authenticated requests cannot redirect.

Optional `GH_TOKEN`/`GITHUB_TOKEN` is sent only to `api.github.com`; it need only
read these public repositories. It is never forwarded to PyPI, release asset
hosts, or the MCP Registry. GHCR uses its own anonymous pull-only token. Tokens
and raw error response bodies are not included in reports. A 401, 403, 429,
timeout, DNS failure, or invalid JSON is never inferred to mean missing.

### Helper tests

```bash
python -m unittest discover -s tests/plugin -p test_release_status.py -v
python -m unittest discover -s tests/plugin -p test_homebrew_prepare.py -v
```

The tests use synthetic provider responses, real temporary Git repositories,
and fake Homebrew/pip/remote-write commands. They do not stand in for the native
macOS acceptance checklist. Both files also run in the plugin suite.

## Primary references

Reviewed September 19, 2026:
[GitHub workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows),
[workflow triggering and token behavior](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow),
[PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/),
[PyPI's 14-day upload restriction](https://blog.pypi.org/posts/2026-07-22-releases-now-reject-new-files-after-14-days/),
[GitHub immutable releases](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases),
[Homebrew command reference](https://docs.brew.sh/Manpage),
[MCP Registry API](https://registry.modelcontextprotocol.io/docs),
[PyPA separated build/publish jobs](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/),
[Twine changelog](https://twine.readthedocs.io/en/stable/changelog.html),
[MCP Registry GitHub Actions](https://modelcontextprotocol.io/registry/github-actions),
[gh skill pinning](https://cli.github.com/manual/gh_skill_install), and
[uv locking](https://docs.astral.sh/uv/concepts/projects/sync/).
