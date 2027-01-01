"""S/MIME, OpenPGP/MIME and AMP parts: what is shown, what is kept and what is reported.

Every package here is synthetic: the CMS structures are built below and hold no
real key, certificate, signature or ciphertext.
"""

from __future__ import annotations

import base64
import logging

import pytest
import yaml

from dead_letter.core import ConvertOptions, convert, convert_bytes, convert_to_bundle
from dead_letter.core import _asn1_cms, _mime_security
from dead_letter.core import mime as mime_module
from dead_letter.core._asn1_cms import inspect_cms
from dead_letter.core._mime_security import is_inline_pgp_message
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.render import render_omission_notice
from dead_letter.core.types import OmissionNotice, ThreadMode
from tests.timing import reference_seconds

ID_DATA = "1.2.840.113549.1.7.1"
SIGNED = "1.2.840.113549.1.7.2"
ENVELOPED = "1.2.840.113549.1.7.3"
DIGESTED = "1.2.840.113549.1.7.5"
COMPRESSED = "1.2.840.113549.1.9.16.1.9"
AUTH_ENVELOPED = "1.2.840.113549.1.9.16.1.23"
RECEIPT = "1.2.840.113549.1.9.16.1.1"


# BER/DER builders.


def tlv(tag: int, *content: bytes) -> bytes:
    body = b"".join(content)
    if len(body) < 0x80:
        return bytes([tag, len(body)]) + body
    size = (len(body).bit_length() + 7) // 8
    return bytes([tag, 0x80 | size]) + len(body).to_bytes(size, "big") + body


def indefinite(tag: int, *content: bytes) -> bytes:
    return bytes([tag, 0x80]) + b"".join(content) + b"\0\0"


def oid(dotted: str) -> bytes:
    return tlv(0x06, _asn1_cms._oid(dotted))


def content_info(kind: str, *body: bytes) -> bytes:
    return tlv(0x30, oid(kind), tlv(0xA0, tlv(0x30, tlv(0x02, b"\0"), *body)))


def signed_data(content: bytes | None, *, content_type: str = ID_DATA) -> bytes:
    encapsulated = [oid(content_type)]
    if content is not None:
        encapsulated.append(tlv(0xA0, tlv(0x04, content)))
    return tlv(0x30, oid(SIGNED), tlv(0xA0, tlv(
        0x30, tlv(0x02, b"\1"), tlv(0x31, tlv(0x30, oid("2.16.840.1.101.3.4.2.1"))),
        tlv(0x30, *encapsulated), tlv(0xA0, b"\x30\x00"), tlv(0x31),
    )))


def streamed_signed_data(content: bytes, *, chunk: int = 7) -> bytes:
    """Indefinite lengths throughout and the content in segments, as streaming signers write it."""
    segments = [tlv(0x04, content[at:at + chunk]) for at in range(0, len(content), chunk)]
    return indefinite(0x30, oid(SIGNED), indefinite(0xA0, indefinite(
        0x30, tlv(0x02, b"\1"), tlv(0x31),
        indefinite(0x30, oid(ID_DATA), indefinite(0xA0, indefinite(0x24, *segments))),
        indefinite(0xA0, tlv(0x30)), tlv(0x31),
    )))


ENVELOPE = content_info(ENVELOPED, tlv(0x31), tlv(0x30, oid(ID_DATA), tlv(0x80, b"CIPHERTEXT")))


# MIME builders.

HEAD = (
    b"From: Alice <alice@example.test>\r\nTo: bob@example.test\r\nSubject: Report\r\n"
    b"Date: Mon, 01 Jan 2024 00:00:00 +0000\r\nMIME-Version: 1.0\r\n"
)


def part(content_type: str, payload: bytes, *extra: str) -> bytes:
    fields = "".join(f"{line}\r\n" for line in (f"Content-Type: {content_type}", *extra))
    return fields.encode("latin-1") + b"\r\n" + payload


def b64(content_type: str, payload: bytes, *extra: str) -> bytes:
    wire = base64.encodebytes(payload).replace(b"\n", b"\r\n")
    return part(content_type, wire, "Content-Transfer-Encoding: base64", *extra)


_boundaries = iter(range(10**6))


def multi(subtype: str, *parts: bytes, params: str = "") -> bytes:
    boundary = f"b{next(_boundaries)}-x"
    line = f"--{boundary}\r\n".encode()
    body = b"".join(line + item + b"\r\n" for item in parts) + f"--{boundary}--\r\n".encode()
    return part(f'multipart/{subtype}; boundary="{boundary}"{params}', body)


def text(body: bytes) -> bytes:
    return part("text/plain; charset=utf-8", body)


def html(body: bytes) -> bytes:
    return part("text/html; charset=utf-8", body)


def p7m(package: bytes, smime_type: str | None = None, *extra: str, name: str | None = None) -> bytes:
    content_type = "application/pkcs7-mime"
    if smime_type is not None:
        content_type += f"; smime-type={smime_type}"
    if name is not None:
        content_type += f'; name="{name}"'
    return b64(content_type, package, *extra)


SMIME_SIGNATURE = tlv(0x30, oid(SIGNED))
PGP_SIGNATURE = b"-----BEGIN PGP SIGNATURE-----\r\n\r\niQEzBAEB\r\n=abcd\r\n-----END PGP SIGNATURE-----\r\n"
ARMOR = b"-----BEGIN PGP MESSAGE-----\r\n\r\nhQEMA0xyz\r\n=abcd\r\n-----END PGP MESSAGE-----\r\n"
PGP_CONTROL = part("application/pgp-encrypted", b"Version: 1\r\n")
PGP_CIPHERTEXT = part("application/octet-stream", ARMOR)
PGP_ENCRYPTED_PARAMS = '; protocol="application/pgp-encrypted"'
AMP_BYTES = b"<!doctype html><html amp4email><body>DYNAMIC \xff caf\xc3\xa9</body></html>"
AMP = part("text/x-amp-html; charset=utf-8", AMP_BYTES)


