"""Thin, thread-safe wrapper over the Gmail API with retries for transient failures."""

from __future__ import annotations

import logging
import random
import socket
import ssl
import threading
import time
from typing import Any

import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from .config import Settings

log = logging.getLogger(__name__)

_SERVER_ERRORS = {500, 502, 503, 504}
_NETWORK_ERRORS = (socket.timeout, TimeoutError, ConnectionError, ssl.SSLError, httplib2.HttpLib2Error)
METADATA_HEADERS = ["From", "To", "Subject", "Date"]


class GmailError(Exception):
    """A Gmail operation failed in a way the caller should be told about."""


class GmailAuthError(GmailError):
    pass


class GmailNotFoundError(GmailError):
    pass


class HistoryExpiredError(GmailError):
    pass


def _status(exc: HttpError) -> int:
    return int(getattr(exc.resp, "status", 0) or 0)


def _is_rate_limited(exc: HttpError) -> bool:
    status = _status(exc)
    content = exc.content or b""
    return status == 429 or (status == 403 and b"ateLimitExceeded" in content)


def is_retryable(exc: BaseException, idempotent: bool) -> bool:
    """Rate limits are always safe to retry: Gmail rejected the request without acting on it.

    Server and network errors are ambiguous (the request may have been applied), so they are
    retried only for idempotent calls. Sending mail is never retried on them, to avoid duplicates.
    """
    if isinstance(exc, HttpError):
        return _is_rate_limited(exc) or (idempotent and _status(exc) in _SERVER_ERRORS)
    return idempotent and isinstance(exc, _NETWORK_ERRORS)


def _retry_after(exc: BaseException) -> float | None:
    if isinstance(exc, HttpError):
        value = exc.resp.get("retry-after") if hasattr(exc.resp, "get") else None
        if value and str(value).isdigit():
            return float(value)
    return None


def translate_error(exc: HttpError, what: str) -> GmailError:
    status = _status(exc)
    reason = exc.reason if hasattr(exc, "reason") else str(exc)
    if status == 401:
        return GmailAuthError(f"{what}: Gmail rejected the credentials ({reason}). Re-run gmail-mcp-auth.")
    if status == 403 and not _is_rate_limited(exc):
        return GmailAuthError(f"{what}: permission denied ({reason}). Check the OAuth scopes.")
    if status == 404:
        return GmailNotFoundError(f"{what}: not found ({reason}).")
    if _is_rate_limited(exc):
        return GmailError(f"{what}: Gmail rate limit still exceeded after retries. Try again later.")
    return GmailError(f"{what}: Gmail API error {status} ({reason}).")


