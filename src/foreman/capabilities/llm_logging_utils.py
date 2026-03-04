"""Shared logging helpers for LLM capability modules (Anthropic, OpenAI).

Both the Anthropic and OpenAI proxy modules need to log tool calls and
assistant output in a concise, consistent format.  This module provides
the common helpers so each capability only implements the parts that are
specific to its wire format (SSE parsing, message structure, etc.).
"""

from __future__ import annotations

import json
import logging
from typing import Any

from foreman.pricing import estimate_cost

logger = logging.getLogger(__name__)

# Set to True to log full request/response bodies for LLM API calls.
# When False (the default), bodies are truncated to a short preview.
LOG_FULL_BODY = False


def truncate(text: str, length: int) -> str:
    """Flatten newlines and truncate for single-line log output."""
    flat = text.replace("\n", " ").replace("\r", "")
    if len(flat) > length:
        return flat[:length] + "..."
    return flat


def body_preview(raw: bytes) -> str:
    """Decode a request/response body for logging.

    Returns the full text when ``LOG_FULL_BODY`` is enabled, otherwise
    only the first 16 characters.
    """
    text = raw.decode(errors="replace")
    if LOG_FULL_BODY:
        return text
    return truncate(text, 16)


def log_tool_use(session: Any, name: str, inp: dict) -> None:
    """Log a single tool call concisely.

    Dispatches on the tool *name* (case-insensitive) to produce a
    human-friendly one-liner.  The original casing is preserved in the
    log output.
    """
    session.audit_log.log("tool_use", name=name, input=inp)
    key = name.lower()
    if key == "bash":
        cmd = inp.get("command", "")
        logger.info("[%s] tool: %s: %s", session.name, name, truncate(cmd, 500))
    elif key == "read":
        logger.info("[%s] tool: %s %s", session.name, name, inp.get("file_path", "?"))
    elif key == "write":
        path = inp.get("file_path", "?")
        content = inp.get("content", "")
        logger.info(
            "[%s] tool: %s %s (%d chars)", session.name, name, path, len(content)
        )
    elif key == "edit":
        logger.info("[%s] tool: %s %s", session.name, name, inp.get("file_path", "?"))
    elif key == "glob":
        logger.info("[%s] tool: %s %s", session.name, name, inp.get("pattern", "?"))
    elif key == "grep":
        logger.info(
            "[%s] tool: %s %s in %s",
            session.name,
            name,
            inp.get("pattern", "?"),
            inp.get("path", "."),
        )
    elif key == "task":
        desc = inp.get("description", inp.get("prompt", "?"))
        logger.info("[%s] tool: %s: %s", session.name, name, truncate(desc, 500))
    else:
        logger.info("[%s] tool: %s", session.name, name)


# ---------------------------------------------------------------------------
# LLM API call helpers (shared between Anthropic and OpenAI)
# ---------------------------------------------------------------------------


def extract_model(request_body: bytes) -> str:
    """Extract the model name from the request body."""
    try:
        return json.loads(request_body).get("model", "")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""


def log_llm_api_call(
    session: Any,
    *,
    provider: str,
    model: str,
    api_duration: float,
    usage: dict | None,
) -> None:
    """Log an LLM API call (timing + token usage) to the audit log.

    Emits an ``llm_api_call`` audit event with:

    - ``duration_s``: wall-clock time for the upstream API call
    - ``model``: model name from the request
    - ``provider``: ``"anthropic"`` or ``"openai"``
    - ``input_tokens``, ``output_tokens``: token counts
    - ``cache_creation_input_tokens``, ``cache_read_input_tokens``
      (Anthropic only, when non-zero)

    *usage* should be a dict with at least ``input_tokens`` and
    ``output_tokens`` keys, or ``None`` when usage could not be
    extracted from the response.

    No derived throughput metric is logged — ``duration_s`` includes
    both input processing (TTFT) and output generation, so
    ``output_tokens / duration_s`` would be misleading.  Consumers
    can compute whatever ratio they need from the raw fields.
    """
    fields: dict[str, Any] = {
        "provider": provider,
        "model": model,
        "duration_s": round(api_duration, 3),
    }
    if usage:
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        fields["input_tokens"] = input_tokens
        fields["output_tokens"] = output_tokens
        # Anthropic cache fields (only included when non-zero)
        for key in ("cache_creation_input_tokens", "cache_read_input_tokens"):
            val = usage.get(key, 0)
            if val:
                fields[key] = val

        # Estimated cost from the pricing table.
        cost = estimate_cost(
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
            cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
        )
        if cost is not None:
            fields["estimated_cost_usd"] = round(cost, 6)
            session.total_cost_usd += cost

    logger.info(
        "[%s] llm_api_call: model=%s duration=%.2fs tokens_in=%s tokens_out=%s",
        session.name,
        model,
        api_duration,
        fields.get("input_tokens", "?"),
        fields.get("output_tokens", "?"),
    )
    session.audit_log.log("llm_api_call", **fields)
