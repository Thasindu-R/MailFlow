"""Turn Gmail API message resources (format=full or metadata) into readable models."""

from __future__ import annotations

import base64
import email.message
import re
from collections.abc import Callable
from datetime import datetime, timezone
from email.header import decode_header, make_header
from email.utils import getaddresses

from bs4 import BeautifulSoup, Comment

from .models import Attachment, EmailAddress, EmailHeader, EmailMessage

# Fetches the base64url data of an attachment-backed body part (large text parts are stored that way).
AttachmentFetcher = Callable[[str], str]

_BLOCK_TAGS = {
    "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
    "table", "ul", "ol", "blockquote", "pre", "hr", "section", "article", "header", "footer",
}


def decode_b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def decode_header_value(value: str) -> str:
    try:
        return str(make_header(decode_header(value)))
    except Exception:  # malformed encoded-words: keep the raw text
        return value


def header_map(headers: list[dict] | None) -> dict[str, str]:
    """Case-insensitive header lookup; first occurrence wins."""
    result: dict[str, str] = {}
    for h in headers or []:
        result.setdefault(h.get("name", "").lower(), decode_header_value(h.get("value", "")))
    return result


def parse_addresses(value: str | None) -> list[EmailAddress]:
    if not value:
        return []
    return [EmailAddress(name=name, email=addr) for name, addr in getaddresses([value]) if addr]


def _charset(part: dict) -> str:
    msg = email.message.Message()
    for h in part.get("headers") or []:
        if h.get("name", "").lower() == "content-type":
            msg["Content-Type"] = h.get("value", "")
    return msg.get_content_charset() or "utf-8"


def _decode_text(raw: bytes, charset: str) -> str:
    try:
        return raw.decode(charset, errors="replace")
    except LookupError:  # unknown charset name
        return raw.decode("utf-8", errors="replace")


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "head", "title", "meta", "noscript", "svg"]):
        tag.decompose()
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        c.extract()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(" ", strip=True)
        if href.startswith(("http://", "https://")) and text and href not in text:
            a.replace_with(f"{text} ({href})")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    for li in soup.find_all("li"):
        li.insert(0, "- ")
    return normalize_text(soup.get_text())


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _walk(part: dict):
    yield part
    for child in part.get("parts") or []:
        yield from _walk(child)


def _part_text(part: dict, fetch_attachment: AttachmentFetcher | None) -> str | None:
    body = part.get("body") or {}
    data = body.get("data")
    if not data and body.get("attachmentId") and fetch_attachment:
        data = fetch_attachment(body["attachmentId"])
    if not data:
        return None
    return _decode_text(decode_b64url(data), _charset(part))


def _is_attachment(part: dict) -> bool:
    if part.get("filename"):
        return True
    disposition = header_map(part.get("headers")).get("content-disposition", "")
    return disposition.lower().startswith("attachment")


def _internal_date(msg: dict) -> str | None:
    ms = msg.get("internalDate")
    if not ms:
        return None
    return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat()


def to_header(msg: dict) -> EmailHeader:
    headers = header_map((msg.get("payload") or {}).get("headers"))
    senders = parse_addresses(headers.get("from"))
    label_ids = msg.get("labelIds") or []
    return EmailHeader(
        id=msg["id"],
        thread_id=msg.get("threadId", ""),
        subject=headers.get("subject", ""),
        sender=senders[0] if senders else None,
        date=headers.get("date"),
        internal_date=_internal_date(msg),
        snippet=decode_header_value(msg.get("snippet", "")),
        label_ids=label_ids,
        is_unread="UNREAD" in label_ids,
    )


def to_message(
    msg: dict,
    *,
    max_body_chars: int,
    include_html: bool = False,
    fetch_attachment: AttachmentFetcher | None = None,
) -> EmailMessage:
    """Parse a format=full message. Prefers text/plain; falls back to HTML converted to text."""
    base = to_header(msg)
    payload = msg.get("payload") or {}
    headers = header_map(payload.get("headers"))

    plain: list[str] = []
    html: list[str] = []
    attachments: list[Attachment] = []
    for part in _walk(payload):
        mime = (part.get("mimeType") or "").lower()
        if mime.startswith("multipart/"):
            continue
        body = part.get("body") or {}
        if _is_attachment(part):
            attachments.append(
                Attachment(
                    filename=part.get("filename") or "(unnamed)",
                    mime_type=mime,
                    size_bytes=body.get("size", 0),
                    attachment_id=body.get("attachmentId"),
                )
            )
        elif mime == "text/plain":
            if (text := _part_text(part, fetch_attachment)) is not None:
                plain.append(text)
        elif mime == "text/html":
            if (text := _part_text(part, fetch_attachment)) is not None:
                html.append(text)

    plain_text = normalize_text("\n\n".join(plain))
    raw_html = "\n".join(html)
    if plain_text:
        body_text, source = plain_text, "text/plain"
    elif raw_html.strip():
        body_text, source = html_to_text(raw_html), "text/html"
    else:
        body_text, source = "", "none"

    truncated = len(body_text) > max_body_chars
    if truncated:
        body_text = body_text[:max_body_chars].rstrip() + "\n[... truncated]"

    return EmailMessage(
        **base.model_dump(),
        to=parse_addresses(headers.get("to")),
        cc=parse_addresses(headers.get("cc")),
        reply_to=parse_addresses(headers.get("reply-to")),
        message_id_header=headers.get("message-id"),
        body_text=body_text,
        body_source=source,
        body_truncated=truncated,
        body_html=raw_html[: max_body_chars * 5] if include_html and raw_html else None,
        attachments=attachments,
        size_estimate=msg.get("sizeEstimate", 0),
    )
