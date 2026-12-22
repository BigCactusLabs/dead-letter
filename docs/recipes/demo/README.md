# Recipe demo: before/after, quick trial, and capture record

Real output from released dead-letter 0.4.21 on the synthetic
[showcase email](../fixtures/showcase/renewal-quote.eml) (`dead-letter convert
renewal-quote.eml`, default options, `o200k_base` token counts):

![Before and after running dead-letter convert renewal-quote.eml with released dead-letter 0.4.21: a 6.1 KB (3,455 tokens) raw .eml with RFC 2047 headers, HTML table, hidden display:none text, quoted reply, and base64 PDF becomes a 432 B (134 tokens, -96%) Markdown file with YAML front matter, Markdown table, and indexed attachment](dead-letter-before-after.png)

## Try the EML conversion in 30 seconds

No repository clone or global install is needed if you have
[`uv`](https://docs.astral.sh/uv/) (`uvx`). In an empty folder, download the
synthetic order email from the recipe inbox and convert it:

```bash
mkdir demo-trial && cd demo-trial
curl -fsSLO https://raw.githubusercontent.com/BigCactusLabs/dead-letter/v0.4.21/docs/recipes/fixtures/inbox/clients/order-update.eml
uvx --python 3.12 dead-letter convert order-update.eml --output out/
```

That writes `out/cedar-works-order-4821-revised-delivery.md` with YAML front
matter and the cleaned reply body while leaving `order-update.eml` untouched.
Already installed `dead-letter`? Drop the `uvx --python 3.12` prefix.

## Where to go next

| Goal | Start here |
| --- | --- |
| Follow step-by-step workflows (folders, RAG, MCP, Cabinet, diagnostics) | [All conversion recipes](../README.md) |
| Move a Gmail Takeout export into an Obsidian vault (with a 5-message sample) | [Takeout to Obsidian](../takeout-to-obsidian.md) |
| Import a Gmail Takeout ZIP in the local web UI (browser upload and resume) | [Takeout in the local web UI](../takeout-web-ui.md) |
| Check CLI, Python, web UI upload/resume, and MCP MBOX rules | [Gmail Takeout / MBOX reference](../../reference/gmail-takeout.md) |
| Choose Homebrew, pip, pipx, Web UI, MCP, Claude plugin, or portable skill | [Installation and distribution map](../../reference/distribution.md) |

---

## Maintainer assets and capture record

| File | Format | Size |
| --- | --- | --- |
| [`dead-letter-before-after.png`](dead-letter-before-after.png) | Before/after card, PNG, 2560×1280 (2×) | 329,801 bytes |
| [`dead-letter-social-1280x640.png`](dead-letter-social-1280x640.png) | Social card, PNG, 1280×640 | 129,989 bytes |
| [`captions.json`](captions.json) | Reviewed captions and alt text for the files here | — |
| [`capture.json`](capture.json) | Commands, full outputs, resolved packages, host tools | — |

## Reusable versions

Link cards use a 2:1 image, and icon fields take a small square image. Use
these files as they are. The limits come from each surface's own docs, schema
or source, checked on 2026-11-04.

| File | Dimensions | Bytes | Use it for | Caption keys |
| --- | --- | ---: | --- | --- |
| [`dead-letter-before-after.png`](dead-letter-before-after.png) | 2560×1280 | 329,801 | README and PyPI through an absolute `https` URL, the recipes index, a blog post. Shows real `dead-letter convert` before/after output and `o200k_base` token counts. | `before_after_alt` |
| [`dead-letter-social-1280x640.png`](dead-letter-social-1280x640.png) | 1280×640 | 129,989 | GitHub repository social preview (1280×640, under 1 MB). `og:image` and `twitter:image` (`summary_large_image`, 2:1, under 5 MB) on a site page. | `title`, `card_description`, `social_alt` |
| [`readme-logo.png`](../../brand/production/readme-logo.png) | 512×512 | 150,851 | Icon fields: Agent Finder (static PNG, at most 256 KiB and 512 px), Smithery (at most 1 MB), MCP Registry icons (PNG or JPEG by `https` URL), Cline (PNG or SVG). Do not make a new icon. | `title`, `one_liner` |

Both cards are rendered in the same run from real command output. The logo is
the existing brand file, a static RGB PNG.

Nothing in this folder is uploaded anywhere. The GitHub social preview
setting, `og:` and `twitter:` tags on bigcactuslabs.xyz, and directory forms
are separate owner actions.

The repository README embeds `dead-letter-before-after.png` from `main` by
absolute URL. PyPI shows README images through its image proxy, so a PyPI page
shows the asset on `main` at view time. That may not match the release the page
describes.

### Captions

[`captions.json`](captions.json) holds the copy. Use it as written. Each key
must stay within the strictest limit of the places it goes;
`tests/plugin/test_demo_assets.py` checks the limits.

| Key | Limit | Use it for |
| --- | --- | --- |
| `version` | — | The release the captions describe. It matches `capture.json`. |
| `title` | 70 | `og:title` and `twitter:title` (70); a directory title (MCP Registry, 100). |
| `one_liner` | 100 | MCP Registry description (100); Cline tagline (120); short directory descriptions. |
| `card_description` | 200 | `og:description` and `twitter:description` (200). |
| `social_alt` | 420 | `og:image:alt` and `twitter:image:alt` (420) for the social card. |
| `before_after_alt` | 420 | Alt text for `dead-letter-before-after.png` on GitHub, PyPI, or a site page. |
| `site_paragraph` | — | A longer description on bigcactuslabs.xyz or a directory field without a short limit. |

## Capture

Captured on 2026-12-22 with uv 0.14.0, CPython 3.12.12, and Node v26.15.1
(Playwright Chromium) on macOS 27.2.1 arm64.

- **Package:** `dead-letter==0.4.21`, installed from PyPI with
  `uv venv --python 3.12` and then
  `uv pip install --exclude-newer 2026-12-23T00:00:00Z dead-letter==0.4.21`.
  This installs into a temporary virtual environment, not the checkout. The
  script checks that `import dead_letter` reports `0.4.21` and resolves outside
  the repository.
- **Resolution:** 0.4.21 was uploaded to PyPI on 2026-12-22. The
  `--exclude-newer` cutoff keeps its dependencies at versions that existed then.
  `capture.json` lists every package that was resolved. The published wheel's
  SHA-256 on PyPI is
  `bba3983f1f0eee3a1de6463547c7443a01fdb57ffaabac17c0b57ad5d8d2ffe5`. The
  script does not re-hash the wheel it installs.
- **Commands:** the commands below ran with `bash -c` in a temporary copy of
  the fixtures, with the venv's `bin/` first on `PATH`. For the exact output of
  each, see `capture.json` (temporary paths are replaced with `<work>`).

  ```bash
  cat inbox/clients/order-update.eml
  dead-letter convert inbox --output vault
  find vault -type f | sort
  cat vault/clients/cedar-works-order-4821-revised-delivery.md
  dead-letter convert showcase/renewal-quote.eml --output showcase-out
  find showcase-out -type f | sort
  ```

- **Checks before rendering:** the script stops before rendering if any of these
  fail:
  - every command exits 0 and conversion prints no unexpected output
  - the folder output layout matches the [folder recipe](../folder-to-markdown.md)
  - hidden prompt-injection text and the quoted reply are absent from showcase output
  - the Markdown table, decoded UTF-8 subject, UTC date, and PDF attachment metadata are present, and base64 is absent
  - no source `.eml` changed (SHA-256 recorded in `capture.json`)

  The repository fixtures are copied and never touched.
- **Before/after card:** laid out at 1280×640 CSS pixels and captured at 2×
  (2560×1280) from a default-flag `dead-letter convert showcase/renewal-quote.eml`
  run on [renewal-quote.eml](../fixtures/showcase/renewal-quote.eml). The left
  pane excerpts verbatim lines from the raw `.eml` (marking every omitted run
  with `… N lines not shown …`) and highlights the `display:none` hidden-text
  span and quoted Gmail reply. The right pane shows the complete, verbatim
  converted Markdown output (`q3-renewal-quote-cedar-works.md`), with exact
  `tiktoken` `o200k_base` token counts recorded in `capture.json`.
- **Social card:** laid out at 1280×640 CSS pixels and captured once at 1×,
  with 48 px margins and 18 px mono text. The left column has `readme-logo.png`,
  the name, the line "Email exports to clean, LLM-ready Markdown" and the
  release chip. On the right, the top pane shows header lines and the first
  MIME boundary from `order-update.eml`, the arrow shows the folder `convert`
  command, and the bottom pane shows the YAML front matter of the converted
  file. Both cards fail the run if any pane overflows or reaches 1 MB.

## Regenerate

Do not hand-edit the media or `capture.json`. `captions.json` is reviewed copy,
not generated. To regenerate the rest, run from the repository root:

```bash
python scripts/render_demo.py            # rewrites docs/recipes/demo/
python scripts/render_demo.py --out /tmp/demo --keep-work   # inspect without touching docs
```

You need network access to PyPI, plus uv, bash, `tiktoken` (installed in the
dev extra), and Node with the `playwright` package and its Chromium. This is a
maintainer tool; CI and the test suites do not run it. Update the sizes above
and `captions.json` when regenerating for another release; the tests check that
`captions.json["version"]` matches `capture.json`.
