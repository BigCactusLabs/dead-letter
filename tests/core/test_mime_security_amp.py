"""S/MIME, OpenPGP/MIME and AMP parts: what is shown, what is kept and what is reported.

Every package here is synthetic: the CMS structures are built below and hold no
real key, certificate, signature or ciphertext.
"""

from __future__ import annotations

import base64
import hashlib
import logging
from types import SimpleNamespace

import pytest
import yaml

from dead_letter.core import ConvertOptions, convert, convert_bytes, convert_to_bundle
from dead_letter.core import _asn1_cms, _mime_security
from dead_letter.core import mime as mime_module
from dead_letter.core._asn1_cms import inspect_cms
from dead_letter.core._mime_security import AMP_TYPE, is_inline_pgp_message
from dead_letter.core._pipeline import _AttachmentNames
from dead_letter.core.mime import parse_eml_bytes
from dead_letter.core.render import render_omission_notice
from dead_letter.core.types import AmpInfo, AttachmentPart, AttachmentRef, OmissionNotice, ThreadMode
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
        max_depth=3,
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
    assert amp.body == AMP_OMITTED
    assert amp.files == {"report.pdf": b"%PDF-1.4\n", "amp-message.amp.html": AMP_BYTES}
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


# Regressions.


def epilogue(head: str, before: list[bytes], after: list[bytes]) -> bytes:
    """A multipart whose close delimiter comes before its ``after`` parts."""
    line = b"\r\n--cut\r\n"
    return part(f"{head}; boundary=cut", b"".join((
        *(line + item for item in before), b"\r\n--cut--", *(line + item for item in after), b"\r\n--cut--\r\n",
    )))


def with_boundary(entity: bytes, boundary: bytes) -> bytes:
    """``entity`` with another boundary for its outermost multipart."""
    return entity.replace(entity.split(b'boundary="')[1].split(b'"')[0], boundary)


PIXEL = b'<img src="https://track.example.test/o.gif?u=1" width="1" height="1">'
SIGNED_PARAMS = 'multipart/signed; protocol="application/pgp-signature"; micalg=pgp-sha512'
ENCRYPTED_PARAMS = 'multipart/encrypted; protocol="application/pgp-encrypted"'
BASE64 = "Content-Transfer-Encoding: base64"
INLINE_NOTICE = "*[Inline OpenPGP message not decrypted; the armored ciphertext is shown as received]*"


@pytest.mark.parametrize("unfinished", [
    "-----BEGIN PGP MESSAGE-----\r\n" + "hQEMA0xyz\r\n" * 1_500,
    "-----BEGIN PGP MESSAGE-----\r\n" + "\r\n" * 20_000 + "x",
    "-----BEGIN PGP MESSAGE-----\r\n" + "\r\n" * 20_000 + "-----END PGP MESSAGE----",
    "-----BEGIN PGP MESSAGE-----" + " \t" * 50_000 + "x",
])
def test_unfinished_inline_armor_is_read_in_linear_time(unfinished):
    found, seconds = reference_seconds(lambda: is_inline_pgp_message(unfinished))
    assert found is False
    assert seconds < 0.2


def test_message_with_unfinished_armor_is_converted_in_time():
    body = b"-----BEGIN PGP MESSAGE-----\r\n" + b"hQEMA0xyz\r\n" * 1_500
    found, seconds = reference_seconds(lambda: parse_eml_bytes(HEAD + text(body), source="cut.eml"), repeats=1)
    assert found.security_parts == []
    assert seconds < 2


@pytest.mark.parametrize("data", [
    b"-----BEGIN PGP SIGNATURE-----" + b"\r\n" * 50_000,
    b" " * 50_000 + b"-----BEGIN PGP SIGNATURE-----" + b"-----END PGP SIGNATURE----- " * 20_000 + b"x",
])
def test_malformed_armored_signature_is_read_in_linear_time(data):
    found, seconds = reference_seconds(lambda: _mime_security._is_pgp_signature(data))
    assert found is False
    assert seconds < 0.2


@pytest.mark.parametrize(("body", "expected"), [
    (ARMOR, True),
    (ARMOR.replace(b"\r\n", b"\n"), True),
    (ARMOR.replace(b"-----\r\n\r\n", b"----- \t\r\n\r\n"), True),
    (ARMOR.replace(b"PGP MESSAGE", b"PGP MESSAGE, PART 1/2"), True),
    (ARMOR.replace(b"BEGIN PGP MESSAGE", b"BEGIN PGP MESSAGE, PART 1/2"), False),
    (ARMOR.replace(b"hQEMA0xyz", b"-----hQEMA0xyz"), False),
    (ARMOR.replace(b"BEGIN PGP MESSAGE-----", b"BEGIN PGP MESSAGE----- x"), False),
])
def test_inline_armor_is_recognized_line_by_line(body, expected):
    assert is_inline_pgp_message(body.decode()) is expected


CID = "Content-ID: <sig@x>"


@pytest.mark.parametrize(("entity", "kept", "payload"), [
    (p7m(ENVELOPE, None, CID), "smime.p7m", ENVELOPE),
    (p7m(signed_data(CONTENT), None, CID), "smime.p7m", signed_data(CONTENT)),
    (pgp_signed(text(b"Signed"), part("application/pgp-signature", PGP_SIGNATURE, CID)), "signature.asc", PGP_SIGNATURE),
    (pgp_encrypted(PGP_CONTROL, part("application/octet-stream", ARMOR, CID)), "encrypted.asc", ARMOR),
    (pgp_encrypted(part("application/pgp-encrypted", b"Version: 1", CID), PGP_CIPHERTEXT), "pgp-version.txt", b"Version: 1"),
    (part("text/x-amp-html", AMP_BYTES, CID), "amp-message.amp.html", AMP_BYTES),
])
def test_signature_image_reference_never_removes_a_security_part(tmp_path, entity, kept, payload):
    signature = html(b'<p>Hi</p><div class="gmail_signature"><img src="cid:sig@x"><img src="cid:logo@x"></div>')
    logo = b64("image/png; name=logo.png", b"\x89PNG\r\n\x1a\nlogo", "Content-ID: <logo@x>", "Content-Disposition: inline")
    raw = HEAD + multi("mixed", signature, logo, entity)
    found = Converted(raw.removeprefix(HEAD))
    assert found.files[kept] == payload
    # An ordinary image is still removed with its reference.
    assert "logo.png" not in found.files and "logo.png" not in found.names
    assert "cid:" not in found.body and len(found.diagnostics["stripped_images"]) == 2
    for handling in ("copy", "move"):
        source = tmp_path / f"{handling}.eml"
        source.write_bytes(raw)
        result = convert_to_bundle(source, bundle_root=tmp_path / handling, source_handling=handling)
        assert result.success, result.error
        files = {path.name: path.read_bytes() for path in result.attachments}
        assert files == found.files
    source = tmp_path / "plain.eml"
    source.write_bytes(raw)
    assert kept in convert(source, output=tmp_path / "plain.md").attachments


VERSION, DIGESTS = tlv(0x02, b"\1"), tlv(0x31)
ENCAPSULATED = tlv(0x30, oid(ID_DATA), tlv(0xA0, tlv(0x04, CONTENT)))
SIGNERS = tlv(0x31, tlv(0x30, tlv(0x02, b"\1")))


def raw_signed_data(*fields: bytes, after: bytes = b"", outer: bytes = b"") -> bytes:
    return tlv(0x30, oid(SIGNED), tlv(0xA0, tlv(0x30, *fields), after), outer)


@pytest.mark.parametrize("package", [
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED),  # No signerInfos.
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0xA0)),
    raw_signed_data(tlv(0x02), DIGESTS, ENCAPSULATED, SIGNERS),
    raw_signed_data(VERSION, ENCAPSULATED, SIGNERS),
    raw_signed_data(VERSION, DIGESTS, tlv(0x30, oid(ID_DATA), tlv(0xA0, tlv(4, CONTENT), tlv(4, b"x"))), SIGNERS),
    raw_signed_data(VERSION, DIGESTS, tlv(0x30, oid(ID_DATA), tlv(0xA0, tlv(4, CONTENT)), tlv(5)), SIGNERS),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0xA0), tlv(0xA0), SIGNERS),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0xA1), tlv(0xA0), SIGNERS),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, SIGNERS, tlv(5)),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, SIGNERS, after=tlv(5)),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, SIGNERS, outer=tlv(5)),
])
def test_malformed_signed_data_is_not_shown(package):
    found = inspect_cms(package)
    assert (found.kind, found.content) == ("signed", None)
    assert found.problem in {"unexpected_structure", "truncated"}
    shown = Converted(p7m(package))
    assert shown.body == SMIME_UNREADABLE
    assert shown.front["security"] == [smime("signed", **OPAQUE, readable=False)]
    assert shown.files == {"smime.p7m": package}
    shown.assert_review("smime_opaque_unreadable")


