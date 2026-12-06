"""Offline regression tests for scripts/check_doc_anchors.py and repo anchors."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_doc_anchors as anchors


class DocAnchorTests(unittest.TestCase):
    def test_github_slug_handles_emoji_code_links_combining_marks_and_punctuation(self):
        self.assertEqual(anchors.github_slug("📦 Install"), "-install")
        self.assertEqual(anchors.github_slug("🚀 Quick Start"), "-quick-start")
        self.assertEqual(
            anchors.github_slug("`POST /api/mbox/uploads` (0.4.11)"),
            "post-apimboxuploads-0411",
        )
        self.assertEqual(
            anchors.github_slug("MCP: bounded `convert_mbox`"),
            "mcp-bounded-convert_mbox",
        )
        self.assertEqual(anchors.github_slug("See [Guide](guide.md) now"), "see-guide-now")
        # Combining acute accent (U+0301, category Mn) preserved alongside base letter.
        self.assertEqual(anchors.github_slug("Cafe\u0301 guide"), "cafe\u0301-guide")

    def test_extract_anchors_handles_duplicates_fences_and_html_ids(self):
        doc = """
# Overview

```markdown
## Fake Heading Inside Fence
```

~~~text
## Another Fake Heading
~~~

## Notes
## Notes
<a id="custom-id"></a>
"""
        found = anchors.extract_anchors(doc)
        self.assertIn("overview", found)
        self.assertIn("notes", found)
        self.assertIn("notes-1", found)
        self.assertIn("custom-id", found)
        self.assertNotIn("fake-heading-inside-fence", found)
        self.assertNotIn("another-fake-heading", found)

    def test_check_files_validates_relative_github_titles_and_wrapped_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            docs.mkdir()
            target = docs / "guide.md"
            target.write_text("# Guide\n\n## Compressed input\n", encoding="utf-8")

            source = root / "README.md"
            source.write_text(
                "\n".join(
                    [
                        "# Top",
                        "",
                        "See [relative ok](docs/guide.md#compressed-input).",
                        'See [titled ok](docs/guide.md#compressed-input "Guide title").',
                        'See [same-file titled](#top "Top heading").',
                        "See [wrapped",
                        "link](docs/guide.md#compressed-input).",
                        "See [gh main ok](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/guide.md#compressed-input).",
                        "Ignore inline code `[bad](docs/guide.md#does-not-exist)`.",
                        "Ignore line link [line](docs/guide.md#L1-L2).",
                        "Bad relative: [broken](docs/guide.md#missing-anchor).",
                        "Bad wrapped:",
                        "[wrapped broken",
                        "link](docs/guide.md#bad-wrapped).",
                        "Bad gh main: [broken gh](https://github.com/BigCactusLabs/dead-letter/blob/main/docs/guide.md#stale-fragment).",
                    ]
                ),
                encoding="utf-8",
            )

            checked, issues = anchors.check_files([source], root=root)
            self.assertEqual(checked, 8)
            self.assertEqual(len(issues), 3)
            self.assertEqual(
                [i.raw_target for i in issues],
                [
                    "docs/guide.md#missing-anchor",
                    "docs/guide.md#bad-wrapped",
                    "https://github.com/BigCactusLabs/dead-letter/blob/main/docs/guide.md#stale-fragment",
                ],
            )
            self.assertEqual(issues[1].line, 13)

    def test_load_files_from_reads_workflow_inventory_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "README.md").write_text("# Hi\n", encoding="utf-8")
            list_file = root / "docs-files.txt"
            list_file.write_text("README.md\n\nmissing.md\n", encoding="utf-8")
            loaded = anchors.load_files_from(list_file, root=root)
            self.assertEqual(loaded, [(root / "README.md").resolve()])

    def test_repository_maintained_markdown_anchors_are_valid(self):
        files = anchors.inventory_maintained_markdown(ROOT)
        self.assertGreater(len(files), 20)
        checked, issues = anchors.check_files(
            files, root=ROOT, required_anchors=anchors.REQUIRED_PUBLIC_ANCHORS
        )
        self.assertGreater(checked, 50)
        self.assertEqual(issues, [], f"Broken markdown anchors: {issues}")


if __name__ == "__main__":
    unittest.main()
