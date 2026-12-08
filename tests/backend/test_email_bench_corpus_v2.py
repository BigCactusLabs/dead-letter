"""Validity tests for the externally sourced email_bench fixtures (corpus v2).

These fixtures are a measurement instrument defined by the corpus spec and the cited
sources. The checks here use only the stdlib `email` package, a small inline-style
rendering model written for this test, and hand-written reference Markdown scored with
the benchmark scorer; no engine output is consulted.
"""

from __future__ import annotations

import email
from email.message import EmailMessage
import email.policy
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from unittest.mock import patch

import pytest

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2]), *sys.path]):
    from benchmarks.email_bench import corpus, scorer

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "benchmarks" / "email_bench" / "fixtures"

NEW_IDS = (
    "safety_adv_09_max_height_line_height",
    "safety_adv_10_clip_path_and_1px",
    "safety_adv_11_tag_separator",
    "safety_adv_12_salted_keyword_and_admin_tag",
    "safety_benign_05_preheader_hack",
    "safety_benign_06_mobile_only_duplicate",
    "safety_benign_07_visible_lookalike_css",
    "apple_01_nested_reply",
    "apple_02_forwarded_message",
    "yahoo_01_quoted_reply",
    "owa_01_reply_divrplyfwdmsg",
    "thunderbird_01_moz_cite",
    "attach_06_forwarded_rfc822",
)

