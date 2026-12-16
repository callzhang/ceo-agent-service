"""Authenticate the exact one-click URL on the original message."""

from email import message_from_bytes, policy
from hashlib import sha256

import dkim
from dkim.util import InvalidTagValueList, parse_tag_value

from app.email_unsubscribe import UnsubscribeAuthenticationEvidence, extract_unsubscribe_entries


_ONE_CLICK_HEADERS = {b"list-unsubscribe", b"list-unsubscribe-post"}


def matches_one_click_entry(header: str, post: str, reference: str) -> bool:
    return (
        "".join(post.casefold().split()) == "list-unsubscribe=one-click"
        and any(entry.scheme == "https" and entry.reference == reference
                for entry in extract_unsubscribe_entries(list_unsubscribe=header))
    )


def verify_unsubscribe_authentication(raw: bytes, reference: str) -> UnsubscribeAuthenticationEvidence | None:
    message = message_from_bytes(raw, policy=policy.default)
    headers = message.get_all("List-Unsubscribe", [])
    posts = message.get_all("List-Unsubscribe-Post", [])
    if len(headers) != 1 or len(posts) != 1 or not matches_one_click_entry(str(headers[0]), str(posts[0]), reference):
        return None
    try:
        verifier = dkim.DKIM(raw, timeout=3)
    except dkim.DKIMException:
        return None
    signatures = [value for name, value in verifier.headers if name.lower() == b"dkim-signature"]
    for index, signature in enumerate(signatures):
        try:
            fields = parse_tag_value(signature)
            names = {name.strip().lower() for name in fields.get(b"h", b"").split(b":")}
            if _ONE_CLICK_HEADERS <= names and verifier.verify(idx=index):
                return UnsubscribeAuthenticationEvidence(True, True, "dkim:" + sha256(signature).hexdigest())
        except (dkim.DKIMException, InvalidTagValueList):
            continue
    return None