def smime_signed(*parts: bytes) -> bytes:
    return multi("signed", *parts, params='; protocol="application/pkcs7-signature"; micalg=sha-256')


def pgp_signed(*parts: bytes) -> bytes:
    return multi("signed", *parts, params='; protocol="application/pgp-signature"; micalg=pgp-sha512')


def pgp_encrypted(*parts: bytes) -> bytes:
    return multi("encrypted", *(parts or (PGP_CONTROL, PGP_CIPHERTEXT)), params=PGP_ENCRYPTED_PARAMS)


SMIME_SIG_PART = b64("application/pkcs7-signature; name=smime.p7s", SMIME_SIGNATURE)
PGP_SIG_PART = part("application/pgp-signature", PGP_SIGNATURE)
PDF_PART = b64("application/pdf; name=report.pdf", b"%PDF-1.4\n", "Content-Disposition: attachment; filename=report.pdf")


class Converted:
    def __init__(self, entity: bytes, *, options: ConvertOptions | None = None, head: bytes = HEAD) -> None:
        output = convert_bytes(head + entity, options=options, include_attachment_payloads=True)
        assert output.success, output.error
        assert output.markdown is not None and output.diagnostics is not None
        _, front, body = output.markdown.split("---\n", 2)
        self.markdown = output.markdown
        self.front = yaml.safe_load(front)
        self.body = body.strip()
        self.files = {item.filename: item.payload for item in output.attachment_parts}
        self.names = output.attachments
        self.diagnostics = output.diagnostics
        self.codes = [warning["code"] for warning in output.warnings]
        self.state = output.diagnostics["state"]
        self.confidence = output.diagnostics["confidence"]

    def assert_normal(self) -> None:
        assert (self.state, self.codes) == ("normal", [])
        assert self.confidence != "low"

    def assert_review(self, *codes: str) -> None:
        assert (self.state, self.confidence) == ("review_recommended", "low")
        assert sorted(self.codes) == sorted(codes)


def smime(kind: str, scope: str = "message", **extra: object) -> dict[str, object]:
    return {"scheme": "smime", "kind": kind, "scope": scope, **extra}


def openpgp(kind: str, scope: str = "message", **extra: object) -> dict[str, object]:
    return {"scheme": "openpgp", "kind": kind, "scope": scope, **extra}


NOT_PERFORMED = {"verification": "not_performed"}
OPAQUE = {"wrapper": "opaque_cms", **NOT_PERFORMED}


def notice(what: str, kept: str, name: str) -> str:
    return f"*[{what}; {kept} preserved in attachment `{name}`]*"


SMIME_ENCRYPTED = notice("Encrypted S/MIME content omitted", "original ciphertext", "smime.p7m")
SMIME_UNREADABLE = notice("Unreadable S/MIME package omitted", "original bytes", "smime.p7m")
SMIME_COMPRESSED = notice("Compressed S/MIME content omitted (not decompressed)", "original bytes", "smime.p7m")
PGP_OMITTED = notice("Encrypted OpenPGP/MIME content omitted", "original ciphertext", "encrypted.asc")
AMP_OMITTED = notice(
    "Dynamic AMP HTML body omitted (no static fallback)", "original AMP content", "amp-message.amp.html",
)


# The CMS reader.


CONTENT = b"Content-Type: text/plain\r\n\r\nSigned body\r\n"


@pytest.mark.parametrize("package", [signed_data(CONTENT), streamed_signed_data(CONTENT)])
def test_cms_signed_content_is_read_in_definite_and_indefinite_form(package):
    assert inspect_cms(package) == _asn1_cms.CmsInspection("signed", content=CONTENT)
    # Mail software pads packages; what follows one is not part of it.
    assert inspect_cms(package + b"\n\0").content == CONTENT


def test_cms_nested_octet_string_segments_are_joined():
    segments = tlv(0x24, tlv(0x04, b"ab"), indefinite(0x24, tlv(0x04, b"cd"), tlv(0x04)), tlv(0x04, b"ef"))
    package = tlv(0x30, oid(SIGNED), tlv(0xA0, tlv(
        0x30, tlv(0x02, b"\1"), tlv(0x31), tlv(0x30, oid(ID_DATA), tlv(0xA0, segments)), tlv(0x31),
    )))
    assert inspect_cms(package).content == b"abcdef"


@pytest.mark.parametrize(("dotted", "kind"), [
    (ENVELOPED, "enveloped"), (AUTH_ENVELOPED, "auth_enveloped"), (COMPRESSED, "compressed"),
    (DIGESTED, "other"), ("1.2.3.4", "other"), ("1.2.840.113549.1.7.6", "encrypted"),
])
def test_cms_kind_comes_from_the_content_type(dotted, kind):
    package = content_info(dotted, tlv(0x04, b"x"))
    assert inspect_cms(package) == _asn1_cms.CmsInspection(kind)
    # Cut short, it still says what it is.
    assert inspect_cms(package[:-1]).kind == kind


@pytest.mark.parametrize("content", [None, b""])
def test_cms_signed_data_without_content_is_certs_only(content):
    assert inspect_cms(signed_data(content)) == _asn1_cms.CmsInspection("certs_only")


@pytest.mark.parametrize("package", [signed_data(CONTENT), streamed_signed_data(CONTENT)])
def test_cms_truncated_anywhere_never_yields_content(package):
    for length in range(len(package)):
        found = inspect_cms(package[:length])
        assert found.content is None
        assert found.kind in {None, "signed"}
        assert found.problem is not None


@pytest.mark.parametrize("data", [
    b"", b"\x30", b"\x30\x80", b"junk", b"\0" * 64, b"\x30\x84\xff\xff\xff\xff", b"\x30\xff" + b"\xff" * 200,
    b"\x30\x88" + b"\xff" * 8 + oid(SIGNED), b"\x30\x89" + b"\xff" * 20, b"\x1f\xff\xff\xff\x7f\x01\x00",
    tlv(0x30, b"\x06\x80\x01"), tlv(0x30, tlv(0x06)), tlv(0x31, oid(SIGNED)),
    tlv(0x30, tlv(0x06, b"\x2a" * 100)),
])
def test_cms_invalid_packages_have_no_kind_or_no_content(data):
    found = inspect_cms(data)
    assert found.content is None and found.problem is not None


