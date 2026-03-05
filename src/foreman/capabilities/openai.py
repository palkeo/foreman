"""OpenAI-compatible LLM capability: Transparent MITM proxy to a LiteLLM gateway.

Provides credential injection and LLM response logging via the transparent proxy.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

from foreman.capabilities import Capability, RequestContext, SetupContext
from foreman.capabilities.llm_logging_utils import (
    extract_model,
    log_llm_api_call,
    log_tool_use,
    truncate,
)
from foreman.config import OpenAIConfig

logger = logging.getLogger(__name__)


class OpenAICapability(Capability):
    """Proxies LLM requests to an OpenAI-compatible API (e.g. LiteLLM gateway)."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self.config = OpenAIConfig(**kwargs)
        parsed = urlparse(self.config.base_url)
        self._domain = parsed.hostname or ""

    def env_vars(self, ctx: SetupContext) -> dict[str, str]:
        return {
            "OPENAI_API_KEY": ctx.session.secret,
            "OPENAI_BASE_URL": self.config.base_url,
            "OPENAI_MODEL": self.config.model,
        }

    def matches(
        self,
        host: str,
        method: str,
        path: str,
    ) -> bool:
        if not self._domain or host != self._domain:
            return False
        # Only match OpenAI API paths — don't inject credentials to
        # admin endpoints or other services on the same host.
        return path.startswith("/v1/") or path.startswith("/api/")

    # --- Transparent proxy handler interface ---

    def forward_request(self, ctx: RequestContext) -> bool:
        """Inject OpenAI API key.  Always buffers responses."""
        ctx.headers["authorization"] = f"Bearer {self.config.api_key}"

        logger.debug(
            "OpenAI proxy request for %s: %s %s\n%s",
            ctx.session.name,
            ctx.method,
            ctx.path,
            ctx.body.decode(errors="replace"),
        )

        ctx.extras["upstream_start"] = time.monotonic()
        return True

    def relay_response(
        self,
        ctx: RequestContext,
        status: int,
        response_body: bytes | None,
        response_bytes: int,
    ) -> None:
        """Log LLM response: thoughts, tool calls, token usage."""
        api_duration = time.monotonic() - ctx.extras.get("upstream_start", 0.0)
        resp_body = response_body or b""

        logger.debug(
            "OpenAI proxy response for %s: status=%d\n%s",
            ctx.session.name,
            status,
            resp_body.decode(errors="replace"),
        )

        # Log main conversation requests (those with tools or model set)
        if ctx.method == "POST" and status == 200:
            _log_tool_results(ctx.session, ctx.body)
            _try_log_response(ctx.session, resp_body)
            _emit_llm_api_call(ctx.session, ctx.body, resp_body, api_duration)


# ---------------------------------------------------------------------------
# Logging helpers
# ---------------------------------------------------------------------------


