import base64

import pytest

from gmail_mcp.client import GmailClient, HistoryExpiredError
from gmail_mcp.config import Settings


def b64(text: str, charset: str = "utf-8") -> str:
    return base64.urlsafe_b64encode(text.encode(charset)).decode().rstrip("=")


def make_message(
    mid: str,
    subject: str,
    sender: str,
    *,
    plain: str | None = None,
    html: str | None = None,
    labels=("INBOX", "UNREAD"),
) -> dict:
    parts = []
    if plain is not None:
        parts.append({"mimeType": "text/plain", "headers": [
            {"name": "Content-Type", "value": 'text/plain; charset="utf-8"'}], "body": {"data": b64(plain)}})
    if html is not None:
        parts.append({"mimeType": "text/html", "headers": [], "body": {"data": b64(html)}})
    return {
        "id": mid,
        "threadId": "t" + mid,
        "labelIds": list(labels),
        "snippet": (plain or "")[:50],
        "internalDate": "1765790000000",
        "sizeEstimate": 1234,
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [
                {"name": "From", "value": sender},
                {"name": "To", "value": "me@example.com"},
                {"name": "Subject", "value": subject},
                {"name": "Date", "value": "Mon, 15 Dec 2026 09:00:00 +0000"},
                {"name": "Message-ID", "value": f"<{mid}@mail.example.com>"},
            ],
            "parts": parts,
        },
    }


class FakeGmailClient(GmailClient):
    """In-memory stand-in for GmailClient used by server tool tests."""

    def __init__(self, messages: list[dict]):
        self.messages = {m["id"]: m for m in messages}
        self.labels = [{"id": "INBOX", "name": "INBOX", "type": "system"},
                       {"id": "UNREAD", "name": "UNREAD", "type": "system"}]
        self._label_cache = None
        self.sent: list[dict] = []
        self.queries: list[str] = []
        self.history_expired = False

    def get_profile(self):
        return {"emailAddress": "me@example.com", "messagesTotal": len(self.messages),
                "threadsTotal": len(self.messages), "historyId": "1000"}

    def list_message_ids(self, query, max_results, page_token):
        self.queries.append(query)
        ids = [{"id": m} for m in list(self.messages)[:max_results]]
        return {"messages": ids, "resultSizeEstimate": len(ids)}

    def get_message_metadata(self, message_id):
        return self.messages[message_id]

    def get_message_full(self, message_id):
        return self.messages[message_id]

    def list_history(self, start_history_id, label_id, max_pages):
        if self.history_expired:
            raise HistoryExpiredError("expired")
        return {"added": list(self.messages), "history_id": "1050", "complete": True}

    def list_labels(self):
        self._label_cache = {l["name"].lower(): l["id"] for l in self.labels}
        return self.labels

    def ensure_label(self, name):
        if found := self.resolve_label_id(name):
            return {"id": found, "name": name, "type": "user"}, False
        label = {"id": f"Label_{len(self.labels)}", "name": name, "type": "user"}
        self.labels.append(label)
        self._label_cache = None
        return label, True

    def modify_labels(self, message_id, add_ids, remove_ids):
        msg = self.messages[message_id]
        msg["labelIds"] = [l for l in msg["labelIds"] if l not in remove_ids] + [
            l for l in add_ids if l not in msg["labelIds"]]
        return {"id": message_id, "labelIds": msg["labelIds"]}

    def send_raw(self, raw, thread_id=None):
        self.sent.append({"raw": raw})
        return {"id": "sent1", "threadId": "tsent1", "labelIds": ["SENT"]}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        token_file=tmp_path / "token.json",
        credentials_file=tmp_path / "credentials.json",
        allowed_recipients=["digest@example.com", "@team.example.org"],
        retry_base_delay=0,
    )
