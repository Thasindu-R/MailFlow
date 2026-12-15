"""In-memory fakes for the Gmail MCP server and the LLM analyzer."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from mailflow.gmail import GmailToolError
from mailflow.models import ActionItem, Deadline, EmailAnalysis


def message(mid: str, subject: str, sender: str, body: str = "Body text", name: str = "") -> dict[str, Any]:
    return {
        "id": mid, "thread_id": "t" + mid, "subject": subject,
        "sender": {"name": name, "email": sender},
        "internal_date": f"2026-12-15T0{len(mid) % 10}:00:00+00:00",
        "label_ids": ["INBOX", "UNREAD"], "body_text": body,
    }


class FakeGmail:
    def __init__(self, messages: list[dict[str, Any]], own: str = "me@example.com"):
        self.messages = {m["id"]: m for m in messages}
        self.own = own
        self.sent: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self.history_id = 100
        self.new_since: dict[int, list[str]] = {}
        self.fail: dict[str, Exception] = {}  # tool name -> exception to raise once
        self.fail_always: dict[str, Exception] = {}

    def add(self, msg: dict[str, Any]) -> None:
        self.messages[msg["id"]] = msg
        self.history_id += 1

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        args = arguments or {}
        self.calls.append(tool)
        if tool in self.fail_always:
            raise self.fail_always[tool]
        if tool in self.fail:
            raise self.fail.pop(tool)
        return getattr(self, tool)(**args)

    def gmail_get_profile(self):
        return {"email_address": self.own, "messages_total": len(self.messages), "threads_total": 1,
                "history_id": str(self.history_id)}

    def gmail_list_history(self, start_history_id, **_):
        start = int(start_history_id)
        added = [] if start >= self.history_id else ["x"]
        return {"start_history_id": start_history_id, "latest_history_id": str(self.history_id),
                "added_message_ids": added, "history_expired": False}

    def gmail_ensure_label(self, name):
        return {"id": "Label_1", "name": name, "type": "user"}

    def gmail_search_messages(self, senders=(), subject_keywords=(), exclude_labels=(), extra_query=None, **_):
        out = []
        for m in self.messages.values():
            if any(l in m["label_ids"] for l in exclude_labels):
                continue
            ms = [s for s in senders if s.lstrip("@") in m["sender"]["email"]]
            mk = [k for k in subject_keywords if k.lower() in m["subject"].lower()]
            if (senders or subject_keywords) and not (ms or mk):
                # Gmail is lenient: return a loose hit whose local match is empty for "loose" subjects.
                if "loose" not in m["subject"]:
                    continue
            hdr = {k: v for k, v in m.items() if k != "body_text"}
            out.append({**hdr, "match": {"matched_senders": ms, "matched_subject_keywords": mk}})
        return {"query": "fake", "messages": out, "next_page_token": None, "result_size_estimate": len(out)}

    def gmail_get_message(self, message_id, **_):
        m = self.messages[message_id]
        return {**m, "to": [{"name": "", "email": self.own}], "attachments": [], "body_truncated": False,
                "date": "Mon, 15 Dec 2026 09:00:00 +0000"}

    def gmail_send_email(self, to, subject, body_text, body_html=None, cc=()):
        self.sent.append({"to": to, "subject": subject, "text": body_text, "html": body_html})
        return {"id": f"sent{len(self.sent)}", "thread_id": "ts", "label_ids": ["SENT"], "recipients": to}

    def gmail_modify_labels(self, message_id, add_labels=(), remove_labels=()):
        m = self.messages[message_id]
        m["label_ids"] = [l for l in m["label_ids"] if l not in remove_labels] + list(add_labels)
        return {"id": message_id, "label_ids": m["label_ids"]}

    def factory(self):
        @asynccontextmanager
        async def cm():
            yield self
        return cm


class FakeAnalyzer:
    def __init__(self):
        self.calls: list[str] = []
        self.fail_ids: dict[str, Exception] = {}

    async def analyze(self, email, *, rules, priority_hint, max_body_chars):
        self.calls.append(email["id"])
        if email["id"] in self.fail_ids:
            raise self.fail_ids[email["id"]]
        return EmailAnalysis(
            summary=f"Summary of {email['subject']}",
            priority="medium" if not priority_hint else priority_hint,
            priority_reason="test",
            category="test",
            key_points=["<b>point</b>"],
            deadlines=[Deadline(description="pay", due="2026-12-19")],
            action_items=[ActionItem(task="Pay invoice", owner="me", due="2026-12-19")],
            requires_response=False,
            security_flags=[],
        )


AUTH_ERROR = GmailToolError("gmail_get_message: No Gmail token. Run `gmail-mcp-auth` once.")