@pytest.mark.parametrize("package", [
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, SIGNERS),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0xA0, tlv(0x30)), tlv(0xA1, tlv(0x30)), SIGNERS),
    raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0xA1, tlv(0x30)), indefinite(0x31, tlv(0x30))),
])
def test_complete_signed_data_is_read(package):
    assert inspect_cms(package) == _asn1_cms.CmsInspection("signed", content=CONTENT)


@pytest.mark.parametrize("signers", [SIGNERS, indefinite(0x31, tlv(0x30))])
def test_detached_signature_in_an_opaque_part_is_not_certificates(signers):
    package = raw_signed_data(VERSION, DIGESTS, tlv(0x30, oid(ID_DATA)), signers)
    assert inspect_cms(package) == _asn1_cms.CmsInspection("signed", problem="detached_signature")
    found = Converted(multi("mixed", text(b"Cover"), p7m(package, "signed-data")))
    assert found.body == f"Cover\n\n{SMIME_UNREADABLE}"
    assert found.front["security"] == [smime("signed", "part", **OPAQUE, readable=False)]
    found.assert_review("smime_opaque_unreadable")
    empty = raw_signed_data(VERSION, DIGESTS, tlv(0x30, oid(ID_DATA)), indefinite(0x31))
    assert inspect_cms(empty) == _asn1_cms.CmsInspection("certs_only")


def test_amp_recovered_beside_visible_html_is_kept():
    found = Converted(
        epilogue("multipart/alternative", [html(b"<p>Fallback</p>")], [AMP]),
        options=ConvertOptions(include_all_headers=True),
    )
    assert found.body == "Fallback"
    assert found.front["amp"] == {"present": True, "fallback": "html", "attachment": "amp-message.amp.html"}
    assert found.files == {"amp-message.amp.html": AMP_BYTES}
    assert found.front["headers"]["Content-Type"] == "multipart/alternative; boundary=cut"
    assert (found.state, found.codes) == ("degraded", ["mime_defect"])


@pytest.mark.parametrize(("parts", "body", "security", "files"), [
    ([p7m(ENVELOPE)], f"Cover\n\n{SMIME_ENCRYPTED}", [smime("encrypted", "part", readable=False)], {"smime.p7m"}),
    ([p7m(signed_data(CONTENT))], "Cover\nSigned body", [smime("signed", "part", **OPAQUE)], {"smime.p7m"}),
    (
        [smime_signed(text(b"Signed"), SMIME_SIG_PART)], "Cover\nSigned",
        [smime("signed", "part", **NOT_PERFORMED, micalg="sha-256")], {"smime.p7s"},
    ),
    (
        [pgp_encrypted(), text(b"After")], f"Cover\nAfter\n\n{PGP_OMITTED}",
        [openpgp("encrypted", "part", readable=False)], {"pgp-version.txt", "encrypted.asc"},
    ),
    (
        [PGP_CONTROL, PGP_CIPHERTEXT, text(b"After")], f"Cover\nAfter\n\n{PGP_OMITTED}",
        [openpgp("encrypted", "part", readable=False, malformed=True)], {"pgp-version.txt", "encrypted.asc"},
    ),
])
def test_security_parts_recovered_from_an_epilogue_are_classified(parts, body, security, files):
    found = Converted(epilogue("multipart/mixed", [text(b"Cover")], parts))
    assert found.body == body
    assert found.front["security"] == security
    assert set(found.files) == files
    assert "mime_defect" in found.codes


def test_signature_recovered_from_an_epilogue_belongs_to_its_layer():
    found = Converted(epilogue(SIGNED_PARAMS, [text(b"Signed")], [PGP_SIG_PART]))
    assert found.body == "Signed"
    assert found.front["security"] == [
        openpgp("signed", **NOT_PERFORMED, micalg="pgp-sha512", malformed=True),
    ]
    assert found.files == {"signature.asc": PGP_SIGNATURE}


def test_ordinary_epilogue_parts_are_read_as_before():
    entity = epilogue("multipart/mixed", [text(b"Cover")], [text(b"After")])
    message = mime_module._parsed_message(HEAD + entity)
    assert _mime_security._repaired(HEAD + entity, message, mime_module._leniently_parsed_message) is None
    assert Converted(entity).body == "Cover\nAfter"


def test_part_in_a_structure_that_cannot_be_repaired_is_withheld():
    long = "b" * 2_100  # Over the header limits, so the boundary is not read.
    line = f"\r\n--{long}\r\n".encode()
    hidden = part(
        f'multipart/mixed; boundary="{long}"', line + AMP + line + p7m(ENVELOPE) + f"\r\n--{long}--\r\n".encode(),
    )
    found = Converted(epilogue("multipart/mixed", [PDF_PART], [hidden]))
    assert "DYNAMIC" not in found.body and "MII" not in found.body
    assert found.front["amp"]["present"] is True
    assert found.files[found.front["amp"]["attachment"]] == AMP_BYTES
    assert [item["kind"] for item in found.front["security"]] == ["encrypted"]
    assert {"amp_only_no_static_fallback", "encrypted_body_unreadable"} <= set(found.codes)
    assert ENVELOPE in found.files.values()


@pytest.mark.parametrize("boundary", [b"b\xc3\xa9", b"b\xe9"])
def test_parts_behind_a_boundary_that_is_not_ascii_are_not_shown(boundary):
    amp = Converted(with_boundary(multi("mixed", AMP), boundary))
    assert amp.body == AMP_OMITTED
    assert amp.front["amp"] == {"present": True, "fallback": "none", "attachment": "amp-message.amp.html"}
    assert amp.files == {"amp-message.amp.html": AMP_BYTES}
    amp.assert_review("mime_defect", "amp_only_no_static_fallback")
    sealed = Converted(with_boundary(multi("mixed", text(b"Cover"), p7m(ENVELOPE)), boundary))
    assert sealed.body == f"Cover\n\n{SMIME_ENCRYPTED}"
    assert sealed.files == {"smime.p7m": ENVELOPE}
    encrypted = Converted(with_boundary(pgp_encrypted(), boundary))
    assert encrypted.body == PGP_OMITTED
    assert encrypted.front["security"] == [openpgp("encrypted", readable=False, malformed=True)]
    signed = Converted(with_boundary(pgp_signed(text(b"Signed"), PGP_SIG_PART), boundary))
    assert signed.body == "Signed"
    assert signed.front["security"] == [openpgp("signed", **NOT_PERFORMED, micalg="pgp-sha512", malformed=True)]
    assert signed.files == {"signature.asc": PGP_SIGNATURE}


def test_nested_boundaries_are_repaired_too():
    inner = with_boundary(multi("alternative", AMP, html(b"<p>Static</p>")), b"z\xc3\xa9")
    for entity in (
        multi("mixed", text(b"Cover"), inner),
        with_boundary(multi("mixed", text(b"Cover"), inner), b"y\xc3\xa9"),
        epilogue("multipart/mixed", [text(b"Cover")], [inner]),
    ):
        found = Converted(entity)
        assert found.body == "Cover\n\nStatic"
        assert found.front["amp"]["fallback"] == "html"
        assert found.files == {"amp-message.amp.html": AMP_BYTES}
    clashing = part('multipart/mixed; boundary="cut--"', b"".join((
        b"--cut--\r\n", AMP, b"\r\n--cut--\r\n", text(b"Inner"), b"\r\n--cut----\r\n",
    )))
    found = Converted(part("multipart/mixed; boundary=cut", b"".join((
        b"--cut\r\n", text(b"Cover"), b"\r\n--cut\r\n", clashing, b"\r\n--cut\r\n", text(b"After"), b"\r\n--cut--\r\n",
    ))))
    assert found.body.split() == ["Cover", "Inner", "After"]
    assert found.files == {"amp-message.amp.html": AMP_BYTES}


HIDDEN = html(b'<p style="display:none">Hidden</p>')
ZERO_WIDTH = text("\u200b".encode())


@pytest.mark.parametrize("invisible", ["\u200e", " \u200f\n\u061c ", "\u200b", "\x1b[1m"])
def test_invisible_plain_text_is_no_amp_fallback_when_parsed_or_rendered(invisible):
    message = multi("alternative", text(invisible.encode()), AMP)
    found = Converted(message)
    parsed = parse_eml_bytes(HEAD + message, source="amp.eml")
    assert parsed.amp_info is not None
    assert parsed.amp_info.fallback == found.front["amp"]["fallback"] == "none"
    assert [notice.kind for notice in parsed.omission_notices] == ["amp_only"]


