"""Performance and security-boundary regressions for the core HTML pipeline."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from email.message import EmailMessage
from pathlib import Path
import time

import nh3
import pytest

import dead_letter.core._html_parser as html_parser_mod
import dead_letter.core._pipeline as pipeline_mod
from dead_letter.core.conversation import ConversationResult
import dead_letter.core.html as html_mod
import dead_letter.core.html_conversation as html_conv_mod
import dead_letter.core.html_to_markdown_adapter as adapter_mod
import dead_letter.core.image_filter as image_filter_mod
import dead_letter.core.quotes as quotes_mod
from dead_letter.core import ConvertOptions, convert
from dead_letter.core.render import serialize_markdown
from dead_letter.core.types import ConversationZone, StrippedImageCategory, ZoneKind

BENCH_FIXTURES = Path(__file__).parents[2] / "benchmarks" / "fixtures"


@contextmanager
def _spy_clean_and_parse(monkeypatch: pytest.MonkeyPatch):
    counts = {"clean": 0, "parse": 0}
    orig_clean = nh3.Cleaner.clean
    orig_parse = html_parser_mod.parse_html

    def counted_clean(self, html: str) -> str:
        counts["clean"] += 1
        return orig_clean(self, html)

    def counted_parse(html: str):
        counts["parse"] += 1
        return orig_parse(html)

    monkeypatch.setattr(nh3.Cleaner, "clean", counted_clean)
    for mod in (
        html_parser_mod,
        html_mod,
        html_conv_mod,
        adapter_mod,
        image_filter_mod,
        quotes_mod,
    ):
        monkeypatch.setattr(mod, "parse_html", counted_parse)

    yield counts


def _write_html_eml(path: Path, html: str, *, plain: str = "") -> Path:
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.test>"
    msg["To"] = "Recipient <recipient@example.test>"
    msg["Subject"] = "HTML pipeline regression"
    msg["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
    if plain:
        msg.set_content(plain)
        msg.add_alternative(html, subtype="html")
    else:
        msg.set_content(html, subtype="html")
    path.write_bytes(bytes(msg))
    return path


class TestCore05SignatureSiblingScaling:
    """CORE-05: Layer 4 signature-sibling walks must stay O(N)."""

    def test_2000_plus_adjacent_signature_spans_run_under_100ms(self) -> None:
        html = '<span class="gmail_signature"></span>' * 2500 + '<img src="cid:trailing.png">'

        (result, stripped), elapsed = _best_of_result(
            lambda: image_filter_mod.filter_images(
                html, strip_signature_images=True, strip_tracking_pixels=False
            )
        )
        elapsed_ms = elapsed * 1000

        assert elapsed_ms < 100.0
        assert "<img" not in result
        assert len(stripped) == 1
        assert stripped[0].category is StrippedImageCategory.SIGNATURE_IMAGE
        assert stripped[0].reason == "structural_boundary_extension"
        assert stripped[0].reference == "cid:trailing.png"

    def test_2000_nested_signature_spans_run_under_100ms(self) -> None:
        count = 2000
        html = (
            '<span class="gmail_signature">' * count
            + '<img src="cid:nested.png">'
            + "</span>" * count
        )

        (result, stripped), elapsed = _best_of_result(
            lambda: image_filter_mod.filter_images(
                html, strip_signature_images=True, strip_tracking_pixels=False
            )
        )
        elapsed_ms = elapsed * 1000

        assert elapsed_ms < 100.0
        assert "<img" not in result
        assert [(s.reason, s.reference) for s in stripped] == [
            ("gmail_signature_wrapper", "cid:nested.png")
        ]

    def test_parity_adjacent_separated_and_nested_wrappers(self) -> None:
        # Adjacent wrappers with no text-bearing block between them.
        adjacent_html = (
            '<div class="gmail_signature"><img src="cid:s1.png"></div>'
            '<span class="moz-signature"><img src="cid:s2.png"></span>'
            '<img src="cid:s3.png">'
        )
        adj_out, adj_stripped = image_filter_mod.filter_images(
            adjacent_html, strip_signature_images=True, strip_tracking_pixels=False
        )
        assert "<img" not in adj_out
        assert [(s.reason, s.reference) for s in adj_stripped] == [
            ("gmail_signature_wrapper", "cid:s1.png"),
            ("structural_boundary_extension", "cid:s2.png"),
            ("structural_boundary_extension", "cid:s3.png"),
        ]

        # Two signature wrappers separated by a non-empty block tag:
        # first wrapper stops at the text block; second wrapper still strips its own trailing img.
        separated_html = (
            '<div class="gmail_signature">Sig 1</div>'
            '<div><p>Body paragraph</p><img src="cid:body.png"></div>'
            '<div class="moz-signature">Sig 2</div>'
            '<img src="cid:after-sig2.png">'
        )
        sep_out, sep_stripped = image_filter_mod.filter_images(
            separated_html, strip_signature_images=True, strip_tracking_pixels=False
        )
        assert 'src="cid:body.png"' in sep_out
        assert "after-sig2.png" not in sep_out
        assert [(s.reason, s.reference) for s in sep_stripped] == [
            ("structural_boundary_extension", "cid:after-sig2.png")
        ]

        # Nested signature wrappers keep outer wrapper's reason attribution and avoid duplicates.
        nested_html = (
            '<div class="gmail_signature">'
            '<div class="moz-signature"><img src="cid:inner.png"></div>'
            '<img src="cid:outer.png">'
            "</div>"
        )
        nest_out, nest_stripped = image_filter_mod.filter_images(
            nested_html, strip_signature_images=True, strip_tracking_pixels=False
        )
        assert "<img" not in nest_out
        assert [(s.reason, s.reference) for s in nest_stripped] == [
            ("gmail_signature_wrapper", "cid:inner.png"),
            ("gmail_signature_wrapper", "cid:outer.png"),
        ]

        # Same node matching multiple selectors in the same group is only processed once.
        dual_attr_html = (
            '<div class="gmail_signature" data-smartmail="gmail_signature">'
            '<img src="cid:a.png"></div>'
            '<img src="cid:b.png">'
        )
        dual_out, dual_stripped = image_filter_mod.filter_images(
            dual_attr_html, strip_signature_images=True, strip_tracking_pixels=False
        )
        assert "<img" not in dual_out
        assert [(s.reason, s.reference) for s in dual_stripped] == [
            ("gmail_signature_wrapper", "cid:a.png"),
            ("structural_boundary_extension", "cid:b.png"),
        ]


class TestCore030714PassReduction:
    """CORE-03 / CORE-07 / CORE-14: eliminate redundant sanitize/parse passes."""

    def test_newsletter_reduces_nh3_clean_and_parse_html_calls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = BENCH_FIXTURES / "newsletter__acme-weekly.eml"

        with _spy_clean_and_parse(monkeypatch) as counts:
            res = convert(fixture, options=ConvertOptions(dry_run=True))

        assert res.success is True
        # Previously: nh3.clean=6, parse_html=4. The third parse is the
        # hidden-text walk: this sheet's white button text could match the
        # inline white background, so the pre-check cannot rule hiding out.
        assert counts["clean"] <= 2
        assert counts["parse"] <= 3

    def test_newsletter_with_image_filtering_keeps_reduced_counts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = BENCH_FIXTURES / "newsletter__acme-weekly.eml"

        with _spy_clean_and_parse(monkeypatch) as counts:
            res = convert(
                fixture,
                options=ConvertOptions(
                    dry_run=True,
                    strip_signature_images=True,
                    strip_tracking_pixels=True,
                ),
            )

        assert res.success is True
        assert counts["clean"] <= 2
        assert counts["parse"] <= 3

    def test_gmail_thread_reduces_parse_html_and_skips_quote_detection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = BENCH_FIXTURES / "gmail-html__webhook-thread-4.eml"
        quote_calls = 0
        orig_detect_tree = html_mod.detect_quote_patterns_from_tree

        def spy_detect_tree(tree):
            nonlocal quote_calls
            quote_calls += 1
            return orig_detect_tree(tree)

        monkeypatch.setattr(html_mod, "detect_quote_patterns_from_tree", spy_detect_tree)

        with _spy_clean_and_parse(monkeypatch) as counts:
            res = convert(fixture, options=ConvertOptions(dry_run=True))

        assert res.success is True
        # Previously: parse_html=7; now 1 (segmenter) + 1 per Path A zone (2).
        assert counts["parse"] <= 3
        # Security boundary: outer body sanitize (1) + per-zone Path A sanitizes (2).
        assert counts["clean"] == 3
        # Path A discards quote_patterns, so quote detection should be skipped.
        assert quote_calls == 0

    def test_core_14_shared_cid_retention_avoids_extra_parse_html(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        msg = EmailMessage()
        msg["From"] = "Sender <sender@example.test>"
        msg["To"] = "Recipient <recipient@example.test>"
        msg["Subject"] = "Shared CID test"
        msg["Date"] = "Mon, 02 Mar 2026 09:00:00 +0000"
        msg.set_content("Plain")
        msg.add_alternative(
            '<html><body><p>Body <img src="cid:photo.png" width="400" height="300"></p>'
            '<div class="gmail_signature">'
            '<img src="cid:photo.png">'
            '<img src="cid:sigonly.png">'
            "</div></body></html>",
            subtype="html",
        )
        msg.get_payload()[1].add_related(
            b"PNGDATA1", maintype="image", subtype="png", cid="<photo.png>", filename="photo.png"
        )
        msg.get_payload()[1].add_related(
            b"PNGDATA2", maintype="image", subtype="png", cid="<sigonly.png>", filename="sigonly.png"
        )
        eml = tmp_path / "shared_cid.eml"
        eml.write_bytes(bytes(msg))

        with _spy_clean_and_parse(monkeypatch) as counts:
            res = convert(
                eml,
                options=ConvertOptions(
                    dry_run=True,
                    strip_signature_images=True,
                    strip_tracking_pixels=True,
                ),
            )

        assert res.success is True
        assert res.attachments == ["photo.png"]
        # 1 (image_filter) + 1 (segmenter) + 1 (fallback html_to_markdown); no extra remaining_tree parse.
        assert counts["parse"] == 3


class TestCore07LazyItalicCheck:
    """CORE-07: html_has_italic_nodes runs only when HTML conversion raises."""

    def test_not_called_on_happy_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        called = 0

        def forbidden_or_counted(*args, **kwargs):
            nonlocal called
            called += 1
            return html_mod.html_has_italic_nodes(*args, **kwargs)

        monkeypatch.setattr(pipeline_mod, "html_has_italic_nodes", forbidden_or_counted)

        for name in ("newsletter__acme-weekly.eml", "gmail-html__webhook-thread-4.eml"):
            res = convert(BENCH_FIXTURES / name, options=ConvertOptions(dry_run=True))
            assert res.success is True

        assert called == 0

    def test_called_when_html_to_markdown_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eml = _write_html_eml(
            tmp_path / "italic_fail.eml",
            "<div><p><i>Broken italic</i></p></div>",
            plain="Fallback plain",
        )
        italic_checks = 0
        orig_has_italic = html_mod.html_has_italic_nodes

        def spy_has_italic(html: str, *, already_sanitized: bool = False) -> bool:
            nonlocal italic_checks
            italic_checks += 1
            return orig_has_italic(html, already_sanitized=already_sanitized)

        def failing_html_to_markdown(*_args, **_kwargs):
            raise RuntimeError("synthetic panic")

        monkeypatch.setattr(pipeline_mod, "html_has_italic_nodes", spy_has_italic)
        monkeypatch.setattr(pipeline_mod, "html_to_markdown", failing_html_to_markdown)

        res = convert(eml, options=ConvertOptions(dry_run=True))

        assert res.success is False
        assert res.error_code == "html_markdown_failed"
        assert res.html_repair_available is True
        assert italic_checks == 1


class TestHtmlSanitizationSecurityBoundaries:
    """Security invariant: reconstructed/mutated HTML fragments never skip sanitize_html."""

    def test_path_a_zone_fragments_always_invoke_sanitize_html_and_strip_dangerous_markup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eml = _write_html_eml(
            tmp_path / "path_a_fragment.eml",
            '<div>Outer safe body</div><div class="gmail_quote">Quoted</div>',
        )

        # Simulate a DOM-fragment reconstruction returning unsafe tags/attributes.
        def unsafe_fragment_segmenter(_html: str, *, client_hint: str | None = None, already_sanitized: bool = False):
            assert already_sanitized is True
            return ConversationResult(
                zones=[
                    ConversationZone(
                        kind=ZoneKind.BODY,
                        content=(
                            '<div>Safe body</div>'
                            '<script>alert("xss")</script>'
                            '<a href="javascript:alert(1)" onclick="alert(2)">Click</a>'
                        ),
                        source_kind="html",
                        client_hint="gmail",
                        confidence=0.95,
                    )
                ],
                client_hint="gmail",
                rules_triggered=["gmail_quote"],
            )

        sanitize_calls: list[str] = []
        orig_html_sanitize = html_mod.sanitize_html

        def spy_html_sanitize(html: str) -> str:
            sanitize_calls.append(html)
            return orig_html_sanitize(html)

        monkeypatch.setattr(pipeline_mod, "segment_html_conversation", unsafe_fragment_segmenter)
        monkeypatch.setattr(html_mod, "sanitize_html", spy_html_sanitize)

        res, _parsed, rendered, _diag = pipeline_mod._build_rendered_markdown(
            eml, ConvertOptions(dry_run=True)
        )
        markdown = serialize_markdown(rendered)

        assert res.success is True
        assert len(sanitize_calls) == 1
        assert "<script>" in sanitize_calls[0]
        assert "Safe body" in markdown
        assert "alert" not in markdown
        assert "javascript:" not in markdown
        assert "onclick" not in markdown

    def test_unwrap_italic_tags_repair_path_always_resanitizes_mutated_html(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        eml = _write_html_eml(
            tmp_path / "panic_repair.eml",
            "<div><p><i>Italic text</i></p></div>",
        )
        sanitize_calls: list[str] = []
        orig_html_sanitize = html_mod.sanitize_html

        def spy_html_sanitize(html: str) -> str:
            sanitize_calls.append(html)
            return orig_html_sanitize(html)

        def mutating_unwrap(_html: str, *, already_sanitized: bool = False) -> str:
            return (
                "<html><body><p>Recovered text</p>"
                '<script>alert("xss")</script>'
                '<img src="javascript:alert(1)" onerror="alert(2)">'
                "</body></html>"
            )

        calls = 0

        def panic_then_real(html: str, *, include_raw_html: bool = False, already_sanitized: bool = False, detect_quotes: bool = True):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("html-to-markdown panic during conversion")
            return html_mod.html_to_markdown(
                html,
                include_raw_html=include_raw_html,
                already_sanitized=already_sanitized,
                detect_quotes=detect_quotes,
            )

        monkeypatch.setattr(html_mod, "sanitize_html", spy_html_sanitize)
        monkeypatch.setattr(pipeline_mod, "unwrap_italic_tags", mutating_unwrap)
        monkeypatch.setattr(pipeline_mod, "html_to_markdown", panic_then_real)

        res, _parsed, rendered, _diag = pipeline_mod._build_rendered_markdown(
            eml, ConvertOptions(dry_run=True, allow_html_repair_on_panic=True, include_raw_html=True)
        )
        markdown = serialize_markdown(rendered)

        assert res.success is True
        assert len(sanitize_calls) == 1
        assert "<script>" in sanitize_calls[0]
        assert "Recovered text" in markdown
        assert "<p>Recovered text</p>" in rendered.front_matter["raw_html"]
        assert "<script" not in markdown
        assert "alert" not in markdown
        assert "javascript:" not in markdown
        assert "onerror" not in markdown

    def test_real_path_a_resanitizes_every_reconstructed_zone_fragment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fixture = BENCH_FIXTURES / "gmail-html__webhook-thread-4.eml"
        pipeline_sanitize_calls: list[str] = []
        fragment_sanitize_calls: list[str] = []
        orig_pipeline_sanitize = pipeline_mod.sanitize_html
        orig_html_sanitize = html_mod.sanitize_html

        def spy_pipeline_sanitize(html: str) -> str:
            pipeline_sanitize_calls.append(html)
            return orig_pipeline_sanitize(html)

        def spy_html_sanitize(html: str) -> str:
            fragment_sanitize_calls.append(html)
            return orig_html_sanitize(html)

        monkeypatch.setattr(pipeline_mod, "sanitize_html", spy_pipeline_sanitize)
        monkeypatch.setattr(html_mod, "sanitize_html", spy_html_sanitize)

        res = convert(fixture, options=ConvertOptions(dry_run=True))

        assert res.success is True
        assert len(pipeline_sanitize_calls) == 1
        assert len(fragment_sanitize_calls) == 2

    def test_public_helpers_sanitize_by_default(self) -> None:
        unsafe = '<script>alert(1)</script><i onclick="alert(2)">hi</i><div class="gmail_quote">q</div>'

        md_res = html_mod.html_to_markdown(unsafe, include_raw_html=True)
        assert "alert" not in md_res.markdown
        assert "<script" not in (md_res.raw_html or "")
        assert "onclick" not in (md_res.raw_html or "")

        assert html_mod.html_has_italic_nodes('<script><i>hidden</i></script>') is False
        assert "script" not in html_mod.unwrap_italic_tags(unsafe).lower()

        conv = html_conv_mod.segment_html_conversation(unsafe)
        assert all("script" not in z.content.lower() for z in conv.zones)

    def test_deeply_nested_separate_signature_wrappers_stay_linear(self) -> None:
        # REV-01 regression: deep non-signature nesting with many leaf signature
        # containers in separate wrappers must stay O(N), not O(D * M).
        depth = 4000
        count = 4000
        html = "<div>" * depth + '<div><b class="gmail_signature"></b></div>' * count + "</div>" * depth
        (_out, stripped), elapsed = _best_of_result(
            lambda: image_filter_mod.filter_images(
                html, strip_signature_images=True, strip_tracking_pixels=False
            )
        )
        assert stripped == []
        assert elapsed < 0.25, f"Deep-nested separate signature wrappers took {elapsed:.3f}s"

    def test_threaded_content_sanitizes_fallback_parsed_html_when_filtered_is_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # REV-04 regression: already_sanitized=True must not skip sanitization when
        # filtered_html_body is None and the helper falls back to parsed.html_body.
        from dead_letter.core.types import ParsedEmail

        sanitize_calls: list[str] = []
        orig_sanitize = pipeline_mod.sanitize_html

        def spy_sanitize(html: str) -> str:
            sanitize_calls.append(html)
            return orig_sanitize(html)

        monkeypatch.setattr(pipeline_mod, "sanitize_html", spy_sanitize)
        parsed = ParsedEmail(
            source=Path("/tmp/rev04.eml"),
            subject="Test",
            sender="a@example.com",
            date=None,
            text_body="",
            html_body='<script>alert(1)</script><p>Hi</p><div class="gmail_quote">Old</div>',
            headers={},
            attachments=[],
            attachment_parts=[],
            inline_cid_to_filename={},
            inline_cid_to_data_uri={},
            calendar_parts=[],
            selected_body_kind="html",
        )
        pipeline_mod._threaded_content_from_conversation(
            parsed, ConvertOptions(), filtered_html_body=None, already_sanitized=True
        )
        assert len(sanitize_calls) == 1
        assert "<script>" in sanitize_calls[0]


def _interleaved_best_of(
    small_run: Callable[[], float],
    large_run: Callable[[], float],
    repeats: int = 9,
) -> tuple[float, float]:
    small_samples = []
    large_samples = []
    for index in range(repeats):
        if index % 2:
            large_samples.append(large_run())
            small_samples.append(small_run())
        else:
            small_samples.append(small_run())
            large_samples.append(large_run())
    return min(small_samples), min(large_samples)


def _best_of_result(run, repeats: int = 3):
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        result = run()
        samples.append((time.perf_counter() - started, result))
    elapsed, result = min(samples, key=lambda sample: sample[0])
    return result, elapsed


class TestI321DeepNestingHtmlSplit:
    """#321 item 1: Outlook splits join per-level tags once, O(depth + size)."""

    DEPTH = 1500

    @staticmethod
    def _top_level_outlook(depth: int, payload: int) -> str:
        return (
            "<div>" * depth
            + "<p>" + "x" * payload + "</p>"
            + '<div id="divRplyFwdMsg"><p>From: A</p></div>'
            + "<p>" + "q" * payload + "</p>"
            + "</div>" * depth
        )

    @staticmethod
    def _scoped_outlook(depth: int, payload: int) -> str:
        return (
            '<div class="gmail_quote"><blockquote>hi</blockquote>'
            + "<div>" * depth
            + "<p>" + "x" * payload + "</p>"
            + '<div id="divRplyFwdMsg"><p>From: A</p></div>'
            + "<p>" + "q" * payload + "</p>"
            + "</div>" * depth
            + "</div>"
        )

    def _split_runner(self, payload: int) -> Callable[[], float]:
        tree = html_parser_mod.parse_html(self._top_level_outlook(self.DEPTH, payload))
        root, boundary = tree.body, tree.css_first("#divRplyFwdMsg")

        def run() -> float:
            started = time.perf_counter()
            html_conv_mod._split_node_html(root, boundary)
            return time.perf_counter() - started

        return run

    def _scoped_runner(self, payload: int) -> Callable[[], float]:
        html = self._scoped_outlook(self.DEPTH, payload)

        def run() -> float:
            tree = html_parser_mod.parse_html(html)
            boundary = tree.css_first("#divRplyFwdMsg")
            scope = tree.css_first("div.gmail_quote")
            started = time.perf_counter()
            html_conv_mod._extract_scoped_history(boundary, scope)
            return time.perf_counter() - started

        return run

    def test_top_level_split_cost_does_not_multiply_payload_by_depth(self) -> None:
        # Re-wrapping per level made a 100x payload ~40x slower at this depth;
        # a single join keeps it within a small constant of the depth cost.
        small, large = _interleaved_best_of(
            self._split_runner(10_000), self._split_runner(1_000_000)
        )
        assert large < small * 10, (small, large)

    def test_scoped_history_cost_does_not_multiply_payload_by_depth(self) -> None:
        small, large = _interleaved_best_of(
            self._scoped_runner(10_000), self._scoped_runner(1_000_000)
        )
        assert large < small * 10, (small, large)

    def test_split_drops_ancestors_whose_half_is_empty(self) -> None:
        tree = html_parser_mod.parse_html(
            '<div class="a"><div><div id="divRplyFwdMsg">Q</div></div><p>after</p></div>'
        )
        body, quoted, found = html_conv_mod._split_node_html(
            tree.body, tree.css_first("#divRplyFwdMsg")
        )
        assert found is True
        assert body == ""
        assert quoted == (
            '<body><div class="a"><div><div id="divRplyFwdMsg">Q</div></div>'
            "<p>after</p></div></body>"
        )

    def test_split_reports_absent_quote_as_unsplit(self) -> None:
        tree = html_parser_mod.parse_html("<p>body</p>")
        other = html_parser_mod.parse_html('<div id="divRplyFwdMsg">Q</div>')
        assert html_conv_mod._split_node_html(
            tree.body, other.css_first("#divRplyFwdMsg")
        ) == ("<body><p>body</p></body>", "", False)

    def test_scoped_history_keeps_intermediate_wrappers_and_trailing_siblings(self) -> None:
        tree = html_parser_mod.parse_html(
            '<div class="gmail_quote"><p>keep</p><div class="mid">'
            '<div id="divRplyFwdMsg">B</div><p>tail1</p></div><p>tail2</p></div>'
        )
        fragment = html_conv_mod._extract_scoped_history(
            tree.css_first("#divRplyFwdMsg"), tree.css_first("div.gmail_quote")
        )
        assert fragment == (
            '<div class="gmail_quote"><div class="mid"><div id="divRplyFwdMsg">B</div>'
            "<p>tail1</p></div><p>tail2</p></div>"
        )
        assert tree.body.html == '<body><div class="gmail_quote"><p>keep</p><div class="mid"></div></div></body>'


