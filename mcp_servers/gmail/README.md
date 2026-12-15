# MailFlow Gmail MCP Server

The Email Integration Layer of MailFlow: a standalone [Model Context Protocol](https://modelcontextprotocol.io)
server that gives an agent controlled access to one Gmail mailbox. It knows nothing about LLMs or
summaries. The MailFlow agent decides *what* to do, and this server handles talking to Gmail.

```
MailFlow agent (LangGraph) ──MCP (stdio / HTTP)──► gmail-mcp ──Gmail API──► Gmail
```

## Tools

| Tool | Purpose |
|---|---|
| `gmail_get_profile` | Account address, totals and current `history_id` (health check, polling baseline) |
| `gmail_search_messages` | Filter by senders, subject keywords (`any`/`all`), dates, labels, unread; returns headers plus a local `match` check |
| `gmail_get_message` | Full message: recipients, readable body (HTML converted to text), attachment list, truncation flag |
| `gmail_list_history` | Ids of messages added since a stored history id (cheap incremental polling; reports `history_expired`) |
| `gmail_list_labels` | All labels and ids |
| `gmail_ensure_label` | Get or create a label such as `MailFlow/Processed` |
| `gmail_modify_labels` | Add/remove labels by name or id (mark processed, mark read via `UNREAD`) |
| `gmail_send_email` | Send plain-text (plus optional HTML) mail to allowlisted recipients only |

A typical monitoring cycle: search with `exclude_labels=["MailFlow/Processed"]`, then fetch each match,
summarize it, send the summary, and finally label the message as processed. The label means
duplicate protection still works if the agent's own database is lost.

## Safety

- **Recipient allowlist.** Email bodies are untrusted, and a prompt-injected email could try to make the
  agent forward data. `gmail_send_email` only delivers to `GMAIL_MCP_ALLOWED_RECIPIENTS`, and refuses to
  send while that list is empty. Header injection (line breaks in subject or addresses) is rejected.
- **No deletion.** No tool trashes or deletes mail.
- **Safe retries.** Rate limits (429 / `rateLimitExceeded`) are always retried with exponential backoff and
  jitter, honouring `Retry-After`. Server and network errors are retried only for idempotent calls. A send
  is never retried after an ambiguous failure, so a summary can't go out twice.
- **Logs go to stderr**, so they never corrupt the stdio protocol stream.

## Setup

1. In Google Cloud Console, enable the **Gmail API**, configure the OAuth consent screen (add yourself as a
   test user), and create an **OAuth client ID** of type *Desktop app*. Download the JSON to
   `credentials/credentials.json`.
2. Install:
   ```bash
   cd mcp_servers/gmail
   python -m venv .venv && .venv/Scripts/activate   # source .venv/bin/activate on Linux/macOS
   pip install -e ".[dev]"
   cp .env.example .env   # then set GMAIL_MCP_ALLOWED_RECIPIENTS
   ```
3. Authorize once (opens a browser and stores `credentials/token.json`):
   ```bash
   gmail-mcp-auth
   ```
4. Run:
   ```bash
   gmail-mcp                                   # stdio
   gmail-mcp --transport streamable-http --port 8765
   ```

Scopes: `gmail.modify` (read and labels) and `gmail.send`. `credentials/` and `.env` are git-ignored.
Keep them private.

### Connecting a client

```json
{
  "mcpServers": {
    "mailflow-gmail": {
      "command": "C:/path/to/MailFlow/mcp_servers/gmail/.venv/Scripts/gmail-mcp.exe",
      "cwd": "C:/path/to/MailFlow/mcp_servers/gmail"
    }
  }
}
```

From LangGraph, use `langchain-mcp-adapters` with the same command (`transport: "stdio"`).

## Configuration

All settings are environment variables prefixed `GMAIL_MCP_` (or a `.env` file). See `.env.example`.

## Tests

```bash
pytest
```

The tests use an in-memory fake of the Gmail client, so they need no network or credentials.