@pytest.mark.parametrize(("entity", "options", "fallback", "body"), [
    (multi("alternative", AMP, ZERO_WIDTH), {}, "none", AMP_OMITTED),
    (multi("alternative", AMP, ZERO_WIDTH), {"strip_hidden_text": False}, "none", f"\u200b\n\n{AMP_OMITTED}"),
    (multi("alternative", AMP, HIDDEN), {}, "none", AMP_OMITTED),
    (multi("alternative", AMP, HIDDEN), {"strip_hidden_text": False}, "html", "Hidden"),
    (multi("alternative", AMP, html(PIXEL)), {}, "none", AMP_OMITTED),
    (multi("alternative", text(b"Plain"), AMP, html(PIXEL)), {}, "plain", "Plain"),
    (multi("alternative", html(b"<p>Unselected</p>"), AMP, html(b" ")), {}, "none", AMP_OMITTED),
    (multi("alternative", text(b"Plain"), AMP, html(b"<p></p>")), {}, "plain", "Plain"),
    (multi("mixed", multi("alternative", AMP, html(PIXEL)), text(b"Footer")), {}, "none", f"Footer\n\n{AMP_OMITTED}"),
    (multi("mixed", multi("alternative", text(b"Plain"), AMP, html(PIXEL)), text(b"Footer")), {}, "plain", "Plain\n\nFooter"),
    (multi("mixed", html(b"<p>Beside</p>"), AMP), {}, "html", "Beside"),
    (multi("alternative", text(b"Plain"), multi("alternative", AMP)), {}, "plain", "Plain"),
])
def test_amp_fallback_is_what_was_rendered(entity, options, fallback, body):
    found = Converted(entity, options=ConvertOptions(**options))
    assert found.body == body
    assert found.front["amp"]["fallback"] == fallback
    assert ("amp_only_no_static_fallback" in found.codes) is (fallback == "none")
    if fallback == "none":
        found.assert_review("amp_only_no_static_fallback")


SIGNED_TEXT = smime_signed(text(b"Signed"), SMIME_SIG_PART)


@pytest.mark.parametrize(("entity", "options", "scope"), [
    (pgp_signed(text(b"Signed"), PGP_SIG_PART, text(b"Footer")), {}, "part"),
    (pgp_signed(text(b"Signed"), text(b"Footer"), PGP_SIG_PART), {}, "part"),
    (pgp_signed(text(b"Signed"), PGP_SIG_PART, PGP_SIG_PART), {}, "message"),
    (pgp_signed(text(b"Signed"), PGP_SIG_PART, ZERO_WIDTH), {}, "message"),
    (pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, text(b"Footer")), {}, "part"),
    (pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, text(b"Between"), PGP_CIPHERTEXT), {}, "part"),
    (pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, PGP_CIPHERTEXT), {}, "message"),
    (epilogue(SIGNED_PARAMS, [text(b"Signed"), PGP_SIG_PART], [text(b"Footer")]), {}, "part"),
    (epilogue(ENCRYPTED_PARAMS, [PGP_CONTROL, PGP_CIPHERTEXT], [text(b"Footer")]), {}, "part"),
    (epilogue("multipart/mixed", [SIGNED_TEXT], [text(b"Footer")]), {}, "part"),
    (multi("mixed", SIGNED_TEXT, HIDDEN), {}, "message"),
    (multi("mixed", SIGNED_TEXT, HIDDEN), {"strip_hidden_text": False}, "part"),
    (multi("mixed", SIGNED_TEXT, html(PIXEL)), {}, "message"),
    (multi("mixed", SIGNED_TEXT, html(PIXEL)), {"strip_tracking_pixels": False}, "part"),
    (multi("mixed", SIGNED_TEXT, PDF_PART), {}, "part"),
])
def test_scope_covers_what_is_shown(entity, options, scope):
    found = Converted(entity, options=ConvertOptions(**options))
    assert [item["scope"] for item in found.front["security"]] == [scope]


def test_complete_layer_before_an_epilogue_is_not_malformed():
    found = Converted(epilogue(SIGNED_PARAMS, [text(b"Signed"), PGP_SIG_PART], [text(b"Footer")]))
    assert found.body == "Signed\nFooter"
    assert found.front["security"] == [openpgp("signed", "part", **NOT_PERFORMED, micalg="pgp-sha512")]


def test_sibling_security_parts_each_cover_a_part():
    found = Converted(multi("mixed", text(ARMOR), p7m(ENVELOPE)))
    assert sorted((item["scheme"], item["scope"]) for item in found.front["security"]) == [
        ("openpgp", "part"), ("smime", "part"),
    ]
    # Here the two layers cover the same text.
    nested = Converted(pgp_signed(text(ARMOR), PGP_SIG_PART))
    assert [item["scope"] for item in nested.front["security"]] == ["message", "message"]


NOTE = text(b"Notes about -----BEGIN PGP MESSAGE-----")


@pytest.mark.parametrize(("entity", "shown"), [
    (multi("mixed", PGP_CONTROL, NOTE), "Notes about -----BEGIN PGP MESSAGE-----"),
    (pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, NOTE), "Notes about -----BEGIN PGP MESSAGE-----"),
    (pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, text(b"Release\r\nVersion: 1\r\nBye")), "Release\nVersion: 1\nBye"),
])
def test_text_that_mentions_openpgp_is_not_taken_for_ciphertext(entity, shown):
    found = Converted(entity)
    assert found.body.startswith(shown + "\n\n*[Encrypted OpenPGP/MIME content omitted")
    assert len(found.files) == len(set(found.files) & {"pgp-version.txt", "encrypted.asc"})
    assert found.front["security"] == [openpgp("encrypted", "part", readable=False, malformed=True)]


def test_control_part_sent_as_text_can_hold_a_comment():
    found = Converted(pgp_encrypted(text(b"Version: 1\r\nComment: GPGTools\r\n\r\n"), text(ARMOR)))
    assert found.body == PGP_OMITTED
    assert set(found.files) == {"pgp-version.txt", "encrypted.asc"}


def test_recovered_attachment_that_mentions_openpgp_is_ordinary():
    markdown = part("text/markdown", b"See -----BEGIN PGP MESSAGE----- blocks")
    found = Converted(epilogue("multipart/mixed", [PDF_PART], [markdown]))
    assert "security" not in found.front
    assert found.body == "See -----BEGIN PGP MESSAGE----- blocks"


@pytest.mark.parametrize(("entity", "body", "files"), [
    (
        part("application/pkcs7-mime; smime-type=enveloped-data", b"A", BASE64),
        "*[Encrypted S/MIME content omitted]*", {},
    ),
    (part("text/x-amp-html", b"A", BASE64), "*[Dynamic AMP HTML body omitted (no static fallback)]*", {}),
    (
        pgp_encrypted(PGP_CONTROL, part("application/octet-stream", b"A", BASE64)),
        "*[Encrypted OpenPGP/MIME content omitted]*", {"pgp-version.txt": b"Version: 1\r\n"},
    ),
])
def test_undecodable_part_is_not_said_to_be_preserved(tmp_path, entity, body, files):
    found = Converted(entity)
    assert found.body == body
    assert found.files == files
    assert found.codes.count("mime_defect") == 1
    assert found.front.get("amp", {"attachment": None})["attachment"] is None
    # Without payloads too.
    source = tmp_path / "mail.eml"
    source.write_bytes(HEAD + entity)
    assert convert(source, output=tmp_path / "mail.md").success
    assert body in (tmp_path / "mail.md").read_text(encoding="utf-8")
    parsed = parse_eml_bytes(HEAD + entity, source=source, include_attachment_payloads=False)
    assert [defect.code for defect in parsed.defects] == ["mime_defect"]


def test_undecodable_part_never_names_another_file():
    other = b64("application/pkcs7-mime; name=smime.p7m", ENVELOPE)
    broken = part("application/pkcs7-mime; smime-type=enveloped-data; name=smime.p7m", b"A", BASE64)
    found = Converted(multi("mixed", other, broken))
    assert found.body == f"{SMIME_ENCRYPTED}\n\n*[Encrypted S/MIME content omitted]*"
    assert found.files == {"smime.p7m": ENVELOPE}


@pytest.mark.parametrize("entity", [pgp_encrypted(PGP_CONTROL), multi("mixed", PGP_CONTROL)])
def test_control_part_alone_holds_no_ciphertext(entity):
    found = Converted(entity)
    assert found.body == "*[Encrypted OpenPGP/MIME content omitted]*"
    assert found.files == {"pgp-version.txt": b"Version: 1\r\n"}
    found.assert_review("encrypted_body_unreadable", "mime_defect")


@pytest.mark.parametrize("first", [True, False])
def test_name_that_loses_a_hidden_character_stays_apart(tmp_path, first):
    amp = part("text/x-amp-html; name*=utf-8''a%C2%ADb.html", AMP_BYTES)
    other = b64("text/html; name=ab.html", b"other", "Content-Disposition: attachment")
    entity = multi("mixed", amp, other) if first else multi("mixed", other, amp)
    for strip in (True, False):
        found = Converted(entity, options=ConvertOptions(strip_hidden_text=strip))
        name = found.front["amp"]["attachment"]
        assert found.files == {name: AMP_BYTES, "ab.html": b"other"}
        assert "\u00ad" not in found.markdown and f"`{name}`" in found.body
    source = tmp_path / "mail.eml"
    source.write_bytes(HEAD + entity)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert {path.name: path.read_bytes() for path in result.attachments} == {name: AMP_BYTES, "ab.html": b"other"}


