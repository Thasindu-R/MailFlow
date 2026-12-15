"""Command-line interface: `mailflow run | monitor | check | history | runs | events | retry`."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import ROOT, AppConfig, load_config
from .store import Store


def setup_logging(cfg: AppConfig, verbose: bool = False) -> None:
    cfg.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    file_handler = RotatingFileHandler(cfg.log_dir / "mailflow.log", maxBytes=5_000_000, backupCount=5,
                                       encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.handlers[:] = [file_handler, console]
    root.setLevel("DEBUG" if verbose else cfg.log_level)
    for noisy in ("httpx", "httpx2", "httpcore", "mcp", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _table(rows: list[dict], cols: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    widths = {c: min(max(len(c), *(len(str(r.get(c) or "")) for r in rows)), 50) for c in cols}
    print("  ".join(c.ljust(widths[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r.get(c) or "")[: widths[c]].ljust(widths[c]) for c in cols))


async def _check(cfg: AppConfig) -> int:
    import anthropic

    from .gmail import GmailMCPClient

    ok = True
    print(f"Config OK: {len(cfg.active_rules)} active rule(s), delivery={cfg.delivery_mode}, "
          f"destination={cfg.destination_email}")
    try:
        async with GmailMCPClient(cfg.gmail_server) as gmail:
            profile = await gmail.call("gmail_get_profile")
            print(f"Gmail OK: {profile['email_address']} ({profile['messages_total']} messages)")
    except Exception as exc:
        ok = False
        print(f"Gmail FAILED: {exc}")
    name = "Groq" if cfg.llm.provider == "groq" else "Claude"
    try:
        if cfg.llm.provider == "groq":
            import groq

            # models.retrieve() URL-encodes the "/" in ids like openai/gpt-oss-120b, so search the list.
            models = await groq.AsyncGroq().models.list()
            model = next((m for m in models.data if m.id == cfg.llm.model_id), None)
            if model is None:
                raise LookupError(f"model {cfg.llm.model_id!r} is not available to this API key")
        else:
            model = await anthropic.AsyncAnthropic().models.retrieve(cfg.llm.model_id)
        print(f"{name} API OK: {model.id}")
    except Exception as exc:
        ok = False
        print(f"{name} API FAILED: {type(exc).__name__}: {exc}")
    print("Remember: the destination must be in the Gmail server's GMAIL_MCP_ALLOWED_RECIPIENTS.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mailflow", description="MailFlow email monitoring agent")
    parser.add_argument("--config", help="Path to mailflow.yaml (default: config/mailflow.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="Run one monitoring cycle")
    mon = sub.add_parser("monitor", help="Monitor continuously")
    mon.add_argument("--interval", type=int, help="Seconds between runs (overrides config)")
    sub.add_parser("check", help="Verify config, Gmail MCP server and Claude API access")
    h = sub.add_parser("history", help="Recently processed emails")
    h.add_argument("--limit", type=int, default=20)
    r = sub.add_parser("runs", help="Recent runs")
    r.add_argument("--limit", type=int, default=20)
    e = sub.add_parser("events", help="Execution log of one run")
    e.add_argument("run_id")
    rt = sub.add_parser("retry", help="Make failed emails eligible again")
    rt.add_argument("message_id", nargs="?", help="One message id; omit to reset all given-up emails")
    sub.add_parser("show", help="Show one email's stored analysis").add_argument("message_id")
    args = parser.parse_args(argv)

    # API keys (GROQ_API_KEY, ANTHROPIC_API_KEY) come from the environment or the project's .env file.
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    try:
        cfg = load_config(args.config)
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if args.command == "monitor" and args.interval:
        cfg.poll_interval_seconds = args.interval
    setup_logging(cfg, args.verbose)
    store = Store(cfg.database_path)

    try:
        if args.command == "run":
            from .runner import run_once

            result = asyncio.run(run_once(cfg, store))
            print(f"{result.status}: {result.discovered} discovered, {result.processed} processed, "
                  f"{result.failed} failed" + (f" ({result.error})" if result.error else ""))
            return 0 if result.status in ("success", "skipped") else 1
        if args.command == "monitor":
            from .runner import monitor

            try:
                asyncio.run(monitor(cfg, store))
            except KeyboardInterrupt:
                print("Stopped.")
            return 0
        if args.command == "check":
            return asyncio.run(_check(cfg))
        if args.command == "history":
            print(json.dumps(store.counts()))
            _table(store.history(args.limit),
                   ["updated_at", "stage", "state", "priority", "attempts", "subject", "sender", "last_error"])
            return 0
        if args.command == "runs":
            _table(store.runs(args.limit),
                   ["run_id", "trigger", "status", "discovered", "processed", "failed", "finished_at", "error"])
            return 0
        if args.command == "events":
            _table(store.events(args.run_id), ["ts", "level", "stage", "message_id", "message"])
            return 0
        if args.command == "retry":
            n = store.reset(args.message_id)
            print(f"{n} email(s) will be retried on the next run.")
            return 0
        if args.command == "show":
            rec = store.get(args.message_id)
            print(rec.model_dump_json(indent=2) if rec else "Not found.")
            return 0
    finally:
        store.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