class GmailClient:
    def __init__(self, service: Any, settings: Settings, sleep=time.sleep):
        self._service = service
        self._settings = settings
        self._sleep = sleep
        # googleapiclient/httplib2 are not thread-safe and MCP runs sync tools in worker threads.
        self._lock = threading.RLock()
        self._label_cache: dict[str, str] | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> GmailClient:
        from .auth import load_credentials

        creds = load_credentials(settings)
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
        return cls(service, settings)

    @property
    def _users(self):
        return self._service.users()

    def _execute(self, make_request, what: str, *, idempotent: bool = True) -> Any:
        """Run a request, retrying transient failures with exponential backoff and jitter."""
        attempts = self._settings.retry_attempts
        for attempt in range(1, attempts + 1):
            try:
                with self._lock:
                    return make_request().execute()
            except Exception as exc:
                if attempt >= attempts or not is_retryable(exc, idempotent):
                    if isinstance(exc, HttpError):
                        raise translate_error(exc, what) from exc
                    if isinstance(exc, _NETWORK_ERRORS):
                        raise GmailError(f"{what}: network error ({exc}).") from exc
                    raise
                delay = _retry_after(exc)
                if delay is None:
                    backoff = self._settings.retry_base_delay * 2 ** (attempt - 1)
                    delay = min(self._settings.retry_max_delay, backoff) * random.uniform(0.5, 1.0)
                log.warning("%s failed (%s); retry %d/%d in %.1fs", what, exc, attempt, attempts - 1, delay)
                self._sleep(delay)
        raise AssertionError("unreachable")

    # Read operations

    def get_profile(self) -> dict:
        return self._execute(lambda: self._users.getProfile(userId="me"), "get profile")

    def list_message_ids(self, query: str, max_results: int, page_token: str | None) -> dict:
        return self._execute(
            lambda: self._users.messages().list(
                userId="me", q=query, maxResults=max_results, pageToken=page_token
            ),
            "search messages",
        )

    def get_message_metadata(self, message_id: str) -> dict:
        return self._execute(
            lambda: self._users.messages().get(
                userId="me", id=message_id, format="metadata", metadataHeaders=METADATA_HEADERS
            ),
            f"get message {message_id}",
        )

    def get_message_full(self, message_id: str) -> dict:
        return self._execute(
            lambda: self._users.messages().get(userId="me", id=message_id, format="full"),
            f"get message {message_id}",
        )

    def get_attachment_data(self, message_id: str, attachment_id: str) -> str:
        result = self._execute(
            lambda: self._users.messages().attachments().get(
                userId="me", messageId=message_id, id=attachment_id
            ),
            f"get attachment of {message_id}",
        )
        return result.get("data", "")

    def list_history(self, start_history_id: str, label_id: str | None, max_pages: int) -> dict:
        """Collect ids of messages added since start_history_id. Raises HistoryExpiredError."""
        added: list[str] = []
        seen: set[str] = set()
        latest = start_history_id
        page_token = None
        for _ in range(max_pages):
            try:
                resp = self._execute(
                    lambda: self._users.history().list(
                        userId="me",
                        startHistoryId=start_history_id,
                        historyTypes=["messageAdded"],
                        labelId=label_id,
                        pageToken=page_token,
                    ),
                    "list history",
                )
            except GmailNotFoundError as exc:
                raise HistoryExpiredError(str(exc)) from exc
            for record in resp.get("history", []):
                for item in record.get("messagesAdded", []):
                    mid = item.get("message", {}).get("id")
                    if mid and mid not in seen:
                        seen.add(mid)
                        added.append(mid)
            latest = resp.get("historyId", latest)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return {"added": added, "history_id": str(latest), "complete": page_token is None}

    # Labels

    def list_labels(self) -> list[dict]:
        labels = self._execute(lambda: self._users.labels().list(userId="me"), "list labels")
        labels = labels.get("labels", [])
        self._label_cache = {l["name"].lower(): l["id"] for l in labels}
        return labels

    def resolve_label_id(self, name_or_id: str) -> str | None:
        """Accept a label id (e.g. UNREAD, Label_12) or a label name (e.g. MailFlow/Processed)."""
        for refresh in (False, True):
            if self._label_cache is None or refresh:
                self.list_labels()
            assert self._label_cache is not None
            if name_or_id in self._label_cache.values():
                return name_or_id
            if (found := self._label_cache.get(name_or_id.lower())) is not None:
                return found
        return None

    def ensure_label(self, name: str) -> tuple[dict, bool]:
        existing = self.resolve_label_id(name)
        if existing:
            return {"id": existing, "name": name, "type": "user"}, False
        try:
            label = self._execute(
                lambda: self._users.labels().create(
                    userId="me",
                    body={"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
                ),
                f"create label {name!r}",
                idempotent=False,
            )
        except GmailError:
            # Another process may have created it in the meantime.
            if found := self.resolve_label_id(name):
                return {"id": found, "name": name, "type": "user"}, False
            raise
        self._label_cache = None
        return label, True

    # Write operations

    def modify_labels(self, message_id: str, add_ids: list[str], remove_ids: list[str]) -> dict:
        # Adding/removing labels is idempotent, so it is safe to retry.
        return self._execute(
            lambda: self._users.messages().modify(
                userId="me", id=message_id, body={"addLabelIds": add_ids, "removeLabelIds": remove_ids}
            ),
            f"modify labels of {message_id}",
        )

    def send_raw(self, raw: str, thread_id: str | None = None) -> dict:
        body: dict[str, str] = {"raw": raw}
        if thread_id:
            body["threadId"] = thread_id
        return self._execute(
            lambda: self._users.messages().send(userId="me", body=body), "send email", idempotent=False
        )
