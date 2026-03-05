# Session Log Format Reference

Session logs are stored as JSONL (one JSON object per line) at:
```
~/foreman-logs/YYYY/MM/DD/<session-name>.jsonl
```

## Live Files

Log files are **append-only and grow in real time** while a session is active. A file you read may have new lines appended moments later. To determine whether a session has ended, look for a **terminal event** — one of:

- `session_end` — normal completion
- `timeout` — session timed out
- `phonehome_logs` — session crashed or was killed (OOM, etc.)
- `agent_end_session` — agent voluntarily ended

**If none of these events are present, the session is likely still running** and the log file will continue to grow. Do not assume a session is dead just because the last event is old or the file appears to stop mid-operation — the agent may be blocked on a long-running tool call (e.g. a multi-minute nix build) with no log output until it completes.

## Event Types

Every line has `ts` (ISO8601 timestamp) and `event` (string).

### session_start
```json
{"ts": "...", "event": "session_start", "name": "default-web-5", "integration": "web", "key": ["session-123"], "template": "foreman-template-anthropic"}
```

### prompt
System prompt sent to the agent. `prompt` field is a (potentially large) string.

### user_message
```json
{"ts": "...", "event": "user_message", "message": {"author": "alice", "timestamp": "2026-02-12 10:00", "content": "..."}}
```

### thought
Agent chain of thought, MITM-ed by the LLM capability (direct API path, not phonehome). `text` field (string). This is distinct from `agent_message` with `type: "intermediate_message"`, which comes from the phonehome script.

### tool_use
```json
{"ts": "...", "event": "tool_use", "name": "Bash", "input": {"command": "ls", "description": "List files"}}
```
Tool names: Bash, Read, Write, Edit, Grep, Glob, Task, WebFetch, WebSearch, TodoWrite, NotebookEdit, etc.

### tool_result
```json
{"ts": "...", "event": "tool_result", "content": "...", "is_error": false}
```

### agent_message
Agent response sent by the phonehome script. Key fields:
- `type`: "final_message" or "intermediate_message"
- `message`: response text
- `num_turns`: cumulative turn count
- `total_cost_usd`: cumulative session cost
- `duration_ms`, `duration_api_ms`: timing
- `usage`: `{input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens, ...}`

### session_end
```json
{"ts": "...", "event": "session_end", "reason": "completed"}
```
If `reason` is `"error"`, an `error` field contains the traceback.

### phonehome_logs
Container systemd/journal logs, **only included when the session ended abnormally**. `logs` field is a newline-separated string of log lines. If this event is present, the session crashed or was killed (e.g. OOM).
```json
{"ts": "...", "event": "phonehome_logs", "logs": "...systemd[1]: foreman-phonehome.service: Failed with result 'oom-kill'.\n..."}
```
The analysis scripts unconditionally surface the last 10 log lines when this event is present.

### context_compaction
Logged when the Claude SDK's automatic context window compaction is triggered.
The SDK replaces the full conversation history with a summary when the context
approaches the model's limit. This causes the agent to lose track of its
immediate task.
```json
{"ts": "...", "event": "context_compaction"}
```

### Other events
- `timeout_warning`: `threshold`, `remaining` (seconds)
- `timeout`: session timed out, `container` field
- `agent_end_session`: agent voluntarily ended
- `verbosity`: `verbosity` ("show_final" or "show_intermediate")
- `channel_error`: `message`