def test_cms_giant_inner_length_is_refused_without_allocating():
    lying = b"\x04\x88" + (2**62).to_bytes(8, "big") + b"x"
    package = indefinite(0x30, oid(SIGNED), indefinite(0xA0, indefinite(
        0x30, tlv(0x02, b"\1"), tlv(0x31), indefinite(0x30, oid(ID_DATA), indefinite(0xA0, lying)),
    )))
    assert inspect_cms(package) == _asn1_cms.CmsInspection("signed", problem="truncated")


@pytest.mark.parametrize("package", [signed_data(b"x" * 101), streamed_signed_data(b"x" * 101)])
def test_cms_content_over_the_limit_is_refused(package):
    assert inspect_cms(package, max_content_bytes=100).problem == "content_too_large"
    assert inspect_cms(package, max_content_bytes=101).content == b"x" * 101


def test_cms_work_is_bounded():
    flood = b"\x04\x00" * 2_000_000
    package = indefinite(0x30, oid(SIGNED), indefinite(0xA0, indefinite(
        0x30, tlv(0x02, b"\1"), tlv(0x31), indefinite(0x30, oid(ID_DATA), indefinite(0xA0, indefinite(0x24, flood))),
    )))
    found, seconds = reference_seconds(lambda: inspect_cms(package))
    assert found.problem == "too_many_elements"
    assert seconds < 2


@pytest.mark.parametrize("opener", [b"\x24\x80", b"\x30\x80"])
def test_cms_nesting_is_bounded(opener):
    inside_content = opener == b"\x24\x80"
    nested = opener * 100_000
    package = b"\x30\x80" + oid(SIGNED) + b"\xa0\x80\x30\x80" + tlv(0x02, b"\1") + (
        tlv(0x31) + b"\x30\x80" + oid(ID_DATA) + b"\xa0\x80" + nested if inside_content else b"\x31\x80" + nested
    )
    assert inspect_cms(package).problem == "nested_too_deep"


def test_cms_other_encapsulated_type_is_not_mail():
    assert inspect_cms(signed_data(b"x", content_type=RECEIPT)).problem == "unsupported_content_type"


# Detached signatures.


@pytest.mark.parametrize(("entity", "scheme", "micalg", "name", "signature"), [
    (smime_signed(text(b"Signed body"), SMIME_SIG_PART), "smime", "sha-256", "smime.p7s", SMIME_SIGNATURE),
    (
        smime_signed(text(b"Signed body"), b64("application/x-pkcs7-signature", SMIME_SIGNATURE)),
        "smime", "sha-256", "smime.p7s", SMIME_SIGNATURE,
    ),
    (pgp_signed(text(b"Signed body"), PGP_SIG_PART), "openpgp", "pgp-sha512", "signature.asc", PGP_SIGNATURE),
    (
        pgp_signed(text(b"Signed body"), part('application/pgp-signature; name="sig.asc"', PGP_SIGNATURE)),
        "openpgp", "pgp-sha512", "sig.asc", PGP_SIGNATURE,
    ),
])
def test_signed_message_shows_its_content_and_keeps_the_signature(entity, scheme, micalg, name, signature):
    found = Converted(entity)
    assert found.body == "Signed body"
    assert found.front["security"] == [
        {"scheme": scheme, "kind": "signed", "scope": "message", **NOT_PERFORMED, "micalg": micalg},
    ]
    assert found.names == [name]
    assert found.files[name] == signature
    found.assert_normal()


def test_no_output_claims_a_verification_result():
    for entity in (
        smime_signed(text(b"x"), SMIME_SIG_PART), pgp_signed(text(b"x"), PGP_SIG_PART), p7m(signed_data(CONTENT)),
    ):
        front = Converted(entity).front["security"]
        assert [item["verification"] for item in front] == ["not_performed"]
        assert not {"verified", "signature", "valid", "trusted"} & set().union(*front)
        assert "unverified" not in str(front)


def test_signed_content_attachments_are_kept():
    found = Converted(smime_signed(multi("mixed", text(b"Signed body"), PDF_PART), SMIME_SIG_PART))
    assert found.body == "Signed body"
    assert found.files == {"report.pdf": b"%PDF-1.4\n", "smime.p7s": SMIME_SIGNATURE}
    found.assert_normal()


@pytest.mark.parametrize("children", [
    (text(b"Signed body"),),
    (text(b"Signed body"), PDF_PART),
    (text(b"Signed body"), text(b"Footer"), PGP_SIG_PART),
    (text(b"Signed body"), PGP_SIG_PART, text(b"Footer")),
    (text(b"Signed body"), PGP_SIG_PART, PGP_SIG_PART),
    (text(b"Signed body"), SMIME_SIG_PART),  # Not the protocol it declares.
    (text(b"Signed body"), text(PGP_SIGNATURE)),
])
def test_malformed_signed_message_is_reported_and_still_shown(children):
    found = Converted(pgp_signed(*children))
    assert found.body.startswith("Signed body")
    assert "BEGIN PGP" not in found.body
    assert found.front["security"][0]["malformed"] is True
    assert found.front["security"][0]["kind"] == "signed"
    assert (found.state, found.codes) == ("degraded", ["mime_defect"])


def test_signature_of_an_empty_body_does_not_become_the_body():
    found = Converted(pgp_signed(text(b""), PGP_SIG_PART))
    assert found.body == ""
    assert found.files == {"signature.asc": PGP_SIGNATURE}
    found.assert_normal()


def test_list_footer_outside_a_signed_part_limits_its_scope():
    found = Converted(multi("mixed", smime_signed(text(b"Signed body"), SMIME_SIG_PART), text(b"List footer")))
    assert found.body.split() == ["Signed", "body", "List", "footer"]
    assert found.front["security"][0]["scope"] == "part"
    found.assert_normal()


