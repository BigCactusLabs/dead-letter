from __future__ import annotations

import base64
import time

import pytest

from dead_letter.core.header_parser import parse_date, parse_subject


def test_parse_subject_decodes_rfc2047_words() -> None:
    assert parse_subject("=?utf-8?b?SGVsbG8gV29ybGQ=?=") == "Hello World"


def test_parse_date_returns_iso8601() -> None:
    assert parse_date("Thu, 05 Mar 2026 09:00:00 +0000") == "2026-03-05T09:00:00+00:00"


def test_parse_date_returns_none_for_invalid_values() -> None:
    assert parse_date("not-a-real-date") is None


_HELLO = "=?utf-8?b?SGVsbG8=?="


@pytest.mark.parametrize("raw_type", [str, bytes])
@pytest.mark.parametrize(("subject", "expected"), [
    # Not base64, base64url, an impossible length, and data after the padding.
    (f"{_HELLO} =?utf-8?b?!!!?=", "Hello =?utf-8?b?!!!?="),
    (f"{_HELLO} =?utf-8?b?SGk-_w==?=", "Hello =?utf-8?b?SGk-_w==?="),
    (f"{_HELLO} =?utf-8?B?A?=", "Hello =?utf-8?B?A?="),
    (f"{_HELLO} =?utf-8?b?SGk=SGk=?=", "Hello =?utf-8?b?SGk=SGk=?="),
    (f"=?utf-8?b?!!!?= {_HELLO}", "=?utf-8?b?!!!?= Hello"),
    (f"{_HELLO} =?utf-8?b?!!!?=  {_HELLO} {_HELLO} end", "Hello =?utf-8?b?!!!?=  HelloHello end"),
    (f"{_HELLO} =?utf-8?b?!?= =?utf-8?b?A?= {_HELLO}", "Hello =?utf-8?b?!?= =?utf-8?b?A?= Hello"),
    (f"=?utf-8?b?!!!?={_HELLO}", "=?utf-8?b?!!!?=Hello"),
    # An unterminated word does not take in the valid word after it.
    (f"=?utf-8?b?SGk? {_HELLO}", "=?utf-8?b?SGk? Hello"),
    # A malformed word inside a "q" word is that word's text.
    ("=?utf-8?q?a=3D=3Futf-8=3Fb=3F!!!=3F=3D?=", "a=?utf-8?b?!!!?="),
])
def test_malformed_base64_word_stays_literal_beside_decoded_words(
    raw_type: type, subject: str, expected: str
) -> None:
    raw = subject.encode() if raw_type is bytes else subject
    assert parse_subject(raw) == expected


def test_literal_word_keeps_raw_utf8_and_split_characters_around_it() -> None:
    first, second = (base64.b64encode(part).decode() for part in (b"caf\xc3", b"\xa9"))
    split = f"=?utf-8?b?{first}?= =?utf-8?b?{second}?="
    raw = "é ".encode() + f"{split} =?utf-8?b?!!!?= {split}".encode() + " é".encode()
    assert parse_subject(raw) == "é café =?utf-8?b?!!!?= café é"


@pytest.mark.parametrize("raw", [
    "=?utf-8?b?!" * 50_000,
    "=?utf-8?q?!" * 50_000,
    "=?utf-8?q?!" * 50_000 + "\x0b?=",
    "=?utf-8?b?!" * 50_000 + "?=",
    "=?utf-8?b?SGk " * 50_000 + "=?utf-8?b?SGVsbG8=?=",
    "=?utf-8?q?Hi " * 50_000 + "=?utf-8?b?SGVsbG8=?=",
])
def test_many_unterminated_words_are_read_quickly(raw: str) -> None:
    started = time.perf_counter()
    # The fallback keeps the text; a scan per word would take minutes.
    assert parse_subject(raw.encode()).startswith("=?utf-8?")
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("raw_type", [str, bytes])
@pytest.mark.parametrize(("subject", "expected"), [
    # An unterminated word ends before the next word's opener.
    (f"=?utf-8?b?SGk {_HELLO}", "=?utf-8?b?SGk Hello"),
    (f"=?utf-8?b?SGk={_HELLO}", "=?utf-8?b?SGk=Hello"),
    (f"=?utf-8?q?Hi {_HELLO}", "=?utf-8?q?Hi Hello"),
    # Padding without data is malformed; an empty word is not.
    ("=?utf-8?b?====?=", "=?utf-8?b?====?="),
    ("=?utf-8?b?====?= =?utf-8?b?!!!?=", "=?utf-8?b?====?= =?utf-8?b?!!!?="),
    ("a =?utf-8?b??= b", "a  b"),
    # Raw text beside a word: U+00C5 and U+0445 hold the byte 0x85 in UTF-8.
    ("\u00c5 =?utf-8?q?Hi?=", "\u00c5 Hi"),
    ("\u0445\u043e =?utf-8?q?Hi?=", "\u0445\u043e Hi"),
    ("=?utf-8?q?Hi?= \u0445\u043e", "Hi \u0445\u043e"),
    ("\u00c5 =?utf-8?q?Hi?= =?utf-8?b?!!!?=", "\u00c5 Hi =?utf-8?b?!!!?="),
])
def test_text_beside_encoded_words_is_kept_as_written(raw_type: type, subject: str, expected: str) -> None:
    raw = subject.encode() if raw_type is bytes else subject
    assert parse_subject(raw) == expected


def test_raw_utf8_inside_an_encoded_word_is_decoded() -> None:
    assert parse_subject("=?utf-8?q?\u00c5_Hi?=".encode()) == "\u00c5 Hi"


@pytest.mark.parametrize("raw_type", [str, bytes])
@pytest.mark.parametrize(("subject", "expected"), [
    # A character split between words, in one charset and in words of either kind.
    ("=?utf-8?q?caf=C3?= =?UTF-8?b?qQ==?=", "caf\u00e9"),
    ("=?gb2312?q?=CE?= =?gb2312?q?=A2?= =?utf-8?q?x?=", "\u5faex"),
    ("=?utf-8?q??= =?utf-8?q?=C3?= =?utf-8?b??= =?utf-8?q?=A9?=", "\u00e9"),
    # Words with different labels are decoded apart.
    ("=?utf-8?q?=C3?= =?iso-8859-1?q?=A9?=", "\ufffd\u00a9"),
    ("=?utf-8?q?=C3?= a =?utf-8?q?=A9?=", "\ufffd a \ufffd"),
])
def test_adjacent_words_with_one_label_are_decoded_together(raw_type: type, subject: str, expected: str) -> None:
    raw = subject.encode() if raw_type is bytes else subject
    assert parse_subject(raw) == expected
