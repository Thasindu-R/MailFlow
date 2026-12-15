import asyncio

import pytest
from fakes import AUTH_ERROR, FakeAnalyzer, FakeGmail, message

from mailflow.config import AppConfig
from mailflow.gmail import GmailToolError
from mailflow.runner import run_once
from mailflow.store import Store


@pytest.fixture
def cfg(tmp_path):
    return AppConfig.model_validate({
        "destination_email": "digest@example.com",
        "database_path": str(tmp_path / "db.sqlite"),
        "log_dir": str(tmp_path / "logs"),
        "max_attempts": 2,
        "rules": [
            {"name": "billing", "senders": ["vendor.com"], "subject_keywords": ["invoice"]},
            {"name": "boss", "senders": ["boss@corp.com"], "subject_keywords": ["urgent"],
             "match_mode": "all", "priority_hint": "high"},
        ],
    })


@pytest.fixture
def store(cfg):
    s = Store(cfg.database_path)
    yield s
    s.close()


@pytest.fixture
def gmail():
    return FakeGmail([
        message("a1", "Invoice #42", "billing@vendor.com"),
        message("b2", "URGENT: budget", "boss@corp.com"),
        message("c3", "Lunch? loose", "friend@example.net"),   # loose Gmail hit, no real match
        message("d4", "Hello", "boss@corp.com"),                # 'all' rule: sender only -> no match
        message("e5", "Invoice copy", "me@example.com"),        # own message -> ignored
    ])


def run(cfg, store, gmail, analyzer):
    return asyncio.run(run_once(cfg, store, gmail_factory=gmail.factory(), analyzer=analyzer))


def test_processes_matching_emails_once(cfg, store, gmail):
    analyzer = FakeAnalyzer()
    result = run(cfg, store, gmail, analyzer)
    assert (result.status, result.discovered, result.processed, result.failed) == ("success", 2, 2, 0)
    assert sorted(analyzer.calls) == ["a1", "b2"]
    subjects = sorted(s["subject"] for s in gmail.sent)
    assert subjects == ["[MailFlow] [HIGH] URGENT: budget", "[MailFlow] [MEDIUM] Invoice #42"]
    assert all(s["to"] == ["digest@example.com"] for s in gmail.sent)
    assert "MailFlow/Processed" in gmail.messages["a1"]["label_ids"]
    assert store.get("b2").matched_rules == ["boss"] and store.get("b2").analysis.priority == "high"
    assert store.counts() == {"done": 2}

    # Second run: Gmail history shows nothing new, so nothing is searched or sent again.
    result2 = run(cfg, store, gmail, analyzer)
    assert (result2.status, result2.processed) == ("success", 0)
    assert len(gmail.sent) == 2 and "gmail_search_messages" not in gmail.calls[-3:]

    # New mail arrives: only the new email is processed.
    gmail.add(message("f6", "Invoice #43", "billing@vendor.com"))
    result3 = run(cfg, store, gmail, analyzer)
    assert result3.processed == 1 and len(gmail.sent) == 3


def test_html_is_escaped(cfg, store, gmail):
    run(cfg, store, gmail, FakeAnalyzer())
    html = gmail.sent[0]["html"]
    assert "&lt;b&gt;point&lt;/b&gt;" in html and "<b>point</b>" not in html


def test_failed_analysis_retries_then_gives_up(cfg, store, gmail):
    analyzer = FakeAnalyzer()
    analyzer.fail_ids["a1"] = RuntimeError("model overloaded")
    r1 = run(cfg, store, gmail, analyzer)
    assert (r1.status, r1.processed, r1.failed) == ("partial", 1, 1)
    assert store.get("a1").status == "failed:pending"

    r2 = run(cfg, store, gmail, analyzer)  # resumed, fails again -> max_attempts=2 reached
    assert analyzer.calls.count("a1") == 2 and store.get("a1").status == "dead:pending"

    r3 = run(cfg, store, gmail, analyzer)  # given up: not attempted again
    assert analyzer.calls.count("a1") == 2 and r3.failed == 0

    assert store.reset("a1") == 1
    del analyzer.fail_ids["a1"]
    gmail.add(message("zz", "noise", "x@y.z"))  # force a new search
    r4 = run(cfg, store, gmail, analyzer)
    assert r4.processed == 1 and store.get("a1").status == "done"


