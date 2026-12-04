from html import unescape
from urllib.parse import ParseResult, parse_qs, unquote, urlparse


AFLOW_HOST = "aflow.dingtalk.com"
URL_TRAILING_CHARS = "\"'`>,.。；;，"


def extract_oa_url(text: str) -> str:
    for candidate in _urlish_candidates(text):
        nested = _nested_aflow_url(candidate)
        if nested:
            return nested
        direct = _aflow_url(candidate)
        if direct:
            return direct
        decoded = unquote(candidate)
        nested = _nested_aflow_url(decoded)
        if nested:
            return nested
        direct = _aflow_url(decoded)
        if direct:
            return direct
    return ""


def resolve_oa_url(
    *, stored_url: str = "", trigger_text: str = "", trigger_message_json: str = ""
) -> str:
    """Return the most actionable OA link available for an approval record.

    The scanner stores a shortened ``/detail`` URL, while DingTalk's original
    notification often contains the full mobile approval URL needed to open
    the approval in the DingTalk client.  Prefer the original trigger text,
    then its serialized payload, and only then the stored projection.
    """
    for source in (trigger_text, trigger_message_json, stored_url):
        url = extract_oa_url(source)
        if url:
            return url
    return str(stored_url or "").strip()


def oa_detail_open_url(oa_url: str) -> str:
    """Open scanner links in the approval viewer instead of the redirector."""
    parsed = urlparse(oa_url)
    if parsed.path == "/detail" and parse_qs(parsed.query).get("procInstId"):
        return parsed._replace(
            path="/dingtalk/pc/query/pchomepage.htm", fragment="/approval"
        ).geturl()
    return oa_url


def _urlish_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    text = unescape(text).replace("\\/", "/").replace("\\u0026", "&")
    for separator in ('"', "'", " ", "\n", "\t", "\r", "<", ">"):
        text = text.replace(separator, "\n")
    for raw in text.splitlines():
        candidate = raw.strip().strip("()[]{}")
        if candidate:
            candidates.append(candidate)
    return candidates


def _parse_link_candidate(value: str) -> ParseResult | None:
    # Chat tokens can resemble links without containing a valid URL authority.
    try:
        return urlparse(value)
    except ValueError:
        return None


def _aflow_url(value: str) -> str:
    marker = f"https://{AFLOW_HOST}"
    start = value.find(marker)
    if start < 0:
        return ""
    url = value[start:]
    for delimiter in ("&quot;", "\\u0026quot;", "}", "]", ")"):
        position = url.find(delimiter)
        if position >= 0:
            url = url[:position]
    url = url.rstrip(URL_TRAILING_CHARS)
    parsed = _parse_link_candidate(url)
    if parsed is None or parsed.netloc != AFLOW_HOST:
        return ""
    return url


def _nested_aflow_url(value: str) -> str:
    parsed = _parse_link_candidate(value)
    if parsed is None:
        return ""
    query = parse_qs(parsed.query)
    for values in query.values():
        for item in values:
            direct = _aflow_url(unquote(item))
            if direct:
                return direct
    return ""
