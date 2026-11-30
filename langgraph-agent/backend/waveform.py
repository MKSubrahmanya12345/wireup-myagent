"""Waveform/timeline capture over the existing browser runtime (step 3).

Extends WireUp/Velxio observation primitives: reads the retained digital edge
samples, pin levels, serial buffer and peripheral telemetry already produced by
the selected runtime and returns them as a logic-analyzer-style timeline.

This does not build a new simulator. It only reports what the runtime recorded.
Honest limits:
  - GPIO timelines are derived from the bounded, retained edge-sample ring. If
    `dropped_samples` is non-zero, earlier edges were lost and the window is
    incomplete. Edges are never interpolated.
  - UART is reported from the UART text buffer (and, when TX/RX GPIO pins are
    sampled, as digital pin timelines). Bit-level/baud-timed UART framing is not
    reconstructed unless the runtime samples those pins with sufficient fidelity.
  - I2C/SPI are reported as grouped digital pin timelines (SCL/SDA, SCK/MOSI/
    MISO/CS, etc.) when those pins are sampled. Protocol byte/frame decoding is
    best-effort and limited by sample fidelity; the raw timeline is the source of
    truth.
  - All observations are digital/runtime-model measurements, not analog voltage,
    current, slew, setup/hold, or electrical-noise proof. Real-board checks are
    still required for physical timing and analog behavior.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

import backend.wireup.hardware.observation as observation

MAX_TIMELINE_SAMPLES = 512
MAX_CHANNELS = 32
MAX_SEGMENTS = 512
MAX_SERIAL_CHARS = 4000
PROTOCOL_KINDS = frozenset({'i2c', 'spi', 'uart', 'gpio'})


def _running(results: dict[str, Any]) -> bool:
    return isinstance(results, dict) and results.get('running') is True


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _ms(results: dict[str, Any]) -> float | None:
    value = _number(results.get('simulated_ms'))
    return round(value, 3) if value is not None else None


def _all_samples(results: dict[str, Any], limit: int = MAX_TIMELINE_SAMPLES) -> list[tuple[str, float, bool]]:
    samples = results.get('samples')
    if not isinstance(samples, list):
        return []
    ordered: list[tuple[str, float, bool]] = []
    for sample in samples:
        if not isinstance(sample, dict):
            continue
        pin = sample.get('pin')
        time_ms = _number(sample.get('time_ms'))
        level = sample.get('level')
        if not isinstance(pin, str) or time_ms is None or not isinstance(level, bool):
            continue
        ordered.append((pin, time_ms, level))
    ordered.sort(key=lambda item: item[1])
    if limit > 0 and len(ordered) > limit:
        ordered = ordered[-limit:]
    return ordered


def _resolve_channel(results: dict[str, Any], pin: Any) -> str | None:
    if not isinstance(pin, str):
        return None
    return observation._channel(results, pin) or (pin.strip() if pin.strip() in (observation._pins(results) or {}) else None)


def _level_name(level: bool | None) -> str | None:
    if level is True:
        return 'high'
    if level is False:
        return 'low'
    return None


def _edges_for_channel(samples: list[tuple[str, float, bool]], channel: str) -> list[tuple[float, bool]]:
    return [(t, level) for pin, t, level in samples if pin == channel]


def _segments(edges: list[tuple[float, bool]], window_end: float | None) -> list[dict[str, Any]]:
    if not edges:
        return []
    segs: list[dict[str, Any]] = []
    for idx, (start, level) in enumerate(edges):
        end = edges[idx + 1][0] if idx + 1 < len(edges) else window_end
        duration = round(end - start, 6) if end is not None and end >= start else None
        segs.append({
            'from_ms': round(start, 6),
            'to_ms': round(end, 6) if end is not None else None,
            'duration_ms': duration,
            'level': _level_name(level),
        })
        if len(segs) >= MAX_SEGMENTS:
            break
    return segs


def _gpio_timeline(results: dict[str, Any], channel: str, samples: list[tuple[str, float, bool]]) -> dict[str, Any]:
    edges = _edges_for_channel(samples, channel)
    state = observation._level(results, channel)
    timing = observation._timing(edges)
    timeline_edges = [{'at_ms': round(t, 6), 'level': _level_name(level)} for t, level in edges]
    payload: dict[str, Any] = {
        'channel': channel,
        'kind': 'gpio',
        'drive': state.get('drive'),
        'current_level': state.get('level') if 'level' in state else None,
        'edge_count': timing.get('edges', len(edges)),
        'period_ms': timing.get('period_ms'),
        'frequency_hz': timing.get('frequency_hz'),
        'duty_cycle': timing.get('duty_cycle'),
        'window_ms': timing.get('window_ms'),
        'edges': timeline_edges,
        'segments': _segments(edges, _ms(results)),
    }
    notes = []
    if not edges:
        if state.get('level') is None:
            notes.append('No retained edges and pin not driven; level is unknown.')
        else:
            notes.append('No retained edge transitions in the sampled window (static, or ring rotated).')
    elif timing.get('frequency_hz') is None and len(edges) >= 2:
        notes.append('Level changed but no full rising-edge cycle retained; frequency not reported.')
    if notes:
        payload['notes'] = notes
    return payload


def _resolve_signal_pins(results: dict[str, Any], pins: Any) -> dict[str, str]:
    mapping: dict[str, str] = {}
    if isinstance(pins, dict):
        for role, pin in pins.items():
            if not isinstance(role, str):
                continue
            resolved = _resolve_channel(results, pin)
            if resolved:
                mapping[role] = resolved
    elif isinstance(pins, list):
        for idx, pin in enumerate(pins):
            resolved = _resolve_channel(results, pin)
            if resolved:
                mapping[f'pin{idx}'] = resolved
    return mapping


def _bus_timeline(results: dict[str, Any], spec: Any, samples: list[tuple[str, float, bool]]) -> dict[str, Any] | None:
    if not isinstance(spec, dict):
        return None
    protocol = str(spec.get('protocol') or spec.get('kind') or 'gpio').strip().lower()
    if protocol not in PROTOCOL_KINDS:
        protocol = 'gpio'
    name = spec.get('name') if isinstance(spec.get('name'), str) and spec.get('name').strip() else protocol.upper()
    pins = spec.get('pins') if isinstance(spec.get('pins'), (dict, list)) else {}
    # convenience shorthands
    shorthand = {}
    for key in ('scl', 'sda', 'sck', 'mosi', 'miso', 'cs', 'ss', 'tx', 'rx', 'clk', 'data'):
        if key in spec and key not in (pins if isinstance(pins, dict) else {}):
            shorthand[key] = spec[key]
    if shorthand:
        if isinstance(pins, dict):
            pins = {**shorthand, **pins}
        else:
            pins = shorthand
    resolved = _resolve_signal_pins(results, pins)
    channels = {role: _gpio_timeline(results, ch, samples) for role, ch in resolved.items()}
    entry: dict[str, Any] = {
        'name': name,
        'protocol': protocol,
        'pins': resolved,
        'channels': channels,
    }
    if protocol == 'uart':
        serial = results.get('serial')
        serial = serial if isinstance(serial, str) else ''
        entry['serial_buffer'] = {
            'chars': len(serial),
            'tail': serial[-MAX_SERIAL_CHARS:],
            'note': 'UART text buffer (ordered bytes/chars as received). Bit-level TX/RX timing is only visible where sampled GPIO pins are provided.',
        }
    elif protocol in ('i2c', 'spi'):
        entry['decode'] = {
            'status': 'timeline_only',
            'note': 'Grouped digital pin timeline from retained samples. Byte/frame protocol decoding is not guaranteed from the digital simulator sample stream; inspect edge transitions for timing/debug.',
        }
    if not channels and protocol != 'uart':
        entry['notes'] = ['No requested pins could be resolved to sampled runtime channels.']
    return entry


def _serial_timeline(results: dict[str, Any]) -> dict[str, Any]:
    serial = results.get('serial')
    serial = serial if isinstance(serial, str) else ''
    tail = serial[-MAX_SERIAL_CHARS:]
    lines = tail.splitlines(keepends=True)
    # Represent as ordered chunks/lines with cumulative offsets in the shown tail.
    offset = max(0, len(serial) - len(tail))
    chunks = []
    cursor = 0
    for line in lines[-200:]:
        start = cursor
        cursor += len(line)
        chunks.append({'offset': offset + start, 'text': line})
    if not chunks and tail:
        chunks.append({'offset': offset, 'text': tail})
    payload = {
        'kind': 'uart_text',
        'buffer_chars': len(serial),
        'shown_chars': len(tail),
        'clipped': len(serial) > len(tail),
        'simulated_ms': _ms(results),
        'text_tail': tail,
        'chunks': chunks,
    }
    if not serial:
        payload['note'] = 'No UART text written yet (buffer empty).'
    else:
        payload['note'] = 'Ordered UART text timeline derived from the serial buffer. Exact per-bit/per-byte timestamps are not provided by the text buffer alone.'
    return payload


def capture_waveform(results: dict[str, Any], args: dict[str, Any] | None = None) -> dict[str, Any]:
    """Capture GPIO/I2C/SPI/UART signals over time as a logic-analyzer-style timeline."""
    if not isinstance(results, dict):
        return {'status': 'error', 'error': 'No simulation snapshot available.'}
    if not _running(results):
        return {
            'status': 'error',
            'captured': False,
            'error': 'The simulation is not running, so no live waveform can be captured. Compile, run, then capture.',
        }
    args = args or {}
    all_samples = _all_samples(results, limit=MAX_TIMELINE_SAMPLES)
    pins_reported = observation._pins(results)
    sampled_channels = sorted({pin for pin, _, _ in all_samples})
    driven_channels = [name for name, state in pins_reported.items() if isinstance(state, dict) and (state.get('level') is not None or state.get('drive') not in (None, 'z'))]

    requested_pins = args.get('pins')
    selected: list[str] = []
    if isinstance(requested_pins, list) and requested_pins:
        for pin in requested_pins[:MAX_CHANNELS]:
            resolved = _resolve_channel(results, pin)
            if resolved and resolved not in selected:
                selected.append(resolved)
    else:
        # default: sampled channels, then driven channels, bounded
        for ch in sampled_channels + [c for c in sorted(driven_channels) if c not in sampled_channels]:
            if ch not in selected:
                selected.append(ch)
            if len(selected) >= MAX_CHANNELS:
                break

    include_serial = bool(args.get('include_serial', True))
    include_gpio = bool(args.get('include_gpio', True))

    gpio_timelines = [_gpio_timeline(results, ch, all_samples) for ch in selected] if include_gpio else []
    buses_in = args.get('signals') or args.get('buses') or []
    buses = []
    if isinstance(buses_in, list):
        for spec in buses_in[:16]:
            bus = _bus_timeline(results, spec, all_samples)
            if bus:
                buses.append(bus)

    dropped = results.get('dropped_samples')
    window_note = observation._window_note(results)
    payload: dict[str, Any] = {
        'status': 'ok',
        'captured': True,
        'running': True,
        'engine': results.get('engine'),
        'simulated_ms': _ms(results),
        'cycles': results.get('cycles'),
        'artifact_id': results.get('artifact_id'),
        'window': {
            'sample_limit': MAX_TIMELINE_SAMPLES,
            'retained_edge_samples': len(all_samples),
            'dropped_samples': dropped if isinstance(dropped, int) else 0,
            'channels_reported': len(pins_reported),
            'channels_sampled': len(sampled_channels),
            'channels_captured': len(gpio_timelines),
            **({'note': window_note} if window_note else {}),
        },
        'gpio': gpio_timelines,
        'buses': buses,
    }
    if include_serial:
        payload['uart'] = _serial_timeline(results)

    warnings = [w for w in (results.get('support_warnings') or []) if isinstance(w, str)][:12]
    if warnings:
        payload['warnings'] = warnings

    payload['scope'] = (
        'Digital logic-analyzer-style timeline derived from retained emulator edge samples and UART text buffer. '
        'Dropped samples are not interpolated. I2C/SPI bus views are grouped pin timelines (not guaranteed protocol decodes). '
        'Not analog voltage/current, setup/hold, or real electrical-noise proof; real-board timing checks still required.'
    )
    if not gpio_timelines and not buses and not (include_serial and (results.get('serial') or '')):
        payload['note'] = 'No waveform data captured: no retained edge samples, no resolved bus pins, and no UART text in this window.'
    return payload
