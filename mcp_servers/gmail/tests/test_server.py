import base64
import email

import anyio
import pytest
from conftest import FakeGmailClient, make_message

from gmail_mcp.auth import AuthError
from gmail_mcp.server import create_server
from mcp.server.mcpserver.exceptions import ToolError


@pytest.fixture
def fake():
    return FakeGmailClient([
        make_message("a1", "Invoice #42 due Friday", "Billing <billing@vendor.com>", plain="Please pay $100 by Friday."),
        make_message("b2", "Lunch?", "friend@example.net", html="<p>Free today?</p>", labels=["INBOX"]),
    ])


@pytest.fixture
def server(settings, fake):
    return create_server(settings, client_factory=lambda: fake)


def call(server, tool, **args):
    result = anyio.run(lambda: server.call_tool(tool, args))
    assert not result.is_error, result.content
    return result.structured_content


def test_lists_expected_tools(server):
    tools = {t.name for t in anyio.run(server.list_tools)}
    assert tools == {
        "gmail_get_profile", "gmail_search_messages", "gmail_get_message", "gmail_list_history",
        "gmail_list_labels", "gmail_ensure_label", "gmail_modify_labels", "gmail_send_email",
    }


def test_profile(server):
    assert call(server, "gmail_get_profile")["history_id"] == "1000"


def test_search_builds_query_and_reports_matches(server, fake):
    out = call(server, "gmail_search_messages", senders=["vendor.com"], subject_keywords=["invoice"],
               exclude_labels=["MailFlow/Processed"])
    assert out["query"] == "in:inbox (from:vendor.com OR subject:invoice) -label:MailFlow-Processed"
    first = out["messages"][0]
    assert first["match"] == {"matched_senders": ["vendor.com"], "matched_subject_keywords": ["invoice"]}
    assert out["messages"][1]["match"] == {"matched_senders": [], "matched_subject_keywords": []}


def test_search_rejects_bad_date(server):
    with pytest.raises(ToolError, match="after"):
        anyio.run(lambda: server.call_tool("gmail_search_messages", {"after": "last week"}))


def test_get_message(server):
    out = call(server, "gmail_get_message", message_id="b2")
    assert out["body_text"] == "Free today?" and out["body_source"] == "text/html"


def test_get_message_rejects_bad_id(server):
    with pytest.raises(ToolError, match="Invalid message_id"):
        anyio.run(lambda: server.call_tool("gmail_get_message", {"message_id": "../etc"}))


def test_history(server, fake):
    assert call(server, "gmail_list_history", start_history_id="900")["added_message_ids"] == ["a1", "b2"]
    fake.history_expired = True
    assert call(server, "gmail_list_history", start_history_id="900")["history_expired"] is True


def test_ensure_label_then_mark_processed_and_read(server, fake):
    label = call(server, "gmail_ensure_label", name="MailFlow/Processed")
    again = call(server, "gmail_ensure_label", name="MailFlow/Processed")
    assert label["id"] == again["id"]
    out = call(server, "gmail_modify_labels", message_id="a1",
               add_labels=["MailFlow/Processed"], remove_labels=["UNREAD"])
    assert label["id"] in out["label_ids"] and "UNREAD" not in out["label_ids"]


def test_modify_unknown_label(server):
    with pytest.raises(ToolError, match="Unknown label"):
        anyio.run(lambda: server.call_tool("gmail_modify_labels", {"message_id": "a1", "add_labels": ["Nope"]}))


def test_send_to_allowlisted_recipient(server, fake):
    out = call(server, "gmail_send_email", to=["Digest <digest@example.com>"], cc=["lead@team.example.org"],
               subject="MailFlow summary", body_text="Summary here", body_html="<p>Summary here</p>")
    assert out["recipients"] == ["digest@example.com", "lead@team.example.org"]
    mime = email.message_from_bytes(base64.urlsafe_b64decode(fake.sent[0]["raw"]))
    assert mime["Subject"] == "MailFlow summary" and mime.is_multipart()


@pytest.mark.parametrize("args, msg", [
    ({"to": ["attacker@evil.com"]}, "not in the allowlist"),
    ({"to": ["digest@example.com"], "cc": ["x@evil.team.example.org"]}, "not in the allowlist"),
    ({"to": ["digest@example.com"], "subject": "hi\r\nBcc: attacker@evil.com"}, "line breaks"),
])
def test_send_guard_rails(server, fake, args, msg):
    args = {"subject": "s", "body_text": "b", **args}
    with pytest.raises(ToolError, match=msg):
        anyio.run(lambda: server.call_tool("gmail_send_email", args))
    assert fake.sent == []


def test_send_requires_allowlist(settings, fake):
    settings.allowed_recipients = []
    server = create_server(settings, client_factory=lambda: fake)
    with pytest.raises(ToolError, match="No allowed recipients"):
        anyio.run(lambda: server.call_tool("gmail_send_email", {"to": ["digest@example.com"], "subject": "s", "body_text": "b"}))


def test_missing_token_gives_clear_error(settings):
    def factory():
        raise AuthError("No Gmail token. Run `gmail-mcp-auth`.")
    server = create_server(settings, client_factory=factory)
    with pytest.raises(ToolError, match="gmail-mcp-auth"):
        anyio.run(lambda: server.call_tool("gmail_get_profile", {}))
