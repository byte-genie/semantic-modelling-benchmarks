"""Token pricing calculator (USD per 1M tokens) for third-party LLM baselines (`auto-ontology` and CLI agents).

ByteGenie queries report server-side `cost_usd` and `compute_ms` directly from `/v1`;
this module prices third-party LLM and embedding API calls using published provider rates.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelRatePerMillion:
    input_usd: float
    cached_input_usd: float
    output_usd: float


# Standard published API rates (USD per 1,000,000 tokens).
# Thinking / reasoning tokens are billed at `output_usd` per provider billing rules.
RATES_BY_PREFIX: tuple[tuple[str, ModelRatePerMillion], ...] = (
    # Google Gemini API rates
    ("gemini-2.5-flash-lite", ModelRatePerMillion(input_usd=0.10, cached_input_usd=0.025, output_usd=0.40)),
    ("gemini-2.5-flash", ModelRatePerMillion(input_usd=0.30, cached_input_usd=0.075, output_usd=2.50)),
    ("gemini-2.5-pro", ModelRatePerMillion(input_usd=1.25, cached_input_usd=0.3125, output_usd=10.00)),
    ("gemini-3.5-flash-lite", ModelRatePerMillion(input_usd=0.10, cached_input_usd=0.025, output_usd=0.40)),
    # List price through 2026-12-31, when the published runs were made; it doubles from 2027-01-01.
    ("gemini-3.8-flash", ModelRatePerMillion(input_usd=0.75, cached_input_usd=0.075, output_usd=3.75)),
    ("gemini-3-flash", ModelRatePerMillion(input_usd=0.50, cached_input_usd=0.05, output_usd=3.00)),
    ("gemini-3.1-pro", ModelRatePerMillion(input_usd=2.00, cached_input_usd=0.20, output_usd=12.00)),
    ("gemini-3-pro", ModelRatePerMillion(input_usd=2.00, cached_input_usd=0.20, output_usd=12.00)),
    ("gemini-4-neon", ModelRatePerMillion(input_usd=3.00, cached_input_usd=0.15, output_usd=15.00)),
    ("gemini-embedding", ModelRatePerMillion(input_usd=0.15, cached_input_usd=0.15, output_usd=0.0)),
    ("text-embedding-3-small", ModelRatePerMillion(input_usd=0.02, cached_input_usd=0.02, output_usd=0.0)),
    ("text-embedding-3-large", ModelRatePerMillion(input_usd=0.13, cached_input_usd=0.13, output_usd=0.0)),
    # OpenAI
    ("gpt-6.3-astra", ModelRatePerMillion(input_usd=8.00, cached_input_usd=0.40, output_usd=40.00)),
    ("gpt-6", ModelRatePerMillion(input_usd=2.50, cached_input_usd=0.25, output_usd=10.00)),
    ("gpt-5-mini", ModelRatePerMillion(input_usd=0.25, cached_input_usd=0.025, output_usd=2.00)),
    ("gpt-5", ModelRatePerMillion(input_usd=1.25, cached_input_usd=0.125, output_usd=10.00)),
    ("gpt-4.1-mini", ModelRatePerMillion(input_usd=0.40, cached_input_usd=0.10, output_usd=1.60)),
    ("gpt-4.1", ModelRatePerMillion(input_usd=2.00, cached_input_usd=0.50, output_usd=8.00)),
    ("o4-mini", ModelRatePerMillion(input_usd=1.10, cached_input_usd=0.275, output_usd=4.40)),
    ("o3", ModelRatePerMillion(input_usd=2.00, cached_input_usd=0.50, output_usd=8.00)),
    # Anthropic
    ("claude-opus", ModelRatePerMillion(input_usd=5.00, cached_input_usd=0.50, output_usd=25.00)),
    ("claude-sonnet", ModelRatePerMillion(input_usd=3.00, cached_input_usd=0.30, output_usd=15.00)),
    ("claude-haiku", ModelRatePerMillion(input_usd=1.00, cached_input_usd=0.10, output_usd=5.00)),
)

DEFAULT_RATE = ModelRatePerMillion(input_usd=1.25, cached_input_usd=0.3125, output_usd=10.00)


def resolve_model_rate(model_name: str | None) -> ModelRatePerMillion:
    """Resolve USD-per-1M-token rates for a model identifier (stripping provider prefixes)."""
    if not model_name:
        return DEFAULT_RATE
    clean = model_name.strip().lower()
    for prefix in ("models/", "google/", "openai/", "anthropic/", "azure/anthropic/", "aws/anthropic/bedrock-"):
        if clean.startswith(prefix):
            clean = clean[len(prefix) :]
    for key, rate in RATES_BY_PREFIX:
        if clean.startswith(key):
            return rate
    if "flash" in clean:
        return ModelRatePerMillion(input_usd=0.30, cached_input_usd=0.075, output_usd=2.50)
    if "embed" in clean:
        return ModelRatePerMillion(input_usd=0.15, cached_input_usd=0.15, output_usd=0.0)
    return DEFAULT_RATE


def estimate_token_cost_usd(
    *,
    model: str | None,
    input_tokens: int = 0,
    cached_tokens: int = 0,
    output_tokens: int = 0,
    thought_tokens: int = 0,
) -> float:
    """Compute USD cost for one LLM or embedding invocation (or homogeneously modeled aggregate).

    Note: Provider APIs report `input_tokens` (`prompt_tokens` / `prompt_token_count`) INCLUSIVE
    of `cached_tokens`, while `thought_tokens` (`thoughts_token_count` / `reasoning_tokens`):
    - On Gemini (`prompt_token_count`, `candidates_token_count`, `thoughts_token_count`),
      `thoughts_token_count` is separate from `candidates_token_count` and billed at output rate.
    - On OpenAI (`completion_tokens`, `completion_tokens_details.reasoning_tokens`),
      `reasoning_tokens` is already included inside `completion_tokens` unless normalized separately.
    Callers should pass `output_tokens` as non-thought completion tokens and `thought_tokens` separately.
    """
    rate = resolve_model_rate(model)
    safe_cached = max(0, min(int(cached_tokens), int(input_tokens)))
    uncached_in = max(0, int(input_tokens) - safe_cached)
    billed_out = max(0, int(output_tokens)) + max(0, int(thought_tokens))
    usd = (
        (uncached_in * rate.input_usd)
        + (safe_cached * rate.cached_input_usd)
        + (billed_out * rate.output_usd)
    ) / 1_000_000.0
    return round(usd, 6)