def test_invisible_name_is_replaced_by_the_usual_one():
    found = Converted(part("text/x-amp-html; name*=utf-8''%C2%AD", AMP_BYTES))
    assert found.front["amp"]["attachment"] == "amp-message.amp.html"
    assert found.files == {"amp-message.amp.html": AMP_BYTES}
    assert found.body == AMP_OMITTED


def test_amp_front_matter_never_restores_a_cleaned_name():
    info = AmpInfo("none", AttachmentRef("text/x-amp-html", "\u00ad", b""))
    assert info.front_matter("")["attachment"] == ""
    assert info.front_matter()["attachment"] == "\u00ad"
    assert AmpInfo("none", None).front_matter()["attachment"] is None


def test_notice_does_not_name_an_unrelated_attached_file():
    inner = HEAD.replace(b"Report", b"Inner") + p7m(ENVELOPE)
    hidden = part("message/rfc822; name*=utf-8''in%C2%ADner.eml", inner)
    other = b64("application/octet-stream; name=inner.eml", b"other", "Content-Disposition: attachment")
    found = Converted(multi("mixed", text(b"Cover"), hidden, other))
    assert found.body.endswith("*[Encrypted S/MIME content omitted]*")


@pytest.mark.parametrize(("entity", "scope"), [
    (multi("alternative", text(ARMOR), html(b"<!-- empty -->")), "message"),
    (multi("alternative", text(ARMOR), html(PIXEL)), "message"),
    (multi("mixed", html(b"<p>Top</p>"), multi("alternative", text(ARMOR), html(PIXEL))), "part"),
    (multi("mixed", text(b"Top"), multi("alternative", text(ARMOR), html(b"<!-- empty -->"))), "part"),
])
def test_inline_armor_shown_as_a_fallback_is_reported(entity, scope):
    found = Converted(entity)
    assert "hQEMA0xyz" in found.body and found.body.endswith(INLINE_NOTICE)
    assert found.front["security"] == [openpgp("encrypted", scope, wrapper="inline_armor", readable=False)]
    found.assert_review("empty_visible_html_plain_text_fallback", "inline_pgp_encrypted")


def test_inline_armor_that_is_not_shown_is_not_reported():
    found = Converted(multi("alternative", text(ARMOR), html(b"<p>Readable</p>")))
    assert found.body == "Readable"
    assert "security" not in found.front
    found.assert_normal()


def test_folded_header_is_split_in_linear_time():
    block = b"Subject: x\r\n" + b" continued\r\n" * 200_000 + b"To: b\r\n\r\n"
    fields, seconds = reference_seconds(lambda: _mime_security._header_fields(block))
    assert [name for name, _ in fields] == ["subject", "to"]
    assert b"".join(field for _, field in fields) == block[:-2]
    assert seconds < 1


@pytest.mark.parametrize("payloads", [True, False])
def test_large_ordinary_attachment_is_not_parsed_again(monkeypatch, payloads):
    filler = bytes(range(256)) * 2_000
    large = b64("application/octet-stream", filler, "Content-Disposition: attachment; filename=big.bin")
    raw = HEAD + smime_signed(multi("mixed", text(b"Signed"), large), SMIME_SIG_PART)
    parse = mime_module._parsed_message
    sizes = []
    monkeypatch.setattr(mime_module, "_parsed_message", lambda data: sizes.append(len(data)) or parse(data))
    parsed = parse_eml_bytes(raw, source="large.eml", include_attachment_payloads=payloads)
    assert [(item.kind, item.scope) for item in parsed.security_parts] == [("signed", "message")]
    assert parsed.attachments == ["big.bin", "smime.p7s"]
    assert max(sizes) < len(raw) // 10
    if payloads:
        assert [item.payload for item in parsed.attachment_parts] == [filler, SMIME_SIGNATURE]


@pytest.mark.parametrize("entity", [
    multi("signed", text(b"Signed"), PGP_SIG_PART),
    multi("signed", text(b"Signed"), SMIME_SIG_PART),
])
def test_signed_message_without_a_protocol_is_malformed(entity):
    found = Converted(entity)
    assert found.body == "Signed"
    [security] = found.front["security"]
    assert (security["kind"], security["malformed"]) == ("signed", True)
    assert security["scheme"] in {"openpgp", "smime"}
    assert (found.state, found.codes) == ("degraded", ["mime_defect"])


def test_encrypted_message_without_a_protocol_is_malformed():
    found = Converted(multi("encrypted", PGP_CONTROL, PGP_CIPHERTEXT))
    assert found.body == PGP_OMITTED
    assert found.front["security"] == [openpgp("encrypted", readable=False, malformed=True)]
    found.assert_review("encrypted_body_unreadable", "mime_defect")


@pytest.mark.parametrize(("entity", "codes"), [
    (p7m(signed_data(CONTENT)), []),
    (smime_signed(text(b"Signed"), b64("application/pkcs7-signature", SMIME_SIGNATURE)), []),
    (p7m(ENVELOPE), ["encrypted_body_unreadable"]),
    (pgp_encrypted(), ["encrypted_body_unreadable"]),
    (AMP, ["amp_only_no_static_fallback"]),
])
def test_unnamed_security_part_of_an_attached_message_is_no_outer_defect(caplog, entity, codes):
    inner = HEAD.replace(b"Report", b"Inner") + entity
    with caplog.at_level(logging.DEBUG, logger="mailparser"):
        found = Converted(multi("mixed", text(b"Outer"), part("message/rfc822", inner)))
    assert found.codes == codes
    assert found.files["inner.eml"] == inner
    assert found.body.startswith("Outer\n\n## Attached message from")
    assert not [record for record in caplog.records if "not handled" in record.getMessage()]


def test_genuine_defects_beside_attached_security_parts_are_reported():
    broken = part("text/plain; charset=utf-8", b"caf\xff")
    inside = Converted(multi("mixed", text(b"Outer"), attached(multi("mixed", broken, p7m(ENVELOPE)))))
    assert "mime_defect" in inside.codes
    outside = Converted(multi("mixed", broken, attached(p7m(ENVELOPE))))
    assert "mime_defect" in outside.codes


# Repairs that change nothing else (R1, R2, R4, R5).


FILE = part("application/octet-stream", b"ORIGINAL", "Content-Disposition: attachment; filename=a.bin")
CLASHING = with_boundary(multi("mixed", AMP), b"cut--")
UNCLOSED = CLASHING.replace(b"--cut----\r\n", b"")
LONG_BOUNDARY = b"b" * 2_100  # Over the header limits, so only mail-parser reads it.


def unreadable(*parts: bytes) -> bytes:
    """A multipart that cannot be split where it is, but can be after the end of the message."""
    return with_boundary(multi("mixed", *parts), LONG_BOUNDARY)


@pytest.mark.parametrize("boundary", [b"cut", b"b\xe9"])
@pytest.mark.parametrize(("entity", "body"), [
    (with_boundary(multi("mixed", CLASHING, FILE), b"cut"), AMP_OMITTED),
    (with_boundary(multi("mixed", UNCLOSED, FILE), b"cut"), AMP_OMITTED),
    (with_boundary(multi("mixed", FILE, UNCLOSED), b"cut"), AMP_OMITTED),
    # The next delimiter line is that of a multipart between the two that clash.
    (with_boundary(multi("mixed", multi("mixed", UNCLOSED, FILE), text(b"After")), b"cut"), "After"),
    # An end of the message before its last parts.
    (epilogue("multipart/mixed", [CLASHING], [text(b"After"), FILE]), "After"),
    (epilogue("multipart/mixed", [UNCLOSED], [text(b"After"), FILE]), "After"),
    (epilogue("multipart/mixed", [text(b"Before")], [CLASHING, text(b"After"), FILE]), "Before\nAfter"),
    (epilogue("multipart/mixed", [text(b"Before")], [UNCLOSED, text(b"After"), FILE]), "Before\nAfter"),
])
def test_clashing_boundary_never_changes_a_sibling(boundary, entity, body):
    found = Converted(entity.replace(b"cut", boundary))
    assert found.body == body
    assert found.files.keys() == {"amp-message.amp.html", "a.bin"}
    assert found.files["a.bin"] == b"ORIGINAL"
    assert found.files["amp-message.amp.html"].rstrip(b"\r\n") == AMP_BYTES
    assert "mime_defect" in found.codes


def test_unclosed_clash_keeps_exact_bytes_on_both_sides():
    inner = part('multipart/mixed; boundary="cut--"', b"--cut--\r\n" + AMP)
    found = Converted(with_boundary(multi("mixed", inner, FILE), b"cut"))
    assert found.files == {"amp-message.amp.html": AMP_BYTES, "a.bin": b"ORIGINAL"}


