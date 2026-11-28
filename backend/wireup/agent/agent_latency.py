"""Process-local latency telemetry for the agent bridge and remote MCP tools.

In a split deployment the agent box calls WireUp over HTTPS *once per tool
call*, and a turn streams back through several proxies. Without timings there is
no way to tell whether a slow turn is the model, a cold start, or twenty
sequential tool round trips. This module keeps bounded rolling samples in
memory: no database writes, no extra network calls, nothing on the hot path but
a monotonic clock and a lock.

Read them at ``GET /api/agent/latency`` (same access rules as
``/api/agent/status``), or watch the ``agent turn timing`` / ``MCP tool`` lines
in the Render log stream. Samples are per-process: a redeploy or a free-tier
restart clears them, which is fine because they describe the current instance.
"""

from __future__ import annotations

import threading
import time
from collections import deque

MAX_TOOL_SAMPLES = 2000
MAX_TURN_SAMPLES = 200

_lock = threading.Lock()
_tools: deque[dict] = deque(maxlen=MAX_TOOL_SAMPLES)
_turns: deque[dict] = deque(maxlen=MAX_TURN_SAMPLES)


def record_tool(name: str, duration_ms: float, ok: bool, *, session_id: str | None = None) -> None:
    """Record one MCP tool dispatch (including the tenant lookup and DB work)."""
    sample = {
        'at': round(time.time(), 3),
        'name': str(name)[:120],
        'duration_ms': round(max(0.0, duration_ms), 1),
        'ok': bool(ok),
        'session': (session_id or '')[:80],
    }
    with _lock:
        _tools.append(sample)


def record_turn(
    *,
    thread_id: str,
    duration_ms: float,
    ttfb_ms: float | None,
    tool_calls: int,
    text_chars: int,
    error: str | None,
    cold_start: bool,
    provider: str | None = None,
    model: str | None = None,
) -> None:
    """Record one streamed agent turn.

    ``ttfb_ms`` is the time until the first assistant text delta reached the
    backend, not until the first byte of the SSE connection (which is an
    immediate ``: connecting`` comment by design).
    """
    sample = {
        'at': round(time.time(), 3),
        'thread': str(thread_id)[:80],
        'duration_ms': round(max(0.0, duration_ms), 1),
        'ttfb_ms': None if ttfb_ms is None else round(max(0.0, ttfb_ms), 1),
        'tool_calls': max(0, int(tool_calls)),
        'text_chars': max(0, int(text_chars)),
        'error': str(error)[:200] if error else None,
        'cold_start': bool(cold_start),
        'provider': (provider or '')[:60],
        'model': (model or '')[:80],
    }
    with _lock:
        _turns.append(sample)


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(len(ordered) * percentile + 0.999999) - 1))
    return round(ordered[index], 1)


def _stats(values: list[float]) -> dict:
    return {
        'count': len(values),
        'p50_ms': _percentile(values, 0.5),
        'p95_ms': _percentile(values, 0.95),
        'max_ms': round(max(values), 1) if values else None,
    }


def snapshot() -> dict:
    """A JSON-safe summary of the rolling windows."""
    with _lock:
        tools = list(_tools)
        turns = list(_turns)

    tool_ms = [item['duration_ms'] for item in tools]
    turn_ms = [item['duration_ms'] for item in turns]
    ttfb_ms = [item['ttfb_ms'] for item in turns if item['ttfb_ms'] is not None]
    tool_counts = [float(item['tool_calls']) for item in turns]
    slowest = sorted(tools, key=lambda item: item['duration_ms'], reverse=True)[:10]

    return {
        'window': {'tools': MAX_TOOL_SAMPLES, 'turns': MAX_TURN_SAMPLES},
        'tools': {
            **_stats(tool_ms),
            'errors': sum(1 for item in tools if not item['ok']),
            'slowest': [
                {'name': item['name'], 'duration_ms': item['duration_ms'], 'ok': item['ok']}
                for item in slowest
            ],
        },
        'turns': {
            **_stats(turn_ms),
            'ttfb': _stats(ttfb_ms),
            'tool_calls_per_turn': {
                'p50': _percentile(tool_counts, 0.5),
                'p95': _percentile(tool_counts, 0.95),
            },
            'errors': sum(1 for item in turns if item['error']),
            'cold_starts': sum(1 for item in turns if item['cold_start']),
        },
        'recent_turns': list(reversed(turns))[:20],
        'hint': (
            'High tools.p95_ms with many turns.tool_calls_per_turn means the '
            'remote MCP round trip dominates; high turns.ttfb_ms with few tool '
            'calls means the model/relay path dominates.'
        ),
    }


def reset() -> None:
    """Clear the rolling windows (tests, and after a box redeploy if desired)."""
    with _lock:
        _tools.clear()
        _turns.clear()
