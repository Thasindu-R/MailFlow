from conftest import b64, make_message

from gmail_mcp.parsing import html_to_text, to_header, to_message


def test_prefers_plain_text():
    msg = make_message("m1", "Hi", "Ann <ann@x.com>", plain="Hello\r\n\r\n\r\n\r\nworld", html="<p>ignored</p>")
    parsed = to_message(msg, max_body_chars=1000)
    assert parsed.body_text == "Hello\n\nworld"
    assert parsed.body_source == "text/plain"
    assert parsed.sender.email == "ann@x.com" and parsed.sender.name == "Ann"
    assert parsed.is_unread and parsed.message_id_header == "<m1@mail.example.com>"


def test_html_only_converted_to_text():
    html = """<html><head><style>p{color:red}</style></head><body>
      <p>Dear user,</p><script>alert(1)</script><!-- hidden -->
      <ul><li>Pay by <b>Friday</b></li><li>Reply</li></ul>
      <a href="https://example.com/pay">Pay now</a></body></html>"""
    parsed = to_message(make_message("m2", "Due", "x@y.com", html=html), max_body_chars=1000)
    assert parsed.body_source == "text/html"
    assert "alert" not in parsed.body_text and "color" not in parsed.body_text and "hidden" not in parsed.body_text
    assert "- Pay by Friday" in parsed.body_text
    assert "Pay now (https://example.com/pay)" in parsed.body_text


def test_truncation():
    parsed = to_message(make_message("m3", "Long", "x@y.com", plain="a" * 5000), max_body_chars=1000)
    assert parsed.body_truncated and parsed.body_text.endswith("[... truncated]")


def test_charset_and_encoded_subject():
    msg = make_message("m4", "=?utf-8?B?Q2Fmw6kgbWVudQ==?=", "x@y.com")
    msg["payload"]["parts"] = [{
        "mimeType": "text/plain",
        "headers": [{"name": "Content-Type", "value": "text/plain; charset=iso-8859-1"}],
        "body": {"data": b64("Café crème", "iso-8859-1")},
    }]
    parsed = to_message(msg, max_body_chars=1000)
    assert parsed.subject == "Café menu"
    assert parsed.body_text == "Café crème"


def test_attachments_and_attachment_backed_body():
    msg = make_message("m5", "Files", "x@y.com")
    msg["payload"]["parts"] = [
        {"mimeType": "text/plain", "headers": [], "body": {"attachmentId": "big", "size": 9}},
        {"mimeType": "application/pdf", "filename": "report.pdf", "headers": [],
         "body": {"attachmentId": "pdf1", "size": 2048}},
    ]
    parsed = to_message(msg, max_body_chars=1000, fetch_attachment=lambda aid: b64("big body"))
    assert parsed.body_text == "big body"
    assert [(a.filename, a.size_bytes, a.attachment_id) for a in parsed.attachments] == [("report.pdf", 2048, "pdf1")]


def test_header_only():
    h = to_header(make_message("m6", "S", "x@y.com", labels=["INBOX"]))
    assert not h.is_unread
    assert h.internal_date == "2025-12-15T09:13:20+00:00"


def test_html_to_text_handles_br():
    assert html_to_text("line1<br>line2") == "line1\nline2"
