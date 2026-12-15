"""Run the MailFlow graph once, or continuously on an interval."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from .analyzer import Analyzer, create_analyzer
from .config import AppConfig
from .gmail import GmailMCPClient, GmailTools
from .graph import Deps, build_graph, recursion_limit
from .store import Store

log = logging.getLogger(__name__)

GmailFactory = Callable[[], AbstractAsyncContextManager[GmailTools]]


@dataclass
class RunResult:
    run_id: str | None
    status: str  # success | partial | failed | skipped
    discovered: int = 0
    processed: int = 0
    failed: int = 0
    error: str | None = None


def lease_owner() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


async def run_once(
    cfg: AppConfig,
    store: Store,
    *,
    trigger: str = "manual",
    gmail_factory: GmailFactory | None = None,
    analyzer: Analyzer | None = None,
) -> RunResult:
    owner = lease_owner()
    if not store.acquire_lease(owner, ttl_seconds=1800):
        log.warning("Another MailFlow process is running; skipping this run.")
        return RunResult(None, "skipped", error="another MailFlow process holds the lease")

    run_id = store.start_run(trigger)
    log.info("Run %s started (%s)", run_id, trigger)
    gmail_factory = gmail_factory or (lambda: GmailMCPClient(cfg.gmail_server))
    try:
        analyzer = analyzer or create_analyzer(cfg.llm)
        async with gmail_factory() as gmail:
            graph = build_graph(Deps(config=cfg, store=store, gmail=gmail, analyzer=analyzer, lease_owner=owner))
            final = await graph.ainvoke({"run_id": run_id}, {"recursion_limit": recursion_limit(cfg)})
        result = RunResult(
            run_id,
            "partial" if final.get("failed") else "success",
            discovered=final.get("discovered", 0),
            processed=final.get("processed", 0),
            failed=final.get("failed", 0),
        )
    except Exception as exc:
        log.exception("Run %s failed", run_id)
        store.log_event(run_id, "ERROR", f"run failed: {type(exc).__name__}: {exc}", stage="run")
        result = RunResult(run_id, "failed", error=f"{type(exc).__name__}: {exc}")
    finally:
        store.release_lease(owner)

    store.finish_run(run_id, result.status, result.discovered, result.processed, result.failed, result.error)
    log.info("Run %s %s: %d discovered, %d processed, %d failed",
             run_id, result.status, result.discovered, result.processed, result.failed)
    return result


async def monitor(cfg: AppConfig, store: Store, *, stop: asyncio.Event | None = None, **kwargs) -> None:
    """Poll forever. After failed runs, wait longer (exponential backoff, capped at 1 hour)."""
    stop = stop or asyncio.Event()
    failures = 0
    log.info("Monitoring every %ds. Press Ctrl+C to stop.", cfg.poll_interval_seconds)
    while not stop.is_set():
        result = await run_once(cfg, store, trigger="schedule", **kwargs)
        failures = failures + 1 if result.status == "failed" else 0
        delay = min(cfg.poll_interval_seconds * (2 ** min(failures, 6)), 3600) if failures else cfg.poll_interval_seconds
        if failures:
            log.warning("%d consecutive failed run(s); next attempt in %ds", failures, delay)
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
