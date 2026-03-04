"""Tests for LLM API call logging (timing + token usage)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from foreman.capabilities.anthropic import (
    _emit_llm_api_call as anthropic_emit_llm_api_call,
)
from foreman.capabilities.anthropic import (
    _extract_usage_json as anthropic_extract_usage_json,
)
from foreman.capabilities.anthropic import (
    _extract_usage_sse as anthropic_extract_usage_sse,
)
from foreman.capabilities.llm_logging_utils import (
    extract_model,
    log_llm_api_call,
)
from foreman.capabilities.openai import (
    _emit_llm_api_call as openai_emit_llm_api_call,
)
from foreman.capabilities.openai import (
    _extract_usage_json as openai_extract_usage_json,
)
from foreman.capabilities.openai import (
    _extract_usage_sse as openai_extract_usage_sse,
)

# ---------------------------------------------------------------------------
# Shared: extract_model
# ---------------------------------------------------------------------------


class TestExtractModel:
    def test_extracts_model(self):
        body = json.dumps({"model": "claude-sonnet-4-6", "messages": []}).encode()
        assert extract_model(body) == "claude-sonnet-4-6"

    def test_openai_model(self):
        body = json.dumps({"model": "gpt-4", "messages": []}).encode()
        assert extract_model(body) == "gpt-4"

    def test_missing_model(self):
        body = json.dumps({"messages": []}).encode()
        assert extract_model(body) == ""

    def test_invalid_json(self):
        assert extract_model(b"not json") == ""


# ---------------------------------------------------------------------------
# Shared: log_llm_api_call
# ---------------------------------------------------------------------------


class TestLogLlmApiCall:
    def test_logs_full_usage(self):
        session = MagicMock()
        session.name = "test"

        log_llm_api_call(
            session,
            provider="anthropic",
            model="claude-sonnet-4-6",
            api_duration=2.5,
            usage={
                "input_tokens": 100,
                "output_tokens": 50,
            },
        )

        kw = session.audit_log.log.call_args[1]
        assert kw["provider"] == "anthropic"
        assert kw["model"] == "claude-sonnet-4-6"
        assert kw["duration_s"] == 2.5
        assert kw["input_tokens"] == 100
        assert kw["output_tokens"] == 50
        assert "estimated_cost_usd" in kw
        # (100 * 3 + 50 * 15) / 1_000_000
        assert abs(kw["estimated_cost_usd"] - 0.00105) < 1e-6

    def test_logs_cache_tokens(self):
        session = MagicMock()
        session.name = "test"

        log_llm_api_call(
            session,
            provider="anthropic",
            model="claude-sonnet-4-6",
            api_duration=5.0,
            usage={
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_creation_input_tokens": 500,
                "cache_read_input_tokens": 300,
            },
        )

        kw = session.audit_log.log.call_args[1]
        assert kw["cache_creation_input_tokens"] == 500
        assert kw["cache_read_input_tokens"] == 300
        assert "estimated_cost_usd" in kw

    def test_zero_cache_tokens_omitted(self):
        session = MagicMock()
        session.name = "test"

        log_llm_api_call(
            session,
            provider="anthropic",
            model="m",
            api_duration=1.0,
            usage={
                "input_tokens": 10,
                "output_tokens": 5,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            },
        )

        kw = session.audit_log.log.call_args[1]
        assert "cache_creation_input_tokens" not in kw
        assert "cache_read_input_tokens" not in kw
        # Unknown model "m" → no cost
        assert "estimated_cost_usd" not in kw

    def test_no_usage(self):
        session = MagicMock()
        session.name = "test"

        log_llm_api_call(
            session,
            provider="openai",
            model="gpt-4",
            api_duration=1.0,
            usage=None,
        )

        kw = session.audit_log.log.call_args[1]
        assert kw["duration_s"] == 1.0
        assert kw["model"] == "gpt-4"
        assert "input_tokens" not in kw
        assert "output_tokens" not in kw
        assert "estimated_cost_usd" not in kw

    def test_zero_duration_no_division_error(self):
        """api_duration=0 must not produce ZeroDivisionError."""
        session = MagicMock()
        session.name = "test"

        log_llm_api_call(
            session,
            provider="anthropic",
            model="m",
            api_duration=0.0,
            usage={"input_tokens": 100, "output_tokens": 50},
        )

        kw = session.audit_log.log.call_args[1]
        assert kw["input_tokens"] == 100
        assert kw["output_tokens"] == 50

    def test_cost_accumulated_on_session(self):
        session = MagicMock()
        session.name = "test"
        session.total_cost_usd = 0.0

        log_llm_api_call(
            session,
            provider="anthropic",
            model="claude-opus-4-6",
            api_duration=1.0,
            usage={"input_tokens": 1_000_000, "output_tokens": 0},
        )

        assert abs(session.total_cost_usd - 5.0) < 0.001


# ---------------------------------------------------------------------------
# Anthropic: _extract_usage_json
# ---------------------------------------------------------------------------


class TestAnthropicExtractUsageJson:
    def test_extracts_full_usage(self):
        resp = json.dumps(
            {
                "id": "msg_01",
                "type": "message",
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 250,
                    "cache_creation_input_tokens": 500,
                    "cache_read_input_tokens": 200,
                },
            }
        ).encode()
        usage = anthropic_extract_usage_json(resp)
        assert usage is not None
        assert usage["input_tokens"] == 1000
        assert usage["output_tokens"] == 250
        assert usage["cache_creation_input_tokens"] == 500
        assert usage["cache_read_input_tokens"] == 200

    def test_no_usage_field(self):
        resp = json.dumps({"id": "msg_01", "type": "message"}).encode()
        assert anthropic_extract_usage_json(resp) is None

    def test_usage_not_dict(self):
        resp = json.dumps({"usage": "invalid"}).encode()
        assert anthropic_extract_usage_json(resp) is None

    def test_invalid_json(self):
        assert anthropic_extract_usage_json(b"not json") is None

    def test_minimal_usage(self):
        resp = json.dumps(
            {
                "type": "message",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            }
        ).encode()
        usage = anthropic_extract_usage_json(resp)
        assert usage["input_tokens"] == 10
        assert usage["output_tokens"] == 5


# ---------------------------------------------------------------------------
# Anthropic: _extract_usage_sse
# ---------------------------------------------------------------------------


class TestAnthropicExtractUsageSse:
    def test_extracts_usage_from_sse_stream(self):
        sse = (
            "event: message_start\n"
            "data: "
            + json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_01",
                        "type": "message",
                        "usage": {
                            "input_tokens": 500,
                            "cache_creation_input_tokens": 100,
                            "cache_read_input_tokens": 50,
                        },
                    },
                }
            )
            + "\n\n"
            "event: message_delta\n"
            "data: "
            + json.dumps(
                {
                    "type": "message_delta",
                    "usage": {"output_tokens": 120},
                }
            )
            + "\n\n"
        )
        usage = anthropic_extract_usage_sse(sse.encode())
        assert usage is not None
        assert usage["input_tokens"] == 500
        assert usage["output_tokens"] == 120
        assert usage["cache_creation_input_tokens"] == 100
        assert usage["cache_read_input_tokens"] == 50

    def test_message_start_only(self):
        sse = (
            "event: message_start\n"
            "data: "
            + json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "usage": {"input_tokens": 300},
                    },
                }
            )
            + "\n\n"
        )
        usage = anthropic_extract_usage_sse(sse.encode())
        assert usage is not None
        assert usage["input_tokens"] == 300
        assert "output_tokens" not in usage

    def test_empty_sse(self):
        assert anthropic_extract_usage_sse(b"") is None

    def test_no_usage_events(self):
        sse = (
            "event: content_block_delta\n"
            "data: "
            + json.dumps(
                {
                    "type": "content_block_delta",
                    "delta": {
                        "type": "text_delta",
                        "text": "Hi",
                    },
                }
            )
            + "\n\n"
        )
        assert anthropic_extract_usage_sse(sse.encode()) is None


# ---------------------------------------------------------------------------
# OpenAI: _extract_usage_json
# ---------------------------------------------------------------------------


class TestOpenAIExtractUsageJson:
    def test_chat_completions_format(self):
        resp = json.dumps(
            {
                "id": "chatcmpl-01",
                "choices": [{"message": {"content": "Hi"}}],
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 50,
                    "total_tokens": 150,
                },
            }
        ).encode()
        usage = openai_extract_usage_json(resp)
        assert usage is not None
        assert usage["input_tokens"] == 100
        assert usage["output_tokens"] == 50

    def test_responses_api_format(self):
        resp = json.dumps(
            {
                "id": "resp_01",
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 80,
                },
            }
        ).encode()
        usage = openai_extract_usage_json(resp)
        assert usage is not None
        assert usage["input_tokens"] == 200
        assert usage["output_tokens"] == 80

    def test_no_usage(self):
        resp = json.dumps({"id": "chatcmpl-01", "choices": []}).encode()
        assert openai_extract_usage_json(resp) is None

    def test_usage_not_dict(self):
        resp = json.dumps({"usage": 42}).encode()
        assert openai_extract_usage_json(resp) is None

    def test_empty_usage_dict(self):
        resp = json.dumps({"usage": {}}).encode()
        assert openai_extract_usage_json(resp) is None

    def test_invalid_json(self):
        assert openai_extract_usage_json(b"not json") is None


# ---------------------------------------------------------------------------
# OpenAI: _extract_usage_sse
# ---------------------------------------------------------------------------


class TestOpenAIExtractUsageSse:
    def test_extracts_usage_from_final_chunk(self):
        sse = (
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {"content": "Hi"}}],
                }
            )
            + "\n\n"
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {}}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "total_tokens": 150,
                    },
                }
            )
            + "\n\n"
            "data: [DONE]\n\n"
        )
        usage = openai_extract_usage_sse(sse.encode())
        assert usage is not None
        assert usage["input_tokens"] == 100
        assert usage["output_tokens"] == 50

    def test_responses_api_keys(self):
        sse = (
            "data: "
            + json.dumps(
                {
                    "usage": {
                        "input_tokens": 200,
                        "output_tokens": 80,
                    },
                }
            )
            + "\n\n"
            "data: [DONE]\n\n"
        )
        usage = openai_extract_usage_sse(sse.encode())
        assert usage is not None
        assert usage["input_tokens"] == 200
        assert usage["output_tokens"] == 80

    def test_no_usage_in_stream(self):
        sse = (
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {"content": "Hi"}}],
                }
            )
            + "\n\n"
            "data: [DONE]\n\n"
        )
        assert openai_extract_usage_sse(sse.encode()) is None

    def test_empty_sse(self):
        assert openai_extract_usage_sse(b"") is None


# ---------------------------------------------------------------------------
# Integration: _emit_llm_api_call (Anthropic)
# ---------------------------------------------------------------------------


class TestAnthropicEmitLlmApiCall:
    def test_json_response(self):
        session = MagicMock()
        session.name = "test-session"
        session.total_cost_usd = 0.0

        request_body = json.dumps({"model": "claude-sonnet-4-6"}).encode()
        resp_body = json.dumps(
            {
                "type": "message",
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                },
            }
        ).encode()

        anthropic_emit_llm_api_call(session, request_body, resp_body, 2.5)

        kw = session.audit_log.log.call_args[1]
        assert kw["provider"] == "anthropic"
        assert kw["model"] == "claude-sonnet-4-6"
        assert kw["duration_s"] == 2.5
        assert kw["input_tokens"] == 100
        assert kw["output_tokens"] == 50
        assert "estimated_cost_usd" in kw
        assert session.total_cost_usd > 0

    def test_sse_response(self):
        session = MagicMock()
        session.name = "test-session"

        request_body = json.dumps({"model": "claude-sonnet-4-6"}).encode()
        sse = (
            "event: message_start\n"
            "data: "
            + json.dumps(
                {
                    "type": "message_start",
                    "message": {
                        "usage": {"input_tokens": 800},
                    },
                }
            )
            + "\n\n"
            "event: message_delta\n"
            "data: "
            + json.dumps(
                {
                    "type": "message_delta",
                    "usage": {"output_tokens": 400},
                }
            )
            + "\n\n"
        )

        anthropic_emit_llm_api_call(session, request_body, sse.encode(), 10.0)

        kw = session.audit_log.log.call_args[1]
        assert kw["input_tokens"] == 800
        assert kw["output_tokens"] == 400

    def test_no_usage_still_logs_duration(self):
        session = MagicMock()
        session.name = "test-session"

        request_body = json.dumps({"model": "claude-sonnet-4-6"}).encode()
        resp_body = json.dumps({"type": "message", "content": []}).encode()

        anthropic_emit_llm_api_call(session, request_body, resp_body, 1.0)

        kw = session.audit_log.log.call_args[1]
        assert kw["duration_s"] == 1.0
        assert kw["model"] == "claude-sonnet-4-6"
        assert "input_tokens" not in kw


# ---------------------------------------------------------------------------
# Integration: _emit_llm_api_call (OpenAI)
# ---------------------------------------------------------------------------


class TestOpenAIEmitLlmApiCall:
    def test_json_response(self):
        session = MagicMock()
        session.name = "test-session"

        request_body = json.dumps({"model": "gpt-4"}).encode()
        resp_body = json.dumps(
            {
                "id": "chatcmpl-01",
                "choices": [{"message": {"content": "Hi"}}],
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 100,
                    "total_tokens": 300,
                },
            }
        ).encode()

        openai_emit_llm_api_call(session, request_body, resp_body, 4.0)

        kw = session.audit_log.log.call_args[1]
        assert kw["provider"] == "openai"
        assert kw["model"] == "gpt-4"
        assert kw["duration_s"] == 4.0
        assert kw["input_tokens"] == 200
        assert kw["output_tokens"] == 100
        # gpt-4 not in pricing table → no cost
        assert "estimated_cost_usd" not in kw

    def test_sse_response(self):
        session = MagicMock()
        session.name = "test-session"

        request_body = json.dumps({"model": "gpt-4"}).encode()
        sse = (
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {"content": "Hi"}}],
                }
            )
            + "\n\n"
            "data: "
            + json.dumps(
                {
                    "choices": [{"delta": {}}],
                    "usage": {
                        "prompt_tokens": 150,
                        "completion_tokens": 75,
                    },
                }
            )
            + "\n\n"
            "data: [DONE]\n\n"
        )

        openai_emit_llm_api_call(session, request_body, sse.encode(), 3.0)

        kw = session.audit_log.log.call_args[1]
        assert kw["input_tokens"] == 150
        assert kw["output_tokens"] == 75

    def test_no_usage_still_logs_duration(self):
        session = MagicMock()
        session.name = "test-session"

        request_body = json.dumps({"model": "gpt-4"}).encode()
        resp_body = json.dumps({"choices": []}).encode()

        openai_emit_llm_api_call(session, request_body, resp_body, 2.0)

        kw = session.audit_log.log.call_args[1]
        assert kw["duration_s"] == 2.0
        assert kw["model"] == "gpt-4"
        assert "input_tokens" not in kw