def _parsed_with_data_uris(uris: dict[str, str]):
    from dead_letter.core.types import ParsedEmail

    return ParsedEmail(
        source=Path("/tmp/i321.eml"),
        subject="s",
        sender="a@example.com",
        date=None,
        text_body="",
        html_body=None,
        headers={},
        attachments=[],
        inline_cid_to_data_uri=uris,
    )


class TestI321InlineImageRewrite:
    """#321 item 2: one re.sub pass with dict lookups rewrites CID references."""

    def test_embeds_strips_and_leaves_unknown_references(self) -> None:
        parsed = _parsed_with_data_uris(
            {"logo": "data:image/png;base64,TE9HTw==", "sig": "data:image/png;base64,U0lH"}
        )
        markdown = (
            "A ![logo](cid:logo) B ![logo again](cid:logo)\n"
            "![signature](cid:sig)  \nC ![x](cid:unknown) [link](cid:sig) "
            "![alt (cid:logo)](cid:other)"
        )
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            markdown, parsed, embed_inline_images=True, stripped_cids={"sig"}
        )
        assert rewritten == (
            "A ![logo](data:image/png;base64,TE9HTw==) B ![logo again](data:image/png;base64,TE9HTw==)\n"
            "C ![x](cid:unknown) [link](cid:sig) "
            "![alt (data:image/png;base64,TE9HTw==)](cid:other)"
        )

    def test_without_embedding_only_stripped_images_change(self) -> None:
        parsed = _parsed_with_data_uris({"logo": "data:image/png;base64,TE9HTw=="})
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            "![logo](cid:logo) ![t](cid:pixel)\nend",
            parsed,
            embed_inline_images=False,
            stripped_cids={"pixel"},
        )
        assert rewritten == "![logo](cid:logo) end"

    def test_spliced_data_uri_containing_cid_reference_is_not_rewritten_again(self) -> None:
        # A hostile content type can put "(cid:...)" inside a data URI.
        hostile = "data:image/png(cid:b);base64,QUFB"
        parsed = _parsed_with_data_uris({"a": hostile, "b": "data:image/png;base64,QkJC"})
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            "![a](cid:a) ![b](cid:b)", parsed, embed_inline_images=True
        )
        assert rewritten == f"![a]({hostile}) ![b](data:image/png;base64,QkJC)"

    def test_spliced_data_uri_containing_stripped_image_is_not_removed(self) -> None:
        hostile = "data:x![t](cid:pixel);base64,QUFB"
        parsed = _parsed_with_data_uris({"a": hostile})
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            "![a](cid:a) ![t](cid:pixel)",
            parsed,
            embed_inline_images=True,
            stripped_cids={"pixel"},
        )
        assert rewritten == f"![a]({hostile}) "

    @staticmethod
    def _rewrite_runner(count: int):
        data_uri = "data:image/png;base64," + "A" * 64
        uris = {f"img{i}@example.test": data_uri for i in range(count)}
        markdown = "\n".join(f"line {i} ![i](cid:img{i}@example.test)" for i in range(count))
        stripped = {f"sig{i}@example.test" for i in range(count)}
        markdown += "\n" + "\n".join(f"![s](cid:sig{i}@example.test)" for i in range(count))
        parsed = _parsed_with_data_uris(uris)

        def run() -> float:
            started = time.perf_counter()
            pipeline_mod._rewrite_inline_image_refs(
                markdown, parsed, embed_inline_images=True, stripped_cids=stripped
            )
            return time.perf_counter() - started

        return run

    def test_cost_grows_linearly_with_embedded_and_stripped_references(self) -> None:
        # Per-CID str.replace and per-CID regex scans grew ~quadratically:
        # 10x the references cost ~100x. One pass stays near 10x.
        # Short data URIs keep payload copying from dominating the CID scan.
        small, large = _interleaved_best_of(
            self._rewrite_runner(300), self._rewrite_runner(3000)
        )
        assert large < small * 30, (small, large)



