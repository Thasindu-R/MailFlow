"""The MailFlow LangGraph workflow for one monitoring run.

    START -> discover -> next_email --(stage)--> fetch -> analyze -> deliver -> mark -> next_email
                             |                                                   ^
                             +--> finalize -> END     (each stage: on failure -> next_email)

`next_email` routes each email to the stage it last reached, so an interrupted email resumes
where it stopped: an email whose summary was sent is only labelled, never sent twice.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

import anthropic
from langgraph.graph import END, START, StateGraph

from .analyzer import Analyzer
from .config import AppConfig, FilterRule
from .gmail import GmailToolError, GmailTools
from .models import PRIORITY_ORDER, EmailRecord
from .render import render_digest, render_single
from .store import Store

log = logging.getLogger(__name__)

HISTORY_KEY = "gmail_history_id"
NEEDS_SEARCH_KEY = "needs_full_search"


class FatalRunError(RuntimeError):
    """A failure that would hit every email (bad credentials, misconfiguration): stop the run."""


class RunState(TypedDict, total=False):
    run_id: str
    queue: list[str]
    current: str | None
    email: dict[str, Any] | None
    stop_chain: bool
    digest_ready: list[str]
    discovered: int
    processed: int
    failed: int
    history_id: str | None
    capped: bool
    note: str


@dataclass
class Deps:
    config: AppConfig
    store: Store
    gmail: GmailTools
    analyzer: Analyzer
    lease_owner: str = "mailflow"
    own_address: str = ""
    label_ready: bool = False


def is_fatal(exc: BaseException) -> bool:
    if isinstance(exc, FatalRunError):
        return True
    if isinstance(exc, (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError)):
        return True
    if isinstance(exc, TypeError) and "authentication method" in str(exc):
        return True  # the SDK found no Claude credentials at all
    try:
        import groq
    except ImportError:
        pass
    else:
        if isinstance(exc, (groq.AuthenticationError, groq.PermissionDeniedError, groq.NotFoundError)):
            return True
    if isinstance(exc, GmailToolError):
        text = str(exc).lower()
        return exc.is_auth_error or "allowlist" in text or "allowed recipients" in text or "sending is disabled" in text
    return False


def rule_matches(rule: FilterRule, match: dict[str, Any] | None) -> bool:
    """Confirm Gmail's (word-based, lenient) search hit against the exact rule."""
    if not (rule.senders or rule.subject_keywords):
        return True  # extra_query-only rule: trust Gmail
    match = match or {}
    by_sender = bool(match.get("matched_senders"))
    by_keyword = bool(match.get("matched_subject_keywords"))
    if rule.match_mode == "all":
        return by_sender and by_keyword
    return by_sender or by_keyword


