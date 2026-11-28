"""Token-usage extraction and cost estimation for agent turns.

Two producers report usage:

* **OpenCode** (`message.updated` info): `cost` plus `tokens` per assistant
  message, priced from models.dev by OpenCode itself.
* **AWS Bedrock Converse** (`metadata.usage`): exact token counts per call,
  no cost — estimated here from the list-price table below.

Costs are therefore *estimates* for management purposes (per prompt / chat /
project / user). AWS's bill remains the settlement record; Bedrock list
prices change, so keep the table roughly current and treat small drift as
normal. Prices are USD per 1M tokens (on-demand, US/global profiles).
"""

from __future__ import annotations

from typing import Any

# (substring match on the model id, input, output, cache_read) USD per 1M tokens.
_PRICES: tuple[tuple[str, float, float, float], ...] = (
    ('kimi-k2.5', 0.60, 3.00, 0.0),
    ('kimi-k2', 0.60, 3.00, 0.0),
    ('claude-sonnet-5', 2.00, 10.00, 0.20),
    ('claude-sonnet-4', 3.00, 15.00, 0.30),
    ('claude-haiku-4-5', 1.00, 5.00, 0.10),
    ('claude-haiku', 1.00, 5.00, 0.10),
    ('claude-opus-4', 5.00, 25.00, 0.50),
    ('nova-micro', 0.035, 0.14, 0.0),
    ('nova-lite', 0.06, 0.24, 0.0),
    ('nova-pro', 0.80, 3.20, 0.0),
    ('nova-premier', 2.00, 8.00, 0.0),
    ('deepseek', 0.62, 1.85, 0.0),
    ('gpt-5.6-luna', 0.22, 1.32, 0.022),
    ('gpt-5.6-terra', 2.20, 13.20, 0.22),
    ('gpt-5.6-sol', 4.40, 22.00, 0.44),
)

USAGE_FIELDS = ('input_tokens', 'output_tokens', 'reasoning_tokens', 'cache_read_tokens', 'cache_write_tokens')


def _int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def usage_from_opencode_info(info: dict[str, Any]) -> dict[str, Any] | None:
    """One assistant message's usage from an OpenCode `message.updated` info."""

    if not isinstance(info, dict):
        return None
    tokens = info.get('tokens') if isinstance(info.get('tokens'), dict) else None
    cost = info.get('cost')
    if tokens is None and cost is None:
        return None
    cache = tokens.get('cache') if tokens and isinstance(tokens.get('cache'), dict) else {}
    usage = {
        'input_tokens': _int(tokens.get('input')) if tokens else 0,
        'output_tokens': _int(tokens.get('output')) if tokens else 0,
        'reasoning_tokens': _int(tokens.get('reasoning')) if tokens else 0,
        'cache_read_tokens': _int(cache.get('read')) if tokens else 0,
        'cache_write_tokens': _int(cache.get('write')) if tokens else 0,
        'cost_usd': float(cost) if isinstance(cost, (int, float)) else None,
        'model': info.get('modelID') if isinstance(info.get('modelID'), str) else None,
        'provider': info.get('providerID') if isinstance(info.get('providerID'), str) else None,
    }
    return usage


def usage_from_converse(metadata_usage: dict[str, Any] | None, *, model: str) -> dict[str, Any]:
    """One Bedrock Converse call's usage (`metadata.usage` of the stream)."""

    usage_in = metadata_usage or {}
    usage = {
        'input_tokens': _int(usage_in.get('inputTokens')),
        'output_tokens': _int(usage_in.get('outputTokens')),
        'reasoning_tokens': 0,
        'cache_read_tokens': _int(usage_in.get('cacheReadInputTokens')),
        'cache_write_tokens': _int(usage_in.get('cacheWriteInputTokens')),
        'model': model,
        'provider': 'amazon-bedrock',
    }
    usage['cost_usd'] = estimate_cost_usd(model, usage)
    return usage


def usage_from_openai(openai_usage: dict[str, Any] | None, *, model: str) -> dict[str, Any]:
    """One Chat Completions call's usage (bedrock-mantle streaming final chunk).

    OpenAI counts are inclusive: `prompt_tokens` contains cached tokens and
    `completion_tokens` contains reasoning tokens. Split them out so the
    ledger fields stay additive like the Converse/OpenCode shapes.
    """

    usage_in = openai_usage or {}
    prompt_details = usage_in.get('prompt_tokens_details') or {}
    completion_details = usage_in.get('completion_tokens_details') or {}
    cached = _int(prompt_details.get('cached_tokens'))
    reasoning = _int(completion_details.get('reasoning_tokens'))
    usage = {
        'input_tokens': max(0, _int(usage_in.get('prompt_tokens') or usage_in.get('input_tokens')) - cached),
        'output_tokens': max(0, _int(usage_in.get('completion_tokens') or usage_in.get('output_tokens')) - reasoning),
        'reasoning_tokens': reasoning,
        'cache_read_tokens': cached,
        'cache_write_tokens': 0,
        'model': model,
        'provider': 'amazon-bedrock',
    }
    usage['cost_usd'] = estimate_cost_usd(model, usage)
    return usage


def estimate_cost_usd(model: str | None, usage: dict[str, Any]) -> float | None:
    """List-price estimate for a usage dict, or None for an unknown model."""

    if not model:
        return None
    needle = model.lower()
    for fragment, rate_in, rate_out, rate_cache in _PRICES:
        if fragment in needle:
            # Reasoning tokens bill as output tokens on every provider here.
            billable_output = usage.get('output_tokens', 0) + usage.get('reasoning_tokens', 0)
            return round(
                usage.get('input_tokens', 0) / 1_000_000 * rate_in
                + billable_output / 1_000_000 * rate_out
                + usage.get('cache_read_tokens', 0) / 1_000_000 * rate_cache,
                8,
            )
    return None


def totals_from_messages(per_message: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Sum the latest usage of each assistant message into one turn total."""

    totals: dict[str, Any] = {field: 0 for field in USAGE_FIELDS}
    totals['cost_usd'] = None
    totals['model'] = None
    totals['provider'] = None
    cost = 0.0
    priced = False
    for usage in per_message.values():
        for field in USAGE_FIELDS:
            totals[field] += _int(usage.get(field))
        if isinstance(usage.get('cost_usd'), (int, float)):
            cost += float(usage['cost_usd'])
            priced = True
        totals['model'] = usage.get('model') or totals['model']
        totals['provider'] = usage.get('provider') or totals['provider']
    if priced:
        totals['cost_usd'] = round(cost, 8)
    elif totals['model']:
        totals['cost_usd'] = estimate_cost_usd(totals['model'], totals)
    return totals
