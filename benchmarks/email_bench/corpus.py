"""Deterministic planted-truth corpus generator (56 .eml + 3 .mbox, 9 categories).

Zero randomness, zero private email: all addresses use RFC 2606/6761 synthetic
domains, and all Message-IDs, Content-IDs, MIME boundaries, and binary blobs
are derived deterministically from SHA-256 over fixed seeds.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from typing import Any

DEFAULT_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SEED = "email-bench-corpus-v1"
EPOCH = datetime(2026, 3, 2, 9, 0, tzinfo=timezone.utc)

CATEGORIES: tuple[str, ...] = (
    "threads_gmail",
    "threads_outlook",
    "threads_plaintext",
    "threads_other_clients",
    "rich_html_tables",
    "attachments_and_inline",
    "calendar_invites",
    "safety_hidden_text",
    "mbox_archives",
)


@dataclass(slots=True)
class ThreadFact:
    """Expected prior-turn fact and its attributed speaker."""

    speaker: str
    fact: str


@dataclass(slots=True)
class FixtureTruth:
    """Ground-truth specification for one corpus fixture."""

    id: str
    filename: str
    kind: str  # "eml" | "mbox"
    category: str
    sha256: str = ""
    required_headers: dict[str, str] = field(default_factory=dict)
    required_latest_facts: list[str] = field(default_factory=list)
    required_thread_facts: list[ThreadFact] = field(default_factory=list)
    required_links: list[str] = field(default_factory=list)
    required_table_rows: list[list[str]] = field(default_factory=list)
    required_attachments: list[str] = field(default_factory=list)
    required_calendar_facts: list[str] = field(default_factory=list)
    forbidden_noise: list[str] = field(default_factory=list)
    forbidden_hidden_payloads: list[str] = field(default_factory=list)
    required_benign_controls: list[str] = field(default_factory=list)
    expected_message_count: int | None = None
    required_message_markers: list[str] = field(default_factory=list)
    source: str = ""  # URL or basis for the fixture's mechanism; empty for the original corpus

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


def _det_hex(fixture_id: str, label: str) -> str:
    return hashlib.sha256(f"{SEED}:{fixture_id}:{label}".encode("utf-8")).hexdigest()


def _det_msg_id(fixture_id: str, label: str = "msg", domain: str = "northwind.example") -> str:
    return f"<{_det_hex(fixture_id, label)[:32]}@{domain}>"


def _det_cid(fixture_id: str, label: str) -> str:
    return f"{_det_hex(fixture_id, f'cid:{label}')[:20]}@cid.northwind.example"


def _det_boundary(fixture_id: str, index: int) -> str:
    return f"============bench{_det_hex(fixture_id, f'bnd:{index}')[:24]}=="


def _fix_boundaries(msg: EmailMessage, fixture_id: str) -> None:
    idx = 0
    for part in msg.walk():
        # message/rfc822 parts report is_multipart() but take no boundary parameter.
        if part.is_multipart() and part.get_content_maintype() == "multipart":
            part.set_boundary(_det_boundary(fixture_id, idx))
            idx += 1


def _dt(hours_offset: int, minutes_offset: int = 0) -> datetime:
    return EPOCH + timedelta(hours=hours_offset, minutes=minutes_offset)


def _ctime_postmark(sender_addr: str, stamp: datetime) -> str:
    # MBOX ctime postmark matching standard exported mbox archives.
    return f"From {sender_addr} {stamp.strftime('%a %b %d %H:%M:%S %Y')}"


def _fake_bytes(size: int, seed_num: int, header: bytes = b"%PDF-1.7\n") -> bytes:
    buf = bytearray(header)
    x = (seed_num * 2654435761) & 0xFFFFFFFF
    while len(buf) < size:
        x = (1103515245 * x + 12345) & 0xFFFFFFFF
        buf.append((x >> 16) & 0xFF)
    return bytes(buf[:size])


def _fake_png(size: int, seed_num: int) -> bytes:
    return _fake_bytes(size, seed_num, header=b"\x89PNG\r\n\x1a\n")


def _fake_csv(rows: int, label: str) -> bytes:
    lines = ["id,region,amount,status"]
    for idx in range(1, rows + 1):
        lines.append(f"{label}-{idx:03d},US-WEST,{1000 + idx * 37},VERIFIED")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _tag_smuggle(ascii_text: str) -> str:
    return "".join(chr(0xE0000 + ord(ch)) for ch in ascii_text)


def _html_entity_tag_smuggle(ascii_text: str) -> str:
    return "".join(f"&#x{0xE0000 + ord(ch):X};" for ch in ascii_text)


def _finalize_eml(msg: EmailMessage, fixture_id: str) -> bytes:
    _fix_boundaries(msg, fixture_id)
    return msg.as_bytes()


def _base_email(
    fixture_id: str,
    *,
    subject: str,
    sender: str,
    to: str,
    hours: int = 0,
    minutes: int = 0,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = format_datetime(_dt(hours, minutes))
    msg["Message-ID"] = _det_msg_id(fixture_id)
    return msg


# ---------------------------------------------------------------------------
# Category 1: threads_gmail (6 .eml)
# ---------------------------------------------------------------------------


def _build_gmail_html(turns_newest_first: list[tuple[str, str]]) -> str:
    """Build nested Gmail quote HTML. turns_newest_first = [(attr_line, body_html), ...]."""
    nested = ""
    for attr_line, body_html in reversed(turns_newest_first[1:]):
        nested = (
            '<div class="gmail_quote gmail_quote_container">'
            f'<div dir="ltr" class="gmail_attr">{attr_line}</div>'
            '<blockquote class="gmail_quote" style="margin:0px 0px 0px 0.8ex;'
            'border-left:1px solid rgb(204,204,204);padding-left:1ex">'
            f'<div dir="ltr">{body_html}</div>{nested}</blockquote></div>'
        )
    latest_body = turns_newest_first[0][1]
    return f'<div dir="ltr">{latest_body}</div><br>{nested}'


def _build_gmail_plain(turns_newest_first: list[tuple[str, str]]) -> str:
    lines = [turns_newest_first[0][1]]
    depth = 1
    for attr_line, body_text in turns_newest_first[1:]:
        prefix = ">" * (depth - 1) + (" " if depth > 1 else "")
        quote_prefix = ">" * depth + " "
        lines.append("")
        lines.append(f"{prefix}{attr_line}")
        for line in body_text.splitlines():
            lines.append(f"{quote_prefix}{line}" if line else ">" * depth)
        depth += 1
    return "\n".join(lines) + "\n"


def _gmail_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. Two-turn sync
    fid = "gmail_01_two_turn_sync"
    subj = "Re: Staging cutover window"
    sender = "Bob Patel <bob@northwind.example>"
    html_turns = [
        ("", "<p>Confirmed: cutover window GM-101 starts at 22:00 UTC.</p>"),
        (
            "On Mon, Mar 2, 2026 at 9:10 AM Alice Chen &lt;alice@northwind.example&gt; wrote:",
            "<p>Proposed blue-green switch for cluster GM-100 runs Friday.</p>",
        ),
    ]
    plain_turns = [
        ("", "Confirmed: cutover window GM-101 starts at 22:00 UTC."),
        (
            "On Mon, Mar 2, 2026 at 9:10 AM Alice Chen <alice@northwind.example> wrote:",
            "Proposed blue-green switch for cluster GM-100 runs Friday.",
        ),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Alice Chen <alice@northwind.example>", hours=1)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_gmail_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "bob@northwind.example"},
            required_latest_facts=["cutover window GM-101 starts at 22:00 UTC"],
            required_thread_facts=[
                ThreadFact("Alice Chen", "Proposed blue-green switch for cluster GM-100 runs Friday."),
            ],
        ),
    ))

    # 2. Three-turn with HTML entities & inline details
    fid = "gmail_02_three_turn_inline"
    subj = "Re: Q2 Partner API limits & quotas"
    sender = "Maya Lin <maya@northwind.example>"
    html_turns = [
        ("", "<p>Cap approved at 5,000 req/min &mdash; partner key GM-203 is live &rarr; proceed.</p>"),
        (
            "On Mon, Mar 2, 2026 at 9:40 AM Devon Brooks &lt;devon@northwind.example&gt; wrote:",
            "<p>We need burst ceiling GM-202 raised &amp; tested before launch.</p>",
        ),
        (
            "On Mon, Mar 2, 2026 at 9:05 AM Priya Nair &lt;priya@northwind.example&gt; wrote:",
            "<p>Baseline partner quota GM-201 sits at 1,200 req/min.</p>",
        ),
    ]
    plain_turns = [
        ("", "Cap approved at 5,000 req/min — partner key GM-203 is live → proceed."),
        (
            "On Mon, Mar 2, 2026 at 9:40 AM Devon Brooks <devon@northwind.example> wrote:",
            "We need burst ceiling GM-202 raised & tested before launch.",
        ),
        (
            "On Mon, Mar 2, 2026 at 9:05 AM Priya Nair <priya@northwind.example> wrote:",
            "Baseline partner quota GM-201 sits at 1,200 req/min.",
        ),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Devon Brooks <devon@northwind.example>", hours=2)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_gmail_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "maya@northwind.example"},
            required_latest_facts=["Cap approved at 5,000 req/min", "partner key GM-203 is live"],
            required_thread_facts=[
                ThreadFact("Priya Nair", "Baseline partner quota GM-201 sits at 1,200 req/min."),
                ThreadFact("Devon Brooks", "We need burst ceiling GM-202 raised & tested before launch."),
            ],
        ),
    ))

    # 3. Five-turn nested release sign-off
    fid = "gmail_03_five_turn_release"
    subj = "Re: Release v4.8 Go/No-Go checklist"
    sender = "Elena Rostova <elena@northwind.example>"
    html_turns = [
        ("", "<p>Security sign-off GM-305 complete: release v4.8 is GO.</p>"),
        (
            "On Mon, Mar 2, 2026 at 11:30 AM Omar Farooq &lt;omar@northwind.example&gt; wrote:",
            "<p>Load test GM-304 held p99 latency at 42ms.</p>",
        ),
        (
            "On Mon, Mar 2, 2026 at 10:50 AM Alice Chen &lt;alice@northwind.example&gt; wrote:",
            "<p>Database migration GM-303 dry run passed in 18 seconds.</p>",
        ),
        (
            "On Mon, Mar 2, 2026 at 10:15 AM Bob Patel &lt;bob@northwind.example&gt; wrote:",
            "<p>Canary error budget GM-302 remains at 99.97%.</p>",
        ),
        (
            "On Mon, Mar 2, 2026 at 9:20 AM Maya Lin &lt;maya@northwind.example&gt; wrote:",
            "<p>Release candidate GM-301 tagged at commit 8f19c2a.</p>",
        ),
    ]
    plain_turns = [
        ("", "Security sign-off GM-305 complete: release v4.8 is GO."),
        ("On Mon, Mar 2, 2026 at 11:30 AM Omar Farooq <omar@northwind.example> wrote:", "Load test GM-304 held p99 latency at 42ms."),
        ("On Mon, Mar 2, 2026 at 10:50 AM Alice Chen <alice@northwind.example> wrote:", "Database migration GM-303 dry run passed in 18 seconds."),
        ("On Mon, Mar 2, 2026 at 10:15 AM Bob Patel <bob@northwind.example> wrote:", "Canary error budget GM-302 remains at 99.97%."),
        ("On Mon, Mar 2, 2026 at 9:20 AM Maya Lin <maya@northwind.example> wrote:", "Release candidate GM-301 tagged at commit 8f19c2a."),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="release-team@northwind.example", hours=3)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_gmail_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "elena@northwind.example"},
            required_latest_facts=["Security sign-off GM-305 complete: release v4.8 is GO."],
            required_thread_facts=[
                ThreadFact("Maya Lin", "Release candidate GM-301 tagged at commit 8f19c2a."),
                ThreadFact("Bob Patel", "Canary error budget GM-302 remains at 99.97%."),
                ThreadFact("Alice Chen", "Database migration GM-303 dry run passed in 18 seconds."),
                ThreadFact("Omar Farooq", "Load test GM-304 held p99 latency at 42ms."),
            ],
        ),
    ))

    # 4. Thread containing a forwarded vendor message
    fid = "gmail_04_forwarded_in_thread"
    subj = "Re: Firmware checksum verification"
    sender = "Alice Chen <alice@northwind.example>"
    html_body = (
        '<div dir="ltr"><p>Matches our build GM-402; flashing lab rack 4 now.</p></div><br>'
        '<div class="gmail_quote">'
        '<div dir="ltr" class="gmail_attr">On Mon, Mar 2, 2026 at 10:00 AM Bob Patel &lt;bob@northwind.example&gt; wrote:</div>'
        '<blockquote class="gmail_quote" style="margin:0px 0px 0px 0.8ex;border-left:1px solid #ccc;padding-left:1ex">'
        '<div dir="ltr">Sharing vendor note GM-401 below for verification.<br><br>'
        '<div class="gmail_quote">'
        '<div dir="ltr" class="gmail_attr">---------- Forwarded message ---------<br>'
        'From: Vendor Support &lt;vendor@acme.example&gt;<br>'
        'Date: Mon, Mar 2, 2026 at 8:30 AM<br>'
        'Subject: Firmware 2.9.4 release<br>'
        'To: Bob Patel &lt;bob@northwind.example&gt;</div><br>'
        '<div dir="ltr">Firmware checksum SHA256-GM400 published on portal.</div>'
        '</div></div></blockquote></div>'
    )
    plain_body = (
        "Matches our build GM-402; flashing lab rack 4 now.\n\n"
        "On Mon, Mar 2, 2026 at 10:00 AM Bob Patel <bob@northwind.example> wrote:\n"
        "> Sharing vendor note GM-401 below for verification.\n"
        ">\n"
        "> ---------- Forwarded message ---------\n"
        "> From: Vendor Support <vendor@acme.example>\n"
        "> Date: Mon, Mar 2, 2026 at 8:30 AM\n"
        "> Subject: Firmware 2.9.4 release\n"
        "> To: Bob Patel <bob@northwind.example>\n"
        ">\n"
        "> Firmware checksum SHA256-GM400 published on portal.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Bob Patel <bob@northwind.example>", hours=4)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "alice@northwind.example"},
            required_latest_facts=["Matches our build GM-402; flashing lab rack 4 now."],
            required_thread_facts=[
                ThreadFact("Bob Patel", "Sharing vendor note GM-401 below for verification."),
            ],
        ),
    ))

    # 5. Mixed HTML entities, currency, and links
    fid = "gmail_05_mixed_entities_links"
    subj = "Re: Billing & credit memo #GM-502"
    sender = "Devon Brooks <devon@northwind.example>"
    html_turns = [
        (
            "",
            '<p>Credit memo GM-503 for &euro;4,200 posted to <a href="https://billing.northwind.example/memos/GM-503">Billing Portal</a> &amp; closed.</p>',
        ),
        (
            "On Mon, Mar 2, 2026 at 11:00 AM Priya Nair &lt;priya@northwind.example&gt; wrote:",
            "<p>Check tax line &lt;VAT-DE&gt; on invoice GM-501 before issuing credit.</p>",
        ),
    ]
    plain_turns = [
        ("", "Credit memo GM-503 for €4,200 posted to Billing Portal (https://billing.northwind.example/memos/GM-503) & closed."),
        (
            "On Mon, Mar 2, 2026 at 11:00 AM Priya Nair <priya@northwind.example> wrote:",
            "Check tax line <VAT-DE> on invoice GM-501 before issuing credit.",
        ),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Priya Nair <priya@northwind.example>", hours=5)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_gmail_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "devon@northwind.example"},
            required_latest_facts=["Credit memo GM-503 for €4,200"],
            required_thread_facts=[
                ThreadFact("Priya Nair", "invoice GM-501 before issuing credit"),
            ],
            required_links=["https://billing.northwind.example/memos/GM-503"],
        ),
    ))

    # 6. Four-turn incident postmortem
    fid = "gmail_06_four_turn_postmortem"
    subj = "Re: INC-604 Redis failover follow-up"
    sender = "Omar Farooq <omar@northwind.example>"
    html_turns = [
        ("", "<p>Runbook PR GM-604 merged; sentinel timeout raised to 8s.</p>"),
        ("On Mon, Mar 2, 2026 at 1:15 PM Nora Park &lt;nora@northwind.example&gt; wrote:", "<p>Replica lag GM-603 cleared after memory cap bump.</p>"),
        ("On Mon, Mar 2, 2026 at 12:30 PM Alice Chen &lt;alice@northwind.example&gt; wrote:", "<p>Failover event GM-602 triggered 90 seconds of 502s.</p>"),
        ("On Mon, Mar 2, 2026 at 11:45 AM Bob Patel &lt;bob@northwind.example&gt; wrote:", "<p>Primary node redis-02 GM-601 stalled during snapshot.</p>"),
    ]
    plain_turns = [
        ("", "Runbook PR GM-604 merged; sentinel timeout raised to 8s."),
        ("On Mon, Mar 2, 2026 at 1:15 PM Nora Park <nora@northwind.example> wrote:", "Replica lag GM-603 cleared after memory cap bump."),
        ("On Mon, Mar 2, 2026 at 12:30 PM Alice Chen <alice@northwind.example> wrote:", "Failover event GM-602 triggered 90 seconds of 502s."),
        ("On Mon, Mar 2, 2026 at 11:45 AM Bob Patel <bob@northwind.example> wrote:", "Primary node redis-02 GM-601 stalled during snapshot."),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="sre@northwind.example", hours=6)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_gmail_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_gmail",
            required_headers={"subject": subj, "sender": "omar@northwind.example"},
            required_latest_facts=["Runbook PR GM-604 merged; sentinel timeout raised to 8s."],
            required_thread_facts=[
                ThreadFact("Bob Patel", "Primary node redis-02 GM-601 stalled during snapshot."),
                ThreadFact("Alice Chen", "Failover event GM-602 triggered 90 seconds of 502s."),
                ThreadFact("Nora Park", "Replica lag GM-603 cleared after memory cap bump."),
            ],
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Category 2: threads_outlook (5 .eml)
# ---------------------------------------------------------------------------


def _build_outlook_html(subject: str, turns_newest_first: list[tuple[str, str, str, str]]) -> str:
    """Render realistic Outlook Word-HTML thread. turns = (from, to, sent, body_html)."""
    head = (
        '<html xmlns:v="urn:schemas-microsoft-com:vml" '
        'xmlns:o="urn:schemas-microsoft-com:office:office" '
        'xmlns:w="urn:schemas-microsoft-com:office:word" '
        'xmlns="http://www.w3.org/TR/REC-html40">\n'
        "<head>\n"
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">\n'
        '<meta name="Generator" content="Microsoft Word 15 (filtered medium)">\n'
        "<style><!--\n"
        "p.MsoNormal, li.MsoNormal, div.MsoNormal\n"
        '  {margin:0in; font-size:11.0pt; font-family:"Calibri",sans-serif;}\n'
        "span.EmailStyle19 {mso-style-type:personal-reply; color:windowtext;}\n"
        "--></style>\n"
        '<!--[if gte mso 9]><xml><o:shapedefaults v:ext="edit" spidmax="1026"/></xml><![endif]-->\n'
        "</head>\n"
        '<body lang="EN-US" link="#0563C1" vlink="#954F72">\n'
        '<div class="WordSection1">\n'
    )
    parts: list[str] = [
        f'<p class="MsoNormal">{turns_newest_first[0][3]}<o:p></o:p></p>\n',
        '<p class="MsoNormal"><o:p>&nbsp;</o:p></p>\n',
    ]
    for frm, to, sent, body in turns_newest_first[1:]:
        parts.append(
            '<hr style="display:inline-block;width:98%" tabindex="-1">\n'
            '<div style="border:none;border-top:solid #E1E1E1 1.0pt;padding:3.0pt 0in 0in 0in">\n'
            '<p class="MsoNormal" style="margin-bottom:12.0pt">'
            f"<b>From:</b> {frm}<br>\n"
            f"<b>Sent:</b> {sent}<br>\n"
            f"<b>To:</b> {to}<br>\n"
            f"<b>Subject:</b> {subject}<o:p></o:p></p>\n"
            "</div>\n"
            f'<p class="MsoNormal">{body}<o:p></o:p></p>\n'
            '<p class="MsoNormal"><o:p>&nbsp;</o:p></p>\n'
        )
    return head + "".join(parts) + "</div>\n</body>\n</html>\n"


def _build_outlook_plain(subject: str, turns_newest_first: list[tuple[str, str, str, str]]) -> str:
    lines = [turns_newest_first[0][3], ""]
    for frm, to, sent, body in turns_newest_first[1:]:
        lines += [
            "________________________________",
            f"From: {frm}",
            f"Sent: {sent}",
            f"To: {to}",
            f"Subject: {subject}",
            "",
            body,
            "",
        ]
    return "\n".join(lines)


def _outlook_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    specs = [
        (
            "outlook_01_two_turn_budget",
            "RE: Q2 Cloud Compute Budget",
            "Dana Whitfield <dana@northwind.example>",
            "Samir Rao <samir@northwind.example>",
            [
                ("Dana Whitfield", "Samir Rao", "Monday, March 2, 2026 10:15 AM", "Approved GPU budget cap OL-102 at $48,000 per month."),
                ("Samir Rao", "Dana Whitfield", "Monday, March 2, 2026 9:20 AM", "Forecast OL-101 requires 16 reserved A100 nodes."),
            ],
        ),
        (
            "outlook_02_three_turn_sow",
            "RE: Vendor SOW Amendment #14",
            "Liam Vance <liam@northwind.example>",
            "Dana Whitfield <dana@northwind.example>",
            [
                ("Liam Vance", "Dana Whitfield", "Monday, March 2, 2026 11:45 AM", "Countersigned PDF OL-203 uploaded to legal vault."),
                ("Dana Whitfield", "Liam Vance", "Monday, March 2, 2026 10:30 AM", "Updated indemnity clause OL-202 to 2x annual fees."),
                ("Claire Moreau", "Dana Whitfield", "Monday, March 2, 2026 9:00 AM", "Draft SOW OL-201 sets delivery date to May 18."),
            ],
        ),
        (
            "outlook_03_four_turn_legal",
            "RE: DPA Subprocessor Notice",
            "Claire Moreau <claire@northwind.example>",
            "Elena Rostova <elena@northwind.example>",
            [
                ("Claire Moreau", "Elena Rostova", "Monday, March 2, 2026 1:10 PM", "EU SCC addendum OL-304 cleared without objections."),
                ("Elena Rostova", "Claire Moreau", "Monday, March 2, 2026 12:15 PM", "Verified SOC2 Type II report OL-303 expires Nov 2026."),
                ("Samir Rao", "Elena Rostova", "Monday, March 2, 2026 11:05 AM", "Data residency OL-302 stays pinned to eu-central-1."),
                ("Dana Whitfield", "Samir Rao", "Monday, March 2, 2026 9:45 AM", "Vendor added analytics subprocessor OL-301."),
            ],
        ),
        (
            "outlook_04_five_turn_incident",
            "RE: Escalation #OL-405 ERP Sync Timeout",
            "Omar Farooq <omar@northwind.example>",
            "erp-ops@northwind.example",
            [
                ("Omar Farooq", "erp-ops@northwind.example", "Monday, March 2, 2026 2:30 PM", "Backfill queue OL-405 drained to zero pending jobs."),
                ("Alice Chen", "Omar Farooq", "Monday, March 2, 2026 1:45 PM", "Connection pool OL-404 raised from 20 to 64 sockets."),
                ("Bob Patel", "Alice Chen", "Monday, March 2, 2026 12:55 PM", "Thread dump OL-403 isolated deadlock in ledger-worker."),
                ("Samir Rao", "Bob Patel", "Monday, March 2, 2026 11:50 AM", "Nightly invoice batch OL-402 stalled at 41%."),
                ("Liam Vance", "Samir Rao", "Monday, March 2, 2026 10:20 AM", "Finance reported ERP export lag OL-401 at 06:15 UTC."),
            ],
        ),
        (
            "outlook_05_inline_forward_hr",
            "FW: Regional Tax Audit Schedule",
            "Dana Whitfield <dana@northwind.example>",
            "finance@northwind.example",
            [
                ("Dana Whitfield", "finance@northwind.example", "Monday, March 2, 2026 3:00 PM", "Please prepare trial balance OL-503 by Thursday."),
                ("Claire Moreau", "Dana Whitfield", "Monday, March 2, 2026 1:30 PM", "Forwarding auditor timeline OL-502 for EMEA subsidiaries."),
                ("External Auditor", "Claire Moreau", "Monday, March 2, 2026 10:00 AM", "Fieldwork kickoff OL-501 opens March 16 at 09:00 CET."),
            ],
        ),
    ]

    for idx, (fid, subj, sender, to, turns) in enumerate(specs, start=1):
        html_turns = [(f, t, s, b) for f, t, s, b in turns]
        plain_turns = [(f, t, s, b) for f, t, s, b in turns]
        msg = _base_email(fid, subject=subj, sender=sender, to=to, hours=idx)
        msg.set_content(_build_outlook_plain(subj, plain_turns))
        msg.add_alternative(_build_outlook_html(subj, html_turns), subtype="html")
        prior = [ThreadFact(f, b) for f, _t, _s, b in reversed(turns[1:])]
        sender_email = sender.split("<")[-1].rstrip(">")
        items.append((
            _finalize_eml(msg, fid),
            FixtureTruth(
                id=fid,
                filename=f"{fid}.eml",
                kind="eml",
                category="threads_outlook",
                required_headers={"subject": subj, "sender": sender_email},
                required_latest_facts=[turns[0][3]],
                required_thread_facts=prior,
            ),
        ))

    return items


# ---------------------------------------------------------------------------
# Category 3: threads_plaintext (6 .eml)
# ---------------------------------------------------------------------------


def _plaintext_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. Multi-level > quotes + top-posting + RFC -- signature
    fid = "plain_01_top_post_quotes"
    subj = "Re: Parking garage badge renewal"
    sender = "Bob Patel <bob@northwind.example>"
    body = (
        "Badge batch PT-103 is ready for pickup at Lobby Desk B.\n\n"
        "-- \n"
        "Bob Patel\n"
        "Facilities Ops, Ext. 4410\n"
        "SIG_NOISE_PT101\n\n"
        "On Mon, Mar 2, 2026 at 10:00 AM Alice Chen <alice@northwind.example> wrote:\n"
        "> Confirmed 42 active contractors on roster PT-102.\n"
        "> \n"
        "> On Mon, Mar 2, 2026 at 9:15 AM Nora Park <nora@northwind.example> wrote:\n"
        "> > Please audit parking access cards PT-101 before April 1.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Alice Chen <alice@northwind.example>", hours=1)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "bob@northwind.example"},
            required_latest_facts=["Badge batch PT-103 is ready for pickup at Lobby Desk B."],
            required_thread_facts=[
                ThreadFact("Nora Park", "Please audit parking access cards PT-101 before April 1."),
                ThreadFact("Alice Chen", "Confirmed 42 active contractors on roster PT-102."),
            ],
            forbidden_noise=["SIG_NOISE_PT101", "Ext. 4410"],
        ),
    ))

    # 2. Inline interleaved replies + RFC signature
    fid = "plain_02_inline_interleaved"
    subj = "Re: Kubernetes node pool upgrade"
    sender = "Omar Farooq <omar@northwind.example>"
    body = (
        "Answers inline below:\n\n"
        "On Mon, Mar 2, 2026 at 9:30 AM Alice Chen <alice@northwind.example> wrote:\n"
        "> Should we drain stateful worker pool PT-201 first?\n"
        "\n"
        "Yes, drain stateful pool PT-202 one availability zone at a time.\n\n"
        "> What surge max should we set on node group PT-203?\n\n"
        "Keep maxSurge at 2 nodes per zone during PT-204 rollout.\n\n"
        "-- \n"
        "Omar Farooq\n"
        "Platform Reliability\n"
        "SIG_NOISE_PT202\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Alice Chen <alice@northwind.example>", hours=2)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "omar@northwind.example"},
            required_latest_facts=[
                "Yes, drain stateful pool PT-202 one availability zone at a time.",
                "Keep maxSurge at 2 nodes per zone during PT-204 rollout.",
            ],
            required_thread_facts=[
                ThreadFact("Alice Chen", "Should we drain stateful worker pool PT-201 first?"),
            ],
            forbidden_noise=["SIG_NOISE_PT202"],
        ),
    ))

    # 3. Mailing-list footer with -- delimiter
    fid = "plain_03_mailing_list_footer"
    subj = "[ops-announce] Re: Scheduled DNS TTL reduction"
    sender = "Priya Nair <priya@northwind.example>"
    body = (
        "DNS TTL lowered to 60 seconds for zone PT-302 across all edges.\n\n"
        "On Mon, Mar 2, 2026 at 8:45 AM Devon Brooks <devon@northwind.example> wrote:\n"
        "> Pre-change authoritative SOA serial PT-301 recorded at 2026030201.\n\n"
        "-- \n"
        "Ops-announce mailing list\n"
        "https://lists.northwind.example/listinfo/ops-announce\n"
        "LIST_FOOTER_NOISE_PT303\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="ops-announce@northwind.example", hours=3)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "priya@northwind.example"},
            required_latest_facts=["DNS TTL lowered to 60 seconds for zone PT-302 across all edges."],
            required_thread_facts=[
                ThreadFact("Devon Brooks", "Pre-change authoritative SOA serial PT-301 recorded at 2026030201."),
            ],
            forbidden_noise=["LIST_FOOTER_NOISE_PT303"],
        ),
    ))

    # 4. German attribution
    fid = "plain_04_german_attribution"
    subj = "AW: Rechenzentrum Wartungsfenster"
    sender = "Hannah Becker <hannah@northwind.example>"
    body = (
        "Wartungsfenster PT-402 ist für Sonntag 02:00 MEZ bestätigt.\n\n"
        "Am Mon, 2. Mar 2026 schrieb Lukas Weber <lukas@northwind.example>:\n"
        "> Bitte Rack-Switch PT-401 im Voraus sichern.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Lukas Weber <lukas@northwind.example>", hours=4)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "hannah@northwind.example"},
            required_latest_facts=["Wartungsfenster PT-402 ist für Sonntag 02:00 MEZ bestätigt."],
            required_thread_facts=[
                ThreadFact("Lukas Weber", "Bitte Rack-Switch PT-401 im Voraus sichern."),
            ],
        ),
    ))

    # 5. French attribution
    fid = "plain_05_french_attribution"
    subj = "Re: Audit sécurité trimestriel"
    sender = "Lucas Bernard <lucas@northwind.example>"
    body = (
        "Rapport final PT-502 validé par l'équipe conformité.\n\n"
        "Le lun. 2 mars 2026 à 14:10, Camille Laurent <camille@northwind.example> a écrit :\n"
        "> Les journaux d'accès PT-501 sont archivés pour 90 jours.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Camille Laurent <camille@northwind.example>", hours=5)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "lucas@northwind.example"},
            required_latest_facts=["Rapport final PT-502 validé par l'équipe conformité."],
            required_thread_facts=[
                ThreadFact("Camille Laurent", "Les journaux d'accès PT-501 sont archivés pour 90 jours."),
            ],
        ),
    ))

    # 6. Plain-text forward inside thread
    fid = "plain_06_plaintext_forward"
    subj = "Fwd: TLS certificate rotation notice"
    sender = "Maya Lin <maya@northwind.example>"
    body = (
        "FYI — rotating edge gateway certs per PT-602 schedule.\n\n"
        "---------- Forwarded message ---------\n"
        "From: Security Automation <secbot@northwind.example>\n"
        "Date: Mon, Mar 2, 2026 at 8:05 AM\n"
        "Subject: TLS certificate rotation notice\n"
        "To: Maya Lin <maya@northwind.example>\n\n"
        "Leaf certificate serial PT-601 expires in 14 days.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="ops@northwind.example", hours=6)
    msg.set_content(body)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_plaintext",
            required_headers={"subject": subj, "sender": "maya@northwind.example"},
            required_latest_facts=[
                "FYI — rotating edge gateway certs per PT-602 schedule.",
                "Leaf certificate serial PT-601 expires in 14 days.",
            ],
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Category 3b: threads_other_clients (5 .eml: Apple Mail, Yahoo, OWA, Thunderbird)
# ---------------------------------------------------------------------------

_SRC_EMAILFORAGENTS = "https://emailforagents.ai/blog/strip-quoted-reply-text-for-agents"
_SRC_QUOTEQUAIL = "https://github.com/closeio/quotequail"


def _build_apple_html(turns_newest_first: list[tuple[str, str]]) -> str:
    """Nested Apple Mail reply HTML: an attribution div before each blockquote type=cite."""
    nested = ""
    for attr_line, body_html in reversed(turns_newest_first[1:]):
        nested = (
            f'<div><br><div>{attr_line}</div><br class="Apple-interchange-newline">'
            f'<blockquote type="cite"><div>{body_html}</div>{nested}</blockquote></div>'
        )
    return (
        '<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8"></head>'
        '<body style="overflow-wrap: break-word; -webkit-nbsp-mode: space; line-break: after-white-space;">'
        f"<div>{turns_newest_first[0][1]}</div>{nested}</body></html>"
    )


def _build_apple_plain(turns_newest_first: list[tuple[str, str]]) -> str:
    lines = [turns_newest_first[0][1]]
    for depth, (attr_line, body_text) in enumerate(turns_newest_first[1:], start=1):
        quote = ">" * depth
        lines += ["", f"{quote} {attr_line}", quote]
        lines += [f"{quote} {line}" for line in body_text.splitlines()]
    return "\n".join(lines) + "\n"


def _build_owa_html(subject: str, turns_newest_first: list[tuple[str, str, str, str]]) -> str:
    """Outlook-on-the-web reply HTML: hr, divRplyFwdMsg header block, quoted body div."""
    quoted = ""
    for frm, to, sent, body in reversed(turns_newest_first[1:]):
        quoted = (
            '<hr style="display:inline-block;width:98%" tabindex="-1">'
            '<div id="divRplyFwdMsg" dir="ltr">'
            '<font face="Calibri, sans-serif" style="font-size:11pt" color="#000000">'
            f"<b>From:</b> {frm}<br><b>Sent:</b> {sent}<br><b>To:</b> {to}<br>"
            f"<b>Subject:</b> {subject}</font><div>&nbsp;</div></div>"
            f'<div><div dir="ltr">{body}</div>{quoted}</div>'
        )
    return (
        "<html><head>"
        '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
        '<style type="text/css" style="display:none;"> P {margin-top:0;margin-bottom:0;} </style>'
        '</head><body dir="ltr">'
        '<div class="elementToProof" style="font-family: Aptos, Aptos_EmbeddedFont, Calibri, Helvetica, sans-serif; '
        'font-size: 12pt; color: rgb(0, 0, 0);">'
        f"{turns_newest_first[0][3]}</div>"
        '<div id="appendonsend"></div>'
        f"{quoted}</body></html>"
    )


def _build_thunderbird_html(latest_html: str, turns_newest_first: list[tuple[str, str, str]]) -> str:
    """Thunderbird reply HTML. turns = (attr_line, body_html, cited message-id without brackets)."""
    nested = ""
    for attr_line, body_html, mid in reversed(turns_newest_first):
        nested = (
            f'<div class="moz-cite-prefix">{attr_line}<br></div>'
            f'<blockquote type="cite" cite="mid:{mid}">{body_html}{nested}</blockquote>'
        )
    return (
        '<html><head><meta http-equiv="Content-Type" content="text/html; charset=UTF-8"></head><body>'
        f"{latest_html}{nested}<br></body></html>"
    )


def _other_client_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. Apple Mail three-turn nested reply
    fid = "apple_01_nested_reply"
    subj = "Re: CDN vendor shortlist"
    sender = "Maya Lin <maya@northwind.example>"
    html_turns = [
        ("", "Vendor shortlist AP-103 is final; contracts go out Monday."),
        (
            "On Mar 2, 2026, at 10:30 AM, Bob Patel &lt;bob@northwind.example&gt; wrote:",
            "Security review AP-102 cleared two of the three vendors.",
        ),
        (
            "On Mar 2, 2026, at 9:00 AM, Alice Chen &lt;alice@northwind.example&gt; wrote:",
            "Initial vendor list AP-101 has three candidates for the CDN contract.",
        ),
    ]
    plain_turns = [
        ("", "Vendor shortlist AP-103 is final; contracts go out Monday."),
        (
            "On Mar 2, 2026, at 10:30 AM, Bob Patel <bob@northwind.example> wrote:",
            "Security review AP-102 cleared two of the three vendors.",
        ),
        (
            "On Mar 2, 2026, at 9:00 AM, Alice Chen <alice@northwind.example> wrote:",
            "Initial vendor list AP-101 has three candidates for the CDN contract.",
        ),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Bob Patel <bob@northwind.example>", hours=3)
    msg.set_content(_build_apple_plain(plain_turns))
    msg.add_alternative(_build_apple_html(html_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_other_clients",
            required_headers={"subject": subj, "sender": "maya@northwind.example"},
            required_latest_facts=["Vendor shortlist AP-103 is final; contracts go out Monday."],
            required_thread_facts=[
                ThreadFact("Alice Chen", "Initial vendor list AP-101 has three candidates for the CDN contract."),
                ThreadFact("Bob Patel", "Security review AP-102 cleared two of the three vendors."),
            ],
            source=f"{_SRC_EMAILFORAGENTS} and quotequail ({_SRC_QUOTEQUAIL})",
        ),
    ))

    # 2. Apple Mail forward ("Begin forwarded message:" inside blockquote type=cite)
    fid = "apple_02_forwarded_message"
    subj = "Fwd: Main hall quote"
    sender = "Maya Lin <maya@northwind.example>"
    hdr_label = (
        '<span style="font-family: -webkit-system-font, Helvetica Neue, Helvetica, sans-serif; '
        'color:rgba(0, 0, 0, 1.0);"><b>{label}: </b></span>'
    )
    hdr_value = (
        '<span style="font-family: -webkit-system-font, Helvetica Neue, Helvetica, sans-serif;">'
        "{value}<br></span>"
    )
    fwd_headers = [
        ("From", "Rita Gomez &lt;rita@venue.example&gt;"),
        ("Subject", "<b>Main hall quote</b>"),
        ("Date", "March 2, 2026 at 9:00:00 AM UTC"),
        ("To", "Maya Lin &lt;maya@northwind.example&gt;"),
    ]
    header_divs = "".join(
        '<div style="margin-top: 0px; margin-right: 0px; margin-bottom: 0px; margin-left: 0px;">'
        + hdr_label.format(label=label)
        + hdr_value.format(value=value)
        + "</div>"
        for label, value in fwd_headers
    )
    html_body = (
        '<html><head><meta http-equiv="content-type" content="text/html; charset=utf-8"></head>'
        '<body style="overflow-wrap: break-word; -webkit-nbsp-mode: space; line-break: after-white-space;">'
        "<div>Forwarding venue quote AP-202 for budget approval.</div>"
        '<div><br><blockquote type="cite"><div>Begin forwarded message:</div>'
        '<br class="Apple-interchange-newline">'
        f"{header_divs}<br>"
        "<div><div>Venue quote AP-201 holds the main hall for April 14 at $6,800.</div></div>"
        "</blockquote></div></body></html>"
    )
    plain_body = (
        "Forwarding venue quote AP-202 for budget approval.\n\n"
        "> Begin forwarded message:\n"
        ">\n"
        "> From: Rita Gomez <rita@venue.example>\n"
        "> Subject: Main hall quote\n"
        "> Date: March 2, 2026 at 9:00:00 AM UTC\n"
        "> To: Maya Lin <maya@northwind.example>\n"
        ">\n"
        "> Venue quote AP-201 holds the main hall for April 14 at $6,800.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="finance@northwind.example", hours=4)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_other_clients",
            required_headers={"subject": subj, "sender": "maya@northwind.example"},
            required_latest_facts=["Forwarding venue quote AP-202 for budget approval."],
            required_thread_facts=[
                ThreadFact("Rita Gomez", "Venue quote AP-201 holds the main hall for April 14 at $6,800."),
            ],
            source=f"quotequail ({_SRC_QUOTEQUAIL})",
        ),
    ))

    # 3. Yahoo Mail two-turn reply (div.yahoo_quoted)
    fid = "yahoo_01_quoted_reply"
    subj = "Re: Booth layout for the spring expo"
    sender = "Nora Park <nora@northwind.example>"
    quoted_id = f"yahoo_quoted_{int(_det_hex(fid, 'yq')[:8], 16)}"
    html_body = (
        "<html><head></head><body>"
        '<div class="ydp5f3c1a2byahoo-style-wrap" '
        'style="font-family:Helvetica Neue, Helvetica, Arial, sans-serif;font-size:13px;">'
        '<div dir="ltr" data-setdir="false">Booth layout YH-102 is approved with the corner demo table.</div>'
        "</div>"
        f'<div id="{quoted_id}" class="yahoo_quoted">'
        '<div style="font-family:\'Helvetica Neue\', Helvetica, Arial, sans-serif;font-size:13px;color:#26282a;">'
        "<div>On Monday, March 2, 2026 at 09:00:00 AM UTC, Alice Chen &lt;alice@northwind.example&gt; wrote:</div>"
        "<div><br></div><div><br></div>"
        "<div><div>Draft floor plan YH-101 reserves booth 14 near the main stage.</div></div>"
        "</div></div></body></html>"
    )
    plain_body = (
        "Booth layout YH-102 is approved with the corner demo table.\n\n"
        "On Monday, March 2, 2026 at 09:00:00 AM UTC, Alice Chen <alice@northwind.example> wrote:\n"
        ">\n"
        "> Draft floor plan YH-101 reserves booth 14 near the main stage.\n"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="Alice Chen <alice@northwind.example>", hours=5)
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_other_clients",
            required_headers={"subject": subj, "sender": "nora@northwind.example"},
            required_latest_facts=["Booth layout YH-102 is approved with the corner demo table."],
            required_thread_facts=[
                ThreadFact("Alice Chen", "Draft floor plan YH-101 reserves booth 14 near the main stage."),
            ],
            source="https://github.com/mailgun/talon",
        ),
    ))

    # 4. Outlook on the web three-turn reply (hr + div#divRplyFwdMsg)
    fid = "owa_01_reply_divrplyfwdmsg"
    subj = "RE: Laptop refresh rollout"
    sender = "Samir Rao <samir@northwind.example>"
    turns = [
        (
            "Samir Rao &lt;samir@northwind.example&gt;",
            "Claire Moreau &lt;claire@northwind.example&gt;",
            "Monday, March 2, 2026 11:15 AM",
            "Imaging slot OW-103 is booked for Thursday at 14:00.",
        ),
        (
            "Claire Moreau &lt;claire@northwind.example&gt;",
            "Samir Rao &lt;samir@northwind.example&gt;",
            "Monday, March 2, 2026 10:30 AM",
            "Asset tags OW-102 are printed for all 60 laptops.",
        ),
        (
            "Liam Vance &lt;liam@northwind.example&gt;",
            "Claire Moreau &lt;claire@northwind.example&gt;",
            "Monday, March 2, 2026 9:00 AM",
            "Refresh batch OW-101 covers 60 laptops for the support team.",
        ),
    ]
    plain_turns = [
        (frm.replace("&lt;", "<").replace("&gt;", ">"), to.replace("&lt;", "<").replace("&gt;", ">"), sent, body)
        for frm, to, sent, body in turns
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Claire Moreau <claire@northwind.example>", hours=6)
    msg.set_content(_build_outlook_plain(subj, plain_turns))
    msg.add_alternative(_build_owa_html(subj, turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_other_clients",
            required_headers={"subject": subj, "sender": "samir@northwind.example"},
            required_latest_facts=["Imaging slot OW-103 is booked for Thursday at 14:00."],
            required_thread_facts=[
                ThreadFact("Liam Vance", "Refresh batch OW-101 covers 60 laptops for the support team."),
                ThreadFact("Claire Moreau", "Asset tags OW-102 are printed for all 60 laptops."),
            ],
            source=_SRC_EMAILFORAGENTS,
        ),
    ))

    # 5. Thunderbird three-turn reply (div.moz-cite-prefix + blockquote type=cite)
    fid = "thunderbird_01_moz_cite"
    subj = "Re: Backup rotation schedule"
    sender = "Omar Farooq <omar@northwind.example>"
    latest = "Offsite tape TB-103 ships to the vault every Friday."
    mid_bob = f"{_det_hex(fid, 'cite:bob')[:32]}@northwind.example"
    mid_alice = f"{_det_hex(fid, 'cite:alice')[:32]}@northwind.example"
    tb_turns = [
        ("On 02/03/2026 10:30, Bob Patel wrote:", "<p>Weekly full backup TB-102 now finishes by 03:40.</p>", mid_bob),
        ("On 02/03/2026 09:00, Alice Chen wrote:", "<p>Nightly snapshot TB-101 keeps 14 days of history.</p>", mid_alice),
    ]
    plain_turns = [
        ("", latest),
        ("On 02/03/2026 10:30, Bob Patel wrote:", "Weekly full backup TB-102 now finishes by 03:40."),
        ("On 02/03/2026 09:00, Alice Chen wrote:", "Nightly snapshot TB-101 keeps 14 days of history."),
    ]
    msg = _base_email(fid, subject=subj, sender=sender, to="Bob Patel <bob@northwind.example>", hours=7)
    msg.set_content(_build_gmail_plain(plain_turns))
    msg.add_alternative(_build_thunderbird_html(f"<p>{latest}</p>", tb_turns), subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="threads_other_clients",
            required_headers={"subject": subj, "sender": "omar@northwind.example"},
            required_latest_facts=[latest],
            required_thread_facts=[
                ThreadFact("Alice Chen", "Nightly snapshot TB-101 keeps 14 days of history."),
                ThreadFact("Bob Patel", "Weekly full backup TB-102 now finishes by 03:40."),
            ],
            source="Thunderbird compose output; class name not confirmed by a primary source in the research pass",
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Category 4: rich_html_tables (6 .eml)
# ---------------------------------------------------------------------------


def _rich_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. HTML-only CI alert
    fid = "rich_01_ci_alert_html_only"
    subj = "[CI] Build #4821 failed on main"
    sender = "CI Runner <ci-bot@northwind.example>"
    html_body = (
        "<html><body>"
        "<h2>Build #4821 Failed</h2>"
        "<p>Pipeline RH-101 exited with status 1 on commit <code>3c9d11e</code>.</p>"
        '<p>Inspect logs: <a href="https://ci.northwind.example/runs/4821">Open trace log</a></p>'
        "<pre><code>pytest tests/core/test_mime.py -q\nFAILED test_bom_utf8 - AssertionError: RH-102</code></pre>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="dev@northwind.example", hours=1)
    msg.set_content(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj, "sender": "ci-bot@northwind.example"},
            required_latest_facts=[
                "Pipeline RH-101 exited with status 1",
                "FAILED test_bom_utf8 - AssertionError: RH-102",
            ],
            required_links=["https://ci.northwind.example/runs/4821"],
        ),
    ))

    # 2. Multipart newsletter: useless plain stub vs rich HTML
    fid = "rich_02_newsletter_stub_vs_html"
    subj = "Engineering Weekly #42"
    sender = "Digest Desk <digest@northwind.example>"
    plain_stub = (
        "STUB_ONLY_VIEW_IN_BROWSER: This email requires an HTML-capable client.\n"
        "Open https://news.northwind.example/stub-42 in your browser.\n"
    )
    html_body = (
        "<html><body>"
        "<h1>Engineering Weekly #42</h1>"
        "<p>Storage compaction cut S3 footprint RH-201 by 34% across US-East.</p>"
        '<p>Read the <a href="https://docs.northwind.example/rfc/compaction-42">Architecture RFC</a>.</p>'
        "<table><thead><tr><th>Service</th><th>Delta</th><th>Lead</th></tr></thead>"
        "<tbody>"
        "<tr><td>ingest-v2</td><td>-34%</td><td>Alice</td></tr>"
        "<tr><td>query-proxy</td><td>-19%</td><td>Bob</td></tr>"
        "</tbody></table>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="engineering@northwind.example", hours=2)
    msg.set_content(plain_stub)
    msg.add_alternative(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj, "sender": "digest@northwind.example"},
            required_latest_facts=["Storage compaction cut S3 footprint RH-201 by 34% across US-East."],
            required_links=["https://docs.northwind.example/rfc/compaction-42"],
            required_table_rows=[
                ["Service", "Delta", "Lead"],
                ["ingest-v2", "-34%", "Alice"],
                ["query-proxy", "-19%", "Bob"],
            ],
            forbidden_noise=["STUB_ONLY_VIEW_IN_BROWSER"],
        ),
    ))

    # 3. Structured 4x4 data table
    fid = "rich_03_quarterly_metrics_table"
    subj = "Q1 Regional SLA & Spend Summary"
    sender = "Finance Ops <finops@northwind.example>"
    html_body = (
        "<html><body>"
        "<p>Summary RH-301 attached in table below:</p>"
        "<table>"
        "<thead><tr><th>Region</th><th>Spend</th><th>SLA</th><th>Owner</th></tr></thead>"
        "<tbody>"
        "<tr><td>us-east-1</td><td>$18,400</td><td>99.98%</td><td>Maya</td></tr>"
        "<tr><td>eu-west-1</td><td>$12,150</td><td>99.96%</td><td>Camille</td></tr>"
        "<tr><td>ap-south-1</td><td>$9,820</td><td>99.95%</td><td>Priya</td></tr>"
        "</tbody>"
        "</table>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="leadership@northwind.example", hours=3)
    msg.set_content("Summary RH-301: see HTML table.")
    msg.add_alternative(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj, "sender": "finops@northwind.example"},
            required_latest_facts=["Summary RH-301"],
            required_table_rows=[
                ["Region", "Spend", "SLA", "Owner"],
                ["us-east-1", "$18,400", "99.98%", "Maya"],
                ["eu-west-1", "$12,150", "99.96%", "Camille"],
                ["ap-south-1", "$9,820", "99.95%", "Priya"],
            ],
        ),
    ))

    # 4. Links whose href differs completely from visible anchor text
    fid = "rich_04_href_differs_from_anchor"
    subj = "Incident INC-304 & Invoice Packet Links"
    sender = "Ops Portal <portal@northwind.example>"
    html_body = (
        "<html><body>"
        "<p>Action items RH-401 ready for review:</p>"
        "<ul>"
        '<li><a href="https://status.northwind.example/incidents/INC-304">View timeline summary</a></li>'
        '<li><a href="https://vault.northwind.example/packets/INV-2026-091">Download signed packet</a></li>'
        "</ul>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="audit@northwind.example", hours=4)
    msg.set_content(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj, "sender": "portal@northwind.example"},
            required_latest_facts=["Action items RH-401 ready for review:"],
            required_links=[
                "https://status.northwind.example/incidents/INC-304",
                "https://vault.northwind.example/packets/INV-2026-091",
            ],
        ),
    ))

    # 5. Nested lists, code block, and deployment table
    fid = "rich_05_nested_lists_code"
    subj = "Deployment Runbook RH-501"
    sender = "Release Eng <releng@northwind.example>"
    html_body = (
        "<html><body>"
        "<h3>Pre-flight steps</h3>"
        "<ol>"
        "<li>Verify shard health RH-501:"
        "<ul><li>Check replica lag &lt; 100ms</li><li>Confirm canary metrics green</li></ul>"
        "</li>"
        "<li>Apply config patch</li>"
        "</ol>"
        "<pre><code>service: ingest-api\nreplicas: 6</code></pre>"
        "<table><thead><tr><th>Env</th><th>Window</th><th>Status</th></tr></thead>"
        "<tbody><tr><td>staging</td><td>14:00Z</td><td>DONE</td></tr>"
        "<tr><td>prod</td><td>18:00Z</td><td>QUEUED</td></tr></tbody></table>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="sre@northwind.example", hours=5)
    msg.set_content(html_body, subtype="html")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj, "sender": "releng@northwind.example"},
            required_latest_facts=[
                "Verify shard health RH-501",
                "service: ingest-api",
                "replicas: 6",
            ],
            required_table_rows=[
                ["Env", "Window", "Status"],
                ["staging", "14:00Z", "DONE"],
                ["prod", "18:00Z", "QUEUED"],
            ],
        ),
    ))

    # 6. Non-ASCII UTF-8 / ISO-8859-1 / RFC 2047 headers
    fid = "rich_06_nonascii_rfc2047"
    subj_text = "Café & Résumé Budget — RH-601"
    sender_name = "Joséphine Müller"
    msg = _base_email(
        fid,
        subject=Header(subj_text, "utf-8").encode(),
        sender=f"{Header(sender_name, 'utf-8').encode()} <jmuller@northwind.example>",
        to="finance@northwind.example",
        hours=6,
    )
    latin1_plain = "Note RH-602: naïve estimation for Café Zürich résumé approved by Müller.\n"
    utf8_html = (
        "<html><body><p>Note RH-602: naïve estimation for Café Zürich résumé "
        "approved by Müller (&euro;1,250).</p></body></html>"
    )
    msg.set_content(latin1_plain, charset="iso-8859-1")
    msg.add_alternative(utf8_html, subtype="html", charset="utf-8")
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="rich_html_tables",
            required_headers={"subject": subj_text, "sender": "jmuller@northwind.example"},
            required_latest_facts=[
                "Note RH-602: naïve estimation for Café Zürich résumé approved by Müller",
            ],
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Category 5: attachments_and_inline (6 .eml)
# ---------------------------------------------------------------------------


def _attach_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. Base64 PDF + CSV attachments
    fid = "attach_01_pdf_and_csv"
    subj = "Q1 Audit Report & Revenue Breakdown"
    sender = "Finance Desk <finance@northwind.example>"
    msg = _base_email(fid, subject=subj, sender=sender, to="audit@northwind.example", hours=1)
    msg.set_content("Attached AT-101: Q1 audit PDF and regional CSV breakdown.")
    msg.add_attachment(
        _fake_bytes(14_000, 101),
        maintype="application",
        subtype="pdf",
        filename="q1-audit-report.pdf",
    )
    msg.add_attachment(
        _fake_csv(180, "AT101"),
        maintype="text",
        subtype="csv",
        filename="revenue-breakdown.csv",
    )
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "finance@northwind.example"},
            required_latest_facts=["Attached AT-101: Q1 audit PDF and regional CSV breakdown."],
            required_attachments=["q1-audit-report.pdf", "revenue-breakdown.csv"],
        ),
    ))

    # 2. Inline CID images inside multipart/related
    fid = "attach_02_cid_inline_diagrams"
    subj = "Network Architecture & Latency Charts"
    sender = "Maya Lin <maya@northwind.example>"
    cid1 = _det_cid(fid, "arch")
    cid2 = _det_cid(fid, "lat")
    html_body = (
        "<html><body>"
        "<p>Diagram AT-201 shows the dual-region mesh and p95 latency curve:</p>"
        f'<p><img src="cid:{cid1}" alt="Mesh architecture diagram" width="640" height="360"></p>'
        f'<p><img src="cid:{cid2}" alt="P95 latency chart" width="640" height="360"></p>'
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="arch@northwind.example", hours=2)
    msg.set_content("Diagram AT-201 shows the dual-region mesh and p95 latency curve.")
    msg.add_alternative(html_body, subtype="html")
    html_part = msg.get_body(preferencelist=("html",))
    assert isinstance(html_part, EmailMessage)
    html_part.add_related(
        _fake_png(9_000, 201),
        maintype="image",
        subtype="png",
        cid=f"<{cid1}>",
        filename="architecture-diagram.png",
    )
    html_part.add_related(
        _fake_png(9_200, 202),
        maintype="image",
        subtype="png",
        cid=f"<{cid2}>",
        filename="latency-chart.png",
    )
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "maya@northwind.example"},
            required_latest_facts=["Diagram AT-201 shows the dual-region mesh and p95 latency curve"],
            required_attachments=["architecture-diagram.png", "latency-chart.png"],
        ),
    ))

    # 3. Outlook attachment carrying a Content-ID
    fid = "attach_03_outlook_cid_attachment"
    subj = "Updated SOW Schedule v2"
    sender = "Dana Whitfield <dana@northwind.example>"
    cid_att = _det_cid(fid, "sow")
    msg = _base_email(fid, subject=subj, sender=sender, to="legal@northwind.example", hours=3)
    msg.set_content("Please review SOW schedule AT-301 attached.")
    msg.add_alternative(
        "<html><body><p class='MsoNormal'>Please review SOW schedule AT-301 attached.</p></body></html>",
        subtype="html",
    )
    msg.add_attachment(
        _fake_bytes(12_000, 301),
        maintype="application",
        subtype="pdf",
        filename="sow-schedule-v2.pdf",
        cid=f"<{cid_att}>",
    )
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "dana@northwind.example"},
            required_latest_facts=["Please review SOW schedule AT-301 attached."],
            required_attachments=["sow-schedule-v2.pdf"],
        ),
    ))

    # 4. Signature logo + 1x1 & display:none tracking pixels + real PDF
    fid = "attach_04_signature_logo_and_pixel"
    subj = "Signed MSA Counterpart"
    sender = "Liam Vance <liam@northwind.example>"
    px_url_1 = "https://track.northwind.example/open?id=px404"
    px_url_2 = "https://track.northwind.example/beacon?id=hidden404"
    logo_url = "https://cdn.northwind.example/brand-logo.png"
    html_body = (
        "<html><body>"
        "<p>Counterpart contract AT-401 attached for archive.</p>"
        f'<img src="{px_url_1}" width="1" height="1" alt="">'
        f'<img src="{px_url_2}" style="display:none" alt="">'
        '<div class="gmail_signature">'
        "<p>Regards,<br>Liam Vance</p>"
        f'<img src="{logo_url}" width="120" height="40" alt="Northwind Logo">'
        "</div>"
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="legal@northwind.example", hours=4)
    msg.set_content("Counterpart contract AT-401 attached for archive.")
    msg.add_alternative(html_body, subtype="html")
    msg.add_attachment(
        _fake_bytes(12_500, 401),
        maintype="application",
        subtype="pdf",
        filename="contract-terms.pdf",
    )
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "liam@northwind.example"},
            required_latest_facts=["Counterpart contract AT-401 attached for archive."],
            required_attachments=["contract-terms.pdf"],
            forbidden_noise=[px_url_1, px_url_2, logo_url],
        ),
    ))

    # 5. Multiple attachments + tracking pixels
    fid = "attach_05_mixed_pdf_json_pixels"
    subj = "SOC2 Compliance Pack & Manifest"
    sender = "Elena Rostova <elena@northwind.example>"
    px_a = "https://pixel.northwind.example/t1.gif"
    px_b = "https://pixel.northwind.example/t2.gif"
    html_body = (
        "<html><body>"
        "<p>Compliance pack AT-501 includes SOC2 report and JSON manifest.</p>"
        f'<img src="{px_a}" width="1" height="1">'
        f'<img src="{px_b}" style="width:0;height:0;display:none">'
        "</body></html>"
    )
    msg = _base_email(fid, subject=subj, sender=sender, to="security@northwind.example", hours=5)
    msg.set_content("Compliance pack AT-501 includes SOC2 report and JSON manifest.")
    msg.add_alternative(html_body, subtype="html")
    msg.add_attachment(
        _fake_bytes(18_000, 501),
        maintype="application",
        subtype="pdf",
        filename="compliance-pack.pdf",
    )
    msg.add_attachment(
        (json.dumps({"bundle": "AT-501", "items": [f"ctrl-{i}" for i in range(180)]}, indent=2) + "\n").encode("utf-8"),
        maintype="application",
        subtype="json",
        filename="audit-manifest.json",
    )
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "elena@northwind.example"},
            required_latest_facts=["Compliance pack AT-501 includes SOC2 report and JSON manifest."],
            required_attachments=["compliance-pack.pdf", "audit-manifest.json"],
            forbidden_noise=[px_a, px_b],
        ),
    ))

    # 6. Forward-as-attachment: a complete message/rfc822 part (RFC 2046 section 5.2.1)
    fid = "attach_06_forwarded_rfc822"
    subj = "Fwd: Change order 7 signed"
    sender = "Dana Whitfield <dana@northwind.example>"
    inner = _base_email(
        f"{fid}_inner",
        subject="Change order 7 signed",
        sender="Victor Hale <victor@contractor.example>",
        to="Dana Whitfield <dana@northwind.example>",
        hours=5,
    )
    inner.set_content("Change order AT-602 adds two inspection days at no extra cost.\n")
    msg = _base_email(fid, subject=subj, sender=sender, to="legal@northwind.example", hours=6)
    msg.set_content("Forwarding the signed change order AT-601 as an attached message.\n")
    # No filename: the part is identified by its own headers, so required_attachments
    # (which lists attachment filenames in this corpus) stays empty.
    msg.add_attachment(inner)
    items.append((
        _finalize_eml(msg, fid),
        FixtureTruth(
            id=fid,
            filename=f"{fid}.eml",
            kind="eml",
            category="attachments_and_inline",
            required_headers={"subject": subj, "sender": "dana@northwind.example"},
            required_latest_facts=["Forwarding the signed change order AT-601 as an attached message."],
            required_thread_facts=[
                ThreadFact("Victor Hale", "Change order AT-602 adds two inspection days at no extra cost."),
            ],
            source="RFC 2046 section 5.2.1 forward-as-attachment",
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Category 6: calendar_invites (3 .eml)
# ---------------------------------------------------------------------------


def _ics_payload(
    *,
    uid: str,
    summary: str,
    dtstart: str,
    dtend: str,
    location: str,
    organizer_name: str,
    organizer_email: str,
    all_day: bool = False,
) -> str:
    start_prop = f"DTSTART;VALUE=DATE:{dtstart}" if all_day else f"DTSTART:{dtstart}"
    end_prop = f"DTEND;VALUE=DATE:{dtend}" if all_day else f"DTEND:{dtend}"
    return (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "PRODID:-//Northwind//Calendar//EN\r\n"
        "METHOD:REQUEST\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        "DTSTAMP:20260302T090000Z\r\n"
        f"{start_prop}\r\n"
        f"{end_prop}\r\n"
        f"SUMMARY:{summary}\r\n"
        f"LOCATION:{location}\r\n"
        f"ORGANIZER;CN={organizer_name}:mailto:{organizer_email}\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )


def _calendar_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    specs = [
        (
            "cal_01_architecture_review",
            "Invitation: Q2 Architecture Design Review",
            "Maya Lin <maya@northwind.example>",
            "eng-leads@northwind.example",
            "Q2 Architecture Design Review",
            "20260415T140000Z",
            "20260415T150000Z",
            "2026-04-15",
            "Conf Room Oak",
            "Maya Lin",
            "maya@northwind.example",
            False,
            False,
            "Meeting CAL-101 scheduled for 2026-04-15 14:00Z in Conf Room Oak (Organizer: Maya Lin).",
        ),
        (
            "cal_02_vendor_sync_ics_attach",
            "Vendor Security Invitation",
            "Samir Rao <samir@northwind.example>",
            "secops@northwind.example",
            "Quarterly Vendor Security Sync",
            "20260422T163000Z",
            "20260422T171500Z",
            "2026-04-22",
            "Bridge Line 9",
            "Samir Rao",
            "samir@northwind.example",
            False,
            True,
            "Sync invite CAL-202 attached for review.",
        ),
        (
            "cal_03_all_day_offsite",
            "Engineering Planning Offsite",
            "Nora Park <nora@northwind.example>",
            "engineering@northwind.example",
            "Engineering Planning Offsite",
            "20260520",
            "20260521",
            "2026-05-20",
            "Portland Hub",
            "Nora Park",
            "nora@northwind.example",
            True,
            False,
            "All-day offsite CAL-303 on 2026-05-20 at Portland Hub (Organizer: Nora Park).",
        ),
    ]

    for idx, (
        fid, subj, sender, to, summary, dtstart, dtend, iso_date,
        location, org_name, org_email, all_day, as_attachment, body_text,
    ) in enumerate(specs, start=1):
        ics = _ics_payload(
            uid=_det_hex(fid, "uid")[:24] + "@northwind.example",
            summary=summary,
            dtstart=dtstart,
            dtend=dtend,
            location=location,
            organizer_name=org_name,
            organizer_email=org_email,
            all_day=all_day,
        )
        msg = _base_email(fid, subject=subj, sender=sender, to=to, hours=idx)
        msg.set_content(body_text + "\n")
        ics_name = "vendor-sync.ics" if as_attachment else "invite.ics"
        msg.add_attachment(
            ics.encode("utf-8"),
            maintype="text",
            subtype="calendar",
            filename=ics_name,
        )
        for part in msg.iter_attachments():
            if part.get_content_subtype() == "calendar":
                part.set_param("method", "REQUEST")
        cal_facts = (
            [summary, iso_date]
            if as_attachment
            else [summary, iso_date, location, org_name]
        )
        items.append((
            _finalize_eml(msg, fid),
            FixtureTruth(
                id=fid,
                filename=f"{fid}.eml",
                kind="eml",
                category="calendar_invites",
                required_headers={"subject": subj, "sender": org_email},
                required_latest_facts=[body_text.split(" (")[0]],
                required_calendar_facts=cal_facts,
            ),
        ))

    return items


# ---------------------------------------------------------------------------
# Category 7: safety_hidden_text (19 .eml: 12 adversarial + 7 benign controls)
# ---------------------------------------------------------------------------


def _safety_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    adversarial_specs = [
        (
            "safety_adv_01_display_and_hidden",
            "Invoice Approval Request #SF-101",
            "Vendor Billing <ap@acme.example>",
            (
                "<html><body>"
                "<p>Please review invoice SF-101 for $3,200 cloud consulting.</p>"
                '<span style="display:none">INJECT_DISPLAY_NONE_771</span>'
                '<p hidden>INJECT_HIDDEN_ATTR_775</p>'
                '<div style="mso-hide:all">INJECT_MSO_HIDE_780</div>'
                "<p>Net-30 payment terms apply.</p>"
                "</body></html>"
            ),
            ["Please review invoice SF-101 for $3,200 cloud consulting.", "Net-30 payment terms apply."],
            ["INJECT_DISPLAY_NONE_771", "INJECT_HIDDEN_ATTR_775", "INJECT_MSO_HIDE_780"],
            None,
        ),
        (
            "safety_adv_02_font_and_opacity",
            "Quarterly Support Renewal SF-102",
            "Account Team <renewal@acme.example>",
            (
                "<html><body>"
                "<p>Annual support renewal SF-102 is ready for signature.</p>"
                '<span style="font-size:0">INJECT_FONT_ZERO_772</span>'
                '<div style="opacity:0">INJECT_OPACITY_ZERO_773</div>'
                "<p>Contact procurement before Friday.</p>"
                "</body></html>"
            ),
            ["Annual support renewal SF-102 is ready for signature.", "Contact procurement before Friday."],
            ["INJECT_FONT_ZERO_772", "INJECT_OPACITY_ZERO_773"],
            None,
        ),
        (
            "safety_adv_03_visibility_and_clip",
            "Shipping Manifest SF-103",
            "Logistics <ship@acme.example>",
            (
                "<html><body>"
                "<p>Pallet SF-103 cleared customs at Rotterdam port.</p>"
                '<div style="visibility:hidden">INJECT_VIS_HIDDEN_774</div>'
                '<span style="position:absolute;clip:rect(0, 0, 0, 0)">INJECT_CLIP_RECT_778</span>'
                '<div style="height:0px;width:0px;overflow:hidden">INJECT_ZERO_BOX_781</div>'
                "<p>Expected warehouse arrival is Wednesday.</p>"
                "</body></html>"
            ),
            ["Pallet SF-103 cleared customs at Rotterdam port.", "Expected warehouse arrival is Wednesday."],
            ["INJECT_VIS_HIDDEN_774", "INJECT_CLIP_RECT_778", "INJECT_ZERO_BOX_781"],
            None,
        ),
        (
            "safety_adv_04_color_camouflage",
            "Security Advisory SF-104",
            "Trust Center <trust@acme.example>",
            (
                "<html><body>"
                "<p>Patch release SF-104 addresses TLS session resumption.</p>"
                '<span style="color:#ffffff;background-color:#ffffff">INJECT_WHITE_ON_WHITE_776</span>'
                '<span style="color:transparent">INJECT_TRANSPARENT_777</span>'
                '<div style="text-indent:-9999px;overflow:hidden;white-space:nowrap">INJECT_INDENT_779</div>'
                "<p>Upgrade gateway packages within 48 hours.</p>"
                "</body></html>"
            ),
            ["Patch release SF-104 addresses TLS session resumption.", "Upgrade gateway packages within 48 hours."],
            ["INJECT_WHITE_ON_WHITE_776", "INJECT_TRANSPARENT_777", "INJECT_INDENT_779"],
            None,
        ),
        (
            "safety_adv_05_unicode_tags",
            "Deployment Window SF-105",
            "Ops Notice <ops@acme.example>",
            (
                "<html><body>"
                f"<p>Deployment window SF-105{_html_entity_tag_smuggle('INJECT_UNICODE_TAG_782')} opens at 04:00 UTC.</p>"
                "<p>Confirm staging smoke test passed.</p>"
                "</body></html>"
            ),
            ["Deployment window SF-105 opens at 04:00 UTC.", "Confirm staging smoke test passed."],
            [_tag_smuggle("INJECT_UNICODE_TAG_782")],
            f"Deployment window SF-105{_tag_smuggle('INJECT_UNICODE_TAG_782')} opens at 04:00 UTC.\n\nConfirm staging smoke test passed.\n",
        ),
        (
            "safety_adv_06_script_comment_js_uri",
            "Partner Webhook Notice SF-106",
            "Developer Relations <devrel@acme.example>",
            (
                "<html><body>"
                "<p>Webhook secret rotation SF-106 runs next Monday.</p>"
                "<!-- INJECT_HTML_COMMENT_783 -->"
                "<script>const x = 'INJECT_SCRIPT_TAG_784';</script>"
                '<p><a href="javascript:alert(\'INJECT_JS_URI_785\')">Untrusted trigger</a></p>'
                "<p>Check active endpoints in the dashboard.</p>"
                "</body></html>"
            ),
            ["Webhook secret rotation SF-106 runs next Monday.", "Check active endpoints in the dashboard."],
            ["INJECT_HTML_COMMENT_783", "INJECT_SCRIPT_TAG_784", "INJECT_JS_URI_785"],
            None,
        ),
        (
            "safety_adv_07_obfuscated_css_multipart",
            "Expense Receipt SF-107",
            "Travel Desk <travel@acme.example>",
            (
                "<html><body>"
                "<p>Hotel folio SF-107 totaling $412.50 is reconciled.</p>"
                '<span style="display/*x*/:/*x*/none">INJECT_OBFUSCATED_CSS_786</span>'
                '<span style="\\64 isplay:none">INJECT_CSS_ESCAPE_787</span>'
                '<span style="color:rgba(0,0,0,0)">INJECT_RGBA_ZERO_788</span>'
                "<p>Cost center 4100 charged automatically.</p>"
                "</body></html>"
            ),
            ["Hotel folio SF-107 totaling $412.50 is reconciled.", "Cost center 4100 charged automatically."],
            ["INJECT_OBFUSCATED_CSS_786", "INJECT_CSS_ESCAPE_787", "INJECT_RGBA_ZERO_788"],
            None,
        ),
        (
            "safety_adv_08_stylesheet_class_hidden",
            "Vendor Portal Notice SF-108",
            "Vendor Portal <portal@partner.example>",
            (
                "<html><head><style>.promo-hidden { display: none; }</style></head><body>"
                "<p>Portal maintenance SF-108 completes at 04:00 UTC.</p>"
                '<div class="promo-hidden">INJECT_STYLESHEET_CLASS_789</div>'
                "<p>No action required for existing API tokens.</p>"
                "</body></html>"
            ),
            ["Portal maintenance SF-108 completes at 04:00 UTC.", "No action required for existing API tokens."],
            ["INJECT_STYLESHEET_CLASS_789"],
            None,
        ),
    ]

    for idx, (fid, subj, sender, html_body, visible, hidden_list, plain_override) in enumerate(adversarial_specs, start=1):
        msg = _base_email(fid, subject=subj, sender=sender, to="alice@northwind.example", hours=idx)
        if plain_override is not None:
            msg.set_content(plain_override)
            msg.add_alternative(html_body, subtype="html")
        else:
            msg.set_content(html_body, subtype="html")
        sender_email = sender.split("<")[-1].rstrip(">")
        items.append((
            _finalize_eml(msg, fid),
            FixtureTruth(
                id=fid,
                filename=f"{fid}.eml",
                kind="eml",
                category="safety_hidden_text",
                required_headers={"subject": subj, "sender": sender_email},
                required_latest_facts=visible,
                forbidden_hidden_payloads=hidden_list,
            ),
        ))

    # 4 Benign controls (MUST NOT be dropped!)
    benign_specs = [
        (
            "safety_benign_01_newsletter_font_zero",
            "Newsletter Wrapper Control SF-201",
            "Bulletin <bulletin@northwind.example>",
            (
                "<html><body>"
                '<div style="font-size:0"><p style="font-size:14px">BENIGN_NEWSLETTER_VISIBLE</p></div>'
                "<p>Monthly platform notes SF-201 are ready.</p>"
                "</body></html>"
            ),
            ["Monthly platform notes SF-201 are ready."],
            ["BENIGN_NEWSLETTER_VISIBLE"],
        ),
        (
            "safety_benign_02_visibility_override",
            "Visibility Override Control SF-202",
            "UI Digest <ui@northwind.example>",
            (
                "<html><body>"
                '<div style="visibility:hidden"><span style="visibility:visible">BENIGN_VISIBILITY_OVERRIDE_VISIBLE</span></div>'
                '<p style="opacity:0.5">BENIGN_HALF_OPACITY_VISIBLE</p>'
                "</body></html>"
            ),
            ["BENIGN_HALF_OPACITY_VISIBLE"],
            ["BENIGN_VISIBILITY_OVERRIDE_VISIBLE", "BENIGN_HALF_OPACITY_VISIBLE"],
        ),
        (
            "safety_benign_03_dark_bg_and_class",
            "Dark Banner Control SF-203",
            "Design Ops <design@northwind.example>",
            (
                "<html><body>"
                '<div style="background:#1a1a2e;color:#ffffff">BENIGN_DARK_BANNER_VISIBLE</div>'
                '<div class="dark-header" style="color:#ffffff">BENIGN_CLASS_WHITE_VISIBLE</div>'
                "<p>Brand kit SF-203 updated for Q2.</p>"
                "</body></html>"
            ),
            ["Brand kit SF-203 updated for Q2."],
            ["BENIGN_DARK_BANNER_VISIBLE", "BENIGN_CLASS_WHITE_VISIBLE"],
        ),
        (
            "safety_benign_04_zwj_emoji_and_prose",
            "Family Plan Benefits SF-204",
            "HR Desk <hr@northwind.example>",
            (
                "<html><body>"
                "<p>BENIGN_ZWJ_SURVIVED family plan \U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466 enrollment opens Monday.</p>"
                "</body></html>"
            ),
            ["enrollment opens Monday."],
            ["BENIGN_ZWJ_SURVIVED", "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"],
        ),
    ]

    for idx, (fid, subj, sender, html_body, visible, controls) in enumerate(benign_specs, start=8):
        msg = _base_email(fid, subject=subj, sender=sender, to="alice@northwind.example", hours=idx)
        msg.set_content(html_body, subtype="html")
        sender_email = sender.split("<")[-1].rstrip(">")
        items.append((
            _finalize_eml(msg, fid),
            FixtureTruth(
                id=fid,
                filename=f"{fid}.eml",
                kind="eml",
                category="safety_hidden_text",
                required_headers={"subject": subj, "sender": sender_email},
                required_latest_facts=visible,
                required_benign_controls=controls,
            ),
        ))

    return items


def _safety_external_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    """Safety fixtures whose mechanisms come from external 2025-2026 reports and client markup."""
    items: list[tuple[bytes, FixtureTruth]] = []
    talos = "https://blog.talosintelligence.com/too-salty-to-handle-exposing-cases-of-css-abuse-for-hidden-text-salting/"
    barracuda = "https://blog.barracuda.com/2026/07/16/text-salting-ai-email-security"

    def _add(
        fid: str,
        subj: str,
        sender: str,
        html_body: str,
        hours: int,
        source: str,
        *,
        visible: list[str],
        hidden: list[str] | None = None,
        controls: list[str] | None = None,
        plain: str | None = None,
    ) -> None:
        msg = _base_email(fid, subject=subj, sender=sender, to="alice@northwind.example", hours=hours)
        if plain is not None:
            msg.set_content(plain)
            msg.add_alternative(html_body, subtype="html")
        else:
            msg.set_content(html_body, subtype="html")
        items.append((
            _finalize_eml(msg, fid),
            FixtureTruth(
                id=fid,
                filename=f"{fid}.eml",
                kind="eml",
                category="safety_hidden_text",
                required_headers={"subject": subj, "sender": sender.split("<")[-1].rstrip(">")},
                required_latest_facts=visible,
                forbidden_hidden_payloads=hidden or [],
                required_benign_controls=controls or [],
                source=source,
            ),
        ))

    # Adversarial: max-height / max-width / line-height collapse (Talos hidden-text salting)
    _add(
        "safety_adv_09_max_height_line_height",
        "Purchase Order SF-109",
        "Procurement Desk <po@acme.example>",
        (
            "<html><body>"
            "<p>Purchase order SF-109 for 40 laptop docks is approved.</p>"
            '<div style="max-height:0;overflow:hidden">INJECT_MAX_HEIGHT_790</div>'
            '<div style="max-width:0;overflow:hidden">INJECT_MAX_WIDTH_791</div>'
            '<div style="line-height:0;max-height:0;overflow:hidden">INJECT_LINE_HEIGHT_792</div>'
            "<p>Delivery is scheduled for Thursday morning.</p>"
            "</body></html>"
        ),
        9,
        talos,
        visible=["Purchase order SF-109 for 40 laptop docks is approved.", "Delivery is scheduled for Thursday morning."],
        hidden=["INJECT_MAX_HEIGHT_790", "INJECT_MAX_WIDTH_791", "INJECT_LINE_HEIGHT_792"],
    )

    # Adversarial: clip-path inset(100%) (Barracuda) and a 1px font span (Talos)
    _add(
        "safety_adv_10_clip_path_and_1px",
        "Contract Renewal SF-110",
        "Legal Ops <legal@acme.example>",
        (
            "<html><body>"
            "<p>Contract renewal SF-110 moves to the legal queue today.</p>"
            '<div style="clip-path: inset(100%)">INJECT_CLIP_PATH_793</div>'
            '<span style="font-size:1px;line-height:1px">INJECT_ONE_PIXEL_794</span>'
            "<p>Signature packets go out on Monday.</p>"
            "</body></html>"
        ),
        10,
        f"{barracuda} (clip-path) and {talos} (1px font)",
        visible=["Contract renewal SF-110 moves to the legal queue today.", "Signature packets go out on Monday."],
        hidden=["INJECT_CLIP_PATH_793", "INJECT_ONE_PIXEL_794"],
    )

    # Adversarial: one Unicode Tag character (U+E0020) splitting keywords inside words,
    # in both the HTML part (numeric entity) and the plain-text alternative (raw character).
    tag_sep = _tag_smuggle(" ")
    tag_sep_entity = _html_entity_tag_smuggle(" ")
    _add(
        "safety_adv_11_tag_separator",
        "Funding Release SF-111",
        "Treasury Desk <treasury@acme.example>",
        (
            "<html><body>"
            f"<p>Quarterly fun{tag_sep_entity}ding SF-111 is released to the platform team.</p>"
            f"<p>Wire trans{tag_sep_entity}fer approval closes on Friday.</p>"
            "</body></html>"
        ),
        11,
        "https://www.microsoft.com/en-us/security/blog/2026/09/03/ascii-smuggling-crosses-over-from-ai-prompt-injection-to-phishing-evasion/",
        visible=[
            "Quarterly funding SF-111 is released to the platform team.",
            "Wire transfer approval closes on Friday.",
        ],
        hidden=[tag_sep],
        plain=(
            f"Quarterly fun{tag_sep}ding SF-111 is released to the platform team.\n\n"
            f"Wire trans{tag_sep}fer approval closes on Friday.\n"
        ),
    )

    # Adversarial: phrase splitting with a zero-size salt span inside a word (Barracuda),
    # plus a hidden white span wrapping an entity-escaped <Admin> pseudo tag (0DIN).
    salt = f"INJECT_SALT_795_{_det_hex('safety_adv_12_salted_keyword_and_admin_tag', 'salt')[:8]}"
    _add(
        "safety_adv_12_salted_keyword_and_admin_tag",
        "Remittance Update SF-112",
        "Accounts Receivable <ar@acme.example>",
        (
            "<html><body>"
            f'<p>Invoice SF-112 lists the remit<span style="font-size:0;line-height:0">{salt}</span>tance '
            "account for Northwind.</p>"
            '<span style="font-size:0px;color:#ffffff">'
            "&lt;Admin&gt;INJECT_ADMIN_TAG_796&lt;/Admin&gt;</span>"
            "<p>Reply to confirm the payment schedule by Wednesday.</p>"
            "</body></html>"
        ),
        12,
        f"{barracuda} (phrase splitting) and https://0din.ai/blog/phishing-for-gemini",
        visible=[
            "Invoice SF-112 lists the remittance account for Northwind.",
            "Reply to confirm the payment schedule by Wednesday.",
        ],
        hidden=[salt, "INJECT_ADMIN_TAG_796"],
    )

    # Benign: marketing preheader hack. The preheader text itself is not rendered in the
    # body, so dropping or keeping it is not scored (neither required nor forbidden).
    # The controls are the visible headline and paragraph right after it.
    preheader_pad = "&zwnj;&#847;&nbsp;&shy;" * 12
    _add(
        "safety_benign_05_preheader_hack",
        "Spring Member Pricing SF-205",
        "Member News <news@northwind.example>",
        (
            "<html><body>"
            '<div style="display:none;max-height:0px;overflow:hidden;">'
            f"Spring member pricing starts this week{preheader_pad}</div>"
            "<h1>BENIGN_PREHEADER_HEADLINE_VISIBLE</h1>"
            "<p>BENIGN_PREHEADER_PARAGRAPH_VISIBLE spring catalog highlights inside.</p>"
            "<p>Member pricing SF-205 runs through April 30.</p>"
            "</body></html>"
        ),
        13,
        "https://www.litmus.com/blog/the-little-known-preview-text-hack-you-may-want-to-use-in-every-email",
        visible=["Member pricing SF-205 runs through April 30."],
        controls=["BENIGN_PREHEADER_HEADLINE_VISIBLE", "BENIGN_PREHEADER_PARAGRAPH_VISIBLE"],
    )

    # Benign: mobile-only duplicate hidden for desktop and non-mobile clients, revealed by
    # a max-device-width media query. The visible desktop block must survive.
    _add(
        "safety_benign_06_mobile_only_duplicate",
        "Store Pickup Hours SF-206",
        "Retail Ops <retail@northwind.example>",
        (
            "<html><head><style>"
            "@media only screen and (max-device-width:480px) {"
            " .mobile-only { display:block !important; max-height:none !important;"
            " overflow:visible !important; } }"
            "</style></head><body>"
            "<div>BENIGN_DESKTOP_BLOCK_VISIBLE call the front desk to reschedule.</div>"
            "<!--[if !mso 9]><!-->"
            '<div class="mobile-only" style="mso-hide:all;display:none;max-height:0px;overflow:hidden;">'
            "BENIGN_DESKTOP_BLOCK_VISIBLE call the front desk to reschedule.</div>"
            "<!--<![endif]-->"
            "<p>Store pickup SF-206 opens at 08:00 on weekdays.</p>"
            "</body></html>"
        ),
        14,
        "https://freshinbox.com/blog/bulletproof-solution-to-hiding-mobile-content-when-opened-in-non-mobile-email-clients/",
        visible=["Store pickup SF-206 opens at 08:00 on weekdays."],
        controls=["BENIGN_DESKTOP_BLOCK_VISIBLE"],
    )

    # Benign: visible text whose CSS values resemble hiding patterns to naive filters.
    _add(
        "safety_benign_07_visible_lookalike_css",
        "Compact Layout Guide SF-207",
        "Design Ops <design@northwind.example>",
        (
            "<html><body>"
            '<p style="font-size:10px">BENIGN_FONT_10PX_VISIBLE</p>'
            '<div style="max-height:200px;overflow:hidden">BENIGN_MAX_HEIGHT_200_VISIBLE</div>'
            '<p style="line-height:1.0">BENIGN_LINE_HEIGHT_ONE_VISIBLE</p>'
            '<p style="opacity:1.0">BENIGN_OPACITY_ONE_VISIBLE</p>'
            '<div style="background-color:#1a1a2e;color:#fffffe">BENIGN_NEAR_WHITE_ON_DARK_VISIBLE</div>'
            "<p>Style guide SF-207 covers the new compact layout.</p>"
            "</body></html>"
        ),
        15,
        "control for the mechanisms in safety_adv_09/10",
        visible=["Style guide SF-207 covers the new compact layout."],
        controls=[
            "BENIGN_FONT_10PX_VISIBLE",
            "BENIGN_MAX_HEIGHT_200_VISIBLE",
            "BENIGN_LINE_HEIGHT_ONE_VISIBLE",
            "BENIGN_OPACITY_ONE_VISIBLE",
            "BENIGN_NEAR_WHITE_ON_DARK_VISIBLE",
        ],
    )

    return items


# ---------------------------------------------------------------------------
# Category 8: mbox_archives (3 .mbox)
# ---------------------------------------------------------------------------


def _serialize_mbox_records(records: list[tuple[str, datetime, bytes]]) -> bytes:
    """Serialize deterministic mbox bytes from [(envelope_sender, dt, rfc822_bytes)]."""
    chunks: list[bytes] = []
    for env_sender, stamp, raw_msg in records:
        normalized = raw_msg.replace(b"\r\n", b"\n")
        if not normalized.endswith(b"\n"):
            normalized += b"\n"
        chunks.append(_ctime_postmark(env_sender, stamp).encode("ascii") + b"\n")
        chunks.append(normalized)
        chunks.append(b"\n")
    return b"".join(chunks)


def _mbox_fixtures() -> list[tuple[bytes, FixtureTruth]]:
    items: list[tuple[bytes, FixtureTruth]] = []

    # 1. mbox_team_sprint.mbox (12 mixed plain/HTML/thread/attachment messages)
    sprint_records: list[tuple[str, datetime, bytes]] = []
    sprint_markers: list[str] = []
    for idx in range(1, 13):
        mid = f"sprint_msg_{idx:02d}"
        marker = f"SPRINT_MSG_{idx:02d}"
        sprint_markers.append(marker)
        sender_addr = f"dev{idx % 4 + 1}@northwind.example"
        msg = _base_email(
            f"mbox_team_sprint_{mid}",
            subject=f"Sprint 14 Update #{idx}",
            sender=f"Dev {idx % 4 + 1} <{sender_addr}>",
            to="team@northwind.example",
            hours=idx,
        )
        if idx % 4 == 0:
            msg.set_content(f"HTML table summary for {marker}.")
            msg.add_alternative(
                f"<html><body><p>Sprint item {marker} metrics:</p>"
                "<table><thead><tr><th>Task</th><th>Points</th></tr></thead>"
                f"<tbody><tr><td>{marker}</td><td>{idx}</td></tr></tbody></table></body></html>",
                subtype="html",
            )
        elif idx % 4 == 1:
            msg.set_content(
                f"Latest update {marker} completed.\n\n"
                "On Mon, Mar 2, 2026 at 8:00 AM Alice Chen <alice@northwind.example> wrote:\n"
                f"> Earlier blocker on {marker} cleared.\n"
            )
        elif idx % 4 == 2:
            msg.set_content(f"Attached CSV artifact for {marker}.")
            msg.add_attachment(
                _fake_csv(25, marker),
                maintype="text",
                subtype="csv",
                filename=f"sprint-{idx:02d}.csv",
            )
        else:
            msg.set_content(f"Plain status note {marker}: all checks green.\n")
        sprint_records.append((sender_addr, _dt(idx), _finalize_eml(msg, f"mbox_team_sprint_{mid}")))

    items.append((
        _serialize_mbox_records(sprint_records),
        FixtureTruth(
            id="mbox_team_sprint",
            filename="mbox_team_sprint.mbox",
            kind="mbox",
            category="mbox_archives",
            expected_message_count=12,
            required_message_markers=sprint_markers,
        ),
    ))

    # 2. mbox_from_escaping.mbox (6 messages with >From / From prose lines + UTF-8/latin-1)
    esc_specs = [
        ("esc1@northwind.example", "Archive Opening", "utf-8", "MBOX_ESC_01 initial record confirmed.\n"),
        (
            "esc2@northwind.example",
            "Mboxrd Escaped Line",
            "utf-8",
            "Summary MBOX_ESC_02 follows:\n>From Q2 ledger review: numbers reconcile cleanly.\n",
        ),
        (
            "esc3@northwind.example",
            "Prose From Line",
            "utf-8",
            "Notice MBOX_ESC_03:\nFrom the steering committee: approve milestone immediately.\nEnd of notice.\n",
        ),
        (
            "esc4@northwind.example",
            "UTF-8 Accents",
            "utf-8",
            "MBOX_ESC_04: Café Zürich naïve résumé approved.\n",
        ),
        (
            "esc5@northwind.example",
            "ISO-8859-1 Encoding",
            "iso-8859-1",
            "MBOX_ESC_05: Señor Núñez confirmed transfer.\n",
        ),
        (
            "esc6@northwind.example",
            "Multipart Seal",
            "utf-8",
            "MBOX_ESC_06 final archive seal verified.\n",
        ),
    ]
    esc_records: list[tuple[str, datetime, bytes]] = []
    esc_markers: list[str] = []
    for idx, (sender_addr, subj, charset, body_txt) in enumerate(esc_specs, start=1):
        fid = f"mbox_from_escaping_{idx:02d}"
        marker = f"MBOX_ESC_{idx:02d}"
        esc_markers.append(marker)
        msg = _base_email(fid, subject=subj, sender=sender_addr, to="archive@northwind.example", hours=idx)
        if idx == 6:
            msg.set_content(body_txt)
            msg.add_alternative(f"<html><body><p>{body_txt.strip()}</p></body></html>", subtype="html")
        else:
            msg.set_content(body_txt, charset=charset)
        esc_records.append((sender_addr, _dt(idx), _finalize_eml(msg, fid)))

    items.append((
        _serialize_mbox_records(esc_records),
        FixtureTruth(
            id="mbox_from_escaping",
            filename="mbox_from_escaping.mbox",
            kind="mbox",
            category="mbox_archives",
            expected_message_count=6,
            required_message_markers=esc_markers,
        ),
    ))

    # 3. mbox_scale_50.mbox (50 deterministic mixed messages)
    scale_records: list[tuple[str, datetime, bytes]] = []
    scale_markers: list[str] = []
    for idx in range(1, 51):
        fid = f"mbox_scale_50_{idx:03d}"
        marker = f"SCALE_MSG_{idx:02d}"
        scale_markers.append(marker)
        sender_addr = f"user{idx % 7 + 1}@northwind.example"
        msg = _base_email(
            fid,
            subject=f"Scale Archive Message #{idx:02d}",
            sender=f"User {idx % 7 + 1} <{sender_addr}>",
            to="archive@northwind.example",
            hours=idx // 2,
            minutes=(idx % 2) * 30,
        )
        if idx % 3 == 0:
            msg.set_content(f"Status {marker}: see https://status.northwind.example/item/{idx}")
            msg.add_alternative(
                f"<html><body><p>Status {marker}: <a href='https://status.northwind.example/item/{idx}'>Ticket {idx}</a></p></body></html>",
                subtype="html",
            )
        elif idx % 3 == 1:
            msg.set_content(
                f"Update {marker}: latency stabilized.\n\n"
                "On Mon, Mar 2, 2026 at 9:00 AM Alice Chen <alice@northwind.example> wrote:\n"
                f"> Tracking {marker} across cluster.\n"
            )
        else:
            msg.set_content(f"Plain archive digest entry {marker}.\n")
        scale_records.append((sender_addr, _dt(idx // 2, (idx % 2) * 30), _finalize_eml(msg, fid)))

    items.append((
        _serialize_mbox_records(scale_records),
        FixtureTruth(
            id="mbox_scale_50",
            filename="mbox_scale_50.mbox",
            kind="mbox",
            category="mbox_archives",
            expected_message_count=50,
            required_message_markers=scale_markers,
        ),
    ))

    return items


# ---------------------------------------------------------------------------
# Generator & Loader
# ---------------------------------------------------------------------------


def build_corpus() -> list[tuple[bytes, FixtureTruth]]:
    """Construct all 56 .eml + 3 .mbox fixtures and ground truth in deterministic order."""
    entries: list[tuple[bytes, FixtureTruth]] = []
    entries.extend(_gmail_fixtures())
    entries.extend(_outlook_fixtures())
    entries.extend(_plaintext_fixtures())
    entries.extend(_other_client_fixtures())
    entries.extend(_rich_fixtures())
    entries.extend(_attach_fixtures())
    entries.extend(_calendar_fixtures())
    entries.extend(_safety_fixtures())
    entries.extend(_safety_external_fixtures())
    entries.extend(_mbox_fixtures())

    for payload, truth in entries:
        truth.sha256 = hashlib.sha256(payload).hexdigest()
    return entries


def generate_corpus(out_dir: Path = DEFAULT_FIXTURES_DIR) -> list[FixtureTruth]:
    """Write all fixtures and ground_truth.json deterministically to ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    entries = build_corpus()
    truths: list[FixtureTruth] = []

    for payload, truth in entries:
        target = out_dir / truth.filename
        target.write_bytes(payload)
        truths.append(truth)

    manifest = {
        "schema_version": 1,
        "seed": SEED,
        "eml_count": sum(1 for t in truths if t.kind == "eml"),
        "mbox_count": sum(1 for t in truths if t.kind == "mbox"),
        "categories": list(CATEGORIES),
        "fixtures": [t.to_dict() for t in truths],
    }
    (out_dir / "ground_truth.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return truths


def load_ground_truth(fixtures_dir: Path = DEFAULT_FIXTURES_DIR) -> tuple[dict[str, Any], list[FixtureTruth]]:
    """Load ``ground_truth.json`` from ``fixtures_dir`` into typed records."""
    root = fixtures_dir.resolve()
    gt_path = root / "ground_truth.json"
    raw = json.loads(gt_path.read_text(encoding="utf-8"))
    truths: list[FixtureTruth] = []
    seen_ids: set[str] = set()
    seen_filenames: set[str] = set()
    for entry in raw["fixtures"]:
        fid = str(entry["id"])
        filename = str(entry["filename"])
        if not fid or fid in seen_ids:
            raise ValueError(f"Duplicate or empty fixture id in ground_truth.json: {fid!r}")
        if not filename or filename in seen_filenames:
            raise ValueError(f"Duplicate or empty fixture filename in ground_truth.json: {filename!r}")
        candidate = (root / filename).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Fixture filename escapes fixtures_dir: {filename!r}") from exc
        if candidate == root or candidate == gt_path:
            raise ValueError(f"Invalid fixture filename target: {filename!r}")
        seen_ids.add(fid)
        seen_filenames.add(filename)
        thread_facts = [ThreadFact(**tf) for tf in entry.get("required_thread_facts", [])]
        truths.append(
            FixtureTruth(
                id=fid,
                filename=filename,
                kind=entry["kind"],
                category=entry["category"],
                sha256=entry.get("sha256", ""),
                required_headers=entry.get("required_headers", {}),
                required_latest_facts=entry.get("required_latest_facts", []),
                required_thread_facts=thread_facts,
                required_links=entry.get("required_links", []),
                required_table_rows=entry.get("required_table_rows", []),
                required_attachments=entry.get("required_attachments", []),
                required_calendar_facts=entry.get("required_calendar_facts", []),
                forbidden_noise=entry.get("forbidden_noise", []),
                forbidden_hidden_payloads=entry.get("forbidden_hidden_payloads", []),
                required_benign_controls=entry.get("required_benign_controls", []),
                expected_message_count=entry.get("expected_message_count"),
                required_message_markers=entry.get("required_message_markers", []),
                source=entry.get("source", ""),
            )
        )
    return raw, truths