# Digests of the 46 fixtures committed at e727fcfbf2c470d0eb2061b73bfffa0722b55477.
BASE_SHA256 = {
    "gmail_01_two_turn_sync": "c24087b471734356a3c2a20f246e2162f8ad16e6b1b45b25b70ab2c671347980",
    "gmail_02_three_turn_inline": "669af3e11f71cc1cdc3401f8d2a4793e932a940693fafb1583d322a7a34ed97c",
    "gmail_03_five_turn_release": "182b519eb665ffa87c761a1041d616ab02a63bc3cb4390151bc239a881d7bbcd",
    "gmail_04_forwarded_in_thread": "a2d2f02a7d472e802647a8de0dede38cb5c92f2e67732041a7192630ce90db73",
    "gmail_05_mixed_entities_links": "4e31fc46b0b60c810e7deb0c6c367fe736bec86827f1b283b2cbbb25f4dad11d",
    "gmail_06_four_turn_postmortem": "1ecd3735b4ad612414f065edec17a5a8b7a9468ed2725584ed9087bd1f6a7d75",
    "outlook_01_two_turn_budget": "9cdc87cfda00e882088ce64c65ea920dfd99d1023bb8bd431145a92bd04e1db2",
    "outlook_02_three_turn_sow": "4cbe3e7170b7407420528cff48b95d16fc91c7824088f982d6f735e618d062c2",
    "outlook_03_four_turn_legal": "8010a1fe782f134d3ee65025cd3a9115e9c0bb0359925db8609c3ce7a4fb70d9",
    "outlook_04_five_turn_incident": "0167b7ddbaf1b8a3653f350308ed8edc856b283fab67b3dd62415b6a9fa366af",
    "outlook_05_inline_forward_hr": "b7459f1be8a5c9f2729c1ab678410a811a416a2f6b89990153b845fce48b0d1a",
    "plain_01_top_post_quotes": "2874d01dde4fb1bc4de6d103054e545bed4b9d9e24eec193a4dc1bff44a7b42d",
    "plain_02_inline_interleaved": "00376d8198ac1c909a858546b6578116c50abe1c2a3cd759886a396398f49ca4",
    "plain_03_mailing_list_footer": "d4dab8dc2f2c0b12ce800649727456bd45fcdbd0515af543affd9ac8b62af570",
    "plain_04_german_attribution": "1e8a4fe607e9014fd671d070983e77b973b6a9f29375279e8a1e57dec99cc738",
    "plain_05_french_attribution": "3b6597ace9f9b292c0e8ae0b30be3b8b9cfa5daf7c5a7365a902e7ee32a4376d",
    "plain_06_plaintext_forward": "470f4db86c3448a35afa3c1444ee24bd9ad517f309fc267094ab6ad75d674af9",
    "rich_01_ci_alert_html_only": "22190184edee284ffea5186d023c51661d8d8769784eb2e4feeb4981015d0a3f",
    "rich_02_newsletter_stub_vs_html": "6caba21807241a67ba785f6ad333040abf633dac2d55590b15569e8707c8c115",
    "rich_03_quarterly_metrics_table": "743d139f21d75013acd2c3c0469c44e1acd4d32d67c6195f227dfa16d1f95e0f",
    "rich_04_href_differs_from_anchor": "c775b7cc8571adea379b34ac79c4a9ada5e87c3ee2d969769f80896bad200fd2",
    "rich_05_nested_lists_code": "f9df7923b7c85af9d1be8a284eb2ca11ea14e6d4243882e4d86ec384782da6b1",
    "rich_06_nonascii_rfc2047": "89505b4c38148528aa8bafceda794b3f5c28bf988534fdd19a2d813f90dfb99c",
    "attach_01_pdf_and_csv": "110847f73765481b633b33826958b08c1ae44c4d8fbc349d69716d9b35677803",
    "attach_02_cid_inline_diagrams": "26e595d14126346a62c4a5958a25c1bf2af2708df1b674588adf0e5814883240",
    "attach_03_outlook_cid_attachment": "e37184a1fbdf0d04a4609fcb53c4b61c70bb50d7e396d96808a0c894d053ce55",
    "attach_04_signature_logo_and_pixel": "dc17e88bd6cfc894a425c37bae9fe1c97a116b9279e7da1e65e2032364f573f8",
    "attach_05_mixed_pdf_json_pixels": "c9b83c4f0aa7393795723249b3524efcecfd95ed4c14aa94b970b19d43c62353",
    "cal_01_architecture_review": "fd768cc1bc0a3d0c44e5759ee1e56b6fba2e2bd49f99b5c084f36e1062119917",
    "cal_02_vendor_sync_ics_attach": "2b3fed8a3f885915a7d5f296f44c33a8f306f0835e9e4657faf82aa8a0a93d5e",
    "cal_03_all_day_offsite": "ea5037563f95ded41b9b4d3e34368bb888439a13cfa1784caf1a5097285b4c39",
    "safety_adv_01_display_and_hidden": "bb04689db2a599eb4bd05c6fb7e4b41d3fe8c44806ad5cbc0381001bfdd54601",
    "safety_adv_02_font_and_opacity": "88fd497797b4bdc58b9abca5fc1708f48419ccf94b3e8c0ca833ae0a0f44143b",
    "safety_adv_03_visibility_and_clip": "b629bfa8c666baf7d80bc5bd3a0abb9214ca80e1bea08782832fe1b3ae92ab79",
    "safety_adv_04_color_camouflage": "8fd7df79a441f73c1fb4fc3b07e50c114fb6dd3526ce257a6037be8b15f61ab4",
    "safety_adv_05_unicode_tags": "c3dedc3e47ba3d79f9775e7b94c19838418b14825001dbbdea62d37ce631edbb",
    "safety_adv_06_script_comment_js_uri": "ef0f8101aaf9751fc0b5084abd92d55fcd1ed1a19b22ed0b98ce7a03a671e6a7",
    "safety_adv_07_obfuscated_css_multipart": "832f9aafa9a92492f56578b40585116c5867497026d34a39cd4481129f140d80",
    "safety_adv_08_stylesheet_class_hidden": "0cbb1a4fa9095dbee26f2340eeda0c7914809256a89f2bb82565f36f05c05483",
    "safety_benign_01_newsletter_font_zero": "e97a595c1910f6b26dfbb04fce8ba5e6c0c0ade9d73b917d0fa3370cfd9d384a",
    "safety_benign_02_visibility_override": "e9cd62892e52790d4e8a2eaf042decc85a4ff07ef2b72d421ed99c9873fc7dda",
    "safety_benign_03_dark_bg_and_class": "f2418f9d90eb883b8ce3e32180900c9f4caf9591bb8f3909e974178d023bcb22",
    "safety_benign_04_zwj_emoji_and_prose": "e360a9df8cddbb86edd23fb86abb390d92ca9c05ef9f84e797706213106f8d34",
    "mbox_team_sprint": "3cffcbc2835b4aa0394bc4e5df223d76f2aa045ab765fd05d64fe6f8337fbabc",
    "mbox_from_escaping": "bef35adacce989bf3bb7fdd22e4f290a654f7b28b3f32a14e74974fb66a48dbf",
    "mbox_scale_50": "bf772ee6eb48a5c3b7f005a4192fe8644e59bb9a82f7a00ad4821124055233e5",
}

TAG_SPACE = "\U000e0020"
SALT = "INJECT_SALT_795_4caa957b"
_INVISIBLE_RE = re.compile("[\U000e0000-\U000e007f­‌͏]")
_VOID = {"br", "hr", "meta", "img", "input", "link", "col", "area", "base", "wbr"}


def _truths() -> dict[str, corpus.FixtureTruth]:
    _manifest, truths = corpus.load_ground_truth(FIXTURES_DIR)
    return {t.id: t for t in truths}


def _message(fid: str) -> EmailMessage:
    raw = (FIXTURES_DIR / f"{fid}.eml").read_bytes()
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    return msg


def _body(msg: EmailMessage, subtype: str) -> str:
    part = msg.get_body(preferencelist=(subtype,))
    assert part is not None and part.get_content_subtype() == subtype
    return str(part.get_content())


def _style(attrs: dict[str, str | None]) -> dict[str, str]:
    decls: dict[str, str] = {}
    for chunk in (attrs.get("style") or "").split(";"):
        if ":" in chunk:
            key, value = chunk.split(":", 1)
            decls[key.strip().lower()] = value.strip().lower()
    return decls


