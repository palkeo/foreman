"""LLM token pricing: model → token-type → cost per million tokens.

Prices are in USD per million tokens (MTok).  Update this table when
Anthropic publishes new pricing or when new models are added.

Source: https://docs.anthropic.com/en/docs/about-claude/models
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ModelPricing:
    """Per-token prices in USD per million tokens."""

    input: float
    output: float
    cache_creation: float
    cache_read: float


MODEL_PRICING: dict[str, ModelPricing] = {
    "claude-opus-4-6": ModelPricing(
        input=5.00,
        output=25.00,
        cache_creation=6.25,
        cache_read=0.50,
    ),
    "claude-sonnet-4-6": ModelPricing(
        input=3.00,
        output=15.00,
        cache_creation=3.75,
        cache_read=0.30,
    ),
    "claude-haiku-4-5-20251001": ModelPricing(
        input=1.00,
        output=5.00,
        cache_creation=1.25,
        cache_read=0.10,
    ),
}


def get_pricing(model: str) -> ModelPricing | None:
    """Look up pricing for a model by exact name.

    Returns None (and logs a warning) if the model is unknown.
    """
    pricing = MODEL_PRICING.get(model)
    if pricing is None:
        logger.warning("Unknown model %r: no pricing available", model)
    return pricing


def estimate_cost(
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
) -> float | None:
    """Estimate cost in USD for a single LLM API call.

    Returns None if the model is not in the pricing table.
    """
    pricing = get_pricing(model)
    if pricing is None:
        return None
    # input_tokens from the Anthropic API excludes cache creation/read
    # tokens, so there is no double-counting here.
    return (
        input_tokens * pricing.input
        + output_tokens * pricing.output
        + cache_creation_input_tokens * pricing.cache_creation
        + cache_read_input_tokens * pricing.cache_read
    ) / 1_000_000