def _log_tool_results(session: Any, request_body: bytes) -> None:
    """Log tool results from the latest turn only.

    OpenAI sends the full conversation history with each request.
    We only log tool messages that appear after the last assistant
    message to avoid re-logging results from previous turns.
    """
    try:
        data = json.loads(request_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return

    messages = data.get("messages", [])

    # Find the last assistant message index
    last_assistant = -1
    for i, msg in enumerate(messages):
        if msg.get("role") == "assistant":
            last_assistant = i

    # Only log tool results after the last assistant message
    for msg in messages[last_assistant + 1 :]:
        if msg.get("role") != "tool":
            continue
        result = msg.get("content", "")
        logger.info(
            "[%s] result: %s",
            session.name,
            truncate(result, 1000),
        )
        session.audit_log.log("tool_result", content=result)


def _try_log_response(session: Any, resp_body: bytes) -> None:
    """Log assistant response content for audit.

    Handles both JSON (non-streaming) and SSE (streaming) responses.
    """
    # Try JSON first
    try:
        data = json.loads(resp_body)
        _log_response_json(session, data)
        return
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass

    # Try SSE format
    if b"data:" in resp_body:
        _log_response_sse(session, resp_body)


def _log_response_json(session: Any, data: dict) -> None:
    """Log from a non-streaming JSON response."""
    # OpenAI chat completions format
    choices = data.get("choices", [])
    for choice in choices:
        message = choice.get("message", {})

        reasoning = message.get("reasoning_content") or message.get("reasoning")
        if reasoning:
            logger.info("[%s] thought: %s", session.name, truncate(reasoning, 500))
            session.audit_log.log("thought", text=reasoning)

        content = message.get("content", "")
        if content:
            logger.info("[%s] thought: %s", session.name, truncate(content, 500))
            session.audit_log.log("thought", text=content)

        # Log tool calls
        for tc in message.get("tool_calls", []):
            _log_tool_call_json(session, tc)

    # Responses API format (output array)
    for output in data.get("output", []):
        if output.get("type") == "message":
            for part in output.get("content", []):
                if part.get("type") == "output_text":
                    text = part.get("text", "")
                    if text:
                        logger.info(
                            "[%s] thought: %s", session.name, truncate(text, 500)
                        )
                        session.audit_log.log("thought", text=text)
        elif output.get("type") == "function_call":
            name = output.get("name", "?")
            args_raw = output.get("arguments", "{}")
            try:
                inp = json.loads(args_raw) if args_raw else {}
            except json.JSONDecodeError:
                inp = {}
            log_tool_use(session, name, inp)


def _log_tool_call_json(session: Any, tc: dict) -> None:
    """Log a single tool_call object from a chat completions response."""
    func = tc.get("function", {})
    name = func.get("name", "?")
    args_raw = func.get("arguments", "{}")
    try:
        inp = json.loads(args_raw) if args_raw else {}
    except json.JSONDecodeError:
        inp = {}
    log_tool_use(session, name, inp)


def _log_response_sse(session: Any, raw: bytes) -> None:
    """Log tool calls and text from a streaming SSE response.

    OpenAI SSE format sends deltas with incremental tool call arguments
    and content text.  We accumulate them and log the final result.
    """
    content_parts: list[str] = []
    # tool_calls keyed by index: {idx: {"name": str, "arguments": [str]}}
    tool_calls: dict[int, dict] = {}

    for line in raw.decode(errors="replace").splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            break
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue

        for choice in data.get("choices", []):
            delta = choice.get("delta", {})

            # Accumulate reasoning and content text — both logged as
            # thought (intermediate assistant text between tool calls)
            reasoning = delta.get("reasoning_content") or delta.get("reasoning")
            if reasoning:
                content_parts.append(reasoning)

            text = delta.get("content")
            if text:
                content_parts.append(text)

            # Accumulate tool calls
            for tc in delta.get("tool_calls", []):
                idx = tc.get("index", 0)
                if idx not in tool_calls:
                    tool_calls[idx] = {"name": "", "arguments": []}
                func = tc.get("function", {})
                if "name" in func:
                    tool_calls[idx]["name"] = func["name"]
                if "arguments" in func:
                    tool_calls[idx]["arguments"].append(func["arguments"])

    # Log accumulated content as thought (intermediate assistant text)
    if content_parts:
        text = "".join(content_parts)
        logger.info("[%s] thought: %s", session.name, truncate(text, 500))
        session.audit_log.log("thought", text=text)

    # Log accumulated tool calls
    for idx in sorted(tool_calls):
        tc = tool_calls[idx]
        name = tc["name"] or "?"
        args_raw = "".join(tc["arguments"])
        try:
            inp = json.loads(args_raw) if args_raw else {}
        except json.JSONDecodeError:
            inp = {}
        log_tool_use(session, name, inp)


# ---------------------------------------------------------------------------
# LLM metrics: timing + token usage
# ---------------------------------------------------------------------------


def _normalize_openai_usage(usage: dict) -> dict | None:
    """Normalise OpenAI usage keys to ``input_tokens`` / ``output_tokens``.

    Chat Completions uses ``prompt_tokens`` / ``completion_tokens``;
    the Responses API uses ``input_tokens`` / ``output_tokens``.
    """
    result: dict[str, int] = {}
    if "prompt_tokens" in usage:
        result["input_tokens"] = usage["prompt_tokens"]
    elif "input_tokens" in usage:
        result["input_tokens"] = usage["input_tokens"]
    if "completion_tokens" in usage:
        result["output_tokens"] = usage["completion_tokens"]
    elif "output_tokens" in usage:
        result["output_tokens"] = usage["output_tokens"]
    return result if result else None


def _extract_usage_json(resp_body: bytes) -> dict | None:
    """Extract usage from a non-streaming JSON response.

    OpenAI chat completions include a top-level ``usage`` object::

        {
          "usage": {
            "prompt_tokens": 25,
            "completion_tokens": 150,
            "total_tokens": 175
          }
        }

    The Responses API uses ``input_tokens`` / ``output_tokens``.
    Both are normalised to ``input_tokens`` / ``output_tokens``.
    """
    try:
        data = json.loads(resp_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None
    return _normalize_openai_usage(usage)


def _extract_usage_sse(resp_body: bytes) -> dict | None:
    """Extract usage from a streaming SSE response.

    OpenAI SSE streams may include usage in the final ``data:`` chunk
    (when ``stream_options.include_usage`` is set).  The ``usage``
    object appears in the last chunk before ``data: [DONE]``.
    """
    usage: dict | None = None
    for line in resp_body.decode(errors="replace").splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            break
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            continue
        chunk_usage = data.get("usage")
        if isinstance(chunk_usage, dict) and chunk_usage:
            usage = chunk_usage
    if usage is None:
        return None
    return _normalize_openai_usage(usage)


def _emit_llm_api_call(
    session: Any,
    request_body: bytes,
    resp_body: bytes,
    api_duration: float,
) -> None:
    """Extract usage from the response and emit an ``llm_api_call`` event."""
    model = extract_model(request_body)

    # Try JSON, then SSE
    usage = _extract_usage_json(resp_body)
    if usage is None:
        usage = _extract_usage_sse(resp_body)

    log_llm_api_call(
        session,
        provider="openai",
        model=model,
        api_duration=api_duration,
        usage=usage,
    )