def test_wrapper_that_is_the_only_content_has_message_scope():
    signed = smime_signed(text(b"Signed body"), SMIME_SIG_PART)
    for entity in (multi("mixed", signed), multi("mixed", text(b" \r\n"), signed)):
        assert Converted(entity).front["security"][0]["scope"] == "message"


def test_signature_named_and_encoded_as_usual_leaves_the_message_untouched():
    raw = HEAD + smime_signed(text(b"Signed body"), SMIME_SIG_PART)
    message = mime_module._parsed_message(raw)
    view = _mime_security.inspect_security(
        raw, message, parse=mime_module._parsed_message, declared_filename=mime_module._declared_filename,
        visible_body_kind=mime_module._visible_body_kind, max_depth=3,
    )
    assert view is not None and view.raw is raw


# Encrypted, compressed and unreadable S/MIME.


@pytest.mark.parametrize(("package", "smime_type"), [
    (ENVELOPE, "enveloped-data"),
    (ENVELOPE, None),
    (content_info(AUTH_ENVELOPED, tlv(0x04, b"x")), "authEnveloped-data"),
    (b"not ASN.1", "enveloped-data"),
    (b"not ASN.1", "authEnveloped-data"),
    (ENVELOPE[:20], "enveloped-data"),
])
@pytest.mark.parametrize("content_type", ["application/pkcs7-mime", "application/x-pkcs7-mime"])
def test_encrypted_smime_is_omitted_and_kept(package, smime_type, content_type):
    declared = f"; smime-type={smime_type}" if smime_type else ""
    found = Converted(b64(content_type + declared, package))
    assert found.body == SMIME_ENCRYPTED
    assert found.front["security"] == [smime("encrypted", readable=False)]
    assert found.files == {"smime.p7m": package}
    found.assert_review("encrypted_body_unreadable")


@pytest.mark.parametrize("wire", [
    b64("application/pkcs7-mime; name=secret.p7m", ENVELOPE, "Content-Disposition: attachment; filename=secret.p7m"),
    b64("application/pkcs7-mime; name=secret.p7m", ENVELOPE),
    part("application/pkcs7-mime; name=secret.p7m", ENVELOPE, "Content-Transfer-Encoding: binary"),
    b64("application/pkcs7-mime", ENVELOPE, "Content-Disposition: inline; filename=secret.p7m"),
])
def test_declared_name_is_used_for_an_encrypted_part(wire):
    found = Converted(wire)
    assert found.files == {"secret.p7m": ENVELOPE}
    assert "attachment `secret.p7m`" in found.body


def test_cleartext_beside_an_encrypted_part_is_kept():
    found = Converted(multi("mixed", text(b"Before"), p7m(ENVELOPE, "enveloped-data"), text(b"After")))
    assert found.body == f"Before\nAfter\n\n{SMIME_ENCRYPTED}"
    assert found.front["security"] == [smime("encrypted", "part", readable=False)]
    found.assert_review("encrypted_body_unreadable")


def test_html_beside_an_encrypted_part_is_kept():
    found = Converted(multi("mixed", html(b"<p>Hello <b>you</b></p>"), p7m(ENVELOPE)))
    assert found.body == f"Hello **you**\n\n{SMIME_ENCRYPTED}"


def test_compressed_smime_is_never_decompressed():
    package = content_info(COMPRESSED, tlv(0x04, b"\x78\x9c" + b"\0" * 20))
    found = Converted(p7m(package, "compressed-data"))
    assert found.body == SMIME_COMPRESSED
    assert found.front["security"] == [smime("compressed", readable=False)]
    assert found.files == {"smime.p7m": package}
    found.assert_review("smime_compressed_unreadable")


@pytest.mark.parametrize(("package", "smime_type", "kind"), [
    (b"junk", None, "indeterminate"),
    (b"", None, "indeterminate"),
    (b"junk", "certs-only", "indeterminate"),
    (b"junk", "something-new", "indeterminate"),
    (content_info(DIGESTED, tlv(0x04, b"x")), None, "indeterminate"),
])
def test_unknown_smime_package_is_omitted_and_kept(package, smime_type, kind):
    found = Converted(p7m(package, smime_type))
    assert found.body == SMIME_UNREADABLE
    assert found.front["security"] == [smime(kind, readable=False)]
    assert found.files == {"smime.p7m": package}
    found.assert_review("smime_opaque_unreadable")


@pytest.mark.parametrize("content", [None, b""])
def test_certificates_only_is_ordinary_mail(content):
    package = signed_data(content)
    found = Converted(multi("mixed", text(b"My certificate"), p7m(package, "certs-only")))
    assert found.body == "My certificate"
    assert found.front["security"] == [smime("certs_only", "part")]
    assert found.files == {"smime.p7m": package}
    found.assert_normal()
    alone = Converted(p7m(package, "certs-only"))
    assert (alone.body, alone.front["security"]) == ("", [smime("certs_only")])
    alone.assert_normal()


@pytest.mark.parametrize(("package", "declared", "kind", "other_codes"), [
    (ENVELOPE, "signed-data", "encrypted", ["encrypted_body_unreadable"]),
    (ENVELOPE, "certs-only", "encrypted", ["encrypted_body_unreadable"]),
    (signed_data(CONTENT), "enveloped-data", "signed", []),
    (signed_data(CONTENT), "certs-only", "signed", []),
    (signed_data(None), "signed-data", "certs_only", []),
    (content_info(COMPRESSED), "enveloped-data", "compressed", ["smime_compressed_unreadable"]),
    (content_info(DIGESTED), "signed-data", "indeterminate", ["smime_opaque_unreadable"]),
])
def test_content_type_wins_over_a_lying_smime_type(package, declared, kind, other_codes):
    found = Converted(p7m(package, declared))
    assert [item["kind"] for item in found.front["security"]] == [kind]
    assert sorted(found.codes) == sorted(["mime_defect", *other_codes])
    assert found.files == {"smime.p7m": package}


# Opaque signatures.


