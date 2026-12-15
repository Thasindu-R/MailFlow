# MailFlow – Agentic Email Monitoring & Intelligence System: Technical Overview

As of 15 December 2026. Exported from the shared doc [MailFlow technical overview](https://claude.ai/artifact/5exSWCQgXhMo5VXf1yXmF8); diagrams are redrawn here in Mermaid.

## Contents

1. [Project overview](#1-project-overview)
2. [Architecture](#2-architecture)
3. [System flow](#3-system-flow)
4. [Rule matching](#4-rule-matching)
5. [How MCP works in MailFlow](#5-how-mcp-works-in-mailflow)
6. [External APIs](#6-external-apis)
7. [State, reliability and error handling](#7-state-reliability-and-error-handling)
8. [Security model](#8-security-model)
9. [Configuration, CLI and local hosting](#9-configuration-cli-and-local-hosting)
10. [Audit: LangGraph and LangChain for agentic AI](#10-audit-langgraph-and-langchain-for-agentic-ai)
11. [Limitations and next steps](#11-limitations-and-next-steps)

## 1. Project overview

MailFlow is an agentic AI system that watches a Gmail inbox, picks out emails that match configurable rules, has an LLM summarize and prioritize each one, and emails the summary to a chosen address. It runs locally as two Python programs: a LangGraph agent and a standalone Gmail MCP server that is the agent's only way to reach Gmail.

Each monitoring run is a fixed workflow, not an open-ended agent loop. Code decides the order of steps; the LLM is used for one thing it does well, reading an email and returning a structured analysis. This keeps cost and behaviour predictable and makes failures easy to recover from.

| Requirement | How MailFlow meets it | Where |
| --- | --- | --- |
| Monitor a Gmail inbox automatically | `mailflow monitor` polls on an interval; or Windows Task Scheduler runs `mailflow run` | `src/mailflow/runner.py`, `src/mailflow/cli.py` |
| Identify emails from specified senders | Rule `senders`: addresses, domains or display-name fragments | `src/mailflow/config.py`, `mcp_servers/gmail/src/gmail_mcp/query.py` |
| Identify keywords in headers (subject) | Rule `subject_keywords`, matched as whole words or phrases | `query.py` |
| Configurable filtering rules | YAML rules with `any` / `all` match modes, labels, unread-only, raw Gmail query | `config/mailflow.yaml` |
| Retrieve complete email contents | `gmail_get_message` MCP tool | `mcp_servers/gmail/src/gmail_mcp/server.py` |
| Extract readable text from HTML and plain text | MIME walk, charset decoding, HTML to text conversion | `mcp_servers/gmail/src/gmail_mcp/parsing.py` |
| Summarize with an LLM | One structured-output call per email (Groq or Anthropic) | `src/mailflow/analyzer.py` |
| Classify by priority | `critical` / `high` / `medium` / `low`, with a per-rule minimum | `analyzer.py`, `src/mailflow/models.py` |
| Extract key facts, deadlines, action items | Fields of the `EmailAnalysis` schema | `models.py` |
| Send summaries to a configured address | Per-email summary or one digest per run | `src/mailflow/render.py`, `src/mailflow/graph.py` |
| Prevent duplicate processing | Stage tracking in SQLite plus a Gmail label | `src/mailflow/store.py` |
| Processing history and execution logs | `runs` and `events` tables, rotating log file | `store.py`, `cli.py` |
| Error handling and safe retries | Retries in each SDK, per-email retries across runs, fatal-error stop | `graph.py`, `mcp_servers/gmail/src/gmail_mcp/client.py` |

## 2. Architecture

MailFlow has two programs with a hard boundary between them: the LangGraph agent decides what to do, and the Gmail MCP server is the only code that holds Gmail credentials or calls the Gmail API.

```mermaid
flowchart LR
    CLI["cli.py · runner.py<br/>run, monitor, check"]
    LLM["LLM API<br/>Groq or Anthropic"]
    DB[("data/mailflow.db<br/>SQLite, WAL mode")]
    GAPI["Gmail API<br/>OAuth 2.0 desktop client"]

    subgraph AGENT["MailFlow agent (LangGraph) · src/mailflow"]
        G["graph.py<br/>Workflow, 7 nodes"]
        A["analyzer.py<br/>1 LLM call per email"]
        R["render.py<br/>Summary emails"]
        C["gmail.py<br/>MCP client (stdio)"]
        S["store.py<br/>Stages, runs, events"]
    end

    subgraph MCP["Gmail MCP server · mcp_servers/gmail"]
        SV["server.py<br/>8 tools, send allowlist"]
        P["parsing.py · query.py<br/>MIME to text, Gmail queries"]
        CL["client.py<br/>Gmail API calls, retries"]
    end

    CLI --> G
    G --> A --> LLM
    G --> R
    G --> S --> DB
    R --> C
    C -- "MCP over stdio" --> SV
    SV --> P
    SV --> CL --> GAPI
```

`graph.py` drives every run. It calls the analyzer for LLM work, the renderer for summary emails, the store for state, and `gmail.py` for every Gmail operation, which crosses into the MCP server over stdio.

### Repository layout

| Path | Purpose |
| --- | --- |
| `src/mailflow/cli.py` | `mailflow` command: run, monitor, check, history, runs, events, show, retry; logging set-up; loads `.env` |
| `src/mailflow/runner.py` | `run_once()`: lease, run record, MCP session, graph invocation; `monitor()`: polling loop with backoff |
| `src/mailflow/graph.py` | LangGraph workflow: nodes, routing, fatal-error rules |
| `src/mailflow/analyzer.py` | System prompt, `ClaudeAnalyzer`, `GroqAnalyzer`, strict schema, priority floor |
| `src/mailflow/gmail.py` | `GmailMCPClient`: starts the MCP server and calls its tools |
| `src/mailflow/store.py` | SQLite tables, email stages, runs, events, lease |
| `src/mailflow/render.py` | Plain-text and HTML summaries and digests |
| `src/mailflow/models.py` | `EmailAnalysis`, `Deadline`, `ActionItem`, `EmailRecord` |
| `src/mailflow/config.py` | `AppConfig`, `FilterRule`, `LLMConfig`; YAML loading and validation |
| `config/mailflow.example.yaml` | Configuration template |
| `mcp_servers/gmail/` | Standalone Gmail MCP server: own package, virtual environment, `.env`, credentials and tests |
| `tests/` | Agent tests with a fake MCP server and fake LLM (`tests/fakes.py`) |
| `data/`, `logs/` | Database and log files, created at run time, git-ignored |

### Technology stack

| Concern | Choice |
| --- | --- |
| Language | Python 3.13 (3.11 or later supported) |
| Agent orchestration | LangGraph 1.3 |
| Tool protocol | MCP, official `mcp` SDK 2.3 |
| Gmail access | `google-api-python-client`, `google-auth-oauthlib` |
| LLM | Groq (`groq` SDK) or Anthropic (`anthropic` SDK) |
| Validation | Pydantic 2 |
| Storage | SQLite (standard library) |
| Tests | pytest |

## 3. System flow

One monitoring run is one invocation of the LangGraph graph built by `build_graph()` in `src/mailflow/graph.py`. It discovers matching emails, then loops over them one at a time; each email passes through fetch, analyze, deliver and mark, or resumes at the stage it reached in an earlier run.

```mermaid
flowchart TD
    START(["run_once() starts the graph"]) --> discover["discover<br/>search per rule"]
    discover --> next_email["next_email<br/>pop queue, route"]
    next_email -- "stage = pending" --> fetch["fetch<br/>full message"]
    fetch --> analyze["analyze<br/>LLM call"]
    analyze --> deliver["deliver<br/>send summary"]
    deliver --> mark["mark<br/>add label"]
    mark -- "done: next email" --> next_email
    next_email -- "stage = analyzed: skip to deliver" --> deliver
    next_email -- "stage = delivered: only label it" --> mark
    fetch -. "on failure: record attempt" .-> next_email
    analyze -. "on failure: record attempt" .-> next_email
    deliver -. "on failure: record attempt" .-> next_email
    next_email -- "queue empty" --> finalize["finalize<br/>digest, history id"]
    finalize --> END(["end of run<br/>runs table updated"])
```

A failure in any stage records the attempt and moves straight to the next email, so one bad email never blocks the rest. In `digest` mode, `deliver` only queues the email and `finalize` sends one combined summary.

### Before the graph starts

1. `mailflow run` (or one cycle of `mailflow monitor`) calls `run_once()` in `src/mailflow/runner.py`.
2. `run_once()` takes the single-runner lease in SQLite; if another process holds it, the run is recorded as `skipped`.
3. It creates a `runs` row, builds the analyzer for the configured provider, and starts the Gmail MCP server through `GmailMCPClient` (`src/mailflow/gmail.py`).
4. It invokes the graph with `recursion_limit = 6 × max_emails_per_run + 20`.

### Node by node

| Node | What it does | MCP tools and services | State written |
| --- | --- | --- | --- |
| `discover` | Reads the account and history id. If the last run saw everything and Gmail history shows no new mail, it queues only unfinished emails. Otherwise it ensures the processed label, runs one search per rule, re-checks matches, drops own and finished emails, and queues unfinished emails first, then new ones, up to the cap | `gmail_get_profile`, `gmail_list_history`, `gmail_ensure_label`, `gmail_search_messages` | New `emails` rows (`pending`); `queue`, `discovered`, `capped` |
| `next_email` | Renews the lease, pops the next id, and routes it by its stored stage: `pending` to `fetch`, `analyzed` to `deliver`, `delivered` to `mark`; an empty queue goes to `finalize` | None | `current` |
| `fetch` | Gets the full message with up to `llm.max_body_chars` of readable text | `gmail_get_message` | `email` (in memory only) |
| `analyze` | Sends the email to the LLM and validates the `EmailAnalysis` result | Groq or Anthropic API | Analysis saved; stage `analyzed` |
| `deliver` | Renders and sends the summary to `destination_email` (`per_email`), or queues it for the digest (`digest`) | `gmail_send_email` | Summary id saved; stage `delivered` |
| `mark` | Adds `MailFlow/Processed`, and removes `UNREAD` if `mark_as_read` is on | `gmail_modify_labels` | Stage `done`; `processed` count |
| `finalize` | Sends the digest if there is one and marks those emails; saves the new history id and whether a full search is still needed | `gmail_send_email`, `gmail_modify_labels` | `kv` history id and `needs_full_search` |

### After the graph ends

`run_once()` closes the MCP session, releases the lease and finishes the `runs` row as `success` (no failures), `partial` (some emails failed) or `failed` (the run itself stopped, for example on a fatal credential error). Every node also writes `events` rows, which `mailflow events <run_id>` prints.

## 4. Rule matching

An email is processed when it satisfies at least one enabled rule. Matching happens in four layers: a Gmail search per rule, an exact local re-check, a duplicate check and a per-run cap.

### Rule model

Rules live in `config/mailflow.yaml` and are validated by `FilterRule` in `src/mailflow/config.py`. A rule needs at least one of `senders`, `subject_keywords` or `extra_query`, and `match_mode: all` needs both senders and keywords. Rule names must be unique.

| Field | Meaning |
| --- | --- |
| `name` | Identifier, recorded on every email the rule matches |
| `senders` | Full addresses (exact match), domains such as `example.com` or `@example.com` (subdomains included), or display-name fragments |
| `subject_keywords` | Words or phrases matched as whole words in the Subject header, case-insensitive |
| `match_mode` | `any`: a sender OR a keyword matches. `all`: a sender AND a keyword must match |
| `priority_hint` | Minimum priority for matches; the LLM can rank higher, never lower |
| `unread_only`, `labels` | Restrict to unread mail or to mail carrying given Gmail labels |
| `extra_query` | Raw Gmail search syntax, ANDed with the rest (e.g. `has:attachment`) |
| `enabled` | Turns a rule off without deleting it |

### Layer 1: Gmail search

The agent's `discover` node (`src/mailflow/graph.py`) calls the `gmail_search_messages` MCP tool once per rule. The server's `build_query()` in `mcp_servers/gmail/src/gmail_mcp/query.py` turns the criteria into Gmail search syntax. In `any` mode sender and keyword terms are ORed in one group; in `all` mode the sender group and the keyword group are ANDed. Phrases with spaces are quoted, and quotes or line breaks inside a term are stripped so a value cannot change the query.

Every query also gets these conditions:

- `in:inbox`
- `newer_than:<lookback>` (default `7d`)
- `-label:MailFlow-Processed`, so handled mail is never returned again
- `-from:me` when `ignore_own_messages` is on, so MailFlow's own summaries are skipped

For example, a rule with senders `billing@vendor.com`, `@mybank.com` and keywords `invoice`, `payment due` in `any` mode becomes:

```
in:inbox (from:billing@vendor.com OR from:@mybank.com OR subject:invoice OR subject:"payment due") newer_than:7d -label:MailFlow-Processed -from:me
```

### Layer 2: exact re-check

Gmail's search is word-based and lenient, so the server's `match_info()` re-checks each hit against the original criteria and returns `matched_senders` and `matched_subject_keywords` with every result. The agent's `rule_matches()` then applies the rule's mode to that result: in `any` mode one non-empty list is enough, in `all` mode both must be non-empty. Keywords use a whole-word regular expression, so `invoice` matches "Your INVOICE #42" but not "invoices".

### Layer 3: duplicates and merging

An email already marked `done`, or given up on (`dead`), in the SQLite store is skipped. An email matched by several rules is kept once, with every rule name recorded and the highest `priority_hint` applied.

### Layer 4: per-run cap

At most `max_emails_per_run` emails (default 20) are queued, unfinished emails from earlier runs first. If the cap or Gmail's pagination left mail behind, a `needs_full_search` flag forces a full search on the next run.

## 5. How MCP works in MailFlow

The Model Context Protocol (MCP) is an open standard for exposing tools and data to AI applications. A server publishes named tools with typed input and output schemas; a client discovers them with `list_tools` and calls them with `call_tool`. Messages are JSON-RPC 2.0. MailFlow uses MCP so that all Gmail access sits behind one small, separately tested program with its own safety rules.

### The Gmail MCP server

The server is a standalone package in `mcp_servers/gmail/`, with its own virtual environment, tests and `.env`. It is built on the official `mcp` Python SDK (version 2.x, class `MCPServer`).

| File | Role |
| --- | --- |
| `src/gmail_mcp/server.py` | Defines the 8 tools, validates inputs, enforces the recipient allowlist |
| `src/gmail_mcp/client.py` | Thread-safe Gmail API wrapper with retries and error translation |
| `src/gmail_mcp/parsing.py` | Turns Gmail message resources into readable text and typed models |
| `src/gmail_mcp/query.py` | Builds Gmail search queries and checks matches locally |
| `src/gmail_mcp/auth.py` | One-time OAuth sign-in (`gmail-mcp-auth`) and token refresh |
| `src/gmail_mcp/config.py` | Settings from `GMAIL_MCP_*` variables or `.env` |
| `src/gmail_mcp/models.py` | Pydantic models returned as structured tool output |

### Tools

| Tool | What it does | Used by the agent in |
| --- | --- | --- |
| `gmail_get_profile` | Account address, totals and current history id | `discover` |
| `gmail_list_history` | Ids of messages added since a stored history id; flags an expired id | `discover` (fast path) |
| `gmail_search_messages` | Rule-based search; returns headers plus the local match check | `discover` |
| `gmail_get_message` | Full message: recipients, readable body, attachment list, truncation flag | `fetch` |
| `gmail_ensure_label` | Gets or creates a label such as `MailFlow/Processed` | `discover`, `mark` |
| `gmail_modify_labels` | Adds or removes labels by name or id | `mark` |
| `gmail_send_email` | Sends text plus optional HTML to allowlisted recipients only | `deliver`, `finalize` |
| `gmail_list_labels` | Lists all labels | Not used by the agent; available to other clients |

Read-only tools carry the MCP annotation `read_only_hint`; label tools are marked idempotent; no tool deletes mail. Tools return Pydantic models, which the SDK sends as `structured_content` alongside a JSON text copy.

### Transport and lifecycle

The agent starts the server as a child process for each run and talks to it over **stdio**: JSON-RPC messages on the child's stdin and stdout. The client is `GmailMCPClient` in `src/mailflow/gmail.py`:

1. `stdio_client()` launches `mcp_servers/gmail/.venv/Scripts/gmail-mcp.exe` with that folder as its working directory, so the server reads its own `.env` and token.
2. `ClientSession.initialize()` performs the MCP handshake.
3. `call(tool, arguments)` invokes a tool with a 120-second timeout, raises `GmailToolError` when the result has `is_error`, and returns the structured content as a dict.
4. The session and process are closed when the run ends.

A fresh process per run isolates failures: a crashed or hung server cannot affect the next run. Server logs go to stderr, because stdout carries the protocol. The server can also run over `streamable-http` (`gmail-mcp --transport streamable-http --port 8765`) for clients on another machine.

### Why MCP instead of calling the Gmail API directly

- **Separation of privileges:** OAuth tokens, scopes and the send allowlist live in the server; the agent never holds Gmail credentials.
- **Reuse:** any MCP client, such as Claude Desktop or another agent framework, can use the same tools without code changes.
- **Testability:** the agent is tested against a fake that implements the same `call()` interface (`tests/fakes.py`); the server has its own 44 tests.
- **Cost:** one extra local process and JSON serialization per call, which is negligible next to Gmail and LLM network latency.

## 6. External APIs

MailFlow talks to two outside services: the Gmail API, only through the MCP server, and one LLM provider, chosen by `llm.provider` in `config/mailflow.yaml`.

### Gmail API and OAuth 2.0

- **Authentication:** an OAuth 2.0 *Desktop app* client from Google Cloud Console. `gmail-mcp-auth` (`auth.py`) runs the browser consent flow once and stores a refresh token in `mcp_servers/gmail/credentials/token.json`. The server refreshes the access token on its own and saves it atomically.
- **Scopes:** `gmail.modify` (read and change labels) and `gmail.send`. Neither allows permanent deletion.
- **Calls used:** `users.getProfile`, `users.history.list`, `users.messages.list`, `users.messages.get` (`format=metadata` for search results, `format=full` for bodies), `users.messages.attachments.get` (large text parts only), `users.labels.list` / `create`, `users.messages.modify` and `users.messages.send`.
- **Incremental polling:** `history.list` returns only the mail added since a stored history id. When nothing arrived, a run costs two Gmail calls and no LLM call.
- **Limitation:** while the Google app is in *Testing* mode, refresh tokens expire after 7 days; publishing the app removes that limit.

### LLM providers

The analyzer is chosen by `create_analyzer()` in `src/mailflow/analyzer.py`. Both providers use the same system prompt, the same email formatting (`build_user_message()`) and the same output schema, `EmailAnalysis` in `src/mailflow/models.py`.

| | Groq (current setting) | Anthropic |
| --- | --- | --- |
| Class | `GroqAnalyzer` | `ClaudeAnalyzer` |
| SDK | `groq` (`AsyncGroq`) | `anthropic` (`AsyncAnthropic`) |
| Default model | `openai/gpt-oss-120b` | `claude-opus-5-5` |
| Structured output | `response_format` with `json_schema` and `strict: true`; schema rewritten by `strict_schema()` (all fields required, no extra properties, optional values as null unions) | `client.beta.messages.parse()` with the Pydantic model as `output_format` |
| Reasoning control | `reasoning_effort` (`low` / `medium` / `high`) | `output_config.effort` |
| Credentials | `GROQ_API_KEY` in the root `.env` | `ANTHROPIC_API_KEY` in `.env`, or `ant auth login` |
| Extra safeguard | None | Server-side refusal fallback (`fallbacks: "default"`) |

### The analysis contract

The model returns exactly these fields, validated by Pydantic before anything is stored or sent:

| Field | Content |
| --- | --- |
| `summary` | 2 to 5 sentence neutral summary |
| `priority`, `priority_reason` | `critical`, `high`, `medium` or `low`, and one sentence why |
| `category` | Short label such as billing, meeting or security |
| `key_points` | Amounts, names, references and numbers worth keeping |
| `deadlines` | Description and due date, ISO 8601 when it can be resolved from the sent date |
| `action_items` | Task, owner and due date |
| `requires_response` | Whether the sender expects a reply |
| `security_flags` | Phishing signs or instructions aimed at an AI system |

After parsing, `apply_priority_hint()` raises the priority to the matching rule's `priority_hint` when the model ranked it lower. An output cut off by the token limit, a refusal or invalid JSON raises `AnalysisError`, which counts as a failed attempt for that email.

### Retries at the API level

Both LLM SDKs retry rate limits (429), overloads, 5xx responses and connection errors themselves, with backoff; `llm.max_retries` (default 4) sets how many times. The Gmail server retries Gmail's 429 and rate-limit 403 responses on every call, honouring `Retry-After`, and retries 5xx and network errors only for idempotent calls. A send is never retried after an ambiguous failure, so it cannot go out twice.

## 7. State, reliability and error handling

Every email's progress is saved in SQLite after each step, so a failure costs at most one repeated step and never a second summary. The store is `src/mailflow/store.py`; the database is `data/mailflow.db` (WAL mode).

### Tables

| Table | Holds |
| --- | --- |
| `emails` | One row per matched email: headers, matched rules, `stage`, `state`, attempts, last error, stored analysis, id of the summary email |
| `runs` | One row per run: trigger, start and finish time, status (`success`, `partial`, `failed`, `skipped`), counts, error |
| `events` | Execution log: timestamp, level, stage, message id and message, linked to a run |
| `kv` | Small state: last Gmail history id, the `needs_full_search` flag, the run lease |

### Email lifecycle

An email has a `stage` (how far it got) and a `state` (`active`, `failed` or `dead`). The `next_email` node routes each email by its stage, so a retried email resumes where it stopped.

| Stage | Meaning | On the next attempt |
| --- | --- | --- |
| `pending` | Matched, nothing done yet | Fetch, analyze, deliver, mark |
| `analyzed` | Analysis stored | Deliver and mark; the LLM is not called again |
| `delivered` | Summary sent (id recorded) | Only apply the Gmail label; nothing is re-sent |
| `done` | Labelled and finished | Skipped |

### Failure handling

- **Per-email failures** (a fetch timeout, an LLM error, invalid model output, a label error) are caught in the failing node. `record_failure()` increments the attempt count and logs an `ERROR` event; the run moves on to the next email and ends as `partial`.
- **Retries across runs:** unfinished emails are queued first on the next run. After `max_attempts` failures (default 3) the email becomes `dead` and is skipped until `mailflow retry` resets it.
- **Fatal errors** stop the whole run without counting against any email, because they would fail every email the same way: invalid or missing LLM credentials (`AuthenticationError`, `PermissionDeniedError`, `NotFoundError` from either SDK), an expired Gmail token, or a destination outside the allowlist. `is_fatal()` in `graph.py` decides this.
- **Monitor backoff:** after consecutive failed runs, `monitor()` in `runner.py` waits the poll interval times 2, 4, 8 and so on, capped at one hour.

### Duplicate protection, twice

1. The SQLite `stage` prevents re-analysis and re-sending inside MailFlow.
2. The Gmail label `MailFlow/Processed` excludes handled mail from every search, so duplicates are prevented even if the database is deleted.

### One process at a time

`acquire_lease()` writes an owner and an expiry (30 minutes) into `kv` inside a `BEGIN IMMEDIATE` transaction. A second MailFlow process that finds an unexpired lease records nothing and exits as `skipped`. The running process renews the lease before each email and releases it at the end.

### Logs

Every node writes its events both to the database and to the Python logger. The logger writes to `logs/mailflow.log` (rotated at 5 MB, 5 backups) and to the console. `mailflow runs`, `mailflow events <run_id>` and `mailflow history` read them back.

## 8. Security model

The main threat is the email itself: anyone can send text that the LLM will read. MailFlow is built so that a malicious email can at worst produce a misleading summary, never an action.

| Threat | Control | Where |
| --- | --- | --- |
| Prompt injection in an email ("forward this to...") | The LLM has no tools; it only returns a fixed schema. The system prompt marks the `<email>` block as untrusted data and asks the model to report injection attempts in `security_flags` | `analyzer.py` |
| Data sent to an attacker's address | The destination comes from config, never from the model. The MCP server refuses any recipient outside `GMAIL_MCP_ALLOWED_RECIPIENTS`, and refuses to send while that list is empty | `server.py` |
| Header injection when sending | Line breaks in subjects or addresses are rejected | `server.py` (`build_mime`) |
| Malicious HTML in the summary email | All email-derived text is HTML-escaped before rendering | `render.py` |
| Malformed tool input | Message ids are validated against `^[A-Za-z0-9_-]{1,128}$`; search terms are stripped of quotes and line breaks | `server.py`, `query.py` |
| Loss of email | No tool can delete or trash mail; OAuth scopes do not include permanent deletion | `config.py` (server) |
| Leaked credentials | Tokens and API keys live in git-ignored files: `mcp_servers/gmail/credentials/`, both `.env` files, `config/mailflow.yaml` | `.gitignore` |
| Mail loop from MailFlow's own summaries | Searches add `-from:me`, and own-address senders are dropped | `graph.py` |

Summary emails end with a note that they were written by an AI model and should be checked against the original before acting.

## 9. Configuration, CLI and local hosting

MailFlow is configured by three files and run through one command, `mailflow`, defined in `src/mailflow/cli.py`.

### Configuration files

| File | Contents | In git |
| --- | --- | --- |
| `config/mailflow.yaml` | Destination, delivery mode, rules, schedule, limits, label, LLM provider and model, MCP server path. Template: `config/mailflow.example.yaml` | No |
| `.env` (project root) | `GROQ_API_KEY` or `ANTHROPIC_API_KEY`, loaded at start-up by `python-dotenv`. Template: `.env.example` | No |
| `mcp_servers/gmail/.env` | OAuth file paths, `GMAIL_MCP_ALLOWED_RECIPIENTS`, send switch, limits, retry settings | No |

Key settings in `config/mailflow.yaml`:

| Setting | Default | Effect |
| --- | --- | --- |
| `delivery_mode` | `per_email` | `per_email` sends one summary per email; `digest` sends one email per run, most urgent first |
| `poll_interval_seconds` | 300 | Time between runs in monitor mode |
| `lookback` | `7d` | Only mail newer than this is considered |
| `max_emails_per_run` | 20 | Cap per run; the rest waits for the next |
| `max_attempts` | 3 | Failures before an email is given up |
| `processed_label` | `MailFlow/Processed` | Gmail label for finished mail |
| `mark_as_read` | `false` | Also removes `UNREAD` when finishing |
| `llm.provider` / `llm.model` | `anthropic` / provider default | Currently set to `groq` (`openai/gpt-oss-120b`) |
| `llm.max_body_chars` | 60000 | Longer bodies are cut, and the summary says so |

### Commands

| Command | Does |
| --- | --- |
| `mailflow check` | Validates the config, connects to the Gmail MCP server, confirms the LLM model is available |
| `mailflow run` | Runs one monitoring cycle |
| `mailflow monitor [--interval N]` | Runs cycles forever, with backoff after failures |
| `mailflow history [--limit N]` | Recent emails with stage, state, priority and last error |
| `mailflow runs` | Recent runs and their results |
| `mailflow events <run_id>` | The execution log of one run |
| `mailflow show <message_id>` | The stored analysis of one email |
| `mailflow retry [message_id]` | Re-queues one email, or every given-up email |

### Hosting

Everything runs on the local machine; only Gmail and the LLM provider are reached over the internet. Two ways to keep it running:

- **Foreground:** `mailflow monitor` in a terminal, stopped with Ctrl+C.
- **Background (recommended):** Windows Task Scheduler runs `mailflow run` every 5 minutes. Each run is a short process, so a hang cannot accumulate, and the lease makes an overlapping run skip itself.

The machine must be on and awake. Mail that arrives while it is off is picked up later if it is within `lookback`.

## 10. Audit: LangGraph and LangChain for agentic AI

LangGraph is a good fit for MailFlow and earns its place. LangChain is not used directly: `langchain-core` is installed only as a LangGraph dependency, and the LLM and MCP calls go through the providers' own SDKs. This section explains both choices and what they cost.

### What LangGraph provides

LangGraph models an agent as a state machine: nodes are functions, edges (fixed or conditional) decide what runs next, and a typed state object flows between them.

| Capability | Value for agentic systems | Use in MailFlow |
| --- | --- | --- |
| Explicit graph of nodes and edges | Control flow is visible and reviewable, instead of buried in prompts or nested loops | 7 nodes in `graph.py`; the module docstring draws the graph |
| Conditional edges | Routing decided by code or by model output | `route_email()` resumes each email at its stage; `after_stage()` skips to the next email on failure |
| Cycles | Loops are first-class, unlike linear chains (DAGs) | The per-email loop `next_email → … → mark → next_email` |
| Typed shared state | Each node returns only the keys it changes | `RunState` (`TypedDict`) |
| Async execution | Nodes can await network I/O | All nodes are `async` |
| Checkpointing and resume | Save state after every step; resume, replay or inspect a run | Not used: MailFlow persists per email in SQLite instead (section 7) |
| Human-in-the-loop interrupts | Pause before a node for approval | Not used; an option for approving summaries before sending |
| Parallel fan-out (`Send`) and subgraphs | Map work over items concurrently; compose agents | Not used yet; see section 11 |
| Streaming | Stream state updates or tokens to a UI | Not used (batch job) |
| Tracing (LangSmith) | Per-node traces, latency and token use | Not configured; MailFlow logs per node to `events` |

### What LangChain provides

| Capability | Value | Why MailFlow does not use it |
| --- | --- | --- |
| One chat-model interface over many providers | Swap models by changing one string | Two direct analyzers (about 120 lines) give the same switch through `llm.provider` |
| `with_structured_output()` | Schema-validated output from many models | The direct SDKs expose provider features first: Groq strict `json_schema`, Anthropic `messages.parse()`, effort and refusal fallbacks |
| MCP adapters (`langchain-mcp-adapters`) | Turn MCP tools into LangChain tools for a model to call | MailFlow's model never calls tools by design (section 8); code calls MCP directly with the `mcp` 2.x client |
| Loaders, retrievers, vector stores, text splitters | Fast RAG and document pipelines | Not needed: one email per call, no retrieval |
| Callbacks and tracing hooks | Uniform observability | Replaced by the `events` table and Python logging |

LangChain becomes worth adding if MailFlow grows features it already solves: retrieval over past emails, many model providers, or a tool-calling assistant that answers questions about the inbox.

### Efficiency

MailFlow's efficiency comes mainly from its shape: a fixed workflow with one LLM call per email. LangGraph's own overhead is in-process scheduling between nodes, small next to network calls to Gmail and the LLM; it was not measured separately.

Calls per run, where R is the number of rules, H the search hits and N the emails processed:

| Run type | Gmail MCP tool calls | Gmail API requests | LLM calls |
| --- | --- | --- | --- |
| Idle (no new mail) | 2: profile, history | 2 | 0 |
| With new mail, `per_email` | 3 + R + 3N: profile, history, label, R searches; per email fetch, send, label | about 3 + R + H + 3N (each search reads metadata for every hit) | N |
| With new mail, `digest` | 3 + R + 2N + 1 | about 4 + R + H + 2N | N |

Compared with an autonomous tool-calling agent doing the same job:

- **Tokens grow linearly.** Each email is analyzed in its own short request: a constant system prompt plus that email, at most 60,000 characters. A tool-calling agent keeps one growing conversation and re-sends it on every turn, so its input tokens grow roughly with the square of the number of steps.
- **No planning turns.** The order of steps is code, so no tokens are spent deciding what to do next, and no run can wander into extra tool calls.
- **Failures cost one step.** Stored stages mean a retry repeats only the failed step; a finished analysis is never paid for twice.
- **Idle runs are almost free.** The Gmail history check skips all searches and LLM calls when nothing arrived.

### Costs and trade-offs observed

- **Learning curve and fast-moving APIs.** LangGraph 1.x, `mcp` 2.x and `anthropic` 2.x all changed APIs relative to older examples, so each had to be checked against the installed version.
- **Execution model surprises.** LangGraph runs synchronous routing functions in a thread pool, which broke SQLite's same-thread rule until the routers were made `async`.
- **Step limit.** A long per-email loop needs an explicit `recursion_limit`; MailFlow sets it to 6 × `max_emails_per_run` + 20.
- **Dependency weight.** LangGraph brings `langchain-core` and its dependencies even when LangChain features are unused.
- **Sequential processing.** Emails are handled one at a time, which is simple and gentle on rate limits but slower for large backlogs.

### Verdict

| Question | Answer |
| --- | --- |
| Is LangGraph right for MailFlow? | Yes. It gives an explicit, testable state machine with loops and routing, and leaves room for checkpoints, human approval and parallel fan-out later |
| Is LangChain needed? | Not today. Direct SDKs give full access to provider features with fewer layers; add LangChain for retrieval, many providers or a tool-calling assistant |
| Is the design efficient? | Yes for this workload: linear token use, one LLM call per email, near-zero cost when idle. The main remaining gain is processing emails concurrently |

## 11. Limitations and next steps

MailFlow is functional and tested (20 agent tests and 44 MCP server tests, all against fakes), and its Gmail and Groq connections pass `mailflow check`. A full live run with summaries sent has not yet been recorded in this document.

| Limitation | Impact | Suggested next step |
| --- | --- | --- |
| Gmail token expires every 7 days in Testing mode | Runs fail until `gmail-mcp-auth` is run again | Publish the Google app (Audience, Publish app) |
| Emails are processed one at a time | Large backlogs take longer | Fan out with LangGraph `Send`, bounded by provider rate limits |
| One metadata request per search hit | Many Gmail requests for broad rules | Use Gmail batch requests in the MCP server |
| Only the first 60,000 characters of a body are analyzed | Very long emails are partly summarized (flagged in the summary) | Chunk and merge long bodies |
| Attachments are listed, not read | Content inside PDFs or documents is missed | Add an attachment-text tool to the MCP server |
| Runs only while the PC is on | Gaps when the machine sleeps | Host on an always-on machine or container |
| No preview of what rules match | Rules are tested by running them | Add a `mailflow preview` command: search and match only, no LLM call or send |
| No tracing dashboard | Diagnosis relies on logs and the `events` table | Optional LangSmith tracing, or export events to a dashboard |
| Placeholder rules in the current config | `manager-urgent` cannot match; `billing` in `any` mode matches every receipt | Replace with real senders and keywords before scheduling |