def test_label_failure_after_send_never_resends(cfg, store, gmail):
    gmail.fail["gmail_modify_labels"] = GmailToolError("gmail_modify_labels: Gmail API error 500")
    analyzer = FakeAnalyzer()
    r1 = run(cfg, store, gmail, analyzer)
    assert r1.failed == 1 and len(gmail.sent) == 2
    stuck = [mid for mid in ("a1", "b2") if store.get(mid).status == "failed:delivered"]
    assert len(stuck) == 1

    r2 = run(cfg, store, gmail, analyzer)
    assert r2.processed == 1 and len(gmail.sent) == 2      # labelled only, no second summary
    assert analyzer.calls.count(stuck[0]) == 1              # and not re-analyzed
    assert store.get(stuck[0]).status == "done"


def test_send_failure_reuses_analysis(cfg, store, gmail):
    gmail.fail["gmail_send_email"] = GmailToolError("gmail_send_email: network error")
    analyzer = FakeAnalyzer()
    run(cfg, store, gmail, analyzer)
    failed = [mid for mid in ("a1", "b2") if store.get(mid).status == "failed:analyzed"]
    assert len(failed) == 1
    run(cfg, store, gmail, analyzer)
    assert analyzer.calls.count(failed[0]) == 1 and store.get(failed[0]).status == "done"


def test_digest_mode_sends_one_email(cfg, store, gmail):
    cfg.delivery_mode = "digest"
    result = run(cfg, store, gmail, FakeAnalyzer())
    assert result.processed == 2 and len(gmail.sent) == 1
    sent = gmail.sent[0]
    assert sent["subject"] == "[MailFlow] Digest: 2 emails (1 need attention)"
    assert sent["text"].index("URGENT: budget") < sent["text"].index("Invoice #42")  # high first
    assert store.counts() == {"done": 2}


def test_fatal_error_aborts_run_without_penalizing_emails(cfg, store, gmail):
    gmail.fail_always["gmail_get_message"] = AUTH_ERROR
    result = run(cfg, store, gmail, FakeAnalyzer())
    assert result.status == "failed" and "gmail-mcp-auth" in result.error
    assert all(store.get(m).attempts == 0 for m in ("a1", "b2"))
    assert store.runs(1)[0]["status"] == "failed"
    assert any(e["level"] == "ERROR" for e in store.events(result.run_id))


def test_missing_claude_credentials_abort_run(cfg, store, gmail):
    analyzer = FakeAnalyzer()
    err = TypeError('"Could not resolve authentication method. Expected one of api_key, auth_token"')
    analyzer.fail_ids = {"a1": err, "b2": err}
    result = run(cfg, store, gmail, analyzer)
    assert result.status == "failed" and len(analyzer.calls) == 1
    assert store.get("a1").attempts == 0 and store.get("b2").attempts == 0


def test_lease_blocks_concurrent_runs(cfg, store, gmail):
    assert store.acquire_lease("other-host:1", ttl_seconds=600)
    result = run(cfg, store, gmail, FakeAnalyzer())
    assert result.status == "skipped" and gmail.sent == []


def test_run_history_is_recorded(cfg, store, gmail):
    result = run(cfg, store, gmail, FakeAnalyzer())
    runs = store.runs()
    assert runs[0]["run_id"] == result.run_id and runs[0]["processed"] == 2
    stages = {e["stage"] for e in store.events(result.run_id)}
    assert {"discover", "fetch", "analyze", "deliver", "mark"} <= stages