def test_repeated_clashing_boundaries_are_told_apart():
    second = part("text/x-amp-html; name=second.html", b"SECOND")
    other = with_boundary(multi("mixed", second), b"cut--").replace(b"--cut----\r\n", b"")
    for first in (CLASHING, UNCLOSED):
        found = Converted(with_boundary(multi("mixed", first, other, FILE), b"cut"))
        assert {name: data.rstrip(b"\r\n") for name, data in found.files.items()} == {
            "amp-message.amp.html": AMP_BYTES, "second.html": b"SECOND", "a.bin": b"ORIGINAL",
        }


def test_part_after_an_empty_end_of_a_clashing_multipart_is_not_lost():
    # The second ``--cut--`` can only end the inner multipart: the outer one goes on.
    inner = CLASHING.replace(b"--cut----\r\n", b"--cut--\r\n")
    for outer in ("mixed", "alternative"):
        found = Converted(multi(outer, with_boundary(multi("mixed", inner, FILE, text(b"After")), b"cut")))
        assert found.body == "After"
        assert found.files == {"amp-message.amp.html": AMP_BYTES, "a.bin": b"ORIGINAL"}


@pytest.mark.parametrize("base", [b"b\xe9", b"cut"])
def test_message_kept_whole_after_too_many_repairs_is_kept_as_sent(base):
    entity = multi("mixed", AMP, FILE)
    for level in range(12):
        boundary = base + f"{level}".encode("ascii")
        entity = with_boundary(multi("mixed", with_boundary(multi("mixed", entity), boundary + b"--"), FILE), boundary)
    found = Converted(entity)
    assert list(found.files) == ["unreadable-part.txt"]
    assert found.files["unreadable-part.txt"] == entity.split(b"\r\n\r\n", 1)[1]
    assert "DYNAMIC" not in found.body and "mime_defect" in found.codes


@pytest.mark.parametrize("boundary", [b"b\xe9", b"b\xc3\xa9"])
def test_parts_after_the_end_of_a_message_survive_a_boundary_that_is_not_ascii(boundary):
    amp_last = Converted(epilogue("multipart/mixed", [text(b"cover")], [AMP]).replace(b"cut", boundary))
    assert amp_last.body == "cover"
    assert amp_last.front["amp"] == {"present": True, "fallback": "plain", "attachment": "amp-message.amp.html"}
    text_last = Converted(epilogue("multipart/mixed", [AMP], [text(b"footer"), FILE]).replace(b"cut", boundary))
    assert text_last.body == "footer"
    assert text_last.files == {"amp-message.amp.html": AMP_BYTES, "a.bin": b"ORIGINAL"}


def test_parts_after_a_second_end_of_a_message_are_read():
    line, end = b"\r\n--cut\r\n", b"\r\n--cut--"
    found = Converted(part("multipart/mixed; boundary=cut", b"".join((
        line, text(b"One"), end, line, AMP, end, line, text(b"Two"), line, FILE, end, b"\r\n",
    ))))
    assert found.body == "One\nTwo"
    assert found.files == {"amp-message.amp.html": AMP_BYTES, "a.bin": b"ORIGINAL"}


def test_repair_that_loses_a_recovered_part_is_not_made():
    found = Converted(epilogue("multipart/mixed", [AMP], [unreadable(AMP, p7m(ENVELOPE))]))
    assert "DYNAMIC" not in found.body and base64.b64encode(ENVELOPE).decode() not in found.body
    assert sorted(found.files.values()) == sorted([AMP_BYTES, AMP_BYTES, ENVELOPE])
    assert found.front["amp"] == {"present": True, "fallback": "none", "attachment": "amp-message.amp.html"}
    assert found.front["security"] == [smime("encrypted", "part", readable=False)]
    assert {"amp_only_no_static_fallback", "encrypted_body_unreadable"} <= set(found.codes)
    # Each notice names the attachment that holds its own part.
    assert all(found.body.count(f"`{name}`") == 1 for name in found.files)
    assert found.body.count("*[") == 3


def test_repair_that_loses_an_ordinary_recovered_part_is_not_made():
    found = Converted(epilogue("multipart/mixed", [AMP], [unreadable(text(b"Recovered"), PDF_PART)]))
    assert found.body == "Recovered"
    assert found.files == {"amp-message.amp.html": AMP_BYTES, "report.pdf": b"%PDF-1.4\n"}


@pytest.mark.parametrize("entity", [
    multi("mixed", text(b"Cover"), unreadable(AMP, p7m(ENVELOPE))),
    multi("mixed", AMP, unreadable(AMP, p7m(ENVELOPE))),
    unreadable(AMP, p7m(ENVELOPE)),
    part("multipart/mixed", b"--x\r\n" + AMP + b"\r\n--x\r\n" + p7m(ENVELOPE) + b"\r\n--x--\r\n"),
    part("multipart/signed", b"--x\r\n" + AMP + b"\r\n--x\r\n" + p7m(ENVELOPE) + b"\r\n--x--\r\n"),
])
def test_multipart_that_cannot_be_split_is_kept_whole(entity):
    found = Converted(entity)
    assert "DYNAMIC" not in found.body and base64.b64encode(ENVELOPE).decode() not in found.body
    whole = found.files["unreadable-part.txt"]
    assert AMP_BYTES in whole and base64.b64encode(ENVELOPE) in whole
    assert found.front["amp"]["present"] is True
    assert [(item["kind"], item["malformed"]) for item in found.front["security"]] == [("indeterminate", True)]
    assert "original bytes preserved in attachment `unreadable-part.txt`" in found.body
    assert {"mime_defect", "smime_opaque_unreadable"} <= set(found.codes)
    assert "X-Dead-Letter" not in found.markdown


def test_mark_of_a_part_kept_whole_cannot_be_forged():
    forged = part("application/octet-stream", b"data", "X-Dead-Letter-Whole: 0", "Content-Disposition: attachment")
    whole = b"X-Dead-Letter-Whole: 0\r\n" + unreadable(AMP)
    found = Converted(multi("mixed", text(b"Cover"), forged, whole))
    assert found.body == "Cover"
    assert found.front["amp"]["attachment"] == "unreadable-part.txt"
    assert b"data" in found.files.values()


def test_file_after_a_complete_encrypted_layer_is_outside_of_it():
    file = part("application/octet-stream", b"FILE")
    found = Converted(epilogue(ENCRYPTED_PARAMS, [PGP_CONTROL, PGP_CIPHERTEXT], [file]))
    assert found.front["security"] == [openpgp("encrypted", "part", readable=False)]
    # Without other text, an unnamed file that holds text is shown, as in any message.
    assert found.body == f"FILE\n\n{PGP_OMITTED}"
    assert len(found.files) == 3
    assert found.files["pgp-version.txt"] == b"Version: 1\r\n"
    assert found.files["encrypted.asc"] == ARMOR
    assert b"FILE" in found.files.values()


def test_two_complete_encrypted_pairs_stay_two_layers():
    other = part("application/octet-stream", ARMOR.replace(b"xyz", b"abc"))
    found = Converted(epilogue(ENCRYPTED_PARAMS, [PGP_CONTROL, PGP_CIPHERTEXT], [PGP_CONTROL, other]))
    assert found.front["security"] == [
        openpgp("encrypted", "part", readable=False), openpgp("encrypted", "part", readable=False, malformed=True),
    ]
    assert found.names == ["pgp-version.txt", "encrypted.asc"] * 2
    assert found.body.count("original ciphertext preserved") == 2


@pytest.mark.parametrize(("entity", "kind", "files"), [
    # Only the missing part is taken in.
    (
        epilogue(ENCRYPTED_PARAMS, [PGP_CONTROL], [PGP_CIPHERTEXT, FILE]), "encrypted",
        {"pgp-version.txt": b"Version: 1\r\n", "encrypted.asc": ARMOR, "a.bin": b"ORIGINAL"},
    ),
    (
        epilogue(SIGNED_PARAMS, [text(b"Signed")], [PGP_SIG_PART, FILE]), "signed",
        {"signature.asc": PGP_SIGNATURE, "a.bin": b"ORIGINAL"},
    ),
    # A file is no signature.
    (epilogue(SIGNED_PARAMS, [text(b"Signed")], [FILE]), "signed", {"a.bin": b"ORIGINAL"}),
    (epilogue(SIGNED_PARAMS, [text(b"Signed"), PGP_SIG_PART], [FILE]), "signed", None),
])
def test_incomplete_layer_takes_in_only_what_it_lacks(entity, kind, files):
    found = Converted(entity)
    [security] = found.front["security"]
    assert (security["kind"], security["scope"]) == (kind, "part")
    assert security.get("malformed", False) is (files is not None)
    assert found.files == (files or {"signature.asc": PGP_SIGNATURE, "a.bin": b"ORIGINAL"})


# Recovered parts and signature images (R3).


SIGNATURE_IMAGE = html(b'<p>Hi</p><div class="gmail_signature"><img src="cid:sig@x"></div>')