def _per_character_format_whitespace(text: str) -> str:
    """The pre-#321 implementation, kept as the reference for equivalence."""
    import unicodedata

    if text.isascii():
        return text
    return "".join(
        " " if char == "­" or unicodedata.category(char) == "Cf" else char
        for char in text
    )


class TestI321FormatWhitespaceClass:
    """#321 item 3: format characters are replaced by one precompiled class."""

    def test_matches_per_character_reference_on_every_format_code_point(self) -> None:
        import sys
        import unicodedata

        format_points = [
            chr(point)
            for point in range(sys.maxunicode + 1)
            if unicodedata.category(chr(point)) == "Cf"
        ]
        assert format_points  # the interpreter's database defines Cf
        samples = [*format_points, "­"]
        # Non-Cf neighbours, other control/space categories, and astral text.
        samples += [
            "é", " ", "\u2028", "　", "﻿é", "\U0001f600", "\ud800",
            "\U000e0080", "؛", "⁣x", "a­b", "\x00", "\x7f", "\x85",
            "日本語", "\U00020000",
        ]
        samples += [chr(ord(char) + 1) for char in format_points]
        samples += [chr(ord(char) - 1) for char in format_points]
        for text in samples:
            assert html_conv_mod._format_whitespace(text) == _per_character_format_whitespace(text), (
                hex(ord(text[0]))
            )
        joined = "x".join(samples)
        assert html_conv_mod._format_whitespace(joined) == _per_character_format_whitespace(joined)

    def test_ascii_text_is_returned_unchanged(self) -> None:
        text = "plain ascii -- text"
        assert html_conv_mod._format_whitespace(text) is text

    def test_class_is_not_built_at_import_or_for_short_non_ascii_text(self) -> None:
        import subprocess
        import sys

        # Review C2: a fresh process converting one short non-ASCII message
        # must not pay the full code-point scan; long text still builds it.
        script = (
            "import dead_letter.core.html_conversation as m\n"
            "builder = m._format_characters_re\n"
            "assert builder.cache_info().misses == 0, builder.cache_info()\n"
            "assert m._format_whitespace('ascii only') == 'ascii only'\n"
            "assert m._format_whitespace('a\\u200bb\\u00adc') == 'a b c'\n"
            "assert m._format_whitespace('d\\u2060e') == 'd e'\n"
            "assert builder.cache_info().misses == 0, builder.cache_info()\n"
            "long = 'é\\u200b' * (m._FORMAT_CLASS_BUDGET_CHARS // 2 + 1)\n"
            "assert m._format_whitespace(long) == 'é ' * (m._FORMAT_CLASS_BUDGET_CHARS // 2 + 1)\n"
            "assert builder.cache_info().misses == 1, builder.cache_info()\n"
            "assert m._format_whitespace('d\\u2060e') == 'd e'\n"
            "assert builder.cache_info().misses == 1, builder.cache_info()\n"
        )
        completed = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True, timeout=60
        )
        assert completed.returncode == 0, completed.stderr

    def test_compiled_class_matches_reference_on_every_format_code_point(self) -> None:
        import sys
        import unicodedata

        format_points = [
            chr(point)
            for point in range(sys.maxunicode + 1)
            if unicodedata.category(chr(point)) == "Cf"
        ]
        neighbours = [chr(ord(char) + 1) for char in format_points]
        neighbours += [chr(ord(char) - 1) for char in format_points]
        text = "x".join([*format_points, "­", "é", " ", "\U0001f600", *neighbours])
        compiled = html_conv_mod._format_characters_re()
        assert compiled.sub(" ", text) == _per_character_format_whitespace(text)

    def test_paths_agree_across_the_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        unit = "Réunion​会議­\U000e0041 "
        budget = 1000
        monkeypatch.setattr(html_conv_mod, "_FORMAT_CLASS_BUDGET_CHARS", budget)
        for length in (budget - 1, budget, budget + 1):
            text = (unit * (length // len(unit) + 1))[:length]
            assert not text.isascii()
            html_conv_mod._format_characters_re.cache_clear()
            monkeypatch.setattr(html_conv_mod, "_format_per_character_chars", 0)
            assert html_conv_mod._format_whitespace(text) == _per_character_format_whitespace(text)
            built = html_conv_mod._format_characters_re.cache_info().currsize == 1
            assert built is (length >= budget), length
            # Once built (or once the budget is spent) every later call uses
            # the compiled class and still agrees with the reference.
            short = text[:37]
            assert html_conv_mod._format_whitespace(short) == _per_character_format_whitespace(short)
        html_conv_mod._format_characters_re.cache_clear()

    @staticmethod
    def _per_character_path(monkeypatch: pytest.MonkeyPatch) -> None:
        html_conv_mod._format_characters_re.cache_clear()
        monkeypatch.setattr(html_conv_mod, "_format_per_character_chars", 0)

    def test_chunked_loop_matches_reference_at_every_chunk_boundary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import random

        # Codex review F7: long text goes through the loop in slices; a
        # replacement on either side of any slice edge must land where the
        # unsliced loop puts it.
        alphabet = [
            "a", "é", "ÿ", "会", "議", "日", "\U0001f600", "\U00020000", "\U000e0041",
            "\u00ad", "\u200b", "\u2060", "\ufeff", "\u0600", "\U000e0001", " ", "\u3000",
        ]
        rng = random.Random(7)
        texts = ["".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 60))) for _ in range(300)]
        for size in (1, 2, 3, 5, 8):
            for position in range(3 * size + 2):
                for mark in ("\u00ad", "\u200b", "\U000e0041"):
                    texts.append("会" * position + mark + "\U0001f600" * (3 * size - position + 1))
        texts += ["é" * 40, "\u200b" * 40, "会" * 39 + "\u00ad"]
        try:
            for size in (1, 2, 3, 5, 8, 4096):
                monkeypatch.setattr(html_conv_mod, "_FORMAT_LOOP_CHUNK_CHARS", size)
                for text in texts:
                    self._per_character_path(monkeypatch)
                    assert html_conv_mod._format_whitespace(text) == _per_character_format_whitespace(text), (
                        size, text,
                    )
                    assert html_conv_mod._format_characters_re.cache_info().currsize == 0
        finally:
            html_conv_mod._format_characters_re.cache_clear()

    def test_long_non_ascii_text_keeps_loop_memory_bounded(self) -> None:
        import subprocess
        import sys
        import textwrap

        # A child owns the tracer, including when the parent started tracing
        # at interpreter startup. Measure only the formatter call per case.
        script = textwrap.dedent("""
            import tracemalloc
            import dead_letter.core.html_conversation as formatter

            tracemalloc.stop()
            for suffix, expected_suffix, limit in [("会", "会", 2 << 20), ("\\u200b", " ", 3 << 20)]:
                text = "会" * 499_999 + suffix
                formatter._format_characters_re.cache_clear()
                formatter._format_per_character_chars = 0
                tracemalloc.start()
                result = formatter._format_whitespace(text)
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                assert formatter._format_characters_re.cache_info().currsize == 0
                assert result == "会" * 499_999 + expected_suffix
                assert peak < limit, (suffix, peak, limit)
        """)
        subprocess.run([sys.executable, "-c", script], check=True, timeout=60)