def build_graph(deps: Deps):
    cfg, store, gmail = deps.config, deps.store, deps.gmail

    def event(state: RunState, level: str, msg: str, *, stage: str | None = None, mid: str | None = None):
        getattr(log, level.lower(), log.info)("%s%s", f"[{mid}] " if mid else "", msg)
        store.log_event(state.get("run_id"), level.upper(), msg, stage=stage, message_id=mid)

    def fail_current(state: RunState, stage: str, exc: Exception) -> RunState:
        mid = state["current"]
        if is_fatal(exc):
            raise exc
        new_state = store.record_failure(mid, f"{stage}: {exc}", cfg.max_attempts)
        verdict = "giving up (use `mailflow retry` to try again)" if new_state == "dead" else "will retry next run"
        event(state, "ERROR", f"{stage} failed: {exc}; {verdict}", stage=stage, mid=mid)
        return {"current": None, "email": None, "stop_chain": True, "failed": state.get("failed", 0) + 1}

    async def ensure_label():
        if not deps.label_ready:
            await gmail.call("gmail_ensure_label", {"name": cfg.processed_label})
            deps.label_ready = True

    # Nodes

    async def discover(state: RunState) -> RunState:
        profile = await gmail.call("gmail_get_profile")
        deps.own_address = profile["email_address"].lower()
        history_now = profile["history_id"]
        limit = cfg.max_emails_per_run

        resumable = [r.message_id for r in store.resumable(cfg.max_attempts, limit)]
        last_history = store.get_value(HISTORY_KEY)
        needs_search = store.get_value(NEEDS_SEARCH_KEY) != "0"

        if last_history and not needs_search:
            hist = await gmail.call("gmail_list_history", {"start_history_id": last_history})
            if not hist["history_expired"] and not hist["added_message_ids"]:
                note = "no new mail since last run"
                event(state, "INFO", note + (f"; resuming {len(resumable)} unfinished" if resumable else ""),
                      stage="discover")
                return {"queue": resumable, "discovered": 0, "history_id": history_now, "capped": False,
                        "note": note}

        await ensure_label()
        found: dict[str, EmailRecord] = {}
        capped = False
        extra_own = "-from:me" if cfg.ignore_own_messages else None
        for rule in cfg.active_rules:
            extra = " ".join(x for x in [rule.extra_query, extra_own] if x) or None
            result = await gmail.call("gmail_search_messages", {
                "senders": rule.senders,
                "subject_keywords": rule.subject_keywords,
                "match_mode": rule.match_mode,
                "newer_than": cfg.lookback,
                "labels": rule.labels,
                "exclude_labels": [cfg.processed_label],
                "unread_only": rule.unread_only,
                "extra_query": extra,
                "max_results": limit,
            })
            capped = capped or bool(result.get("next_page_token"))
            kept = 0
            for msg in result["messages"]:
                sender = (msg.get("sender") or {})
                if cfg.ignore_own_messages and sender.get("email", "").lower() == deps.own_address:
                    continue
                if not rule_matches(rule, msg.get("match")):
                    continue
                stage = store.stage(msg["id"])
                if stage and (stage[0] == "done" or stage[1] == "dead"):
                    continue
                kept += 1
                rec = found.get(msg["id"])
                if rec is None:
                    sender_text = f"{sender.get('name')} <{sender.get('email')}>" if sender.get("name") else sender.get("email", "")
                    rec = found[msg["id"]] = EmailRecord(
                        message_id=msg["id"], thread_id=msg.get("thread_id", ""), subject=msg.get("subject", ""),
                        sender=sender_text, received_at=msg.get("internal_date"),
                    )
                rec.matched_rules.append(rule.name)
                if rule.priority_hint and (rec.priority_hint is None or
                                           _rank(rule.priority_hint) < _rank(rec.priority_hint)):
                    rec.priority_hint = rule.priority_hint
            event(state, "INFO", f"rule {rule.name!r}: {len(result['messages'])} search hits, {kept} to process",
                  stage="discover")

        for rec in found.values():
            store.upsert_discovered(rec)
        queue = list(dict.fromkeys(resumable + list(found)))
        if len(queue) > limit:
            capped = True
            queue = queue[:limit]
        event(state, "INFO", f"{len(found)} new matching emails, {len(resumable)} to resume, "
                             f"{len(queue)} queued{' (more left for next run)' if capped else ''}", stage="discover")
        return {"queue": queue, "discovered": len(found), "history_id": history_now, "capped": capped}

    async def next_email(state: RunState) -> RunState:
        queue = list(state.get("queue", []))
        store.acquire_lease(deps.lease_owner, ttl_seconds=1800)  # renew while working
        current = queue.pop(0) if queue else None
        return {"queue": queue, "current": current, "email": None, "stop_chain": False}

    async def route_email(state: RunState) -> Literal["fetch", "deliver", "mark", "next_email", "finalize"]:
        mid = state.get("current")
        if mid is None:
            return "finalize"
        stage = store.stage(mid)
        if stage is None or stage[0] == "done" or stage[1] == "dead":
            return "next_email"
        return {"pending": "fetch", "analyzed": "deliver", "delivered": "mark"}[stage[0]]

    async def fetch(state: RunState) -> RunState:
        mid = state["current"]
        try:
            email = await gmail.call("gmail_get_message", {
                "message_id": mid, "max_body_chars": cfg.llm.max_body_chars,
            })
        except Exception as exc:
            return fail_current(state, "fetch", exc)
        event(state, "INFO", f"fetched {email.get('subject')!r} ({len(email.get('body_text', ''))} chars)",
              stage="fetch", mid=mid)
        return {"email": email}

    async def analyze(state: RunState) -> RunState:
        mid, email = state["current"], state["email"]
        rec = store.get(mid)
        try:
            analysis = await deps.analyzer.analyze(
                email, rules=rec.matched_rules, priority_hint=rec.priority_hint,
                max_body_chars=cfg.llm.max_body_chars,
            )
        except Exception as exc:
            return fail_current(state, "analyze", exc)
        truncated = bool(email.get("body_truncated")) or len(email.get("body_text", "")) > cfg.llm.max_body_chars
        store.save_analysis(mid, analysis, truncated)
        event(state, "INFO", f"analyzed: priority={analysis.priority}, category={analysis.category}, "
                             f"{len(analysis.action_items)} action items, {len(analysis.deadlines)} deadlines",
              stage="analyze", mid=mid)
        return {"email": None}

    async def deliver(state: RunState) -> RunState:
        mid = state["current"]
        if cfg.delivery_mode == "digest":
            # Sent together in finalize; the email waits in stage 'analyzed' until then.
            # stop_chain ends this email's pass through the graph without counting a failure.
            return {"digest_ready": state.get("digest_ready", []) + [mid], "current": None, "stop_chain": True}
        rec = store.get(mid)
        subject, text, html = render_single(rec, cfg.subject_prefix)
        try:
            sent = await gmail.call("gmail_send_email", {
                "to": [cfg.destination_email], "subject": subject, "body_text": text, "body_html": html,
            })
        except Exception as exc:
            return fail_current(state, "deliver", exc)
        store.mark_delivered(mid, sent["id"])
        event(state, "INFO", f"summary sent to {cfg.destination_email} (message {sent['id']})", stage="deliver", mid=mid)
        return {}

    async def label_done(state: RunState, mid: str) -> None:
        await ensure_label()
        await gmail.call("gmail_modify_labels", {
            "message_id": mid,
            "add_labels": [cfg.processed_label],
            "remove_labels": ["UNREAD"] if cfg.mark_as_read else [],
        })
        store.mark_done(mid)
        event(state, "INFO", f"labelled {cfg.processed_label}; done", stage="mark", mid=mid)

    async def mark(state: RunState) -> RunState:
        try:
            await label_done(state, state["current"])
        except Exception as exc:
            return fail_current(state, "mark", exc)
        return {"processed": state.get("processed", 0) + 1}

    async def finalize(state: RunState) -> RunState:
        processed, failed = state.get("processed", 0), state.get("failed", 0)
        ready = state.get("digest_ready", [])
        if ready:
            records = [store.get(mid) for mid in ready]
            subject, text, html = render_digest(records, cfg.subject_prefix)
            try:
                sent = await gmail.call("gmail_send_email", {
                    "to": [cfg.destination_email], "subject": subject, "body_text": text, "body_html": html,
                })
            except Exception as exc:
                if is_fatal(exc):
                    raise
                for mid in ready:
                    store.record_failure(mid, f"deliver (digest): {exc}", cfg.max_attempts)
                event(state, "ERROR", f"digest of {len(ready)} emails failed: {exc}", stage="deliver")
                failed += len(ready)
            else:
                event(state, "INFO", f"digest of {len(ready)} emails sent (message {sent['id']})", stage="deliver")
                for mid in ready:
                    store.mark_delivered(mid, sent["id"])
                    try:
                        await label_done(state, mid)
                        processed += 1
                    except Exception as exc:
                        if is_fatal(exc):
                            raise
                        store.record_failure(mid, f"mark: {exc}", cfg.max_attempts)
                        event(state, "ERROR", f"mark failed: {exc}; will retry next run", stage="mark", mid=mid)
                        failed += 1

        if state.get("history_id"):
            store.set_value(HISTORY_KEY, state["history_id"])
        store.set_value(NEEDS_SEARCH_KEY, "1" if state.get("capped") else "0")
        return {"processed": processed, "failed": failed}

    def after_stage(next_node: str):
        async def route(state: RunState) -> str:
            return "next_email" if state.get("stop_chain") else next_node
        return route

    g = StateGraph(RunState)
    for name, fn in [("discover", discover), ("next_email", next_email), ("fetch", fetch),
                     ("analyze", analyze), ("deliver", deliver), ("mark", mark), ("finalize", finalize)]:
        g.add_node(name, fn)
    g.add_edge(START, "discover")
    g.add_edge("discover", "next_email")
    g.add_conditional_edges("next_email", route_email,
                            ["fetch", "deliver", "mark", "next_email", "finalize"])
    g.add_conditional_edges("fetch", after_stage("analyze"), ["analyze", "next_email"])
    g.add_conditional_edges("analyze", after_stage("deliver"), ["deliver", "next_email"])
    g.add_conditional_edges("deliver", after_stage("mark"), ["mark", "next_email"])
    g.add_edge("mark", "next_email")
    g.add_edge("finalize", END)
    return g.compile(name="mailflow")


def _rank(priority: str) -> int:
    return PRIORITY_ORDER[priority]


def recursion_limit(cfg: AppConfig) -> int:
    # Up to 5 node visits per email, plus discover/finalize.
    return cfg.max_emails_per_run * 6 + 20