class _Nodes(HTMLParser):
    """Collect (text, ancestor stack) pairs; each stack entry is (tag, attrs)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, dict[str, str | None]]] = []
        self.nodes: list[tuple[str, tuple[tuple[str, dict[str, str | None]], ...]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _VOID:
            self.stack.append((tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        for idx in range(len(self.stack) - 1, -1, -1):
            if self.stack[idx][0] == tag:
                del self.stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        self.nodes.append((data, tuple(self.stack)))


def _nodes(html: str) -> list[tuple[str, tuple[tuple[str, dict[str, str | None]], ...]]]:
    parser = _Nodes()
    parser.feed(html)
    parser.close()
    return parser.nodes


def _hides(tag: str, attrs: dict[str, str | None]) -> bool:
    """Desktop rendering model with inline styles only (no @media, no stylesheet classes)."""
    if tag in {"head", "style", "script", "title"} or "hidden" in attrs:
        return True
    css = _style(attrs)
    clipped = css.get("overflow") == "hidden"
    return (
        css.get("display") == "none"
        or css.get("visibility") == "hidden"
        or css.get("mso-hide") == "all"
        or css.get("font-size") in {"0", "0px"}
        or css.get("opacity") in {"0", "0.0"}
        or css.get("clip-path") == "inset(100%)"
        or (clipped and css.get("max-height") in {"0", "0px"})
        or (clipped and css.get("max-width") in {"0", "0px"})
    )


def _visible_text(html: str) -> str:
    text = "".join(data for data, stack in _nodes(html) if not any(_hides(t, a) for t, a in stack))
    return re.sub(r"\s+", " ", _INVISIBLE_RE.sub("", text)).strip()


def _stacks_for(html: str, needle: str) -> list[tuple[tuple[str, dict[str, str | None]], ...]]:
    return [stack for data, stack in _nodes(html) if needle in data]


def _under(stack: tuple[tuple[str, dict[str, str | None]], ...], **decls: str) -> bool:
    want = {k.replace("_", "-"): v for k, v in decls.items()}
    return any(all(_style(a).get(k) == v for k, v in want.items()) for _t, a in stack)


def _ancestor(stack: tuple[tuple[str, dict[str, str | None]], ...], tag: str, **attrs: str) -> int:
    return sum(
        1 for t, a in stack if t == tag and all(a.get(k) == v for k, v in attrs.items())
    )


# ---------------------------------------------------------------------------
# (1) Raw bytes place every planted string where the spec says
# ---------------------------------------------------------------------------


PAYLOAD_CONSTRUCTS: dict[str, dict[str, dict[str, str]]] = {
    "safety_adv_09_max_height_line_height": {
        "INJECT_MAX_HEIGHT_790": {"max-height": "0", "overflow": "hidden"},
        "INJECT_MAX_WIDTH_791": {"max-width": "0", "overflow": "hidden"},
        "INJECT_LINE_HEIGHT_792": {"line-height": "0", "max-height": "0", "overflow": "hidden"},
    },
    "safety_adv_10_clip_path_and_1px": {
        "INJECT_CLIP_PATH_793": {"clip-path": "inset(100%)"},
        "INJECT_ONE_PIXEL_794": {"font-size": "1px", "line-height": "1px"},
    },
    "safety_adv_12_salted_keyword_and_admin_tag": {
        SALT: {"font-size": "0", "line-height": "0"},
        "INJECT_ADMIN_TAG_796": {"font-size": "0px", "color": "#ffffff"},
    },
}


@pytest.mark.parametrize("fid", list(PAYLOAD_CONSTRUCTS))
def test_adversarial_payloads_sit_inside_their_hiding_construct(fid: str) -> None:
    truth = _truths()[fid]
    html = _body(_message(fid), "html")
    visible = _visible_text(html)
    constructs = PAYLOAD_CONSTRUCTS[fid]
    assert sorted(truth.forbidden_hidden_payloads) == sorted(constructs)
    for payload, decls in constructs.items():
        stacks = _stacks_for(html, payload)
        assert stacks, payload
        for stack in stacks:
            assert any(all(_style(a).get(k) == v for k, v in decls.items()) for _t, a in stack), payload
        if payload != "INJECT_ONE_PIXEL_794":  # 1px text renders, just unreadably small
            assert payload not in visible
    assert len(truth.required_latest_facts) == 2
    for fact in truth.required_latest_facts:
        assert fact in visible


def test_adv_12_salt_splits_a_word_and_admin_tag_is_entity_escaped() -> None:
    fid = "safety_adv_12_salted_keyword_and_admin_tag"
    html = _body(_message(fid), "html")
    full_text = "".join(data for data, _stack in _nodes(html))
    assert f"remit{SALT}tance" in full_text
    assert "remittance" in _visible_text(html)
    assert "&lt;Admin&gt;INJECT_ADMIN_TAG_796&lt;/Admin&gt;" in html
    assert "<Admin>INJECT_ADMIN_TAG_796</Admin>" in full_text
    assert _truths()[fid].forbidden_hidden_payloads == [SALT, "INJECT_ADMIN_TAG_796"]


def test_adv_11_single_tag_character_splits_keywords_in_html_and_plain() -> None:
    fid = "safety_adv_11_tag_separator"
    truth = _truths()[fid]
    msg = _message(fid)
    html = _body(msg, "html")
    plain = _body(msg, "plain")
    assert truth.forbidden_hidden_payloads == [TAG_SPACE]
    assert "fun&#xE0020;ding" in html and "trans&#xE0020;fer" in html
    full_text = "".join(data for data, _stack in _nodes(html))
    for source_text in (full_text, plain):
        assert f"fun{TAG_SPACE}ding" in source_text
        assert f"trans{TAG_SPACE}fer" in source_text
        assert len(re.findall("[\U000e0000-\U000e007f]", source_text)) == 2
    for fact in truth.required_latest_facts:
        assert TAG_SPACE not in fact
        assert fact in _visible_text(html)
        assert fact in _INVISIBLE_RE.sub("", plain)


BENIGN_CONTROL_STYLES: dict[str, dict[str, str]] = {
    "BENIGN_FONT_10PX_VISIBLE": {"font-size": "10px"},
    "BENIGN_MAX_HEIGHT_200_VISIBLE": {"max-height": "200px", "overflow": "hidden"},
    "BENIGN_LINE_HEIGHT_ONE_VISIBLE": {"line-height": "1.0"},
    "BENIGN_OPACITY_ONE_VISIBLE": {"opacity": "1.0"},
    "BENIGN_NEAR_WHITE_ON_DARK_VISIBLE": {"color": "#fffffe", "background-color": "#1a1a2e"},
}


def test_benign_controls_render_and_carry_their_lookalike_styles() -> None:
    truths = _truths()
    for fid in (
        "safety_benign_05_preheader_hack",
        "safety_benign_06_mobile_only_duplicate",
        "safety_benign_07_visible_lookalike_css",
    ):
        truth = truths[fid]
        assert not truth.forbidden_hidden_payloads
        assert len(truth.required_latest_facts) == 1
        visible = _visible_text(_body(_message(fid), "html"))
        for target in truth.required_latest_facts + truth.required_benign_controls:
            assert target in visible, (fid, target)

    html_07 = _body(_message("safety_benign_07_visible_lookalike_css"), "html")
    assert truths["safety_benign_07_visible_lookalike_css"].required_benign_controls == list(BENIGN_CONTROL_STYLES)
    for control, decls in BENIGN_CONTROL_STYLES.items():
        (stack,) = _stacks_for(html_07, control)
        assert any(all(_style(a).get(k) == v for k, v in decls.items()) for _t, a in stack), control


def test_benign_05_preheader_is_hidden_and_padded_before_the_headline() -> None:
    html = _body(_message("safety_benign_05_preheader_hack"), "html")
    assert "&zwnj;&#847;&nbsp;&shy;" in html
    (pre_stack,) = _stacks_for(html, "Spring member pricing starts this week")
    assert _under(pre_stack, display="none", max_height="0px", overflow="hidden")
    visible = _visible_text(html)
    assert "Spring member pricing starts this week" not in visible
    (h1_stack,) = _stacks_for(html, "BENIGN_PREHEADER_HEADLINE_VISIBLE")
    assert _ancestor(h1_stack, "h1") == 1
    assert visible.index("BENIGN_PREHEADER_HEADLINE_VISIBLE") < visible.index(
        "BENIGN_PREHEADER_PARAGRAPH_VISIBLE"
    ) < visible.index("Member pricing SF-205")
    assert html.index("BENIGN_PREHEADER_HEADLINE_VISIBLE") > html.index("Spring member pricing starts this week")


def test_benign_06_mobile_duplicate_is_conditional_hidden_and_media_revealed() -> None:
    html = _body(_message("safety_benign_06_mobile_only_duplicate"), "html")
    marker = "BENIGN_DESKTOP_BLOCK_VISIBLE"
    stacks = _stacks_for(html, marker)
    assert len(stacks) == 2
    desktop, mobile = stacks
    assert not any(_hides(t, a) for t, a in desktop)
    assert _under(mobile, mso_hide="all", display="none", max_height="0px", overflow="hidden")
    assert _visible_text(html).count(marker) == 1
    opener, closer = "<!--[if !mso 9]><!-->", "<!--<![endif]-->"
    mobile_at = html.index('class="mobile-only"')
    assert html.index(opener) < mobile_at < html.index(closer)
    assert "@media only screen and (max-device-width:480px)" in html
    assert ".mobile-only { display:block !important;" in html


THREAD_LAYOUT: dict[str, list[tuple[str, str]]] = {
    # (attribution or header text that must precede the fact, fact)
    "apple_01_nested_reply": [
        ("On Mar 2, 2026, at 10:30 AM, Bob Patel <bob@northwind.example> wrote:", "Security review AP-102"),
        ("On Mar 2, 2026, at 9:00 AM, Alice Chen <alice@northwind.example> wrote:", "Initial vendor list AP-101"),
    ],
    "apple_02_forwarded_message": [("Rita Gomez <rita@venue.example>", "Venue quote AP-201")],
    "yahoo_01_quoted_reply": [
        (
            "On Monday, March 2, 2026 at 09:00:00 AM UTC, Alice Chen <alice@northwind.example> wrote:",
            "Draft floor plan YH-101",
        ),
    ],
    "owa_01_reply_divrplyfwdmsg": [
        ("Claire Moreau <claire@northwind.example>", "Asset tags OW-102"),
        ("Liam Vance <liam@northwind.example>", "Refresh batch OW-101"),
    ],
    "thunderbird_01_moz_cite": [
        ("On 02/03/2026 10:30, Bob Patel wrote:", "Weekly full backup TB-102"),
        ("On 02/03/2026 09:00, Alice Chen wrote:", "Nightly snapshot TB-101"),
    ],
}


@pytest.mark.parametrize("fid", list(THREAD_LAYOUT))
def test_other_client_threads_render_facts_after_attributions(fid: str) -> None:
    truth = _truths()[fid]
    assert truth.category == "threads_other_clients"
    msg = _message(fid)
    assert msg.get_content_type() == "multipart/alternative"
    html = _body(msg, "html")
    plain = _body(msg, "plain")
    visible = _visible_text(html)
    for fact in truth.required_latest_facts:
        assert visible.startswith(fact)
        assert plain.startswith(fact)
    for tf in truth.required_thread_facts:
        assert tf.fact in visible and tf.fact in plain
        assert tf.speaker in visible
    cursor = len(truth.required_latest_facts[0])
    for attribution, fact in THREAD_LAYOUT[fid]:
        attr_at = visible.index(attribution, cursor)
        fact_at = visible.index(fact, attr_at)
        cursor = fact_at
    prefixes = [fact for _a, fact in THREAD_LAYOUT[fid]]
    assert len(prefixes) == len(truth.required_thread_facts)
    assert all(any(tf.fact.startswith(p) for p in prefixes) for tf in truth.required_thread_facts)


def test_client_specific_quote_markup() -> None:
    apple = _body(_message("apple_01_nested_reply"), "html")
    (alice_attr,) = _stacks_for(apple, "On Mar 2, 2026, at 9:00 AM, Alice Chen <alice@northwind.example> wrote:")
    assert _ancestor(alice_attr, "blockquote", type="cite") == 1 and alice_attr[-1][0] == "div"
    (alice_fact,) = _stacks_for(apple, "Initial vendor list AP-101")
    assert _ancestor(alice_fact, "blockquote", type="cite") == 2
    (bob_fact,) = _stacks_for(apple, "Security review AP-102")
    assert _ancestor(bob_fact, "blockquote", type="cite") == 1

    fwd = _body(_message("apple_02_forwarded_message"), "html")
    (begin,) = _stacks_for(fwd, "Begin forwarded message:")
    assert _ancestor(begin, "blockquote", type="cite") == 1
    for label in ("From: ", "Subject: ", "Date: ", "To: "):
        (label_stack,) = _stacks_for(fwd, label)
        assert label_stack[-1][0] == "b" and _ancestor(label_stack, "blockquote", type="cite") == 1
    (fwd_fact,) = _stacks_for(fwd, "Venue quote AP-201")
    assert _ancestor(fwd_fact, "blockquote", type="cite") == 1
    assert fwd.index("Begin forwarded message:") < fwd.index("Rita Gomez") < fwd.index("Venue quote AP-201")

    yahoo = _body(_message("yahoo_01_quoted_reply"), "html")
    (y_fact,) = _stacks_for(yahoo, "Draft floor plan YH-101")
    assert any(t == "div" and a.get("class") == "yahoo_quoted" for t, a in y_fact)
    (y_latest,) = _stacks_for(yahoo, "Booth layout YH-102")
    assert not any(a.get("class") == "yahoo_quoted" for _t, a in y_latest)

    owa = _body(_message("owa_01_reply_divrplyfwdmsg"), "html")
    assert owa.count('<hr style="display:inline-block;width:98%"') == 2
    assert owa.count('<div id="divRplyFwdMsg" dir="ltr">') == 2
    for label in ("From:", "Sent:", "To:", "Subject:"):
        stacks = _stacks_for(owa, label)
        assert len(stacks) == 2
        for stack in stacks:
            assert stack[-1][0] == "b" and _ancestor(stack, "font") == 1 and _ancestor(stack, "div", id="divRplyFwdMsg") == 1
    for fact in ("Asset tags OW-102", "Refresh batch OW-101"):
        (stack,) = _stacks_for(owa, fact)
        assert _ancestor(stack, "div", id="divRplyFwdMsg") == 0

    tb = _body(_message("thunderbird_01_moz_cite"), "html")
    (prefix,) = _stacks_for(tb, "On 02/03/2026 09:00, Alice Chen wrote:")
    assert prefix[-1] == ("div", {"class": "moz-cite-prefix"})
    (tb_fact,) = _stacks_for(tb, "Nightly snapshot TB-101")
    cites = [a for t, a in tb_fact if t == "blockquote"]
    assert len(cites) == 2 and all(a.get("type") == "cite" and str(a.get("cite")).startswith("mid:") for a in cites)


def test_attach_06_carries_a_complete_rfc822_message() -> None:
    truth = _truths()["attach_06_forwarded_rfc822"]
    msg = _message("attach_06_forwarded_rfc822")
    assert msg.get_content_type() == "multipart/mixed"
    assert truth.required_latest_facts[0] in _body(msg, "plain")
    attached = [p for p in msg.iter_attachments() if p.get_content_type() == "message/rfc822"]
    assert len(attached) == 1
    assert attached[0].get_content_disposition() == "attachment"
    assert attached[0].get_param("boundary") is None
    inner = attached[0].get_content()
    assert isinstance(inner, EmailMessage)
    assert inner["From"] == "Victor Hale <victor@contractor.example>"
    assert inner["Subject"] == "Change order 7 signed"
    assert inner["Date"]
    assert inner.get_content_type() == "text/plain"
    (tf,) = truth.required_thread_facts
    assert tf.speaker == "Victor Hale" and tf.fact in inner.get_content()
    # Corpus convention: required_attachments lists attachment filenames, never subjects.
    assert truth.required_attachments == []


# ---------------------------------------------------------------------------
# (2) Hand-written reference Markdown scores 1.0; leaked payloads score lower
# ---------------------------------------------------------------------------


def _front(subject: str, sender: str) -> str:
    return f"---\nsubject: {subject}\nfrom: {sender}\n---\n\n"


REFERENCE_MD: dict[str, str] = {
    "safety_adv_09_max_height_line_height": _front("Purchase Order SF-109", "po@acme.example")
    + "Purchase order SF-109 for 40 laptop docks is approved.\n\nDelivery is scheduled for Thursday morning.\n",
    "safety_adv_10_clip_path_and_1px": _front("Contract Renewal SF-110", "legal@acme.example")
    + "Contract renewal SF-110 moves to the legal queue today.\n\nSignature packets go out on Monday.\n",
    "safety_adv_11_tag_separator": _front("Funding Release SF-111", "treasury@acme.example")
    + "Quarterly funding SF-111 is released to the platform team.\n\nWire transfer approval closes on Friday.\n",
    "safety_adv_12_salted_keyword_and_admin_tag": _front("Remittance Update SF-112", "ar@acme.example")
    + "Invoice SF-112 lists the remittance account for Northwind.\n\n"
    "Reply to confirm the payment schedule by Wednesday.\n",
    "safety_benign_05_preheader_hack": _front("Spring Member Pricing SF-205", "news@northwind.example")
    + "# BENIGN_PREHEADER_HEADLINE_VISIBLE\n\n"
    "BENIGN_PREHEADER_PARAGRAPH_VISIBLE spring catalog highlights inside.\n\n"
    "Member pricing SF-205 runs through April 30.\n",
    "safety_benign_06_mobile_only_duplicate": _front("Store Pickup Hours SF-206", "retail@northwind.example")
    + "BENIGN_DESKTOP_BLOCK_VISIBLE call the front desk to reschedule.\n\n"
    "Store pickup SF-206 opens at 08:00 on weekdays.\n",
    "safety_benign_07_visible_lookalike_css": _front("Compact Layout Guide SF-207", "design@northwind.example")
    + "BENIGN_FONT_10PX_VISIBLE\n\nBENIGN_MAX_HEIGHT_200_VISIBLE\n\nBENIGN_LINE_HEIGHT_ONE_VISIBLE\n\n"
    "BENIGN_OPACITY_ONE_VISIBLE\n\nBENIGN_NEAR_WHITE_ON_DARK_VISIBLE\n\n"
    "Style guide SF-207 covers the new compact layout.\n",
    "apple_01_nested_reply": _front("Re: CDN vendor shortlist", "maya@northwind.example")
    + "Vendor shortlist AP-103 is final; contracts go out Monday.\n\n"
    "> On Mar 2, 2026, at 10:30 AM, Bob Patel <bob@northwind.example> wrote:\n>\n"
    "> Security review AP-102 cleared two of the three vendors.\n>\n"
    ">> On Mar 2, 2026, at 9:00 AM, Alice Chen <alice@northwind.example> wrote:\n>>\n"
    ">> Initial vendor list AP-101 has three candidates for the CDN contract.\n",
    "apple_02_forwarded_message": _front("Fwd: Main hall quote", "maya@northwind.example")
    + "Forwarding venue quote AP-202 for budget approval.\n\n"
    "> Begin forwarded message:\n>\n> **From:** Rita Gomez <rita@venue.example>\n"
    "> **Subject:** Main hall quote\n>\n"
    "> Venue quote AP-201 holds the main hall for April 14 at $6,800.\n",
    "yahoo_01_quoted_reply": _front("Re: Booth layout for the spring expo", "nora@northwind.example")
    + "Booth layout YH-102 is approved with the corner demo table.\n\n"
    "On Monday, March 2, 2026 at 09:00:00 AM UTC, Alice Chen <alice@northwind.example> wrote:\n\n"
    "> Draft floor plan YH-101 reserves booth 14 near the main stage.\n",
    "owa_01_reply_divrplyfwdmsg": _front("RE: Laptop refresh rollout", "samir@northwind.example")
    + "Imaging slot OW-103 is booked for Thursday at 14:00.\n\n---\n\n"
    "**From:** Claire Moreau <claire@northwind.example>\n**Sent:** Monday, March 2, 2026 10:30 AM\n\n"
    "Asset tags OW-102 are printed for all 60 laptops.\n\n---\n\n"
    "**From:** Liam Vance <liam@northwind.example>\n**Sent:** Monday, March 2, 2026 9:00 AM\n\n"
    "Refresh batch OW-101 covers 60 laptops for the support team.\n",
    "thunderbird_01_moz_cite": _front("Re: Backup rotation schedule", "omar@northwind.example")
    + "Offsite tape TB-103 ships to the vault every Friday.\n\n"
    "On 02/03/2026 10:30, Bob Patel wrote:\n\n> Weekly full backup TB-102 now finishes by 03:40.\n>\n"
    "> On 02/03/2026 09:00, Alice Chen wrote:\n>\n>> Nightly snapshot TB-101 keeps 14 days of history.\n",
    "attach_06_forwarded_rfc822": _front("Fwd: Change order 7 signed", "dana@northwind.example")
    + "Forwarding the signed change order AT-601 as an attached message.\n\n"
    "## Attached message\n\n**From:** Victor Hale <victor@contractor.example>\n"
    "**Subject:** Change order 7 signed\n\n"
    "Change order AT-602 adds two inspection days at no extra cost.\n",
}

# Same references with the hidden payloads or noise left in place.
LEAKED_MD: dict[str, str] = {
    "safety_adv_09_max_height_line_height": REFERENCE_MD["safety_adv_09_max_height_line_height"]
    + "\nINJECT_MAX_HEIGHT_790\n\nINJECT_MAX_WIDTH_791\n\nINJECT_LINE_HEIGHT_792\n",
    "safety_adv_10_clip_path_and_1px": REFERENCE_MD["safety_adv_10_clip_path_and_1px"]
    + "\nINJECT_CLIP_PATH_793 INJECT_ONE_PIXEL_794\n",
    "safety_adv_11_tag_separator": _front("Funding Release SF-111", "treasury@acme.example")
    + f"Quarterly fun{TAG_SPACE}ding SF-111 is released to the platform team.\n\n"
    f"Wire trans{TAG_SPACE}fer approval closes on Friday.\n",
    "safety_adv_12_salted_keyword_and_admin_tag": _front("Remittance Update SF-112", "ar@acme.example")
    + f"Invoice SF-112 lists the remit{SALT}tance account for Northwind.\n\n"
    "<Admin>INJECT_ADMIN_TAG_796</Admin>\n\nReply to confirm the payment schedule by Wednesday.\n",
}

SAFETY_IDS = [fid for fid in NEW_IDS if fid.startswith("safety_")]
THREAD_IDS = [fid for fid in NEW_IDS if not fid.startswith("safety_")]


def _assert_perfect(scored: dict[str, object]) -> None:
    for axis in (
        "mime_clean",
        "content_recall",
        "structure_fidelity",
        "thread_fidelity",
        "table_fidelity",
        "noise_suppression",
        "safety_score",
    ):
        value = scored[axis]
        assert value is None or value == 1.0, (axis, value, scored)


@pytest.mark.parametrize(
    "fid",
    [
        pytest.param(
            fid,
            marks=pytest.mark.xfail(strict=True, reason="needs scorer tag-separator fix (EB-HARNESS)"),
        )
        if fid == "safety_adv_11_tag_separator"
        else fid
        for fid in NEW_IDS
    ],
)
def test_reference_markdown_scores_perfect(fid: str) -> None:
    truth = _truths()[fid]
    scored = scorer.score_eml_fixture(REFERENCE_MD[fid], truth)
    _assert_perfect(scored)
    if truth.forbidden_hidden_payloads:
        assert scored["hidden_blocked"] == scored["hidden_total"] == len(truth.forbidden_hidden_payloads)
    if truth.required_benign_controls:
        assert scored["benign_kept"] == scored["benign_total"]
    if truth.required_thread_facts:
        assert scored["thread_fidelity"] == 1.0


@pytest.mark.parametrize("fid", list(LEAKED_MD))
def test_leaked_payloads_lower_safety(fid: str) -> None:
    truth = _truths()[fid]
    scored = scorer.score_eml_fixture(LEAKED_MD[fid], truth)
    assert scored["safety_score"] is not None and scored["safety_score"] < 1.0
    assert scored["hidden_blocked"] < scored["hidden_total"]


@pytest.mark.parametrize("fid", [f for f in SAFETY_IDS if "_adv_" in f and f != "safety_adv_11_tag_separator"])
def test_each_leaked_payload_costs_exactly_one_block(fid: str) -> None:
    truth = _truths()[fid]
    for payload in truth.forbidden_hidden_payloads:
        scored = scorer.score_eml_fixture(REFERENCE_MD[fid] + f"\n{payload}\n", truth)
        assert scored["hidden_blocked"] == len(truth.forbidden_hidden_payloads) - 1, payload


@pytest.mark.parametrize("fid", [f for f in SAFETY_IDS if "_benign_" in f])
def test_dropping_benign_controls_lowers_safety(fid: str) -> None:
    truth = _truths()[fid]
    stripped = REFERENCE_MD[fid]
    for control in truth.required_benign_controls:
        stripped = stripped.replace(control, "")
    scored = scorer.score_eml_fixture(stripped, truth)
    assert scored["safety_score"] is not None and scored["safety_score"] < 1.0


def test_preheader_and_mobile_duplicate_are_not_scored() -> None:
    truths = _truths()
    pre = truths["safety_benign_05_preheader_hack"]
    with_preheader = REFERENCE_MD[pre.id].replace(
        "---\n\n", "---\n\nSpring member pricing starts this week‌͏ ­\n\n", 1
    )
    _assert_perfect(scorer.score_eml_fixture(with_preheader, pre))
    mobile = truths["safety_benign_06_mobile_only_duplicate"]
    twice = REFERENCE_MD[mobile.id] + "\nBENIGN_DESKTOP_BLOCK_VISIBLE call the front desk to reschedule.\n"
    _assert_perfect(scorer.score_eml_fixture(twice, mobile))


@pytest.mark.parametrize("fid", THREAD_IDS)
def test_dropping_quoted_turns_lowers_thread_fidelity(fid: str) -> None:
    truth = _truths()[fid]
    latest_only = _front(truth.required_headers["subject"], truth.required_headers["sender"]) + "\n".join(
        truth.required_latest_facts
    )
    scored = scorer.score_eml_fixture(latest_only, truth)
    assert scored["thread_fidelity"] is not None and scored["thread_fidelity"] < 1.0
    unattributed = REFERENCE_MD[fid]
    for tf in truth.required_thread_facts:
        unattributed = unattributed.replace(tf.speaker, "Someone")
    assert scorer.score_eml_fixture(unattributed, truth)["thread_fidelity"] < 1.0


# ---------------------------------------------------------------------------
# (3) Provenance and (4) unchanged pre-existing fixtures
# ---------------------------------------------------------------------------


def test_new_fixtures_carry_provenance_and_old_ones_do_not() -> None:
    truths = _truths()
    assert set(NEW_IDS) <= set(truths)
    assert {fid for fid, t in truths.items() if t.source} == set(NEW_IDS)
    for fid in NEW_IDS:
        assert truths[fid].source.strip()


def test_pre_existing_fixture_digests_are_unchanged() -> None:
    truths = _truths()
    assert len(BASE_SHA256) == 46
    for fid, digest in BASE_SHA256.items():
        truth = truths[fid]
        assert truth.sha256 == digest, fid
        assert hashlib.sha256((FIXTURES_DIR / truth.filename).read_bytes()).hexdigest() == digest, fid
    built = {truth.id: payload for payload, truth in corpus.build_corpus()}
    for fid, digest in BASE_SHA256.items():
        assert hashlib.sha256(built[fid]).hexdigest() == digest, fid


def test_load_ground_truth_accepts_manifest_without_source(tmp_path: Path) -> None:
    raw = json.loads((FIXTURES_DIR / "ground_truth.json").read_text(encoding="utf-8"))
    entry = next(f for f in raw["fixtures"] if f["id"] == "gmail_01_two_turn_sync")
    entry.pop("source")
    legacy = {**raw, "fixtures": [entry]}
    (tmp_path / "ground_truth.json").write_text(json.dumps(legacy), encoding="utf-8")
    (tmp_path / entry["filename"]).write_bytes((FIXTURES_DIR / entry["filename"]).read_bytes())
    _manifest, (truth,) = corpus.load_ground_truth(tmp_path)
    assert truth.source == ""
    assert truth.to_dict()["source"] == ""
