# Cron Jobs

This directory contains cron job definitions for Foreman.

Each `.md` file (except this README) defines a scheduled job that runs a
Foreman session on a cron schedule.

## File Format

```markdown
---
name: my-job
description: What this job does
cron: 0 9 * * *
profile: red
timeout: 600
enabled: true
---

The rest of the file is the prompt that will be sent to the agent.
You can use the full markdown here.
```

### Frontmatter Fields

| Field         | Required | Default | Description                                    |
|---------------|----------|---------|------------------------------------------------|
| `name`        | yes      | —       | Unique job identifier (alphanumeric + hyphens) |
| `description` | no       | `""`    | Human-readable description                     |
| `cron`        | yes      | —       | Standard cron expression (5 fields)            |
| `profile`     | yes      | —       | Foreman profile name to use                    |
| `timeout`     | no       | `600`   | Max session runtime in seconds                 |
| `enabled`     | no       | `true`  | Set to `false` to disable without deleting     |

### Cron Expression

Standard 5-field cron: `minute hour day-of-month month day-of-week`

Examples:
- `0 9 * * *` — daily at 09:00
- `*/30 * * * *` — every 30 minutes
- `0 9 * * 1` — every Monday at 09:00
- `0 */6 * * *` — every 6 hours