@pytest.mark.parametrize("package", [signed_data, streamed_signed_data])
@pytest.mark.parametrize("smime_type", ["signed-data", None])
def test_opaque_signed_message_is_shown(package, smime_type):
    inner = multi("mixed", multi("alternative", text(b"Plain"), html(b"<p>Rich <b>body</b></p>")), PDF_PART)
    original = package(inner)
    found = Converted(p7m(original, smime_type))
    assert found.body == "Rich **body**"
    assert found.front["security"] == [smime("signed", **OPAQUE)]
    assert found.files == {"report.pdf": b"%PDF-1.4\n", "smime.p7m": original}
    found.assert_normal()


@pytest.mark.parametrize("newline", [b"\r\n", b"\n"])
def test_opaque_signed_part_is_shown_in_its_place(newline):
    original = signed_data(CONTENT)
    entity = multi("mixed", text(b"Before"), p7m(original, "signed-data", name="signed.p7m"), text(b"After"))
    found = Converted(entity.replace(b"\r\n", newline), head=HEAD.replace(b"\r\n", newline))
    assert found.body.split() == ["Before", "Signed", "body", "After"]
    assert found.front["security"] == [smime("signed", "part", **OPAQUE)]
    assert found.files == {"signed.p7m": original}
    found.assert_normal()


def test_opaque_signed_binary_encoding_keeps_exact_bytes():
    original = signed_data(CONTENT + bytes(range(256)))
    found = Converted(part("application/pkcs7-mime", original, "Content-Transfer-Encoding: binary"))
    assert found.body.startswith("Signed body")
    assert found.files == {"smime.p7m": original}


def test_opaque_signed_root_keeps_the_headers_as_sent():
    found = Converted(p7m(signed_data(CONTENT), "signed-data"), options=ConvertOptions(include_all_headers=True))
    headers = found.front["headers"]
    assert headers["Content-Type"] == "application/pkcs7-mime; smime-type=signed-data"
    assert headers["Subject"] == "Report"
    assert "dead-letter" not in found.markdown


def test_opaque_signed_embedded_message_and_inline_image():
    attached = part("message/rfc822", HEAD.replace(b"Report", b"Inner") + text(b"Attached body"))
    found = Converted(p7m(signed_data(multi("mixed", text(b"Cover"), attached))))
    assert found.body.startswith("Cover\n\n## Attached message from")
    assert found.body.endswith("Attached body")
    assert set(found.files) == {"inner.eml", "smime.p7m"}


@pytest.mark.parametrize("package", [
    signed_data(CONTENT)[:-3],
    signed_data(b"x", content_type=RECEIPT),
    signed_data(b"%PDF-1.4\n%binary"),  # A signed file, not a message.
    signed_data(b"\r\n\0binary"),
])
def test_unreadable_opaque_signature_fails_closed(package):
    found = Converted(multi("mixed", text(b"Cover"), p7m(package, "signed-data")))
    assert found.body == f"Cover\n\n{SMIME_UNREADABLE}"
    assert found.front["security"] == [smime("signed", "part", **OPAQUE, readable=False)]
    assert found.files == {"smime.p7m": package}
    found.assert_review("smime_opaque_unreadable")


def nested_signatures(levels: int, *, name: str | None = None) -> bytes:
    entity = text(b"Deepest")
    for _ in range(levels):
        entity = p7m(signed_data(entity), "signed-data", name=name)
    return entity


@pytest.mark.parametrize("name", [None, "smime.p7m"])
def test_nested_opaque_signatures_stop_at_the_depth_limit(name):
    within = Converted(nested_signatures(3, name=name))
    assert within.body == "Deepest"
    assert within.front["security"] == [smime("signed", **OPAQUE)] * 3
    within.assert_normal()
    beyond = Converted(nested_signatures(4, name=name))
    assert beyond.body == SMIME_UNREADABLE
    assert beyond.front["security"] == [smime("signed", **OPAQUE)] * 3 + [smime("signed", **OPAQUE, readable=False)]
    assert len(beyond.names) == 4
    beyond.assert_review("smime_opaque_unreadable")


def test_oversized_opaque_content_fails_closed(monkeypatch):
    monkeypatch.setattr(_mime_security, "inspect_cms", lambda data: inspect_cms(data, max_content_bytes=10))
    found = Converted(p7m(signed_data(CONTENT)))
    assert found.body == SMIME_UNREADABLE
    found.assert_review("smime_opaque_unreadable")


def test_signed_content_cannot_close_the_multipart_around_it():
    boundary = "outer-boundary"
    inner = CONTENT + b"--outer-boundary\r\nContent-Type: text/plain\r\n\r\nINJECTED\r\n"
    entity = part(f"multipart/mixed; boundary={boundary}", b"".join((
        b"--outer-boundary\r\n", p7m(signed_data(inner)), b"\r\n--outer-boundary\r\n", text(b"After"),
        b"\r\n--outer-boundary--\r\n",
    )))
    found = Converted(entity)
    assert "INJECTED" not in found.body
    assert found.body == f"After\n\n{SMIME_UNREADABLE}"
    found.assert_review("smime_opaque_unreadable")


def test_decoy_copy_of_the_payload_is_not_rewritten():
    original = signed_data(CONTENT)
    wire = base64.encodebytes(original).replace(b"\n", b"\r\n")
    found = Converted(multi("mixed", text(b"Decoy\r\n\r\n" + wire), p7m(original)))
    assert found.body.startswith("Decoy")
    assert found.body.endswith("Signed body")
    assert found.files == {"smime.p7m": original}


def test_signed_then_encrypted_layers_are_both_reported():
    found = Converted(p7m(signed_data(p7m(ENVELOPE, "enveloped-data"))))
    assert found.front["security"] == [smime("signed", **OPAQUE), smime("encrypted", readable=False)]
    assert found.body == SMIME_ENCRYPTED
    triple = Converted(smime_signed(p7m(ENVELOPE, "enveloped-data"), SMIME_SIG_PART))
    assert [item["kind"] for item in triple.front["security"]] == ["signed", "encrypted"]
    assert [item["scope"] for item in triple.front["security"]] == ["message", "message"]


