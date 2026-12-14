import base64

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.email_unsubscribe import unsubscribe_entry_reference
from app.email_unsubscribe_auth import verify_unsubscribe_authentication


URL = "https://newsletter.example/leave?id=synthetic"
REFERENCE = unsubscribe_entry_reference(URL)
UNSUBSCRIBE_HEADERS = [b"list-unsubscribe", b"list-unsubscribe-post"]
MESSAGE = (
    b"From: Newsletter <news@newsletter.example>\r\n"
    b"To: Inbox <inbox@example.com>\r\n"
    b"Message-ID: <fixture@newsletter.example>\r\n"
    + f"List-Unsubscribe: <{URL}>\r\n".encode()
    + b"List-Unsubscribe-Post: List-Unsubscribe=One-Click\r\n"
    b"\r\nFixture body.\r\n"
)


@pytest.fixture
def sign_original(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    signing_key = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    dns_key = b"v=DKIM1; p=" + base64.b64encode(public_key)
    real_verify = dkim.DKIM.verify

    def lookup(name, **kwargs):
        assert name == b"fixture._domainkey.newsletter.example."
        return dns_key

    monkeypatch.setattr(dkim.DKIM, "verify", lambda signer, idx: real_verify(signer, idx, dnsfunc=lookup))

    def sign(message, headers=UNSUBSCRIBE_HEADERS):
        return dkim.sign(
            message, b"fixture", b"newsletter.example", signing_key,
            include_headers=[b"from", *headers],
        )

    return sign


def test_one_valid_signature_covers_both_original_headers(sign_original):
    original = sign_original(MESSAGE, [b"list-unsubscribe"]) + sign_original(MESSAGE) + MESSAGE
    result = verify_unsubscribe_authentication(original, REFERENCE)
    assert result is not None and result.one_click_verified
    assert result.evidence_reference.startswith("dkim:")
    assert URL not in result.evidence_reference


@pytest.mark.parametrize("case", ["split_signatures", "changed_body", "replaced_url", "duplicate_header", "different_plan"])
def test_unverified_or_different_entries_do_not_enable_one_click(sign_original, case):
    message = MESSAGE
    reference = REFERENCE
    signature = sign_original(message)
    if case == "split_signatures":
        signature = b"".join(sign_original(message, [name]) for name in UNSUBSCRIBE_HEADERS)
    elif case == "changed_body":
        message = message.replace(b"Fixture body.", b"Changed body.")
    elif case == "replaced_url":
        message = message.replace(b"id=synthetic", b"id=changed")
        reference = unsubscribe_entry_reference(URL.replace("synthetic", "changed"))
    elif case == "duplicate_header":
        message = f"List-Unsubscribe: <{URL}>\r\n".encode() + message
    else:
        reference = unsubscribe_entry_reference("https://newsletter.example/other")
    assert verify_unsubscribe_authentication(signature + message, reference) is None


def test_exact_imap_read_supplies_authentication_only_for_the_planned_header(sign_original):
    from app.email_classifier_contracts import EmailProviderLocator
    from app.email_imap_readonly import (
        ImapReadonlyAdapter,
        ephemeral_unsubscribe_authentication,
        parse_rfc822_message,
    )
    from tests.test_email_imap_readonly import FakeImapSession

    signed = sign_original(MESSAGE) + MESSAGE
    session = FakeImapSession(
        headers=MESSAGE.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n",
        bodystructure=b'("TEXT" "PLAIN" ("CHARSET" "UTF-8") NIL NIL "7BIT" 15 1 NIL NIL NIL NIL)',
        section_payloads={"1": b"Fixture body.\r\n", "": signed},
    )
    provider = ImapReadonlyAdapter(session, account_id="inbox")
    locator = EmailProviderLocator(account_id="inbox", folder="INBOX", uidvalidity=42, uid=1)
    identity = parse_rfc822_message(
        signed, account_id="inbox", folder="INBOX", uidvalidity=42, uid=1,
    )["stableMessageIdentity"]

    for reference in ("", unsubscribe_entry_reference("https://newsletter.example/other")):
        ordinary = provider.fetch_message(locator, stable_message_identity=identity, unsubscribe_reference=reference)
        assert ephemeral_unsubscribe_authentication(ordinary) is None
    assert not any(call[-1].startswith("(BODY.PEEK[]") for call in session.calls if call[0] == "uid")

    original = provider.fetch_message(locator, stable_message_identity=identity, unsubscribe_reference=REFERENCE)
    evidence = ephemeral_unsubscribe_authentication(original)
    assert evidence is not None and evidence.one_click_verified
    full_reads = [call for call in session.calls if call[0] == "uid" and call[-1].startswith("(BODY.PEEK[]")]
    assert len(full_reads) == 1
    assert full_reads[0][1:3] == ("FETCH", b"1")
    assert session.calls[-2:] == [("select", "INBOX", True), ("response", "UIDVALIDITY")]
    assert "DKIM-Signature" not in repr(original)
