"""Tests for the pricing module."""

from __future__ import annotations

from foreman.pricing import estimate_cost, get_pricing


class TestGetPricing:
    def test_opus(self):
        p = get_pricing("claude-opus-4-6")
        assert p is not None
        assert p.input == 5.0
        assert p.output == 25.0

    def test_sonnet(self):
        p = get_pricing("claude-sonnet-4-6")
        assert p is not None
        assert p.input == 3.0

    def test_haiku(self):
        p = get_pricing("claude-haiku-4-5-20251001")
        assert p is not None
        assert p.input == 1.0

    def test_unknown_model(self):
        assert get_pricing("gpt-4o") is None


class TestEstimateCost:
    def test_basic_cost(self):
        # 1M input tokens of Opus at $5/MTok = $5.00
        cost = estimate_cost("claude-opus-4-6", input_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 5.0) < 0.001

    def test_output_tokens(self):
        # 1M output tokens of Opus at $25/MTok = $25.00
        cost = estimate_cost("claude-opus-4-6", output_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 25.0) < 0.001

    def test_cache_tokens(self):
        # 1M cache creation of Opus at $6.25/MTok = $6.25
        cost = estimate_cost("claude-opus-4-6", cache_creation_input_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 6.25) < 0.001

        # 1M cache read of Opus at $0.50/MTok = $0.50
        cost = estimate_cost("claude-opus-4-6", cache_read_input_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 0.50) < 0.001

    def test_mixed_tokens(self):
        cost = estimate_cost(
            "claude-opus-4-6",
            input_tokens=100,
            output_tokens=50,
            cache_creation_input_tokens=200,
            cache_read_input_tokens=300,
        )
        assert cost is not None
        expected = (100 * 5 + 50 * 25 + 200 * 6.25 + 300 * 0.5) / 1_000_000
        assert abs(cost - expected) < 1e-9

    def test_unknown_model_returns_none(self):
        assert estimate_cost("unknown-model", input_tokens=1000) is None

    def test_zero_tokens(self):
        cost = estimate_cost("claude-opus-4-6")
        assert cost == 0.0

    def test_haiku_pricing(self):
        cost = estimate_cost("claude-haiku-4-5-20251001", input_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 1.0) < 0.001

    def test_sonnet_pricing(self):
        cost = estimate_cost("claude-sonnet-4-6", output_tokens=1_000_000)
        assert cost is not None
        assert abs(cost - 15.0) < 0.001