def test_large_packages_keep_their_bytes(tmp_path):
    filler = bytes(range(256)) * 16384  # 4 MiB, over the size above which payloads are read by span.
    large = b64("application/octet-stream", filler, "Content-Disposition: attachment; filename=big.bin")
    original = signed_data(multi("mixed", text(b"Signed body"), large))
    assert len(original) > mime_module.LARGE_MESSAGE_THRESHOLD
    signed = Converted(p7m(original, "signed-data"))
    assert signed.body == "Signed body"
    assert signed.files == {"big.bin": filler, "smime.p7m": original}
    signed.assert_normal()
    package = content_info(ENVELOPED, tlv(0x04, filler))
    encrypted = Converted(p7m(package, "signed-data"))  # Classified from its bytes, not its label.
    assert encrypted.files == {"smime.p7m": package}
    encrypted.assert_review("encrypted_body_unreadable", "mime_defect")


def test_many_packages_are_handled_in_linear_time():
    entity = multi("mixed", *([p7m(signed_data(CONTENT))] * 400))
    parsed, seconds = reference_seconds(lambda: parse_eml_bytes(HEAD + entity, source="many.eml"))
    assert len(parsed.security_parts) == 400
    assert parsed.text_body.count("Signed body") == 400
    assert seconds < 5


# OpenPGP/MIME encryption.


def test_openpgp_encrypted_message_shows_no_control_text_or_armor():
    found = Converted(pgp_encrypted())
    assert found.body == PGP_OMITTED
    assert found.front["security"] == [openpgp("encrypted", readable=False)]
    assert found.files == {"pgp-version.txt": b"Version: 1\r\n", "encrypted.asc": ARMOR}
    found.assert_review("encrypted_body_unreadable")


def test_openpgp_encrypted_part_keeps_declared_names_and_sibling_text():
    found = Converted(multi("mixed", text(b"Clear note"), pgp_encrypted(
        part('application/pgp-encrypted; name="version.txt"', b"Version: 1\r\n"),
        part('application/octet-stream; name="msg.asc"', ARMOR, 'Content-Disposition: inline; filename="msg.asc"'),
    )))
    assert found.body == "Clear note\n\n" + PGP_OMITTED.replace("encrypted.asc", "msg.asc")
    assert found.front["security"] == [openpgp("encrypted", "part", readable=False)]
    assert found.files == {"version.txt": b"Version: 1\r\n", "msg.asc": ARMOR}
    found.assert_review("encrypted_body_unreadable")


@pytest.mark.parametrize("children", [
    (PGP_CIPHERTEXT,),
    (PGP_CONTROL,),
    (PGP_CONTROL, PGP_CIPHERTEXT, PGP_CIPHERTEXT),
    (PGP_CIPHERTEXT, PGP_CONTROL),
    (part("application/pgp-encrypted", b"Version: 2\r\n"), PGP_CIPHERTEXT),
    (text(b"Version: 1\r\n"), text(ARMOR)),
    (PGP_CONTROL, html(b"<pre>" + ARMOR + b"</pre>")),
    (multi("mixed", PGP_CONTROL, PGP_CIPHERTEXT),),
])
def test_malformed_openpgp_encryption_leaks_nothing(children):
    found = Converted(pgp_encrypted(*children))
    assert "Version" not in found.body and "BEGIN PGP" not in found.body and "hQEMA" not in found.body
    assert found.body.startswith("*[Encrypted OpenPGP/MIME content omitted")
    assert found.front["security"] == [openpgp("encrypted", readable=False, malformed=True)]
    assert len(found.names) >= len(children)
    found.assert_review("encrypted_body_unreadable", "mime_defect")


def test_cleartext_footer_inside_malformed_encryption_is_kept():
    found = Converted(pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, text(b"List footer")))
    assert found.body == f"List footer\n\n{PGP_OMITTED}"
    assert found.front["security"][0]["malformed"] is True


def test_encrypted_multipart_without_a_boundary_is_not_shown():
    found = Converted(part('multipart/encrypted; protocol="application/pgp-encrypted"', b"Version: 1\r\n\r\n" + ARMOR))
    assert found.body == PGP_OMITTED
    assert found.files == {"encrypted.asc": b"Version: 1\r\n\r\n" + ARMOR}
    found.assert_review("encrypted_body_unreadable", "mime_defect")


def test_encryption_rewritten_as_mixed_by_a_gateway_is_recognized():
    found = Converted(multi("mixed", text(b""), PGP_CONTROL, PGP_CIPHERTEXT))
    assert found.body == PGP_OMITTED
    assert found.front["security"] == [openpgp("encrypted", readable=False, malformed=True)]
    found.assert_review("encrypted_body_unreadable", "mime_defect")


def test_truncated_encrypted_message_is_still_recognized():
    whole = pgp_signed(pgp_encrypted(), PGP_SIG_PART)
    end = whole.index(b"-----END PGP MESSAGE-----")
    for length in range(whole.index(b"-----BEGIN PGP MESSAGE"), end + 40):
        found = Converted(whole[:length])
        assert "hQEMA" not in found.body and "BEGIN PGP" not in found.body and "Version" not in found.body
        assert "encrypted_body_unreadable" in found.codes


def _epilogue(head: bytes, before: bytes, *after: bytes) -> bytes:
    """A multipart closed too early, with its other parts after the close delimiter."""
    line = b"\r\n--cut\r\n"
    return head + b"\r\n" + line + before + b"\r\n--cut--" + b"".join(line + item for item in after) + b"\r\n--cut--\r\n"


