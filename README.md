# MailFlow

Agentic Email Monitoring & Intelligence System. MailFlow watches a Gmail inbox for emails that match
your rules, summarizes and prioritizes them with an LLM (Groq or Claude), and sends the summaries to an address you choose.

For a detailed walkthrough of the system flow, rule matching, MCP, APIs and a LangGraph/LangChain audit,
see the [technical overview](docs/MailFlow-Technical-Overview.md).

## Architecture

```
            ┌──────────────────────── MailFlow agent (LangGraph) ─────────────────────────┐
 schedule → │ discover → next_email → fetch → analyze → deliver → mark → next_email … → finalize │
            └────┬──────────────────────────┬──────────────┬──────────────────────────────┘
                 │ MCP (stdio)              │ Claude API   │ SQLite
                 ▼                          ▼              ▼
      Gmail MCP server (mcp_servers/gmail)  claude-opus-5-5   data/mailflow.db
                 │                                          (emails, runs, events)
                 ▼
               Gmail
```

| Layer | Where | Role |
|---|---|---|
| Email integration | [mcp_servers/gmail](mcp_servers/gmail/README.md) | Standalone MCP server: search, read, label and send Gmail |
| Workflow | [src/mailflow/graph.py](src/mailflow/graph.py) | LangGraph state machine for one monitoring run |
| Intelligence | [src/mailflow/analyzer.py](src/mailflow/analyzer.py) | Claude structured output: summary, priority, key points, deadlines, action items, security flags |
| Delivery | [src/mailflow/render.py](src/mailflow/render.py) | Per-email summary or one digest per run (text + HTML) |
| State | [src/mailflow/store.py](src/mailflow/store.py) | Processed-email tracking, run history, execution events, single-runner lease |
| Scheduling | [src/mailflow/runner.py](src/mailflow/runner.py) | Run once or poll on an interval with failure backoff |

### What happens in a run

1. **discover**: reads the Gmail history id. If nothing arrived since the last run, it skips searching.
   Otherwise it searches once per rule. Each search excludes mail already labelled `MailFlow/Processed`
   and MailFlow's own messages. Every hit is checked against the exact rule, because Gmail's search is
   looser.
2. **fetch**: gets the full message. HTML-only mail is converted to text.
3. **analyze**: one Claude call returns validated structured output. A rule's `priority_hint` sets a
   minimum priority.
4. **deliver**: sends the summary (`per_email`), or queues it for the run's digest (`digest`).
5. **mark**: adds the Gmail label (and optionally marks the email read), then records it as done.

### Reliability

- **No duplicates.** Each email moves through the stages `pending → analyzed → delivered → done` in
  SQLite, and also gets a Gmail label. A failed email resumes at the stage it reached. If its summary
  was already sent, the email is only labelled, never re-summarized or re-sent.
- **Retries.** The Claude SDK and the Gmail server retry transient errors themselves. If an email still
  fails, the next run retries it. After `max_attempts` failures MailFlow gives up on that email; you can
  re-queue it with `mailflow retry`.
- **Fatal errors stop the run.** Missing or invalid credentials, or recipients outside the allowlist,
  would fail every email. Instead of counting a failure against each one, the run stops.
- **One process at a time.** A lease in the database prevents two MailFlow processes from running
  together.
- **Untrusted content.** The email is passed to Claude as data, and Claude has no tools. The
  destination address comes from config, and the Gmail server only sends to its allowlist. Phishing
  and prompt-injection attempts are reported as security warnings in the summary.

## Setup

1. Set up the Gmail MCP server: see [mcp_servers/gmail/README.md](mcp_servers/gmail/README.md). Add the
   summary address to `GMAIL_MCP_ALLOWED_RECIPIENTS` in `mcp_servers/gmail/.env`.
2. Install the agent (from the repository root):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
   ```
3. LLM API key: copy `.env.example` to `.env` in the project root and fill in the key for your provider:
   `GROQ_API_KEY` with `llm.provider: groq`, or `ANTHROPIC_API_KEY` (or `ant auth login`) with
   `llm.provider: anthropic`. `.env` is git-ignored.
4. Configure:
   ```powershell
   Copy-Item config\mailflow.example.yaml config\mailflow.yaml
   ```
   Then edit `destination_email` and `rules`.
5. Verify the setup:
   ```powershell
   .\.venv\Scripts\mailflow.exe check
   ```

## Usage

```powershell
mailflow run                 # one monitoring cycle
mailflow monitor             # poll every poll_interval_seconds (Ctrl+C to stop)
mailflow history             # recently processed emails and their status
mailflow runs                # run history
mailflow events <run_id>     # execution log of one run
mailflow show <message_id>   # stored analysis of one email
mailflow retry [message_id]  # re-queue given-up emails
```

Logs are written to `logs/mailflow.log` (rotated) and to the database's `events` table.

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest                      # agent (fake Gmail + fake LLM)
cd mcp_servers\gmail; .\.venv\Scripts\python.exe -m pytest  # Gmail MCP server
```

cd C:\Users\thasindur\MailFlow
.\.venv\Scripts\mailflow.exe monitor