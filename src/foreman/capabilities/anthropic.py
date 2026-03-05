"""Anthropic LLM capability: Transparent MITM proxy to api.anthropic.com.

Provides credential injection (API key) and LLM response logging
(thoughts, tool calls, token usage) via the transparent proxy.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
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
from foreman.config import AnthropicConfig

logger = logging.getLogger(__name__)

class AnthropicCapability(Capability):
    """Proxies LLM requests to the Anthropic API via transparent MITM proxy."""

    def __init__(self, name: str, **kwargs: Any) -> None:
        self.name = name
        self.config = AnthropicConfig(**kwargs)
        parsed = urlparse(self.config.upstream_url)
        self._domain = parsed.hostname or "api.anthropic.com"

    def env_vars(self, ctx: SetupContext) -> dict[str, str]:
        return {
            "ANTHROPIC_API_KEY": ctx.session.secret,
            "ANTHROPIC_BASE_URL": self.config.upstream_url,
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

    def matches(
        self,
        host: str,
        method: str,
        path: str,
    ) -> bool:
        if host != self._domain:
            return False
        if not path.startswith("/v1/"):
            return False
        return method.upper() == "POST"

    # --- Transparent proxy handler interface ---

    def forward_request(self, ctx: RequestContext) -> bool:
        """Inject Anthropic API credentials.  Always buffers responses."""
        api_key = self.config.get_api_key()

        logger.debug(
            "LLM proxy request for %s: path=%s\n%s",
            ctx.session.name,
            ctx.path,
            ctx.body.decode(errors="replace"),
        )

        # Forward relevant client headers
        forwarded = (
            "content-type",
            "anthropic-version",
            "anthropic-beta",
            "accept",
            "user-agent",
            "x-app",
            "anthropic-dangerous-direct-browser-access",
        )
        # Keep only forwarded headers + inject auth
        filtered: dict[str, str] = {}
        for key in forwarded:
            if key in ctx.headers:
                filtered[key] = ctx.headers[key]

        filtered["x-api-key"] = api_key

        # Replace all headers with our filtered set
        ctx.headers.clear()
        ctx.headers.update(filtered)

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
            "LLM proxy response for %s: status=%d\n%s",
            ctx.session.name,
            status,
            resp_body.decode(errors="replace"),
        )

        # Log assistant thoughts/tool calls from the main conversation.
        # Claude Code sends sidecar requests (policy prefix checks, file
        # path extraction) that use the same /v1/messages endpoint but
        # carry no tools — skip those to keep logs readable.
        is_main = (
            ctx.path.startswith("/v1/messages")
            and "/count_tokens" not in ctx.path
            and status == 200
            and _has_tools(ctx.body)
        )
        if is_main:
            _log_tool_results(ctx.session, ctx.body)
            _try_log_response(ctx.session, resp_body)
            _emit_llm_api_call(ctx.session, ctx.body, resp_body, api_duration)


# ---------------------------------------------------------------------------
# Response logging helpers
# ---------------------------------------------------------------------------


def _log_response_json(session: Any, resp_data: dict) -> None:
    """Log assistant thoughts and tool calls from a non-streaming response."""
    if resp_data.get("type") != "message":
        return
    for block in resp_data.get("content", []):
        block_type = block.get("type")
        if block_type == "text":
            text = _clean_thought(block.get("text", ""))
            if text:
                preview = truncate(text, 500)
                logger.info("[%s] thought: %s", session.name, preview)
                session.audit_log.log("thought", text=text)
        elif block_type == "tool_use":
            log_tool_use(session, block.get("name", "?"), block.get("input", {}))


def _log_response_sse(session: Any, raw: bytes) -> None:
    """Log assistant thoughts and tool calls from a streaming SSE response."""
    text_blocks: dict[int, list[str]] = {}
    tool_names: dict[int, str] = {}
    tool_inputs: dict[int, list[str]] = {}

    for event_type, data in _parse_sse(raw):
        if event_type == "content_block_start":
            idx = data.get("index", 0)
            cb = data.get("content_block", {})
            if cb.get("type") == "tool_use":
                tool_names[idx] = cb.get("name", "?")
                tool_inputs[idx] = []
            elif cb.get("type") == "text":
                text_blocks[idx] = []

        elif event_type == "content_block_delta":
            idx = data.get("index", 0)
            delta = data.get("delta", {})
            if delta.get("type") == "text_delta" and idx in text_blocks:
                text_blocks[idx].append(delta.get("text", ""))
            elif delta.get("type") == "input_json_delta" and idx in tool_inputs:
                tool_inputs[idx].append(delta.get("partial_json", ""))

    # Log accumulated text blocks
    for idx in sorted(text_blocks):
        text = _clean_thought("".join(text_blocks[idx]))
        if text:
            logger.info(
                "[%s] thought: %s",
                session.name,
                truncate(text, 500),
            )
            session.audit_log.log("thought", text=text)

    # Log tool calls
    for idx in sorted(tool_names):
        name = tool_names[idx]
        raw_json = "".join(tool_inputs.get(idx, []))
        try:
            inp = json.loads(raw_json) if raw_json else {}
        except json.JSONDecodeError:
            inp = {}
        log_tool_use(session, name, inp)


def _parse_sse(raw: bytes):
    """Yield (event_type, data_dict) from SSE bytes."""
    event_type = ""
    data_lines: list[str] = []

    for line in raw.decode(errors="replace").splitlines():
        if line.startswith("event: "):
            event_type = line[7:].strip()
        elif line.startswith("data: "):
            data_lines.append(line[6:])
        elif line == "" and data_lines:
            raw_data = "".join(data_lines)
            with contextlib.suppress(json.JSONDecodeError):
                yield event_type, json.loads(raw_data)
            event_type = ""
            data_lines = []


# Claude Code internal metadata tags to filter from thought logs
_NOISE_PATTERN = re.compile(
    r"<is_displaying_contents>.*?</is_displaying_contents>"
    r"|<filepaths>.*?</filepaths>",
    re.DOTALL,
)


def _clean_thought(text: str) -> str:
    """Remove Claude Code internal metadata from thought text."""
    return _NOISE_PATTERN.sub("", text).strip()


def _log_tool_results(session: Any, request_body: bytes) -> None:
    """Log tool results (command outputs) from the request sent to Anthropic.

    Tool outputs are included in the user messages as ``tool_result`` blocks.
    We log a truncated preview so operators can see what the agent observed
    without having to dig through the full DEBUG-level request dumps.
    """
    try:
        data = json.loads(request_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    # Tool results are in the last user message
    for msg in reversed(data.get("messages", [])):
        if msg.get("role") != "user":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            break
        for block in content:
            if block.get("type") != "tool_result":
                continue
            result = block.get("content", "")
            # content may be a list if multiple tools are called at once
            if isinstance(result, list):
                result = "\n".join(
                    part.get("text", "") for part in result if isinstance(part, dict)
                )
            error = " (error)" if block.get("is_error") else ""
            logger.info(
                "[%s] result%s: %s",
                session.name,
                error,
                truncate(result, 1000),
            )
            session.audit_log.log(
                "tool_result",
                content=result,
                is_error=block.get("is_error", False),
            )
        break


def _has_tools(request_body: bytes) -> bool:
    """Check if a request body contains a non-empty tools list.

    Claude Code sends sidecar requests (policy prefix checks, file path
    extraction) with ``"tools": []``.  Only the main conversation carries
    actual tool definitions, so this distinguishes the two.
    """
    try:
        return bool(json.loads(request_body).get("tools"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return True  # if we can't parse, log it anyway


def _try_log_response(session: Any, resp_body: bytes) -> None:
    """Try to parse and log the response, logging raw body on failure."""
    try:
        data = json.loads(resp_body)
        _log_response_json(session, data)
        return
    except (json.JSONDecodeError, UnicodeDecodeError):
        pass

    # Try SSE format
    try:
        if b"event:" in resp_body:
            _log_response_sse(session, resp_body)
            return
    except Exception:
        pass

    # Couldn't parse either format
    logger.warning(
        "[%s] unparseable LLM response (%d bytes): %s",
        session.name,
        len(resp_body),
        resp_body.decode(errors="replace"),
    )


# ---------------------------------------------------------------------------
# LLM metrics: timing + token usage
# ---------------------------------------------------------------------------


def _extract_usage_json(resp_body: bytes) -> dict | None:
    """Extract usage from a non-streaming JSON response.

    Anthropic JSON responses include a top-level ``usage`` object::

        {
          "usage": {
            "input_tokens": 25,
            "output_tokens": 150,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0
          }
        }
    """
    try:
        data = json.loads(resp_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    usage = data.get("usage")
    if isinstance(usage, dict):
        return usage
    return None


def _extract_usage_sse(resp_body: bytes) -> dict | None:
    """Extract usage from a streaming SSE response.

    In SSE streams, token counts are split across two events:

    - ``message_start`` carries ``message.usage`` with ``input_tokens``
      (and cache fields).
    - ``message_delta`` carries ``usage`` with ``output_tokens``.

    We merge both into a single dict.
    """
    usage: dict = {}
    for event_type, data in _parse_sse(resp_body):
        if event_type == "message_start":
            msg_usage = data.get("message", {}).get("usage", {})
            if isinstance(msg_usage, dict):
                usage.update(msg_usage)
        elif event_type == "message_delta":
            delta_usage = data.get("usage", {})
            if isinstance(delta_usage, dict):
                usage.update(delta_usage)
    return usage if usage else None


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
        provider="anthropic",
        model=model,
        api_duration=api_duration,
        usage=usage,
    )