def test_parts_recovered_from_an_epilogue_are_not_shown_either():
    encrypted = Converted(_epilogue(
        b'Content-Type: multipart/encrypted; protocol="application/pgp-encrypted"; boundary=cut\r\n',
        PGP_CONTROL, PGP_CIPHERTEXT,
    ))
    assert encrypted.body.startswith("*[Encrypted OpenPGP/MIME content omitted")
    assert "hQEMA" not in encrypted.body and ARMOR.strip() in {item.strip() for item in encrypted.files.values()}
    assert (encrypted.state, encrypted.confidence) == ("review_recommended", "low")
    amp = Converted(_epilogue(b"Content-Type: multipart/alternative; boundary=cut\r\n", PDF_PART, AMP))
    assert amp.body == "*[Dynamic AMP HTML body omitted (no static fallback)]*"
    assert AMP_BYTES in amp.files.values()
    assert "amp_only_no_static_fallback" in amp.codes


# Inline OpenPGP.


def test_inline_armored_message_is_shown_and_reported():
    found = Converted(text(b"\r\n" + ARMOR + b"\r\n"))
    assert "-----BEGIN PGP MESSAGE-----" in found.body and "hQEMA0xyz" in found.body
    assert found.body.endswith("*[Inline OpenPGP message not decrypted; the armored ciphertext is shown as received]*")
    assert found.front["security"] == [openpgp("encrypted", wrapper="inline_armor", readable=False)]
    assert found.names == []
    found.assert_review("inline_pgp_encrypted")


@pytest.mark.parametrize("body", [
    b"Look at this:\r\n" + ARMOR,
    ARMOR + b"\r\nRegards, Alice",
    b"```\r\n" + ARMOR + b"```",
    ARMOR + ARMOR,
    b"-----BEGIN PGP MESSAGE-----",
    b"How do I read -----BEGIN PGP MESSAGE----- blocks?",
    b"-----BEGIN PGP SIGNED MESSAGE-----\r\n\r\nhi\r\n" + PGP_SIGNATURE,
    b"> " + ARMOR.replace(b"\r\n", b"\r\n> "),
])
def test_text_that_mentions_openpgp_is_ordinary(body):
    assert not is_inline_pgp_message(body.decode())
    found = Converted(text(body))
    assert "security" not in found.front
    found.assert_normal()


# AMP.


@pytest.mark.parametrize(("parts", "fallback", "body"), [
    ((text(b"Plain"), AMP, html(b"<p>Static <b>HTML</b></p>")), "html", "Static **HTML**"),
    ((text(b"Plain"), html(b"<p>Static <b>HTML</b></p>"), AMP), "html", "Static **HTML**"),
    ((text(b"Plain"), AMP), "plain", "Plain"),
])
def test_amp_message_shows_its_static_fallback(parts, fallback, body):
    found = Converted(multi("alternative", *parts))
    assert found.body == body
    assert found.front["amp"] == {"present": True, "fallback": fallback, "attachment": "amp-message.amp.html"}
    assert found.files == {"amp-message.amp.html": AMP_BYTES}
    assert "security" not in found.front
    found.assert_normal()


@pytest.mark.parametrize("entity", [
    AMP, multi("alternative", AMP), multi("alternative", text(b" "), AMP), multi("alternative", html(b"<p></p>"), AMP),
])
def test_amp_without_a_fallback_is_not_shown(entity):
    found = Converted(entity)
    assert found.body == AMP_OMITTED
    assert found.front["amp"] == {"present": True, "fallback": "none", "attachment": "amp-message.amp.html"}
    assert found.files == {"amp-message.amp.html": AMP_BYTES}
    found.assert_review("amp_only_no_static_fallback")


def test_footer_beside_an_amp_only_alternative_is_no_fallback():
    found = Converted(multi("mixed", multi("alternative", AMP), text(b"Footer")))
    assert found.body == f"Footer\n\n{AMP_OMITTED}"
    assert found.front["amp"]["fallback"] == "none"


def test_amp_name_is_sanitized_and_cannot_write_markdown():
    hostile = "../x`*[a](http://evil.test)*`.html"
    amp = part(f'text/x-amp-html; name="{hostile}"', AMP_BYTES, f'Content-Disposition: inline; filename="{hostile}"')
    found = Converted(amp)
    [name] = found.names
    assert "/" not in name
    assert found.front["amp"]["attachment"] == name
    ticks = "``" if "`" in name else "`"
    assert ticks in found.body and name in found.body
    assert found.files == {name: AMP_BYTES}


def test_notice_names_are_code_spans():
    shown = render_omission_notice(OmissionNotice("smime_encrypted"), "a`<b>*\n# x`")
    assert shown == (
        "*[Encrypted S/MIME content omitted; original ciphertext preserved in attachment `` a`<b>*_# x` ``]*"
    )
    assert render_omission_notice(OmissionNotice("amp_only")) == (
        "*[Dynamic AMP HTML body omitted (no static fallback)]*"
    )


# Attached messages.


def attached(entity: bytes) -> bytes:
    return part("message/rfc822", HEAD.replace(b"Report", b"Inner") + entity)


@pytest.mark.parametrize(("entity", "code", "text_start"), [
    (pgp_encrypted(), "encrypted_body_unreadable", "*[Encrypted OpenPGP/MIME"),
    (p7m(ENVELOPE, name="smime.p7m"), "encrypted_body_unreadable", "*[Encrypted S/MIME"),
    (p7m(b"junk", name="smime.p7m"), "smime_opaque_unreadable", "*[Unreadable S/MIME"),
    (part("text/x-amp-html", b"<html amp4email>DYNAMIC</html>"), "amp_only_no_static_fallback", "*[Dynamic AMP"),
])
def test_unreadable_attached_message_is_noted_in_its_own_section(entity, code, text_start):
    found = Converted(multi("mixed", text(b"Cover"), attached(entity)))
    cover, section = found.body.split("\n\n## Attached message from ")
    assert cover == "Cover"
    assert section.split("\n\n")[1].startswith(text_start)
    # Nothing of an attached message is written but the message itself.
    assert section.endswith("preserved in attachment `inner.eml`]*")
    assert found.names[0] == "inner.eml"
    assert "security" not in found.front and "amp" not in found.front
    found.assert_review(code)


