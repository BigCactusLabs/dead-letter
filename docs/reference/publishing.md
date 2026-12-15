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

Do not enable a HEAD-tracking community marketplace while merging unreleased
plugin assets to `main`. The previous review of Anthropic's community updater
found a HEAD-tracking blocker. Recheck its current policy before submission;
a separate catalog's automation must not bypass this repo's release-only
contract. No catalog enrollment or license change is implied by this runbook.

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
and ARD entries. It never changes the plugin: the plugin's `uv.lock` can only
resolve a package that is already on PyPI (see [Plugin Release](#plugin-release)).
Dependency versions and checksums in `uv.lock` are not refreshed by this
operation. Dependency changes require their own reviewed lock update.

`prepare` does not edit MCP tool lists. `mcpb/manifest.json` lists exactly the
tools of the package version the bundle pins, and
`tests/plugin/test_mcpb_bundle.py` (`SHIPPED_TOOLS`) fails until the new version
is recorded. The release that first ships a new tool must add it to
`mcpb/manifest.json`, move it from `UNRELEASED_TOOLS` to that version's
`SHIPPED_TOOLS` entry, and add it to `PUBLISHED_TOOLS` in
`scripts/smoke_mcpb.py`. 0.4.5 did this for `convert_mbox` (#145).

The helper rejects version reuse/rollback. Until a later plugin release adopts
the new package, the different exact plugin pin is a warning, not a
package-release failure; record the deferral. (`--keep-plugin` is still
accepted and changes nothing.)

Finalize a dated `## [X.Y.Z] - YYYY-MM-DD` entry in `CHANGELOG.md`. Do not
fabricate release notes from a version bump. Keep the PyPI ownership marker
in README. The source `server.json` retains a zero MCPB hash and no OCI entry:
those values are **build-time placeholders**, not publishable metadata.

Run the source and packaged-install checks before merging:

```bash
python scripts/release.py check --tag "v$VERSION"
uv sync --extra dev --locked
python scripts/verify.py full
python scripts/verify.py packaging
```

The [verification guide](verification.md) defines the modes and JSON outcomes;
[Contributing](../../CONTRIBUTING.md#test-commands) retains individual commands.
`full` includes Python/frontend suites, frontend syntax, plugin schema, Agent
Skill dry run, and offline release metadata. `packaging` checks the distributions
independently of the editable development environment.

`gh skill publish --dry-run` requires a CLI version with skill support and
publishes nothing. CI also runs cross-platform local MCPB smoke tests and,
for container-related paths, native amd64/arm64 container checks. The docs
link check and the fast `release-check` metadata job must pass. Neither CLI
validation nor a stdio smoke test proves a GUI client's installation flow.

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
`--dist-dir` and `--checksums`; those arguments prohibit rebuilding. It runs
pinned `twine==7.0.0` with `check --strict` on the actual distribution metadata,
then installs the wheel core and each documented extra in separate venvs,
plus the sdist core in another clean venv. Probes run outside the checkout
with isolated Python and verify import origin/direct-artifact provenance,
CLI conversion, MCP tool discovery/conversion, UI assets, extra imports, and
source preservation. Full details and the local command are in [Verification](verification.md).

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

From the recorded, reviewed release checkout, replace the placeholders below:

```bash
VERSION=X.Y.Z
RELEASE_SHA=FULL_40_CHARACTER_REVIEWED_MAIN_COMMIT

git fetch origin main --tags
git switch --detach "$RELEASE_SHA"
python scripts/release.py check --tag "v$VERSION"
git merge-base --is-ancestor HEAD origin/main
# No local changes may be left in the release checkout.
test -z "$(git status --porcelain)"
git tag -a "v$VERSION" "$RELEASE_SHA" -m "dead-letter $VERSION"
git push origin "refs/tags/v$VERSION"
gh release create "v$VERSION" --verify-tag --latest \
  --notes-file /absolute/path/outside-the-repo/release-notes.md
```

Build `release-notes.md` from the dated `## [X.Y.Z] - YYYY-MM-DD` section of
`CHANGELOG.md`; do not draft new release prose. Rewrite that section's
repo-relative links (`](docs/...)`, `](README.md)`, `](plugin/...)`) to
absolute `https://github.com/BigCactusLabs/dead-letter/blob/vX.Y.Z/...` links,
since relative links do not resolve on the GitHub release page. Title the
release `dead-letter X.Y.Z`. Keep the notes file itself outside the repository,
as the path above shows.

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

The separate `client-installs` workflow (`published-launcher` on each OS,
`cline-registration`) runs on PRs and `main` pushes that touch client-install,
submission, or discovery files (including `server.json`, so every release
preparation PR and release commit triggers it), as well as on `workflow_dispatch`;
it launches the latest *public* PyPI package and compares its tools against
`PUBLISHED_TOOLS`. When a release adds or changes MCP tools, that comparison
fails on the preparation PR and on `main` after merge until the new version
reaches PyPI. This workflow is not part of the release gate and does not block
tagging or publication. Once `wait-pypi` confirms readiness, rerun its failed
jobs on the release commit to turn `main` green again. Both jobs keep a uv cache
keyed on the OS and `server.json`; a failed job saves no cache, and the first
passing run after a release starts from an empty cache.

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

The committed `server.json` is a source template. Its `--exclude-newer` value is
a template for the current release; `prepare` leaves it unchanged and the release
workflow overwrites it at publish. **Never manually publish it
with a zero bundle hash or invent an OCI digest.** The resolved manifest
assets are produced only by releases using this refreshed workflow; do not
expect them on older releases such as `0.3.1`.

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
bundle is downloaded, checked against its sidecar, and smoke-tested again
instead of silently rebuilt and replaced. Asset upload compares existing
bytes first: identical assets are reused; different bytes fail closed.
Missing or invalid sidecars need explicit recovery of the original bytes.
Never repair a published registry hash with `--clobber`.

`build_mcpb.py` runs `uv lock` against PyPI, so `build-mcpb` can hit the same
propagation lag as the container's `--compare-pypi` check (below): "no version
of dead-letter[mcp]==X.Y.Z" right after a successful `pypi-ready` job. On
0.4.8 it failed twice, a few minutes apart, before passing on the third
attempt. Nothing is uploaded when it fails here, and `publish-mcp` is skipped
until it passes. Rerun **failed jobs** after a few minutes.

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

A first GHCR package may need a maintainer to enable public visibility. That
step is recorded as complete for dead-letter's `0.3.1` image; the workflow
continues to verify anonymous access on each release. Do not infer Docker
Catalog acceptance from GHCR publication.

Rebuilding can change attestation/index digests even with unchanged source.
Rerun failed jobs, not successful publication jobs. Never overwrite a different
existing version digest to make a retry pass.

The `publish` job's own `--compare-pypi` check resolves
`dead-letter[mcp]==X.Y.Z` from PyPI before promoting the tested index digest.
It has failed with "no version of dead-letter[mcp]==X.Y.Z" immediately after a
successful `pypi-ready` job, on 0.4.0, 0.4.5 and 0.4.8 — index/CDN propagation
lag rather than a real publication failure. The image is not promoted to the
version tag when this happens. Recovery is the same as any other job: rerun
**failed jobs**; no rebuild is needed once the index catches up.

## Update The Homebrew Tap

Homebrew remains a manual channel after PyPI succeeds; the preparation policy
includes the CLI and core MCP server. In a checkout of `BigCactusLabs/homebrew-tap` (installed as `BigCactusLabs/tap`),
update `Formula/dead-letter.rb` to the exact released pure-Python wheel URL and
SHA-256 from PyPI (`dead_letter-X.Y.Z-py3-none-any.whl`, matching the original
build checksums; `release.py status` continues to recognize historical `.tar.gz`
sdist formulas). Review its dependency resources; do not accidentally add the
optional UI/watch extras or unrelated development packages. MCP and its core
dependency subtree must remain included, and `dead-letter-mcp` must be retained
(the formula's `test do` block asserts that entrypoint exists and reads
`doctor --json` without requiring exit 0, because `doctor` reports the
missing UI extra and inbox paths as errors).
The optional `dead-letter-ui` entrypoint must still be removed.

`scripts/release.py homebrew-prepare` can generate the formula change and open
the draft tap PR, and it requires the original build's checksums. It never
merges: a maintainer still reviews the generated diff, runs the manual `brew`
install and test steps below, and records the tap commit in the release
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
arrays for `brew bump-formula-pr --write-only --no-audit --python-package-name=dead-letter`
and the `brew update-python-resources --package-name=dead-letter` fallback.
It never passes `--commit`, extras, or an ignore-errors option to Homebrew.
`--no-audit` is needed because Homebrew 7 audits the intermediate formula, whose
sdist resources can fail audit before the helper swaps
in wheels (observed with Homebrew 7.0.7 on September 30, 2026). The final
formula goes through `brew style`, `brew audit --strict`, and the native install
checklist.
When the formula has a `pyyaml` resource, the helper adds `depends_on "libyaml"`
because Homebrew's `ResourceRequiresDependencies` style cop requires it, even
though the PyYAML wheel bundles libyaml.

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
It asks Homebrew to regenerate resources. When the bump leaves the resource
blocks unchanged, it invokes the dedicated resource updater explicitly.
The core graph includes MCP and its dependencies since 0.4.7. Preparation
removes the old `rm bin/"dead-letter-mcp"` line, while preserving removal of
`dead-letter-ui`. Evidence checks allow MCP removal for versions before 0.4.7,
reject it for 0.4.7 and later, and reject optional-only resources such as FastAPI
and watchfiles. `uvicorn` is core through MCP; its `standard`
extra remains optional. The locked MCP graph uses `httpx2`, while `httpx` is
still a UI extra.

Homebrew commonly emits source archives. The existing tap deliberately uses
wheels, including native binaries: blindly replacing them with sdists would
change its build/toolchain requirements. The helper therefore uses the declared
Homebrew Python's isolated `pip download --only-binary=:all: --no-deps --platform macosx_15_0_arm64 --python-version <py> --implementation cp`
to select compatible wheels targeting the tap's declared macOS floor (default
`sequoia`, macOS 15) for **Homebrew's resolved exact versions**, and validates
every downloaded wheel's platform tag against that floor so preparing on a newer
macOS release never silently breaks Sequoia users or `macos-15` bottle builds.
Downloads are checked against PyPI URLs and hashes; no dependency sdist build
hooks are run by that pip step. Any prior-version `bottle do ... end` block is
stripped during preparation so stale bottle checksums cannot carry forward into
the new version. Missing compatible wheels stop preparation rather than adding
Rust/build requirements or silently retaining stale resources.

A successful run changes only `Formula/dead-letter.rb` and creates three external
review files: `formula.patch`, `preparation.json`, and `pr-body.md`. The packet
records the base commit and patch/formula SHA-256. `brew style` runs, but package
installation, conversion, and `brew test` are **not** claimed. Failure restores
only the known formula output when it still matches this invocation's recorded
state, including output a Homebrew command wrote before exiting nonzero; unrelated or concurrent edits are left for inspection. Inspect the tap
and any partial review packet before rerunning.
For a failed public `brew` command, the error includes the final nonempty stderr
line, with known credential values and common token patterns redacted, control
characters removed, and length limited.
Empty stderr retains the instruction to inspect locally. Output from other
commands and authenticated operations remains hidden.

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
absence of the optional UI entrypoint unchecked.
Merge remains a maintainer action. Status reports a different valid tap version
as deferred until its main-branch formula adopts the requested package.

### Manual install and test

```bash
# In the tap checkout, after editing and reviewing the formula:
brew fetch --build-from-source dead-letter
brew style BigCactusLabs/tap/dead-letter
brew audit --strict BigCactusLabs/tap/dead-letter
brew install --build-from-source BigCactusLabs/tap/dead-letter
brew test BigCactusLabs/tap/dead-letter
brew linkage --test BigCactusLabs/tap/dead-letter
dead-letter doctor
```

Use `brew reinstall --build-from-source` instead of `install` on a test machine
where the formula is already installed. Verify `dead-letter-mcp` responds to MCP
`initialize` and `tools/list`, and `dead-letter-ui` is absent. Convert a
synthetic fixture, then commit/push the reviewed formula. Record the tap commit
and version in the release checklist. A successful Python release does not
update the tap.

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
(`dead-letter==X.Y.Z`), and moves the `.mcp.json` environment key
(`UV_PROJECT_ENVIRONMENT=${CLAUDE_PLUGIN_DATA}/venv-<plugin version>`) to the
new plugin version. The launcher runs the shipped lock through
`uv run --frozen --project ${CLAUDE_PLUGIN_ROOT}` in that persistent
environment, so each plugin version gets its own directory. Then regenerate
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
project, the launcher uses the exact frozen form, and the environment key
matches the plugin version. For a plugin-only
release, run `prepare-plugin` with the current pin, then relock with `--upgrade`
and smoke-test the selected dependencies as above.

```bash
PLUGIN_VERSION=A.B.C
PLUGIN_SHA=FULL_40_CHARACTER_REVIEWED_MAIN_COMMIT

git switch --detach "$PLUGIN_SHA"
python scripts/release.py check --plugin-tag "plugin-v$PLUGIN_VERSION"
# Check the exact package version in plugin/pyproject.toml before tagging:
MCP_VERSION=$(python scripts/release.py check | python -c 'import json,sys; print(json.load(sys.stdin)["plugin_pin"])')
python scripts/release.py wait-pypi "$MCP_VERSION"
git tag -a "plugin-v$PLUGIN_VERSION" "$PLUGIN_SHA" -m "dead-letter plugin $PLUGIN_VERSION"
git push origin "refs/tags/plugin-v$PLUGIN_VERSION"
```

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
- A third finding asks for `--locked` before the script name in a
  `uv run` launcher. The scanner's locked-launch grammar is otherwise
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
| `plugin/.mcp.json` | Frozen launcher for the shipped lock, with a per-plugin-version environment under `${CLAUDE_PLUGIN_DATA}` | Exact command/args/env checked; `venv-<plugin version>` matches `plugin.json`; no package pin in the launcher |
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
| Discovery | Submission/listing URL and status, tested client/version; no inferred acceptance |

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
python scripts/release.py status --version X.Y.Z --json \
  --checksums /absolute/path/to/original-build/SHA256SUMS \
  --oci-digest sha256:REPLACE_WITH_RECORDED_64_CHARACTER_INDEX_DIGEST
```

`--checksums` is the original wheel/sdist manifest produced by the build-once
release gate, recovered from its Actions artifact or retained release ledger.
It must contain the target version's wheel and sdist with their original SHA-256
values. **Do not regenerate it from the current checkout or from PyPI**: comparing
PyPI to itself would not establish that the tested build was published.

Recover it from the release workflow's run-scoped `python-package-<commit>`
Actions artifact:

```bash
gh run download RELEASE_RUN_ID -n "python-package-$RELEASE_SHA" \
  -D "python-package-$RELEASE_SHA"
python scripts/release.py status --version X.Y.Z \
  --checksums "python-package-$RELEASE_SHA/SHA256SUMS"
```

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

Status is a metadata and checksum reconciliation, **not** a fresh installation,
GUI test, image-layer pull, or replay of release CI. Sidecars establish internal
consistency, not independent cryptographic attestation of the publisher.

### Results and recovery

Each channel includes `status`, `detail`, `next_action`, and bounded selected
`evidence`. JSON also includes `schema_version: 1`, target `version`, UTC
`checked_at`, counts, and `exit_code`. The exit code is 0 only when every
channel is `verified` or `deferred`; `missing`, `conflicting`, and
`unable-to-verify` exit 1. An `unable-to-verify` channel records the failure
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
macOS acceptance checklist. Both files are also included by the existing plugin
suite; no new scheduled status crawler or release authority is introduced.

## Do Not Automate The Tap Yet

Do not extend package publication to modify the tap in this pass. Cross-repo
credentials, tests, approval, and rollback need their own design. Keep the
manual CLI/MCP formula update visible in the completion ledger.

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
