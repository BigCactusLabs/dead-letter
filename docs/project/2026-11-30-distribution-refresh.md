# Distribution refresh (2026-11-30)

Read-only status check of the channels tracked by issues #150, #151, #157 and
#160, plus a check of Cursor skill support and a search for changed discovery
surfaces. Observations ran 2026-11-30 from about 20:46 UTC. Every request was
an HTTP GET, a read-only `gh api` GET or GraphQL query, or `curl -I`. The
lookups executed no upstream code. No sign-in, claim, form, fork, PR, comment,
payment, publish, or catalog edit was made, and **no submission was made to
any directory**. Two local installs happened during the Cursor check and are
described in that section: the portable skill went into a scratch git
repository, and Cursor's own CLI wrapper installed `cursor-agent` as an
unrequested side effect. Neither touched a catalog.
The baseline is the [November 18 refresh](https://github.com/BigCactusLabs/dead-letter/blob/v0.4.12/docs/project/2026-11-18-distribution-refresh.md)
and the [distribution ledger](../reference/mcp-distribution.md).

Not rechecked this run: the Official MCP Registry entry, Glama, mcpservers.org
(#153), Smithery (#152), mcp.so (#154), cursor.directory (#155), Awesome, the
ARD hosting (#159), the VS Code by-name link, and Copilot. Their November 18
states stand as recorded there.

Changes since November 18. The GitHub MCP Registry grew from 896 to 922
entries and still does not list dead-letter. Agent Finder has a new HEAD and
203 more entries, and its two merged PRs both came from branches in its own
repository. Cline merged nothing, and its open-PR backlog grew. The largest
change is Cursor: its site now carries a "Cursor is now Grok Build" banner and
its documentation URLs redirect to a new host, which splits project skill
locations between two surfaces. A runtime check of dead-letter in Cursor was
attempted and was blocked before any prompt was sent.

## Summary

| Channel | State on 2026-11-30 | Changed since 11-18? | Next maintainer action | Confidence |
| --- | --- | --- | --- | --- |
| GitHub MCP Registry (#150) | **not listed**: 922 entries over 10 pages at limit 100; only text match is the same false positive as 11-18; direct lookup returns 404 | Count 896 to 922; dead-letter state and onboarding route unchanged | The partnerships email is still the only owner-documented route; a draft exists and nothing was sent | direct API (listing); reported (onboarding) |
| Agent Finder (#160) | not listed; HEAD `efd4ac2` (2,046 entries) | Yes: HEAD `b8f7aa4` to `efd4ac2`, 1,843 to 2,046 entries; policy and dead-letter state unchanged | Unchanged: the owner's hold on the fork PR stands | direct observation; reported (reading of #108) |
| Cline (#151) | not listed in either catalog; nothing merged since 2026-09-18 | Backlog only: 453 to 525 open PRs in `cline/marketplace` | Unchanged; the README-only install observation is still not done | consensus |
| Cursor skills (#157) | vendor docs moved; project skill locations differ by surface; runtime use **not observed** | Yes | None planned: recorded as untested and #157 closed; results welcome in #315 | direct observation (blocker); reported (docs) |
| mcp.directory | submitted 2026-11-18; no listing visible | No new state | None | early signal |
| New surfaces (hunt) | Skills over MCP (beta); PulseMCP submissions paused; no new self-serve directory found | Yes | None recommended | reported |

## GitHub MCP Registry (#150)

- **State:** not listed.
- **Endpoint and method:** `GET https://api.mcp.github.com/v0.1/servers?limit=100`, cursor-paged through `metadata.nextCursor` until absent (run at 2026-11-30T20:46:52Z): 10 pages, 922 entries, 922 unique names, `metadata.total` 922. A case-insensitive search of each entry's JSON for `dead-letter`, `dead_letter` and `bigcactus` matched only `com.streamkap/tools`, the dead-letter-queue false positive recorded on 11-10 and 11-18. `GET .../v0.1/servers/io.github.BigCactusLabs%2Fdead-letter/versions/latest` returns 404 `{"error":"Server not found"}`.
- **Changed since 11-18:** the count rose from 896 to 922 (+26 in 12 days). The 11-18 list was not saved, so the 26 additions cannot be identified. Today's dump was saved outside the repository for a later diff, but that location is not durable.
- **Owner and maintainer sources:**
  - [Discussion #1257](https://github.com/github/github-mcp-server/discussions/1257) had 863 top-level comments, last updated 2026-11-30T17:10Z. 198 top-level comments were created on or after 2026-11-18, all onboarding requests. None of those comments, and none of the replies read (the first 20 per comment), came from an account associated with the repository: every author association is NONE. Within that sampling limit, the last maintainer statement observed in the thread is still the 2026-11-05 one recorded on 11-18.
  - A GraphQL search for discussions created since 2026-11-18 found 19, 17 of them onboarding or listing requests. In [#3984](https://github.com/github/github-mcp-server/discussions/3984) (2026-11-29), [#3979](https://github.com/github/github-mcp-server/discussions/3979), [#3976](https://github.com/github/github-mcp-server/discussions/3976), [#3965](https://github.com/github/github-mcp-server/discussions/3965), [#3952](https://github.com/github/github-mcp-server/discussions/3952) and [#3949](https://github.com/github/github-mcp-server/discussions/3949), the same COLLABORATOR account again says that repository's issues and discussions are not the right forum for registry inclusion requests and links the blog post below.
  - The [October 24, 2025 GitHub Blog post](https://github.blog/ai-and-ml/generative-ai/how-to-find-install-and-manage-mcp-servers-with-the-github-mcp-registry/) was fetched 2026-11-30 (HTTP 200). Its text is unchanged: the publishing section still ends with "email partnerships@github.com", and the page still says the registry "has 44 MCP servers".
- **Not checked:** the GitHub changelog and docs. No newer owner source was found incidentally.
- **Next maintainer action:** unchanged. The partnerships email is the only owner-documented step. A draft exists and nothing was sent; sending it is the maintainer's decision.

## Agent Finder (#160)

- **State:** not listed.
- **HEAD:** `gh api repos/github/agentfinder-catalog/commits/main` at 2026-11-30T20:48:13Z returned `efd4ac2836cf580efeea124c0d5ec9133a731e22`, committed 2026-11-26T15:06:42Z ("Merge pull request #104"). The 11-18 HEAD was `b8f7aa4`. Three "Update generated ARD catalog" commits dated 2026-11-26 sit between them.
- **Catalog:** `ai-catalog.json` at main has 2,046 entries: 973 `application/mcp-server+json`, 926 `application/ai-skill`, 69 Claude plugin, 56 Copilot plugin, 22 Cursor plugin. On 11-18 it had 1,843 entries, 771 of them MCP, so most of the growth is MCP entries. There is no dead-letter, dead_letter or bigcactus match. Issue and PR searches for `dead-letter` and for `bigcactus` return 0.
- **PRs merged since 2026-11-18:** two, both from branches in `github/agentfinder-catalog` itself, neither from a fork.
  - [#108](https://github.com/github/agentfinder-catalog/pull/108) "Restore the standalone Grill Me skill record" (author association COLLABORATOR, merged 2026-11-24). Its body restores a record that #95 had removed and says the GitHub Copilot app features that skill on its own. This record reads it as a first-party correction, not a third-party submission. That reading is not an owner statement.
  - [#104](https://github.com/github/agentfinder-catalog/pull/104) "Bump Pillow from 12.3.0 to 13.0.0", merged 2026-11-26.
- **Open PRs:** 55 (52 on 11-18). Opened since 11-18 and still open: #106, #107, #109, #110, #111, #112 and #113, all third-party skill, plugin or MCP additions. Automated PR [#105](https://github.com/github/agentfinder-catalog/pull/105) "Update generated ARD catalog" is still open.
- **Policy:** `CONTRIBUTING.md` last changed 2026-10-14 (`6eea851`). Unchanged.
- **Next action:** unchanged. The owner's hold on the fork PR stands. No fork PR from an unaffiliated author has merged since 2026-11-12. Re-run the generator at the new pin before any PR.

## Cline (#151)

- **State:** not listed in either catalog.
- **HEADs**, checked 2026-11-30T20:48Z via `gh api repos/<repo>/commits?per_page=1`: `cline/marketplace` `6969aa8` (2026-09-18) and `cline/mcp-marketplace` `87390ab` (2025-06-24), both unchanged and not archived. A merged-PR search finds 0 merges after 2026-09-18 in each repository.
- **Backlog:**

  | Repository | Open PRs | Open issues |
  | --- | --- | --- |
  | `cline/marketplace` | 525 (453 on 11-18) | 3 |
  | `cline/mcp-marketplace` | 6 | 3,868 (3,509 on 11-18) |

- **Catalogs:** `https://cline.github.io/marketplace/catalog.json` has `generatedAt` 2026-09-18T20:15:28Z and 203 entries (149 mcp, 38 skill, 16 plugin); `https://api.cline.bot/v1/mcp/marketplace` has 199 entries. Both are unchanged and neither has a dead-letter, dead_letter or bigcactus match. The only `dead-letter` search hit in `cline/marketplace` is the unrelated #251 (Streamkap); `cline/mcp-marketplace` has none.
- **Owner statements:** none found. One web search returned only 2025-era and third-party pages and no owner statement about the backlog or a new route. This rests on a single search, not an exhaustive check. `CONTRIBUTING.md` in `cline/marketplace` last changed 2026-06-17 (`99419e0`).
- **Next action:** unchanged. The observed autonomous README-only install for `cline/mcp-marketplace` is still not done. Upstream has merged nothing in over two months, so expect no quick review.

## Cursor skill runtime check (#157)

On 2026-11-30 the portable skill was installed in a scratch git repository to
check it in Cursor. The check was blocked before any prompt was sent. It
observed file placement only.

- **Install:** gh 2.106.0 on macOS (arm64). `gh skill install BigCactusLabs/dead-letter dead-letter@v0.4.11 --agent cursor --scope project` resolved commit `7d591269e00d8beaf7679c1ff7e0618f121bd41a` and placed `.agents/skills/dead-letter/SKILL.md`. Two synthetic fixtures from `tests/core/fixtures/` were staged: `gmail_quote.eml` and `html_only.eml`.
- **Desktop app:** Cursor 2.4.28 opened the scratch project, but on the first chat input it showed "Update required: This version of Cursor is no longer supported. Please update to continue." No prompt was sent and the app was not updated.
- **CLI:** `cursor-agent` was not installed beforehand. Running `cursor agent --help` through the CLI bundled with Cursor 2.4.28 printed "cursor-agent not found, installing via https://cursor.com/install" and installed version 2026.11.22-e9042b2 without asking. That install was not intended; a help flag on that wrapper is not a read-only probe. `cursor-agent status` then reports "Not logged in". No prompt was sent.
- **Result:** **blocked, not a pass.** Runtime skill selection and conversion in Cursor or Grok Build were not observed. This is a blocker record, not an "unsupported host" finding. Unblocking it needs an updated, signed-in desktop app or a signed-in CLI. Both are owner steps.
- **Existing passes:** the Codex (2026-09-24) and Copilot CLI (2026-11-18) passes are unchanged and are not evidence for Cursor.
- **Maintainer decision (2026-11-30):** Cursor is recorded as **untested** and #157 is closed on that basis. No maintainer run is planned. Results from anyone who runs the check are welcome in [#315](https://github.com/BigCactusLabs/dead-letter/issues/315).

**Surfaces, from vendor documentation read the same day (reported, not run):**

- **Rebrand and redirects:** [cursor.com/changelog](https://cursor.com/changelog) (HTTP 200) carries the banner "Cursor is now Grok Build"; its newest dated entry is Nov 6, 2026. `curl -I` shows `cursor.com/docs/context/skills` returning 308 to `https://docs.grok.com/build/agents-window/skills`, `cursor.com/docs` to `docs.grok.com/build`, `cursor.com/docs/cli/overview` to `docs.grok.com/build/overview`, and `docs.cursor.com` to `cursor.com/docs`. Cursor's own host serves these redirects. The relationship between Cursor and xAI or Grok was not researched (UNVERIFIED).
- **Desktop Agents Window**, per [the skills page](https://docs.grok.com/build/agents-window/skills.md): project scope is `.agents/skills/` and `.cursor/skills/`; user scope is `~/.agents/skills/` and `~/.cursor/skills/`. For compatibility it also loads `.claude/skills/`, `.codex/skills/` and their `~/` equivalents. Skills are discovered when the app starts, and the page names no setting or channel gate for local skills (only cloud sync is opt-in). It states that `~/.agents/skills/` is the only directory both surfaces read.
- **`grok` terminal UI**, per [the skills, plugins and marketplaces page](https://docs.grok.com/build/features/skills-plugins-marketplaces.md): it lists `./.grok/skills/` (walked up to the repository root), `~/.grok/skills/`, enabled plugins' `skills/` directories and `[skills] paths` in `~/.grok/config.toml`. The project-scope list does not include `.agents/skills/`. The page says Grok reads Claude Code skills and user-level `~/.agents/skills/`. It does not say whether project `.claude/skills/` is read; that is inferred from a generic compatibility sentence (UNVERIFIED).
- **gh placement**, from `internal/skills/registry/registry.go` at [cli/cli v2.106.0](https://github.com/cli/cli/blob/v2.106.0/internal/skills/registry/registry.go) (latest release, 2026-11-25): the `cursor` agent maps to `.agents/skills` at project scope and `.cursor/skills` at user scope; a separate `grok` agent maps to `.grok/skills`. So `--agent cursor --scope project` writes where the Agents Window looks and the `grok` terminal UI does not list at project scope.
- **`cursor-agent`:** [cursor.com/install](https://cursor.com/install) (HTTP 200) still installs version `2026.11.22-e9042b2` and links both `agent` and `cursor-agent`; the script also handles a `grok-switch.json` record. No current docs page mentions `cursor-agent`, so its project skill directories and how a headless run reports skill use are **unknown**. How `grok -p --output-format json` marks a skill invocation is also unknown.
- **Implication:** a future run should say which surface it covers. Installing to `.agents/skills` covers the Agents Window. Covering the `grok` terminal UI needs `--agent grok` (`.grok/skills`) or a user-scope `~/.agents/skills`.

## mcp.directory

- **State:** the free form was submitted on 2026-11-18 (see that record). On 2026-11-30 at about 20:50 UTC, `/servers/dead-letter` and `/servers/io-github-bigcactuslabs-dead-letter` return 404, and `sitemap.xml` (13,327 `<loc>`, the same count as 11-18) has no match.
- **Reading:** the promised "within 24 hours" has passed with no visible listing. The unchanged sitemap count may mean the sitemap is stale. This is a slug and sitemap check, not proof of rejection.

## New or changed discovery surfaces (hunt)

Two web searches, plus direct fetches. Nothing here is a recommendation.

- **Skills over MCP (Anthropic, announced 2026-11-24).** The [claude.com article](https://claude.com/resources/articles/skills-over-mcp-tasks-and-more) says servers can publish skills alongside their tools and that the feature is in public beta in Claude and Claude Code. It describes no listing or registry route, so it is not a directory. It is a possible distribution mechanism for dead-letter's skill; whether it applies to local stdio servers is not stated in the article. Worth a separate design look, not a listing action. Confidence: reported.
- **PulseMCP.** [pulsemcp.com/submit](https://www.pulsemcp.com/submit) says it is not accepting new MCP server or client submissions and is not changing existing listings. This matches the paused-submissions banner already in the ledger. The page shows "Last updated: September 3, 2026", so when the pause began is uncertain. No action is available.
- **Unchecked leads, not opened:** agentskillsdir.com, agentskillsmarketplace.dev and pickaplugin.com surfaced in one search. Their credibility is unchecked and none is recommended.
- No new registry, catalog or client marketplace with a maintainer self-serve route was found. Coverage was thin.

## Related issues

- #150: the owner's partnerships email draft exists and nothing was sent.
- #151: the README-only install observation is still open.
- #157: Cursor runtime check blocked; see above. Closed with Cursor recorded as untested; #315 invites results. Existing Codex and Copilot CLI results are unchanged.
- #160: the owner's hold on the Agent Finder fork PR stands.
- #152 (closed as not planned) and #153 (closed as completed) were not rechecked.

## Unresolved

- Which 26 servers the GitHub registry added since 11-18 (no saved baseline dump).
- Whether Cursor or Grok Build loads and uses the skill at runtime on either surface, and which update, sign-in and agent target a run needs.
- How `cursor-agent` 2026.11.22 loads project skills and reports skill use in headless output.
- Whether the `grok` terminal UI reads project `.claude/skills/`, and how `grok -p --output-format json` marks a skill invocation.
- The Cursor and xAI relationship behind the rebrand (not researched).
- Whether Skills over MCP works with local stdio servers in Claude Code.
- mcp.directory: whether the submission is pending, rejected, or listed under another slug.
- Whether Cline or Agent Finder will merge a PR from an unaffiliated author.
