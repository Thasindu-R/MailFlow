import socket

import httplib2
import pytest
from googleapiclient.errors import HttpError

from gmail_mcp.client import GmailAuthError, GmailClient, GmailError, is_retryable


def http_error(status: int, content: bytes = b"{}") -> HttpError:
    return HttpError(httplib2.Response({"status": status}), content)


class Req:
    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = 0

    def execute(self):
        outcome = self.outcomes[self.calls]
        self.calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def client(settings):
    sleeps = []
    c = GmailClient(service=None, settings=settings, sleep=sleeps.append)
    c.sleeps = sleeps
    return c


def test_retries_transient_errors_then_succeeds(client):
    req = Req([http_error(503), socket.timeout("slow"), {"ok": True}])
    assert client._execute(lambda: req, "op") == {"ok": True}
    assert req.calls == 3 and len(client.sleeps) == 2


def test_gives_up_after_max_attempts(client):
    req = Req([http_error(500)] * 10)
    with pytest.raises(GmailError, match="500"):
        client._execute(lambda: req, "op")
    assert req.calls == client._settings.retry_attempts


def test_send_not_retried_on_ambiguous_server_error(client):
    req = Req([http_error(503), {"id": "x"}])
    with pytest.raises(GmailError):
        client._execute(lambda: req, "send", idempotent=False)
    assert req.calls == 1


def test_send_retried_on_rate_limit(client):
    req = Req([http_error(429), http_error(403, b'{"reason": "userRateLimitExceeded"}'), {"id": "x"}])
    assert client._execute(lambda: req, "send", idempotent=False) == {"id": "x"}


def test_auth_errors_are_not_retried(client):
    req = Req([http_error(401)])
    with pytest.raises(GmailAuthError):
        client._execute(lambda: req, "op")
    assert req.calls == 1


def test_is_retryable_matrix():
    assert is_retryable(http_error(429), idempotent=False)
    assert is_retryable(http_error(502), idempotent=True)
    assert not is_retryable(http_error(502), idempotent=False)
    assert not is_retryable(http_error(400), idempotent=True)
    assert not is_retryable(ConnectionResetError(), idempotent=False)
    assert not is_retryable(ValueError(), idempotent=True)