def test_signed_attached_message_says_nothing_about_the_outer_one():
    for entity in (smime_signed(text(b"Signed body"), SMIME_SIG_PART), p7m(signed_data(CONTENT), name="smime.p7m")):
        found = Converted(multi("mixed", text(b"Cover"), attached(entity)))
        assert "security" not in found.front
        assert found.body.endswith("Signed body")
        found.assert_normal()


def test_outer_and_attached_security_are_reported_apart():
    raw = HEAD + smime_signed(multi("mixed", text(b"Cover"), attached(pgp_encrypted())), SMIME_SIG_PART)
    parsed = parse_eml_bytes(raw, source="outer.eml")
    assert [(item.scheme, item.kind, item.scope) for item in parsed.security_parts] == [("smime", "signed", "message")]
    assert parsed.omission_notices == []
    [inner] = parsed.embedded_messages
    assert [(item.scheme, item.kind, item.scope) for item in inner.security_parts] == [
        ("openpgp", "encrypted", "message"),
    ]
    assert [item.kind for item in inner.omission_notices] == ["openpgp_encrypted"]


# Bundles, files and options.


def test_bundle_holds_exact_bytes_and_the_notice_names_the_written_file(tmp_path):
    first, second = ENVELOPE, content_info(ENVELOPED, tlv(0x04, b"another"))
    source = tmp_path / "mail.eml"
    raw = HEAD + multi("mixed", text(b"Cover"), p7m(first), p7m(second), AMP)
    source.write_bytes(raw)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert result.success, result.error
    assert {path.name: path.read_bytes() for path in result.attachments} == {
        "smime.p7m": first, "smime-2.p7m": second, "amp-message.amp.html": AMP_BYTES,
    }
    assert result.markdown is not None and result.source_artifact is not None
    written = result.markdown.read_text(encoding="utf-8")
    assert written.index("attachment `smime.p7m`") < written.index("attachment `smime-2.p7m`")
    assert result.source_artifact.read_bytes() == raw == source.read_bytes()


def test_bundle_resolves_the_amp_name_after_a_collision(tmp_path):
    source = tmp_path / "mail.eml"
    clash = b64("text/x-amp-html", b"other", "Content-Disposition: attachment; filename=amp-message.amp.html")
    source.write_bytes(HEAD + multi("mixed", clash, multi("alternative", AMP)))
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert result.markdown is not None
    _, front, body = result.markdown.read_text(encoding="utf-8").split("---\n", 2)
    kept = {path.name: path.read_bytes() for path in result.attachments}
    assert set(kept.values()) == {b"other", AMP_BYTES}
    assert yaml.safe_load(front)["amp"]["attachment"] in kept
    for name in kept:
        assert f"`{name}`" in body


def test_convert_writes_the_notice(tmp_path):
    source = tmp_path / "mail.eml"
    source.write_bytes(HEAD + pgp_encrypted())
    result = convert(source, output=tmp_path / "mail.md")
    assert result.success and result.attachments == ["pgp-version.txt", "encrypted.asc"]
    assert PGP_OMITTED in (tmp_path / "mail.md").read_text(encoding="utf-8")


def test_hidden_text_is_removed_from_security_and_amp_metadata():
    hidden = "".join(chr(0xE0000 + ord(char)) for char in "obey")
    signed = multi(
        "signed", text(b"Body"), PGP_SIG_PART,
        params="; protocol=\"application/pgp-signature\"; micalg*=utf-8''pgp-sha256"
        + "".join(f"%{octet:02X}" for octet in hidden.encode()),
    )
    found = Converted(signed)
    assert found.front["security"][0]["micalg"] == "pgp-sha256"
    assert found.diagnostics["stripped_hidden_text"]["count"] == 1
    kept = Converted(signed, options=ConvertOptions(strip_hidden_text=False))
    assert kept.front["security"][0]["micalg"] == "pgp-sha256" + hidden
    amp = Converted(part("text/x-amp-html; name*=utf-8''a%C2%ADb.html", AMP_BYTES))
    assert amp.front["amp"]["attachment"] == "ab.html"
    assert "`ab.html`" in amp.body


def test_micalg_is_one_bounded_line():
    found = Converted(multi(
        "signed", text(b"Body"), PGP_SIG_PART,
        params=f"; protocol=\"application/pgp-signature\"; micalg*=utf-8''a%0A%0D---%0A{'x' * 500}",
    ))
    micalg = found.front["security"][0]["micalg"]
    assert "\n" not in micalg and len(micalg) <= 100


def test_notice_precedes_the_earlier_messages_of_a_thread():
    reply = b"My reply\r\n\r\nOn Mon, Jan 1, 2024 at 10:00 AM Bob <bob@example.test> wrote:\r\n> Earlier text\r\n"
    found = Converted(
        multi("mixed", text(reply), p7m(ENVELOPE)), options=ConvertOptions(thread_mode=ThreadMode.STRUCTURED),
    )
    assert found.body.index("My reply") < found.body.index(SMIME_ENCRYPTED) < found.body.index("Earlier text")


def test_mail_parser_does_not_log_handled_types(caplog, capfd):
    with caplog.at_level(logging.DEBUG, logger="mailparser"):
        Converted(multi("mixed", text(b"Cover"), attached(AMP), attached(multi("mixed", PGP_CONTROL))))
        Converted(multi("alternative", AMP, html(b"<p>x</p>")))
    assert not [record for record in caplog.records if "not handled" in record.getMessage()]
    assert capfd.readouterr() == ("", "")
    logging.getLogger("mailparser.core").warning("Email content 'x-other' not handled")
    assert "x-other" in caplog.text


def test_ordinary_message_has_no_security_fields():
    raw = HEAD + multi("mixed", text(b"pkcs7-mime, multipart/encrypted and text/x-amp-html in prose"), PDF_PART)
    parsed = parse_eml_bytes(raw, source="plain.eml")
    assert (parsed.security_parts, parsed.amp_info, parsed.omission_notices) == ([], None, [])
    found = Converted(raw.removeprefix(HEAD))
    assert not {"security", "amp"} & found.front.keys()
    found.assert_normal()
