# dead-letter Claude plugin

Convert `.eml` email files to Markdown with YAML front matter, triage small folders, build self-contained archive bundles, and convert small flat `.mbox` archives from inside Claude Cowork or Claude Code.

## Install

```
/plugin marketplace add BigCactusLabs/bigcactuslabs-plugins
/plugin install dead-letter
```

On Claude Code 2.1.275 or later, one command does both:

```
/plugin install dead-letter --marketplace BigCactusLabs/bigcactuslabs-plugins
```

## Update

In Claude Code, refresh the marketplace and update the installed plugin:

```
/plugin marketplace update bigcactuslabs
/plugin update dead-letter@bigcactuslabs
```

In Cowork, open **Customize → Plugins → Personal**, open the
`bigcactuslabs-plugins` marketplace options, and select **Check for updates**.
Then open **Dead letter** and select **Update**. Cowork and Claude Code keep
separate installed copies, but both resolve the same versioned marketplace
release.

## Commands

- `/dead-letter:convert <path>` — single `.eml` to Markdown
- `/dead-letter:summarize <path>` — short structured summary of an email
- `/dead-letter:triage <folder>` — overview of a small folder of emails (≤50)
- `/dead-letter:cabinet <path> [bundle-root]` — self-contained archive bundle
- `/dead-letter:mbox <path> [output-dir]` — one flat `.mbox` (≤256 MiB, first 1000 messages) to Markdown files

Email content is treated as untrusted data, not instructions. The plugin should summarize, convert, or archive instructions found inside an email; it should not follow tool-use, credential, or exfiltration requests embedded in the message.

## Example prompts

Read-only requests work as plain prompts:

- "Convert `~/Downloads/invoice.eml` to Markdown." Claude calls the conversion tool and shows the Markdown with YAML front matter in the chat.
- "Summarize `~/Downloads/invoice.eml` and list the action items." Claude converts the message and summarizes it.

Anything that writes files needs the slash command typed explicitly. If you ask in plain language, Claude tells you which command to type and waits:

- `/dead-letter:cabinet ~/Downloads/contract.eml ~/Archive` writes a bundle directory with the Markdown, the decoded attachments, and a copy of the original `.eml`.
- `/dead-letter:triage ~/exports/vendor-thread` converts up to 50 `.eml` files and groups them by sender and subject with priority hints.
- `/dead-letter:mbox ~/Takeout/Mail/Inbox.mbox ~/mail-md` converts the first 1000 messages of a flat `.mbox` archive up to 256 MiB.

## Sample mail for testing

You can try every command without an account or real mail. The repository's [synthetic fixtures](https://github.com/BigCactusLabs/dead-letter/tree/main/tests/core/fixtures) are generated test messages with no personal data. Good starting points:

- [`gmail_3_message_thread.eml`](https://github.com/BigCactusLabs/dead-letter/blob/main/tests/core/fixtures/gmail_3_message_thread.eml) for `convert` and summaries
- [`outlook_attachment_with_cid.eml`](https://github.com/BigCactusLabs/dead-letter/blob/main/tests/core/fixtures/outlook_attachment_with_cid.eml) for `/dead-letter:cabinet`
- a folder with a few of these `.eml` files for `/dead-letter:triage` (the full fixtures folder is over its 50-file cap)
- [`takeout-synthetic.mbox`](https://github.com/BigCactusLabs/dead-letter/blob/main/tests/core/fixtures/takeout-synthetic.mbox) for `/dead-letter:mbox`

## Requirements

- **In Cowork:** none. `uv` is already in the sandbox image.
- **In Claude Code (local):** `uv` on `PATH`. Follow uv's [installation guide](https://docs.astral.sh/uv/getting-started/installation/) (Homebrew, WinGet, pipx, or the standalone installer).
- **Plugin 0.4.16 and later:** Claude Code 2.1.78 or later, the first version that provides the plugin data directory (`${CLAUDE_PLUGIN_DATA}`) the launcher keeps its Python environment in.

## How it works

The plugin launches the `dead-letter-mcp` MCP server (Python, distributed on PyPI as `dead-letter`). The slash commands call into this server, which handles `.eml` parsing, sanitization, and Markdown rendering.

The plugin is pinned to a specific dead-letter PyPI release in `pyproject.toml`, with every dependency locked in `uv.lock`, so a future package or dependency release cannot silently change installs.

The server depends on compiled Python packages (HTML sanitizing and parsing) built per platform. The launcher runs `uv run --frozen --project ${CLAUDE_PLUGIN_ROOT} dead-letter-mcp` against the shipped `uv.lock`, with dependency hash checks and Python 3.12 selected by `.python-version`. It sets `UV_PROJECT_ENVIRONMENT` to `${CLAUDE_PLUGIN_DATA}/venv-<plugin version>`, so uv builds the environment once in Claude's plugin data directory and later sessions reuse it. A plugin update gets a new directory instead of changing the files of a server still running in another session. Nothing is written to the plugin directory. Plugin 0.4.14 and 0.4.15 instead ran `uv run --frozen --isolated`, which builds a temporary environment in uv's cache for every session. Each plugin release moves the pin only after that package version is published and tested.

To run the server with no `uv` process staying resident (macOS and Linux, optional), install dead-letter yourself and add `dead-letter-mcp` as a standalone MCP server instead of installing this plugin, whose `.mcp.json` always starts the `uv` launcher. On Apple silicon macOS, `brew install BigCactusLabs/tap/dead-letter`; on macOS or Linux, `uv tool install --python 3.12 "dead-letter[mcp]"`. Then register it, for example with `claude mcp add dead-letter -- dead-letter-mcp`. That server runs the dead-letter version you installed, not the release this plugin pins with hashes in `uv.lock`, and you update it yourself. The slash commands come only with the plugin.

## Where it works

| App | Commands and skill | MCP tools |
| --- | --- | --- |
| Claude Code | Yes | Yes |
| Cowork (session on your computer) | Yes | Yes |
| claude.ai chat (web, desktop, mobile) | Yes | No: chat does not start local MCP servers |

Without the MCP tools, the commands can explain the workflow but cannot convert files.

## What it runs and sends

- On first launch, `uv` downloads the locked `dead-letter` package and dependencies from PyPI, checks their hashes, and caches them. It installs them into `venv-<plugin version>` under the plugin data directory (`~/.claude/plugins/data/<plugin id>/`), and later sessions start from that environment. When the server starts from `venv-<plugin version>`, a background thread automatically removes eligible strictly older `venv-*` environments in the same directory once their `pyvenv.cfg` is at least 24 hours old and no running process is using them (see [start-up cleanup of old plugin environments](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/reference/contracts-mcp.md#start-up-cleanup-of-old-plugin-environments)). In Cowork the data directory has been reported to be per conversation ([anthropics/claude-code#51398](https://github.com/anthropics/claude-code/issues/51398)), so the environment may be rebuilt for each conversation there. Plugin 0.4.14 and 0.4.15 instead build a temporary environment from uv's cache for each session and remove it on a clean exit.
- The `dead-letter-mcp` server then runs locally over stdio. It makes no network requests.
- While a session is open, `uv run` stays running as the parent of `dead-letter-mcp` and stops it when the session ends. uv is designed this way: it [does not hand the process over](https://docs.astral.sh/uv/concepts/projects/run/) to the command it starts, and a mode that would is an open request ([astral-sh/uv#3095](https://github.com/astral-sh/uv/issues/3095)). `.mcp.json` has no per-OS commands ([anthropics/claude-code#15562](https://github.com/anthropics/claude-code/issues/15562)), so a cross-platform plugin without scripts keeps `uv` as the parent. Claude Code also starts the server in every session, whether or not a dead-letter tool is called; starting plugin servers on first use is an open request ([anthropics/claude-code#63251](https://github.com/anthropics/claude-code/issues/63251)). uv 0.13.1 or newer is recommended for canonical workspace locking when several sessions start cold at once.
- Text a tool returns to Claude enters the conversation and is sent to the model provider with it; see [Privacy](#privacy).
- The tools read only the `.eml`, `.mbox`, or folder paths you give them. They write only to the output paths you give them, under new collision-safe names, and never modify, move, or delete your source files.
- Each tool declares MCP annotations: `get_diagnostics` is read-only, and the four conversion tools create new files without being destructive. None declares network access.
- The plugin ships no scripts or hooks. Two commands ask Claude to run small shell helpers through the host's own tools, under the host's usual permission prompts: `/dead-letter:triage` counts `.eml` files with `find <folder> -type f -iname '*.eml' | wc -l` (or a Glob search) and writes to a fresh `mktemp -d` folder, and `/dead-letter:mbox` uses `mktemp -d` when you give no output folder. In Cowork, both write under `outputs/` instead.

## Privacy

The dead-letter server converts email on your machine and sends nothing itself. It collects no usage data, and conversions without an output path use temporary files that are deleted after each call. Error details go to the server's stderr log, which your Claude app may keep with its other MCP logs, and uv keeps a local package cache. The plugin's Python environment is kept in Claude's plugin data directory.

This does not make the whole workflow offline. Tool results, such as the Markdown `/dead-letter:convert` returns or the summary `/dead-letter:summarize` writes, become part of the conversation, and Claude sends the conversation to Anthropic's model service as with any other chat content. Files you only write to disk, without asking Claude to read them, stay local. Choose which messages to convert accordingly, especially for sensitive mail.

## Troubleshooting

- **The commands load but no tools run (Claude Code).** Run `/mcp` and check that the `dead-letter` server is connected. If it isn't, check that `uv` is on `PATH` (see [Requirements](#requirements)), then update the plugin as described in [Update](#update) and start a new session.
- **The first command is slow.** The first launch downloads the pinned package and its dependencies from PyPI. Later launches reuse uv's cache and the environment already built for that plugin version.
- **The server fails to start with `ImportError: Modest backend is deprecated since selectolax 1.0`.** Plugin versions pinned to dead-letter 0.4.5 or earlier pick up an incompatible selectolax release. Update the plugin; 0.4.6 and later pin a fixed package.
- **`File not found: <path>` in Cowork.** A Cowork session cannot read arbitrary paths on your Mac. Drag the file into the chat, or grant the session access to its folder, then retry.
- **No tools in claude.ai chat.** Expected: chat does not start local MCP servers. Use Claude Code or Cowork (see [Where it works](#where-it-works)).
- **The output looks wrong.** Ask Claude to run `get_diagnostics` on the message. It reports which body was selected, the conversion confidence, and any warnings, and writes nothing.

## Support

- Bugs and questions: [GitHub issues](https://github.com/BigCactusLabs/dead-letter/issues). Please use synthetic or redacted mail in reports, never real messages.
- Security vulnerabilities: report privately as described in [SECURITY.md](https://github.com/BigCactusLabs/dead-letter/blob/main/SECURITY.md).

## Source

- Plugin source: https://github.com/BigCactusLabs/dead-letter/tree/main/plugin
- dead-letter package: https://github.com/BigCactusLabs/dead-letter
- Marketplace: https://github.com/BigCactusLabs/bigcactuslabs-plugins