@pytest.mark.parametrize(("hidden", "payload"), [
    (p7m(ENVELOPE, None, CID), ENVELOPE),
    (part("text/x-amp-html", AMP_BYTES, CID), AMP_BYTES),
    (p7m(ENVELOPE, None, "Content-ID: <si\u00adg@x>"), ENVELOPE),
])
def test_signature_image_reference_never_removes_a_recovered_security_part(tmp_path, hidden, payload):
    entity = epilogue("multipart/mixed", [SIGNATURE_IMAGE], [unreadable(hidden)])
    parsed = parse_eml_bytes(HEAD + entity, source="mail.eml")
    assert parsed.protected_cids
    found = Converted(entity)
    assert list(found.files.values()) == [payload]
    assert found.names == parsed.attachments
    source = tmp_path / "mail.eml"
    source.write_bytes(HEAD + entity)
    result = convert_to_bundle(source, bundle_root=tmp_path / "out", source_handling="copy")
    assert [path.read_bytes() for path in result.attachments] == [payload]


# CMS framing (R6).


@pytest.mark.parametrize("version", [b"", b"\xff", b"\x00\x01", b"\x00", b"\x02", b"\x06", b"\x01\x00", b"\x00\x00\x03"])
def test_cms_version_must_be_a_known_one(version):
    package = raw_signed_data(tlv(0x02, version), DIGESTS, ENCAPSULATED, SIGNERS)
    assert inspect_cms(package) == _asn1_cms.CmsInspection("signed", problem="unexpected_structure")
    assert Converted(p7m(package)).body == SMIME_UNREADABLE


@pytest.mark.parametrize("version", [b"\x01", b"\x03", b"\x04", b"\x05"])
def test_cms_known_versions_are_read(version):
    assert inspect_cms(raw_signed_data(tlv(0x02, version), DIGESTS, ENCAPSULATED, SIGNERS)).content == CONTENT


@pytest.mark.parametrize("form", [tlv, indefinite])
@pytest.mark.parametrize("members", [
    b"\x30", b"\x30\x05\x02", tlv(0x30) + b"\x30", tlv(0x30) + b"\x01", tlv(0x31), tlv(0x02, b"\1"),
    tlv(0x30) + tlv(0x04, b"x"), b"\x30\x80",
])
def test_cms_sets_hold_whole_sequences_only(form, members):
    for package in (
        raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, form(0x31, members)),
        raw_signed_data(VERSION, form(0x31, members), ENCAPSULATED, SIGNERS),
    ):
        found = inspect_cms(package)
        assert (found.kind, found.content) == ("signed", None)
        assert found.problem in {"truncated", "unexpected_structure"}


def test_cms_set_members_are_counted_in_bounded_linear_time():
    many = tlv(0x31, tlv(0x30) * 100_000)
    assert inspect_cms(raw_signed_data(VERSION, many, ENCAPSULATED, SIGNERS)).content == CONTENT
    package = raw_signed_data(VERSION, DIGESTS, ENCAPSULATED, tlv(0x31, tlv(0x30) * 2_000_000))
    found, seconds = reference_seconds(lambda: inspect_cms(package))
    assert found == _asn1_cms.CmsInspection("signed", problem="too_many_elements")
    assert seconds < 2


# What is visible, parsed and rendered (R7).


@pytest.mark.parametrize("strip", [True, False])
def test_html_that_shows_nothing_beside_plain_text_is_no_html_fallback(strip):
    options = ConvertOptions(strip_hidden_text=strip)
    found = Converted(multi("mixed", AMP, html(PIXEL), text(b"plain")), options=options)
    assert (found.body, found.front["amp"]["fallback"]) == ("plain", "plain")
    beside = Converted(multi("mixed", AMP, html(b"<p>Rich</p>"), html(PIXEL), text(b"plain")), options=options)
    assert beside.front["amp"]["fallback"] == "html"


@pytest.mark.parametrize("entity", [
    multi("alternative", AMP, html(PIXEL)),
    multi("alternative", text(b"Plain"), AMP, html(PIXEL)),
    multi("alternative", text(ARMOR), html(PIXEL)),
    multi("alternative", text(ARMOR), html(b"<!-- empty -->")),
    multi("alternative", text(ARMOR), html(b"<p>Readable</p>")),
    multi("mixed", html(b"<p>Top</p>"), multi("alternative", text(ARMOR), html(PIXEL))),
    multi("mixed", AMP, html(PIXEL), text(b"plain")),
    multi("mixed", SIGNED_TEXT, html(PIXEL)),
    multi("mixed", SIGNED_TEXT, HIDDEN),
    multi("mixed", text(ARMOR), PDF_PART),
    smime_signed(multi("alternative", text(ARMOR), html(PIXEL)), SMIME_SIG_PART),
    part("text/markdown", ARMOR),
])
def test_parsed_fields_agree_with_the_default_conversion(entity):
    found = Converted(entity)
    parsed = parse_eml_bytes(HEAD + entity, source="mail.eml")
    assert [part.front_matter() for part in parsed.security_parts] == found.front.get("security", [])
    fallback = parsed.amp_info.fallback if parsed.amp_info is not None else None
    assert fallback == found.front.get("amp", {}).get("fallback")
    noted = {"openpgp_inline": "inline_pgp_encrypted", "amp_only": "amp_only_no_static_fallback"}
    assert {noted[item.kind] for item in parsed.omission_notices} == set(found.codes) & set(noted.values())


def test_tracking_pixel_is_no_visible_html_when_parsed():
    amp = parse_eml_bytes(HEAD + multi("alternative", AMP, html(PIXEL)), source="m.eml")
    assert amp.amp_info is not None and amp.amp_info.fallback == "none"
    assert [item.kind for item in amp.omission_notices] == ["amp_only"]
    armored = parse_eml_bytes(HEAD + multi("alternative", text(ARMOR), html(PIXEL)), source="m.eml")
    assert [(item.wrapper, item.scope) for item in armored.security_parts] == [("inline_armor", "message")]
    assert [item.kind for item in armored.omission_notices] == ["openpgp_inline"]


# Roles of text parts (R8).


@pytest.mark.parametrize(("body", "expected"), [
    (PGP_SIGNATURE, True),
    (b"\r\n" + PGP_SIGNATURE.replace(b"\r\n", b"\n"), True),
    (PGP_SIGNATURE.replace(b"SIGNATURE-----\r\n\r\n", b"SIGNATURE----- \t\r\n\r\n"), True),
    (b"-----BEGIN PGP SIGNATURE----- and -----END PGP SIGNATURE-----", False),
    (b"-----BEGIN PGP SIGNATURE----------END PGP SIGNATURE-----", False),
    (b"-----BEGIN PGP SIGNATURE-----\r\nx and -----END PGP SIGNATURE-----", False),
    (PGP_SIGNATURE.replace(b"iQEzBAEB", b"-----iQEzBAEB"), False),
    (PGP_SIGNATURE + b"Regards", False),
])
def test_armored_signature_is_recognized_line_by_line(body, expected):
    assert _mime_security._is_pgp_signature(body) is expected
    found = Converted(pgp_signed(text(b"Signed"), PGP_SIG_PART, text(body)))
    assert (found.body == "Signed") is expected
    assert found.body.startswith("Signed")


BOM = "\ufeff"
VERSION_TEXT = "Version: 1\r\n"


@pytest.mark.parametrize(("charset", "prefix"), [
    ("utf-8", BOM), ("utf-16-le", BOM), ("utf-16-be", BOM), ("utf-16-le", ""), ("utf-16", ""), ("latin-1", ""),
])
@pytest.mark.parametrize("encoded", [True, False])
def test_openpgp_text_is_read_in_its_charset_and_kept_as_sent(charset, prefix, encoded):
    def sent(content: str) -> bytes:
        data = (prefix + content).encode(charset)
        if encoded:
            return b64(f"text/plain; charset={charset}", data)
        return part(f"text/plain; charset={charset}", data, "Content-Transfer-Encoding: binary")

    armor, control, signature = ARMOR.decode(), VERSION_TEXT, PGP_SIGNATURE.decode()
    if not encoded:  # A binary part cannot hold line breaks of another charset.
        armor, control, signature = armor.strip(), control.strip(), signature.strip()
    found = Converted(pgp_encrypted(sent(control), sent(armor)))
    assert found.body == PGP_OMITTED
    assert found.front["security"] == [openpgp("encrypted", readable=False, malformed=True)]
    assert found.files == {
        "pgp-version.txt": (prefix + control).encode(charset), "encrypted.asc": (prefix + armor).encode(charset),
    }
    signed = Converted(pgp_signed(text(b"Signed"), sent(signature)))
    assert signed.body == "Signed"
    assert signed.files == {"signature.asc": (prefix + signature).encode(charset)}


def test_control_part_with_a_byte_order_mark_is_well_formed():
    control = part("application/pgp-encrypted", b"\xef\xbb\xbfVersion: 1\r\n")
    assert Converted(pgp_encrypted(control, PGP_CIPHERTEXT)).front["security"] == [
        openpgp("encrypted", readable=False),
    ]


