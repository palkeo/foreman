# Foreman Dashboard

A read-only web dashboard for monitoring Foreman sessions in real-time.

## Quick Start

```bash
uv run foreman-dashboard
```

Opens at http://127.0.0.1:8099 by default.

## What It Does

The dashboard reads Foreman's JSONL session logs and presents them as a live-updating web UI. It shows:

- **Waiting sessions** — prominently highlighted at the top when a session needs your input
- **Active sessions** — with live tool activity feeds (which files are being read, commands being run, etc.)
- **Completed sessions** — faded, with final status (completed, error, timeout)
- **Merge request links** — extracted from session chat history
- **Cost tracking** — per-session and daily totals
- **User/status filters** and search

The frontend polls the API every 3 seconds, no WebSocket needed.

## Configuration

Create `~/.config/foreman/dashboard.toml`:

```toml
# Auth token — required for all API and page requests when set
token = "your-secret-token"

# Listen address (default: 127.0.0.1)
host = "127.0.0.1"

# Listen port (default: 8099)
port = 8099

# Path to foreman logs (auto-detected if omitted)
logs_dir = "/home/you/foreman-logs"
```

All config values can be overridden via CLI flags.

## CLI Options

```
--host HOST     Host to bind to (default: config or 127.0.0.1)
--port PORT     Port to serve on (default: config or 8099)
--logs-dir DIR  Path to foreman logs directory (default: auto-detect)
--token TOKEN   Auth token for API access (default: from config file)
```

To expose the dashboard on your network:

```bash
uv run foreman-dashboard --host 0.0.0.0 --token mysecret
```

## Authentication

When a token is configured (via config file or `--token`), the dashboard uses HTTP Basic Auth. Your browser will prompt for credentials — use any username and the token as the password.

For programmatic API access, you can also use a Bearer token: `Authorization: Bearer <token>`.

Without a token, the dashboard is open to anyone who can reach it — which is fine when bound to localhost.

## Log Discovery

The server looks for JSONL session logs in these locations (in order):

1. `~/foreman-logs/`
2. `~/.local/share/foreman/logs/`

Logs are expected in the standard Foreman layout: `YYYY/MM/DD/<session-name>.jsonl`.

## Architecture

```
src/foreman/dashboard/
├── __init__.py        # Module marker
├── __main__.py        # CLI entrypoint (argparse)
├── server.py          # HTTP server + JSON API (stdlib only)
├── log_parser.py      # JSONL session log parser
├── README.md          # This file
└── static/
    ├── index.html     # Page structure
    ├── style.css      # Styles
    ├── app.js         # Frontend logic (polling, rendering)
    └── favicon.svg    # Tab icon
```

**Zero external dependencies** — the backend uses only Python stdlib (`http.server`, `json`, `tomllib`). The frontend is vanilla HTML/CSS/JS with no frameworks.

## API

### `GET /api/sessions`

Returns all sessions as JSON, grouped by status.

Query parameters:

| Param    | Description                          | Default |
|----------|--------------------------------------|---------|
| `days`   | How many days of logs to scan (max 30) | `1`   |
| `user`   | Filter by username                   | all     |
| `status` | Filter: `active`, `waiting`, `completed`, or `all` | `all` |

Response shape:

```json
{
  "waiting": [...],
  "active": [...],
  "completed": [...],
  "users": ["alice", "bob"],
  "stats": {
    "active_count": 3,
    "waiting_count": 1,
    "completed_count": 12,
    "total_cost_usd": 4.57
  }
}
```

### `GET /api/session/<name>`

Returns detailed info for a single session, including a full conversation timeline.

Response includes all fields from the list endpoint plus:

```json
{
  "timeline": [
    {"ts": "...", "kind": "user", "content": "...", "author": "alice"},
    {"ts": "...", "kind": "tool", "tool_name": "Bash", "tool_detail": "npm run build"},
    {"ts": "...", "kind": "agent", "content": "Done! Build succeeded."}
  ]
}
```

## Development & Testing

### Run with mock data

```bash
bash tests/dashboard/run_dev_server.sh
```

This generates mock session logs in a temp directory and starts the server on http://127.0.0.1:8098.

### Run with real data

```bash
uv run foreman-dashboard --logs-dir ~/foreman-logs
```

### Run tests

```bash
uv run pytest tests/dashboard/ -v
```

The test suite includes:
- **Log parser tests** — parsing active/waiting/completed/error sessions, MR extraction, edge cases
- **Server tests** — API endpoints, filtering, authentication, static file serving, directory traversal prevention
- **Mock data generator** — `tests/dashboard/mock_sessions.py` creates realistic JSONL session logs
