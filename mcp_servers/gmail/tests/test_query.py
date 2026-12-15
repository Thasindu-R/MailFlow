import pytest

from gmail_mcp.models import EmailAddress
from gmail_mcp.query import SearchCriteria, build_query, keyword_matches, match_info, sender_matches


def test_any_mode_ors_senders_and_keywords():
    q = build_query(SearchCriteria(senders=["boss@corp.com"], subject_keywords=["invoice", "action required"]))
    assert q == 'in:inbox (from:boss@corp.com OR subject:invoice OR subject:"action required")'


def test_all_mode_ands_groups():
    q = build_query(SearchCriteria(senders=["a@x.com", "b@y.com"], subject_keywords=["urgent"], match_mode="all"))
    assert q == "in:inbox (from:a@x.com OR from:b@y.com) subject:urgent"


def test_extra_filters_and_labels():
    q = build_query(SearchCriteria(
        after="2026-12-01", newer_than="2d", exclude_labels=["MailFlow/Processed"],
        unread_only=True, in_inbox=False,
    ))
    assert q == "after:2026/12/01 newer_than:2d -label:MailFlow-Processed is:unread"


def test_quotes_cannot_break_out_of_terms():
    q = build_query(SearchCriteria(subject_keywords=['foo" OR from:evil']))
    assert q.count('"') == 2


@pytest.mark.parametrize("bad", [{"after": "yesterday"}, {"newer_than": "2 weeks"}, {"match_mode": "some"}])
def test_invalid_values_rejected(bad):
    with pytest.raises(ValueError):
        build_query(SearchCriteria(**bad))


@pytest.mark.parametrize(("pattern", "expected"), [
    ("alerts@bank.com", True), ("ALERTS@BANK.COM", True), ("other@bank.com", False),
    ("bank.com", True), ("@bank.com", True), ("ank.com", False), ("Bank Alerts", True),
])
def test_sender_matches(pattern, expected):
    sender = EmailAddress(name="Bank Alerts", email="alerts@mail.bank.com" if pattern == "bank.com" else "alerts@bank.com")
    assert sender_matches(pattern, sender) is expected


def test_keyword_matches_whole_words():
    assert keyword_matches("invoice", "Your INVOICE #42")
    assert not keyword_matches("voice", "Your invoice #42")
    assert keyword_matches("action required", "[Action Required] renew")


def test_match_info():
    info = match_info(SearchCriteria(senders=["x.com"], subject_keywords=["urgent", "invoice"]),
                      "Urgent: pay", EmailAddress(email="a@x.com"))
    assert info.matched_senders == ["x.com"] and info.matched_subject_keywords == ["urgent"]