# Signatures of an unknown scheme (R9).


def unknown_signed(protocol: str, *parts: bytes) -> bytes:
    return multi("signed", *parts, params=f'; protocol="{protocol}"')


def test_body_text_is_no_signature_of_an_unknown_scheme():
    for protocol, second in (("text/plain", text(b"Outside")), ("text/html", html(b"<p>Outside</p>"))):
        found = Converted(unknown_signed(protocol, text(b"Signed"), second))
        assert found.body.split() == ["Signed", "Outside"]
        [security] = found.front["security"]
        assert (security["scheme"], security["scope"], security["malformed"]) == ("unknown", "part", True)
        assert found.codes == ["mime_defect"]


def test_special_part_is_no_signature_of_an_unknown_scheme():
    amp = Converted(unknown_signed("text/x-amp-html", text(b"Signed"), AMP))
    assert amp.front["amp"] == {"present": True, "fallback": "plain", "attachment": "amp-message.amp.html"}
    assert amp.front["security"][0]["malformed"] is True and amp.body == "Signed"
    package = Converted(unknown_signed("application/pkcs7-mime", text(b"Signed"), p7m(ENVELOPE)))
    assert package.body == f"Signed\n\n{SMIME_ENCRYPTED}"
    nested = Converted(unknown_signed("multipart/mixed", text(b"Signed"), multi("mixed", AMP)))
    assert nested.front["amp"]["present"] is True
    message = Converted(unknown_signed("message/rfc822", text(b"Signed"), attached(text(b"Inner"))))
    assert message.front["security"][0]["malformed"] is True and message.body.endswith("Inner")


@pytest.mark.parametrize("kind", ["application/x-custom-sig", "text/x-custom-sig"])
def test_signature_of_an_unknown_scheme_is_kept_and_never_shown(kind):
    for content, body in ((text(b"Signed"), "Signed"), (text(b""), "")):
        found = Converted(unknown_signed(kind, content, part(kind, b"SIGNATURE")))
        assert found.body == body
        assert found.files == {"signature.bin": b"SIGNATURE"}
        assert found.front["security"] == [
            {"scheme": "unknown", "kind": "signed", "scope": "message", **NOT_PERFORMED},
        ]
        found.assert_normal()
    footer = Converted(unknown_signed(kind, text(b"Signed"), part(kind, b"SIGNATURE"), text(b"Footer")))
    assert footer.body == "Signed\nFooter" and footer.files == {"signature.bin": b"SIGNATURE"}
    assert footer.front["security"][0]["malformed"] is True


# Nested layers and what a scope covers (R10).


def test_layers_inside_a_malformed_encrypted_one_are_reported():
    found = Converted(pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, SIGNED_TEXT))
    assert found.front["security"] == [
        openpgp("encrypted", "part", readable=False, malformed=True),
        smime("signed", "part", **NOT_PERFORMED, micalg="sha-256"),
    ]
    assert found.files == {
        "pgp-version.txt": b"Version: 1\r\n", "encrypted.asc": ARMOR, "smime.p7s": SMIME_SIGNATURE,
    }
    inner = Converted(pgp_encrypted(PGP_CONTROL, multi("mixed", PGP_CIPHERTEXT, pgp_encrypted(), AMP, p7m(ENVELOPE))))
    assert [(item["scheme"], item["kind"], item.get("malformed", False)) for item in inner.front["security"]] == [
        ("openpgp", "encrypted", True), ("openpgp", "encrypted", False), ("smime", "encrypted", False),
    ]
    assert inner.front["amp"]["present"] is True
    opaque = Converted(pgp_encrypted(PGP_CONTROL, PGP_CIPHERTEXT, p7m(signed_data(CONTENT))))
    assert opaque.body.startswith("Signed body")
    assert [item["kind"] for item in opaque.front["security"]] == ["encrypted", "signed"]


@pytest.mark.parametrize("missing", [
    pgp_encrypted(PGP_CONTROL), multi("mixed", PGP_CONTROL), pgp_encrypted(ZERO_WIDTH),
    part("application/pkcs7-mime; smime-type=enveloped-data", b"A", BASE64),
])
def test_missing_ciphertext_is_content_outside_the_layer_beside_it(missing):
    found = Converted(multi("mixed", SIGNED_TEXT, missing))
    assert [item["scope"] for item in found.front["security"]] == ["part", "part"]
    assert [item["scope"] for item in Converted(missing).front["security"]] == ["message"]


def test_recovered_part_is_content_outside_the_layer_beside_it():
    found = Converted(epilogue("multipart/mixed", [SIGNED_TEXT], [unreadable(p7m(ENVELOPE))]))
    assert [(item["kind"], item["scope"]) for item in found.front["security"]] == [
        ("signed", "part"), ("encrypted", "part"),
    ]


def test_image_removed_with_a_signature_does_not_limit_a_scope():
    logo = b64("image/png; name=logo.png", b"\x89PNG\r\n\x1a\nlogo", CID, "Content-Disposition: inline")
    entity = multi("mixed", smime_signed(SIGNATURE_IMAGE, SMIME_SIG_PART), logo)
    removed = Converted(entity)
    assert removed.names == ["smime.p7s"]
    assert removed.front["security"][0]["scope"] == "message"
    parsed = parse_eml_bytes(HEAD + entity, source="mail.eml")
    assert [item.scope for item in parsed.security_parts] == ["message"]
    kept = Converted(entity, options=ConvertOptions(strip_signature_images=False))
    assert set(kept.names) == {"smime.p7s", "logo.png"}
    assert kept.front["security"][0]["scope"] == "part"
    # An attachment nothing refers to stays.
    assert Converted(multi("mixed", entity, PDF_PART)).front["security"][0]["scope"] == "part"


# Names of kept files (R11).


def test_cleaned_name_never_points_to_another_listed_attachment():
    inner = part("message/rfc822; name*=utf-8''in%C2%ADner.eml", HEAD + p7m(ENVELOPE))
    other = b64("application/octet-stream; name=inner.eml", b"other", "Content-Disposition: attachment")
    for payloads in (True, False):
        found = convert_bytes(HEAD + multi("mixed", inner, other), include_attachment_payloads=payloads)
        assert found.markdown is not None
        body = found.markdown.split("---\n", 2)[2]
        assert "*[Encrypted S/MIME content omitted]*" in body and "inner.eml" not in body
        alone = convert_bytes(HEAD + multi("mixed", inner), include_attachment_payloads=payloads)
        assert alone.markdown is not None
        assert "preserved in attachment `inner.eml`" in alone.markdown.split("---\n", 2)[2]


# Work (R12, R13).


def test_outline_of_many_amp_parts_is_made_in_linear_time():
    count = 20_000
    message = mime_module._parsed_message(b"Content-Type: multipart/mixed; boundary=b\n\n" + b"--b\n\nx\n" * count + b"--b--\n")
    nodes = list(message.walk())
    assert len(nodes) == count + 1
    view = _mime_security.SecurityView(
        b"", contents=list(range(1, count + 1)),
        amp_marks=[_mime_security.AmpMark(index % 2, count + 1, index % 2 == 0, 0) for index in range(count)],
        omission_notices=[OmissionNotice("amp_only")],
    )
    reading = SimpleNamespace(sequence=nodes[1:], fallback_plain_parts=[], html_alternatives=[])
    outline, seconds = reference_seconds(lambda: mime_module._outlined(view, message, reading), repeats=1)  # type: ignore[arg-type]
    assert len(outline.amp) == count and all(mark.whole for mark in outline.amp)
    assert seconds < 3


def test_outline_tells_whether_all_shown_text_is_beside_an_amp_part():
    def whole(entity: bytes) -> list[bool]:
        parsed = parse_eml_bytes(HEAD + entity, source="mail.eml")
        assert parsed.security_outline is not None
        return [mark.whole for mark in parsed.security_outline.amp]

    alternative = multi("alternative", text(b"Plain"), AMP)
    assert whole(multi("mixed", alternative)) == [True]
    assert whole(multi("mixed", alternative, text(b"Footer"))) == [False]
    assert whole(multi("mixed", text(b"Top"), alternative)) == [False]
    assert whole(multi("mixed", multi("alternative", AMP), text(b"Footer"))) == [False]
    assert whole(multi("mixed", AMP, text(b"Footer"))) == [True]


def test_names_of_many_attachments_are_found_in_linear_time():
    count = 20_000
    parts = [
        AttachmentPart(filename=f"{index}.html", content_type=AMP_TYPE, payload=b"%d" % index)
        for index in range(count)
    ]
    refs = [AttachmentRef(AMP_TYPE, part.filename, hashlib.sha256(part.payload).digest()) for part in parts]

    def look_up() -> list[str | None]:
        names = _AttachmentNames(parts)
        assert all(names.is_kept(part.filename) for part in parts)
        return [names(ref) for ref in refs]

    found, seconds = reference_seconds(look_up, repeats=1)
    assert found == [part.filename for part in parts]
    assert seconds < 2


