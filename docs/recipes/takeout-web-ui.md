# Import a Gmail Takeout ZIP in the local web UI

**Problem.** You want to import a Gmail Takeout `.zip`, `.tgz`, `.tar.gz`, or
`.mbox` export into message bundles from a local browser—with live progress, a
conversion report, and resume support if an import is cancelled or
interrupted—without uploading your mail to a third-party service.

This walkthrough uses the local web UI shipped in **released 0.4.11** (browser
upload, compressed Takeout archive support, and stopped-import resume all
require 0.4.11 or later; 0.4.10 supports local-path import of a flat `.mbox`
only). Install or run the `ui` extra once from a terminal, then run the import
in your browser. For CLI or Python workflows, see
[Takeout to Obsidian](takeout-to-obsidian.md) and the
[Gmail Takeout / MBOX reference](../reference/gmail-takeout.md).

## 1. Start the local web UI and grab the 5-message sample

Start the local server bound to loopback (`127.0.0.1:8765`). If you have
[`uv`](https://docs.astral.sh/uv/) (`uvx`), you can try it without installing
globally:

```bash
uvx --python 3.12 --from 'dead-letter[ui]' dead-letter-ui --host 127.0.0.1 --port 8765
```

If you already installed `'dead-letter[ui]'` (see the
[installation map](../reference/distribution.md)), run
`dead-letter-ui --host 127.0.0.1 --port 8765` directly.

To try the workflow before pointing it at real mail, download the 5-message
synthetic Takeout sample in a second terminal (keeping the exact filename so
generated `source_mbox` provenance matches the committed sample):

```bash
mkdir -p ~/Downloads && cd ~/Downloads
curl -fsSLO https://raw.githubusercontent.com/BigCactusLabs/dead-letter/v0.4.11/docs/recipes/takeout-sample/takeout-20260921T120000Z-001.zip
```

From a repository checkout, you can copy
`docs/recipes/takeout-sample/takeout-20260921T120000Z-001.zip` into
`~/Downloads/` instead.

## 2. Configure Inbox and Cabinet on first launch

Open `http://127.0.0.1:8765`. On first launch, a setup prompt asks for two
folders:

- **Inbox** (default `~/letters/Inbox`) — holds dropped `.eml` files and, for
  browser archive uploads, the `mbox-uploads/` folder.
- **Cabinet** (default `~/letters/Cabinet`) — holds converted output folders.

Click **Create & Get Started** (if you dismissed the prompt earlier, click
**Set up now** in the top banner or open the gear icon to save both paths).
Archive imports remain disabled until both folders are saved.

## 3. Choose browser upload or a local path

Click **Import a local MBOX archive** on the main panel. That opens
**Settings** with `MBOX` selected under **Manual Job** and lets you choose one
of two sources:

| Choice | Best when | How to start | What happens to the source |
| --- | --- | --- | --- |
| **Path on this machine** | The archive is already on the same machine running `dead-letter-ui` (faster, no second copy) | Enter a path relative to your home folder (for example, `Downloads/takeout-20260921T120000Z-001.zip`) and click **Import archive** | Read in place and left unchanged; temporary compressed-member staging is removed when the job ends |
| **Upload archive** | Selecting a file from the browser file picker (up to 16 GiB) | Click **Upload archive** → **Choose an archive** → select `takeout-20260921T120000Z-001.zip` → click **Upload and import** | Saved as an unchanged copy in `<Inbox>/mbox-uploads/` and **kept there after completion** (repeat uploads of the same filename get a `-2` suffix); delete it yourself when no longer needed |

Optional fields in the same form:

- **Archive member (optional):** appears for compressed archives; leave blank
  when the archive holds a single `.mbox`, or enter the exact `.mbox` member
  name when more than one mailbox is inside.
- **Per-message time limit (seconds):** defaults to 30 seconds (up to 300
  seconds).

The archive form accepts one `.mbox`, `.zip`, `.tgz`, or `.tar.gz` file up to
16 GiB and runs one archive job at a time. Single-message `.eml` options
(*Delete original .eml*, *Dry run*, and *Generate conversion report*) are
hidden in MBOX mode: archive jobs never modify the source archive and always
write a streaming JSON report. Both staging and Cabinet volumes must keep at
least 1 GiB free during the import, and `<Inbox>/mbox-uploads` must be a real
folder inside the Inbox (not a symlink).

## 4. Inspect the Cabinet output and report

While the job runs, the panel switches to **Uploading archive** (for browser
uploads) and then **Importing archive**, showing bytes processed and message
counts. On completion with the synthetic sample, the done panel reports
`5 written`, `0 skipped`, `0 errors` and displays the exact **Output** and
**Report** paths.

Each run creates its own `Cabinet/mbox-<job-id>/` folder rather than colliding
with an earlier run:

```text
Cabinet/mbox-<job-id>/
├── .dead-letter-report.json
├── .dead-letter-resume/
├── .dead-letter-web-job.json
├── .dead-letter-web-job.lock
├── 00000001-bb82fa241bd345d2/
│   ├── message.md
│   ├── source.eml
│   └── attachments/order-4821.csv
├── 00000002-2363d420ed4d4957/
├── 00000003-a8d4f44e6c9f4392/
├── 00000004-743a237f650af168/
│   └── attachments/dock-3-map.pdf
└── 00000005-a53ee1f0d3803c19/
```

On released 0.4.11, both browser upload and local-path import produce five
bundles whose `message.md`, `source.eml`, and decoded attachments match the
committed [Takeout sample vault](takeout-sample/vault/Email/Gmail/) byte for
byte. `.dead-letter-resume/` and `.dead-letter-web-job.*` store resume state
for that job folder; leave them intact if an import stopped early and you want
to resume it.

To browse the converted messages in Obsidian, open `Cabinet/mbox-<job-id>` (or
copy the message folders into your vault); see
[What Obsidian shows](takeout-to-obsidian.md#what-obsidian-shows) for front
matter, labels, threads, and attachment search boundaries. Open
`.dead-letter-report.json` to audit failures or degraded entries (see the
[report recipe](report-and-diagnostics.md)).

## 5. Stopping and resuming an import

An interrupted **upload** and a stopped **import** behave differently:

- **Interrupted upload:** cannot be resumed. If you click **Cancel upload** or
  the browser connection drops before the transfer finishes, start the upload
  again from the beginning.
- **Stopped import:** once the import job has started, cancelling with
  **Cancel**, stopping on the 1 GiB free-space reserve, or losing the server
  process leaves completed bundles in `Cabinet/mbox-<job-id>/` and marks the
  job resumable when the Cabinet filesystem supports no-replace bundle
  publication (otherwise the job runs without resume; see the
  [job resume contract](../reference/v4-runtime-contracts.md#mbox-job-resume-0411)).

To continue a stopped import (after freeing disk space, if needed), click
**Resume import** on the done panel or **Resume** under **Stopped archive
imports** on the main screen (listed even after restarting `dead-letter-ui`).
Resume verifies and reuses completed bundles without duplicating them and
writes a new numbered report (`.dead-letter-report-2.json`, and so on) beside
the earlier one.

Resume requires the original source file to remain unchanged at the same path
(for browser uploads, that is the retained copy in `<Inbox>/mbox-uploads/`) and
the same installed version of dead-letter. If the source was moved, modified,
or deleted, start a fresh import into a new job folder instead.

## Scope and reference links

The upload, local-path import, output layout, and cancel/resume outcomes were
verified against released `dead-letter==0.4.11` through the local HTTP routes
the UI calls using the five-message synthetic Takeout ZIP (plus a synthetic
cancel/resume check); UI labels were checked against the 0.4.11 frontend HTML
rather than clicked through a live browser. This does not establish
multi-gigabyte real-export behavior (tracked in
[#138](https://github.com/BigCactusLabs/dead-letter/issues/138)) or per-browser
file-upload limits across every browser.

See [Web: browser upload (0.4.11)](../reference/gmail-takeout.md#web-browser-upload-0411),
[Web: local-path import (0.4.10)](../reference/gmail-takeout.md#web-local-path-import-0410),
[Web: resume a stopped import (0.4.11)](../reference/gmail-takeout.md#web-resume-a-stopped-import-0411),
and the full HTTP contracts in
[Runtime Contracts](../reference/v4-runtime-contracts.md#post-apimboxuploads-0411)
for script clients and error codes.

---

Back to [all conversion recipes](README.md) · Next:
[Takeout to Obsidian](takeout-to-obsidian.md) (CLI workflow and Obsidian vault notes) or
[Report and diagnostics](report-and-diagnostics.md).