class TestI321HotPathCleanups:
    """#321 item 5: scoped-range filtering, CID reference memo, node creation."""

    @staticmethod
    def _plan_runner(count: int) -> Callable[[], float]:
        html = "<p>top</p>" + (
            '<div class="gmail_quote"><blockquote>q</blockquote>'
            '<div id="divRplyFwdMsg">From: A</div><p>old</p></div>'
        ) * count
        tree = html_parser_mod.parse_html(html)
        wrappers, lines = html_conv_mod._classify_tree(tree.body)

        def run() -> float:
            started = time.perf_counter()
            planned = html_conv_mod._plan_extraction(tree.body, wrappers, lines)
            elapsed = time.perf_counter() - started
            assert len(planned[1]) == count and len(planned[4]) == count
            return elapsed

        return run

    def test_scoped_outlook_filtering_scales_linearly_with_replies(self) -> None:
        # Rebuilding the reply list per scoped boundary was O(S * R): 8x the
        # wrappers cost ~64x. Filtering once with bisect stays near 8x.
        small, large = _interleaved_best_of(
            self._plan_runner(500), self._plan_runner(4000)
        )
        assert large < small * 24, (small, large)

    def test_boundary_nodes_are_created_without_parsing_html(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        calls: list[str] = []
        original = html_conv_mod.parse_html

        def counted(html: str):
            calls.append(html)
            return original(html)

        monkeypatch.setattr(html_conv_mod, "parse_html", counted)
        result = html_conv_mod.segment_html_conversation(
            'x<div class="gmail_quote">Hello there</div>y'
            '<div class="gmail_quote">intro<blockquote>q</blockquote>tail</div>'
        )

        assert len(calls) == 1
        assert [zone.content for zone in result.zones] == [
            '<body>x<div></div>Hello there<div></div>y<div class="gmail_quote">intro<br>tail</div></body>',
            '<div class="gmail_quote"><blockquote>q</blockquote></div>',
        ]

    def test_inline_reference_search_runs_once_per_cid(self) -> None:
        from dead_letter.core.types import AttachmentPart

        class CountingText(str):
            searches = 0

            def __contains__(self, item: object) -> bool:
                type(self).searches += 1
                return super().__contains__(item)

        cids = [f"img{i}" for i in range(20)]
        parsed = _parsed_with_data_uris({cid: f"data:image/png;base64,{cid}" for cid in cids})
        parsed.attachments = [f"{cid}.png" for cid in cids]
        parsed.attachment_parts = [
            AttachmentPart(f"{cid}.png", "image/png", b"x", content_id=cid, disposition="inline")
            for cid in cids
        ]
        parsed.inline_cid_to_filename = {cid: f"{cid}.png" for cid in cids}
        text = CountingText("![a](cid:img0) ![b](data:image/png;base64,img1)")

        retained = pipeline_mod._retain_referenced_inline_attachments(parsed, reference_text=text)

        assert retained.attachments == ["img0.png", "img1.png"]
        assert sorted(retained.inline_cid_to_filename) == ["img0", "img1"]
        # At most a cid: search and a data-URI search per CID, not per pass.
        assert CountingText.searches <= 2 * len(cids)



class TestI321CidReferenceBoundaries:
    """A CID reference match covers one link destination only (#321 review C1)."""

    def test_literal_cid_text_does_not_hide_a_later_embedded_image(self) -> None:
        parsed = _parsed_with_data_uris({"logo": "data:image/png;base64,TE9HTw=="})
        markdown = "Notes mention (cid: something unclosed\n\n![logo](cid:logo) after"
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            markdown, parsed, embed_inline_images=True
        )
        assert rewritten == (
            "Notes mention (cid: something unclosed\n\n"
            "![logo](data:image/png;base64,TE9HTw==) after"
        )

    def test_literal_cid_text_does_not_hide_a_later_bare_reference(self) -> None:
        parsed = _parsed_with_data_uris({"logo": "data:image/png;base64,TE9HTw=="})
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            "see (cid:(cid:logo) and (cid:logo)", parsed, embed_inline_images=True
        )
        assert rewritten == (
            "see (cid:(data:image/png;base64,TE9HTw==) and (data:image/png;base64,TE9HTw==)"
        )

    def test_literal_cid_text_does_not_hide_a_later_stripped_image(self) -> None:
        parsed = _parsed_with_data_uris({})
        markdown = "Literal (cid: text\n![t](cid:pixel)\nend"
        rewritten = pipeline_mod._rewrite_inline_image_refs(
            markdown, parsed, embed_inline_images=False, stripped_cids={"pixel"}
        )
        assert rewritten == "Literal (cid: text\nend"