@pytest.mark.parametrize("payloads", [True, False])
@pytest.mark.parametrize(("build", "texts"), [
    (lambda big: multi("mixed", text(b"Cover"), big, AMP), ["Cover"]),
    (lambda big: multi("mixed", AMP, big, p7m(signed_data(CONTENT)), big, text(b"After")), ["Signed body", "After"]),
    (lambda big: epilogue("multipart/mixed", [text(b"Cover"), big], [AMP]), ["Cover"]),
])
def test_rewrite_beside_a_large_attachment_parses_only_the_rest(monkeypatch, payloads, build, texts):
    filler = bytes(range(256)) * 2_048  # 512 KiB.
    raw = HEAD + build(b64("application/octet-stream", filler, "Content-Disposition: attachment; filename=big.bin"))
    sizes: list[int] = []
    for name in ("_parsed_message", "_leniently_parsed_message"):
        parse = getattr(mime_module, name)
        monkeypatch.setattr(
            mime_module, name, lambda data, parse=parse: sizes.append(len(data)) or parse(data),
        )
    parsed = parse_eml_bytes(raw, source="large.eml", include_attachment_payloads=payloads)
    assert sizes and max(sizes) < 8_192
    assert parsed.amp_info is not None and parsed.amp_info.attachment is not None
    assert parsed.amp_info.attachment.filename == "amp-message.amp.html"
    assert parsed.text_body.split() == " ".join(texts).split()
    assert parsed.attachments.count("big.bin") == raw.count(b"big.bin")
    if payloads:
        kept = [item.payload for item in parsed.attachment_parts if item.filename == "big.bin"]
        assert kept == [filler] * len(kept) and len(kept) == raw.count(b"big.bin")
        assert AMP_BYTES in [item.payload for item in parsed.attachment_parts]


def test_rewrite_falls_back_to_the_whole_message_for_a_large_special_part(monkeypatch):
    package = content_info(ENVELOPED, tlv(0x04, bytes(range(256)) * 2_048))
    large = b64("application/pkcs7-mime; name=smime.p7m", package, "Content-Disposition: attachment")
    raw = HEAD + multi("mixed", AMP, large)
    parse = mime_module._parsed_message
    sizes: list[int] = []
    monkeypatch.setattr(mime_module, "_parsed_message", lambda data: sizes.append(len(data)) or parse(data))
    parsed = parse_eml_bytes(raw, source="large.eml")
    assert max(sizes) > len(package)
    assert [item.kind for item in parsed.security_parts] == ["encrypted"]
    assert {item.filename: item.payload for item in parsed.attachment_parts} == {
        "amp-message.amp.html": AMP_BYTES, "smime.p7m": package,
    }


def test_left_out_attachments_are_put_back_exactly():
    raw, stubbed = b"aaBIG1bbBIG2BIG2cc", b"aa..bb..cc"
    spans = [(2, 6), (8, 16)]
    stubs = _mime_security._Stubs(raw, stubbed, lambda: spans)
    assert stubs.restored(stubbed) is raw
    edited = _mime_security._rewritten(stubbed, [(0, 1, b"XYZ"), (4, 6, b""), (10, 10, b"!")], stubs)
    edited = _mime_security._rewritten(edited, [(3, 4, b"?")], stubs)
    assert stubs.restored(edited) == b"XYZ?BIG1BIG2BIG2cc!"
    with pytest.raises(_mime_security._Stubbed):
        _mime_security._rewritten(stubbed, [(1, 3, b"")], _mime_security._Stubs(raw, stubbed, lambda: spans))
    with pytest.raises(_mime_security._Stubbed):  # Not the spans the copy was made with.
        _mime_security._rewritten(stubbed, [(0, 1, b"")], _mime_security._Stubs(raw, stubbed, lambda: [(0, 12)]))
    # Out-of-range spans must raise _Stubbed rather than clipping silently (A2).
    with pytest.raises(_mime_security._Stubbed):
        _mime_security._Stubs(b"0123456789abcdefgh", b"0X23456789", lambda: [(1, 99)])._locate()


# Final delta regressions (F1-F9).


@pytest.mark.parametrize("entity", [
    b64("multipart/mixed", b"--x\r\n" + AMP + b"\r\n--x--"),
    part("multipart/mixed", (b"--x\r\n" + AMP + b"\r\n--x--").replace(b"\r\n", b"\r")),
    part('multipart/encrypted; protocol="application/foo"', b"UNSPLIT DATA"),
])
def test_unsplittable_special_multiparts_are_withheld_and_preserved(entity):
    found = Converted(entity)
    assert "DYNAMIC" not in found.body
    assert "UNSPLIT DATA" not in found.body
    assert "unreadable-part.txt" in found.files


def test_recovered_signed_part_keeps_signature_content_id_from_signature_image_stripping():
    sig = part("application/pgp-signature", PGP_SIGNATURE, CID)
    entity = epilogue("multipart/mixed", [SIGNATURE_IMAGE], [unreadable(pgp_signed(text(b"Signed"), sig))])
    found = Converted(entity)
    assert found.files == {"inline-1.asc": PGP_SIGNATURE}
    assert found.front.get("security") == [
        {"scheme": "openpgp", "kind": "signed", "scope": "part", "verification": "not_performed", "micalg": "pgp-sha512"}
    ]


def test_nested_unsplit_multipart_preserves_exact_body_bytes_without_trailing_delimiter_break():
    inner = b"--x\r\n" + AMP + b"\r\n--x--"
    found = Converted(multi("mixed", part("multipart/mixed", inner), FILE))
    assert found.files["unreadable-part.txt"] == inner


@pytest.mark.parametrize("count", [8, 9, 10, 15])
def test_many_clashing_siblings_preserve_trailing_attachments_and_amp(count):
    expected = Converted(FILE).files["a.bin"]
    found = Converted(with_boundary(multi("mixed", *[CLASHING] * count, FILE), b"cut"))
    assert found.files["a.bin"] == expected
    assert found.names.count("amp-message.amp.html") == count


def test_utf32_bom_openpgp_ciphertext_is_recognized_before_utf16():
    encoded = b64("text/plain; charset=utf-32", ARMOR.decode().encode("utf-32"))
    found = Converted(pgp_encrypted(PGP_CONTROL, encoded))
    assert "encrypted.asc" in found.files
    assert len(found.front["security"]) == 1
    assert found.front["security"][0]["kind"] == "encrypted"
    assert "BEGIN PGP MESSAGE" not in found.body


@pytest.mark.parametrize("entity", [
    multi("alternative", AMP, html(b"<hr>")),
    multi("alternative", text(ARMOR), html(b"<hr>")),
    text(ARMOR.replace(b"PGP MESSAGE", b"PGP\xc2\xad MESSAGE")),
])
def test_default_parse_agrees_with_converted_on_hr_and_soft_hyphen_armor(entity):
    found = Converted(entity)
    parsed = parse_eml_bytes(HEAD + entity, source="mail.eml")
    assert [item.front_matter() for item in parsed.security_parts] == found.front.get("security", [])
    fallback = parsed.amp_info.fallback if parsed.amp_info is not None else None
    assert fallback == found.front.get("amp", {}).get("fallback")


def test_secondary_role_detection_does_not_override_special_or_whole_amp_parts():
    amp_as_proto = Converted(unknown_signed(AMP_TYPE, text(b"Signed"), part(AMP_TYPE, PGP_SIGNATURE)))
    assert amp_as_proto.front.get("amp", {}).get("present") is True
    assert "signature.asc" not in amp_as_proto.files

    stray_control = Converted(multi("mixed", PGP_CONTROL, unreadable(AMP)))
    assert stray_control.front.get("amp", {}).get("present") is True
    assert stray_control.front["security"][0]["kind"] == "encrypted"


def test_complete_unknown_protocol_signed_layer_is_not_reopened_by_epilogue_part():
    proto = "application/x-custom-sig"
    pair = [part(proto, b"First"), part(proto, b"Signature")]
    clean = Converted(unknown_signed(proto, *pair))
    with_epilogue = Converted(epilogue(f'multipart/signed; protocol="{proto}"', pair, [PDF_PART]))
    assert not clean.front["security"][0].get("malformed")
    assert not with_epilogue.front["security"][0].get("malformed")


def test_recovered_omission_notices_name_ciphertext_and_respect_static_cover():
    recovered_pgp = Converted(epilogue("multipart/mixed", [text(b"Cover")], [unreadable(pgp_encrypted())]))
    assert "attachment-2.bin" in recovered_pgp.body
    assert "attachment-1.bin" not in recovered_pgp.body

    control_only = Converted(unreadable(PGP_CONTROL))
    assert "ciphertext" not in control_only.body.lower()

    recovered_amp = Converted(epilogue("multipart/mixed", [text(b"Cover")], [unreadable(AMP)]))
    assert recovered_amp.front["amp"]["fallback"] == "plain"
    assert "no static fallback" not in recovered_amp.body.lower()

