"""Data models returned by the MCP tools (serialised as structured tool output)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class EmailAddress(BaseModel):
    name: str = ""
    email: str


class Attachment(BaseModel):
    filename: str
    mime_type: str
    size_bytes: int
    attachment_id: str | None = None


class MatchInfo(BaseModel):
    """Which filter criteria a message satisfied, checked locally against its headers.

    Gmail search is word-based and lenient, so this lets the agent confirm a match.
    """

    matched_senders: list[str] = Field(default_factory=list)
    matched_subject_keywords: list[str] = Field(default_factory=list)


class EmailHeader(BaseModel):
    """Lightweight view of a message, for search results."""

    id: str
    thread_id: str
    subject: str = ""
    sender: EmailAddress | None = None
    date: str | None = Field(None, description="Date header as sent")
    internal_date: str | None = Field(None, description="When Gmail received it, ISO 8601 UTC")
    snippet: str = ""
    label_ids: list[str] = Field(default_factory=list)
    is_unread: bool = False
    match: MatchInfo | None = None


class EmailMessage(EmailHeader):
    """A full message with readable body text."""

    to: list[EmailAddress] = Field(default_factory=list)
    cc: list[EmailAddress] = Field(default_factory=list)
    reply_to: list[EmailAddress] = Field(default_factory=list)
    message_id_header: str | None = Field(None, description="RFC 5322 Message-ID")
    body_text: str = Field("", description="Readable text; HTML converted to text if no plain part")
    body_source: Literal["text/plain", "text/html", "none"] = "none"
    body_truncated: bool = False
    body_html: str | None = Field(None, description="Raw HTML body, only when include_html=true")
    attachments: list[Attachment] = Field(default_factory=list)
    size_estimate: int = 0


class SearchResult(BaseModel):
    query: str = Field(description="The Gmail search query that was run")
    messages: list[EmailHeader]
    next_page_token: str | None = None
    result_size_estimate: int = 0


class Profile(BaseModel):
    email_address: str
    messages_total: int
    threads_total: int
    history_id: str = Field(description="Current mailbox history id; baseline for gmail_list_history")


class HistoryResult(BaseModel):
    start_history_id: str
    latest_history_id: str
    added_message_ids: list[str]
    history_expired: bool = Field(
        False,
        description="True if start_history_id is too old; fall back to gmail_search_messages "
        "and take a new baseline from gmail_get_profile",
    )


class Label(BaseModel):
    id: str
    name: str
    type: str = "user"


class ModifyResult(BaseModel):
    id: str
    label_ids: list[str]


class SendResult(BaseModel):
    id: str
    thread_id: str
    label_ids: list[str] = Field(default_factory=list)
    recipients: list[str]
