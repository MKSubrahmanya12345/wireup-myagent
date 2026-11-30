"""Evidence-only tools over the real browser runtime; an observation never mutates.

read_serial(results, cursor) returns only the console text written after the given
character cursor, so repeated reads stay incremental instead of repeating the whole
UART buffer. probe_pin(results, pin) reduces retained emulator edge samples to edge
count, measured period, frequency and duty cycle. read_instruments(results) reports
the pins the runtime actually drives plus implemented peripheral models and their
warnings. verify_behavior(results, assertions) checks declared behavior against that
same measured evidence with an explicit tolerance and returns one verdict per
assertion.

Every payload names its measurement window and what it does not prove. These are
digital observations from the selected emulator: they are not analog current,
physical timing, or a safety certification, and an unknown level is reported as
unknown rather than guessed.
"""

SERIAL_CHARS = 4000
SAMPLE_CHARS = 64
DEFAULT_TOLERANCE = 0.1
DEFAULT_EDGES = 2
MAX_SAMPLES = 512
KINDS = ('pin_frequency', 'pin_toggles', 'pin_level', 'serial_contains', 'serial_matches', 'serial_regex', 'peripheral_value')


def _number(value):
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _running(results):
    return isinstance(results, dict) and results.get('running') is True


def _ms(results):
    value = _number(results.get('simulated_ms'))
    return round(value, 3) if value is not None else None


def _pins(results):
    pins = results.get('pins')
    return pins if isinstance(pins, dict) else {}


def _channel(results, pin):
    """Resolve a requested pin name against the channels the runtime actually reports."""
    pins = _pins(results)
    if not isinstance(pin, str) or not pin.strip() or not pins:
        return None
    folded = {name.upper(): name for name in pins}
    raw = pin.strip().upper()
    digits = raw[4:] if raw.startswith('GPIO') else raw[2:] if raw.startswith('GP') else raw[1:] if raw.startswith('D') else raw
    candidates = [raw, digits]
    if digits.isdigit():
        candidates += ['D' + digits, 'GP' + digits, 'GPIO' + digits]
    if raw.startswith('A') and raw[1:].isdigit():
        candidates += ['A' + raw[1:]]
    for candidate in candidates:
        if candidate in folded:
            return folded[candidate]
    return None


def _edges(results, channel):
    """Return edge samples for one channel ordered by simulated time."""
    samples = results.get('samples')
    if not isinstance(samples, list):
        return []
    ordered = []
    for sample in samples:
        if not isinstance(sample, dict) or sample.get('pin') != channel:
            continue
        time_ms = _number(sample.get('time_ms'))
        if time_ms is None or not isinstance(sample.get('level'), bool):
            continue
        ordered.append((time_ms, sample['level']))
    return sorted(ordered)[-SAMPLE_CHARS:]


def _timing(edges):
    """Reduce ordered edges to measured period, frequency and duty cycle."""
    if len(edges) < 2:
        return {'edges': len(edges), 'period_ms': None, 'frequency_hz': None, 'duty_cycle': None}
    window = edges[-1][0] - edges[0][0]
    high = sum(later[0] - earlier[0] for earlier, later in zip(edges, edges[1:]) if earlier[1])
    rising = [later[0] for earlier, later in zip(edges, edges[1:]) if not earlier[1] and later[1]]
    gaps = [later - earlier for earlier, later in zip(rising, rising[1:]) if later > earlier]
    period = sorted(gaps)[len(gaps) // 2] if gaps else None
    return {
        'edges': len(edges),
        'period_ms': round(period, 3) if period else None,
        'frequency_hz': round(1000.0 / period, 3) if period else None,
        'duty_cycle': round(high / window, 4) if window > 0 else None,
        'window_ms': round(window, 3),
    }


def _level(results, channel):
    channel_state = _pins(results).get(channel)
    return channel_state if isinstance(channel_state, dict) else {}


def _window_note(results):
    dropped = results.get('dropped_samples')
    if isinstance(dropped, int) and dropped > 0:
        return f'{dropped} earlier edges were dropped by the bounded sample ring; measurements cover only retained edges.'
    return None


def read_serial(results, cursor=0):
    """Return console text written after cursor, plus the next cursor."""
    buffer = results.get('serial')
    buffer = buffer if isinstance(buffer, str) else ''
    start = cursor if isinstance(cursor, int) and not isinstance(cursor, bool) and 0 <= cursor <= len(buffer) else 0
    restarted = start == 0 and isinstance(cursor, int) and cursor > len(buffer)
    fresh = buffer[start:]
    clipped = len(fresh) > SERIAL_CHARS
    if clipped:
        fresh = fresh[-SERIAL_CHARS:]
    payload = {
        'status': 'ok', 'running': _running(results), 'text': fresh,
        'new_chars': len(buffer) - start, 'shown_chars': len(fresh), 'clipped': clipped,
        'cursor': len(buffer), 'buffer_chars': len(buffer), 'restarted': restarted,
        'simulated_ms': _ms(results),
    }
    if clipped:
        payload['note'] = f'Only the last {SERIAL_CHARS} characters of this read are shown; earlier text was already sent.'
    elif not fresh:
        payload['note'] = (
            'The firmware has written nothing to Serial yet. Confirm Serial.begin() runs and the sketch reaches a Serial call.'
            if not buffer else
            'No new console output since the previous read; the firmware has not printed since then.'
        )
    return payload


def probe_pin(results, pin):
    """Measure one pin from retained edge samples instead of guessing from firmware."""
    channel = _channel(results, pin)
    if channel is None:
        available = sorted(_pins(results))[:24]
        return {'status': 'error',
                'error': f'Unknown pin {pin!r} for this runtime. Reported channels: {", ".join(available) or "none (start the simulation first)"}.'}
    edges = _edges(results, channel)
    state = _level(results, channel)
    payload = {
        'status': 'ok', 'pin': channel, 'running': _running(results),
        'level': state.get('level'), 'drive': state.get('drive'),
        **_timing(edges), 'simulated_ms': _ms(results),
        'recent_edges': [{'at_ms': round(at, 3), 'level': 'high' if level else 'low'} for at, level in edges[-8:]],
    }
    notes = [note for note in (_window_note(results),) if note]
    if not edges:
        notes.append(f'No edges retained for {channel}; the pin is static, unwired, or the sample ring rotated. read_instruments lists every driven channel.')
    elif payload['frequency_hz'] is None:
        notes.append(f'{channel} changed level but no full cycle was retained, so no frequency is reported.')
    if state.get('level') is None:
        notes.append(f'{channel} is not driven by the firmware right now; its level is unknown, not low.')
    if notes:
        payload['note'] = ' '.join(notes)
    payload['scope'] = 'Edge samples recorded by the selected emulator; dropped edges are never interpolated.'
    return payload


def read_instruments(results):
    """Report driven pins, implemented peripheral models and their warnings."""
    pins = _pins(results)
    driven, idle = {}, 0
    for name, state in pins.items():
        if not isinstance(state, dict):
            continue
        if state.get('level') is not None or state.get('drive') not in (None, 'z'):
            driven[name] = {'level': state.get('level'), 'drive': state.get('drive')}
        else:
            idle += 1
    peripherals = results.get('peripherals')
    payload = {
        'status': 'ok', 'running': _running(results), 'engine': results.get('engine'),
        'simulated_ms': _ms(results), 'cycles': results.get('cycles'),
        'artifact_id': results.get('artifact_id'), 'driven_pins': driven,
        'undriven_channels': idle,
        'peripherals': peripherals if isinstance(peripherals, dict) else {},
        'warnings': [warning for warning in results.get('support_warnings') or [] if isinstance(warning, str)][:12],
    }
    if 'state' in results:
        payload['state'] = results.get('state')
    if results.get('error'):
        payload['error'] = str(results['error'])[:500]
    if not driven:
        payload['note'] = 'No channel is driven. Start the simulation and let the firmware reach pinMode/digitalWrite before reading instruments.'
    payload['scope'] = 'Digital levels and implemented peripheral models only; no analog current, no unsimulated part.'
    return payload


def _check(assertion, results, serial):
    kind = assertion.get('kind')
    tolerance = assertion.get('tolerance')
    tolerance = DEFAULT_TOLERANCE if tolerance is None else float(tolerance)
    verdict = {'kind': kind, 'ok': False}
    if kind == 'peripheral_value':
        component = assertion.get('component')
        key = assertion.get('key')
        peripherals = results.get('peripherals') if isinstance(results.get('peripherals'), dict) else {}
        entry = peripherals.get(component) if isinstance(component, str) else None
        if not isinstance(entry, dict):
            verdict['detail'] = f'Peripheral {component!r} was not reported in runtime telemetry.'
            return verdict
        if not entry.get('attached'):
            warn = entry.get('warning') or 'Peripheral is not attached to the simulator.'
            verdict['detail'] = f'Peripheral {component!r} is unattached: {warn}'
            return verdict
        values = entry.get('values') if isinstance(entry.get('values'), dict) else {}
        if not isinstance(key, str) or key not in values:
            verdict['detail'] = f'Peripheral {component!r} does not expose value {key!r} (available: {sorted(values.keys())}).'
            return verdict
        measured = values[key]
        verdict.update(component=component, key=key, measured=measured)
        eq_val = assertion.get('equals')
        min_val = _number(assertion.get('min'))
        max_val = _number(assertion.get('max'))
        if eq_val is not None:
            verdict['expected'] = eq_val
            if isinstance(eq_val, (int, float)) and not isinstance(eq_val, bool) and _number(measured) is not None:
                band = max(abs(float(eq_val)) * tolerance, 1e-6)
                verdict['ok'] = abs(float(measured) - float(eq_val)) <= band
            else:
                verdict['ok'] = measured == eq_val
            verdict['detail'] = (
                f'{component}.{key} matched {eq_val!r} (measured {measured!r}).'
                if verdict['ok'] else
                f'{component}.{key} measured {measured!r}, expected {eq_val!r}.'
            )
            return verdict
        if min_val is not None or max_val is not None:
            num = _number(measured)
            bounds = f'[{min_val if min_val is not None else "-inf"}, {max_val if max_val is not None else "+inf"}]'
            verdict['expected'] = bounds
            if num is None:
                verdict['detail'] = f'{component}.{key} measured non-numeric {measured!r}, expected {bounds}.'
                return verdict
            ok_min = min_val is None or num >= min_val
            ok_max = max_val is None or num <= max_val
            verdict['ok'] = ok_min and ok_max
            verdict['detail'] = (
                f'{component}.{key} measured {num:g} within {bounds}.'
                if verdict['ok'] else
                f'{component}.{key} measured {num:g}, outside {bounds}.'
            )
            return verdict
        verdict['detail'] = 'peripheral_value requires equals, min, or max.'
        return verdict
    if kind in ('pin_frequency', 'pin_toggles', 'pin_level'):
        channel = _channel(results, assertion.get('pin'))
        if channel is None:
            verdict['detail'] = f'Unknown pin {assertion.get("pin")!r}; no measurement is possible for it.'
            return verdict
        verdict['pin'] = channel
        edges = _edges(results, channel)
        timing = _timing(edges)
        if kind == 'pin_toggles':
            want = assertion.get('min_edges') or DEFAULT_EDGES
            verdict.update(expected=f'{want} edges', measured=timing['edges'])
            verdict['ok'] = timing['edges'] >= want
            verdict['detail'] = (f'{timing["edges"]} edges met the {want}-edge minimum.'
                                 if verdict['ok'] else
                                 f'{channel} produced {timing["edges"]} edges; at least {want} were expected.')
        elif kind == 'pin_frequency':
            want = _number(assertion.get('frequency_hz'))
            if not want or want <= 0:
                verdict['detail'] = 'pin_frequency needs a positive frequency_hz.'
                return verdict
            measured = timing['frequency_hz']
            verdict.update(expected=f'{want:g} Hz ±{tolerance * 100:g}%', measured=measured)
            verdict['ok'] = measured is not None and abs(measured - want) <= want * tolerance
            verdict['detail'] = (f'Measured {measured:g} Hz within tolerance.' if verdict['ok'] and measured is not None else
                                 f'No complete cycle was retained for {channel}; measure again after more simulated time.' if measured is None else
                                 f'Measured {measured:g} Hz against {want:g} Hz ±{tolerance * 100:g}%.')
        else:
            want = assertion.get('level')
            if want not in ('high', 'low'):
                verdict['detail'] = 'pin_level needs level to be high or low.'
                return verdict
            state = _level(results, channel)
            measured = state.get('level')
            verdict.update(expected=want, measured='high' if measured is True else 'low' if measured is False else None)
            verdict['ok'] = (measured is True and want == 'high') or (measured is False and want == 'low')
            verdict['detail'] = ('Level matched.' if verdict['ok'] else
                                 f'{channel} is not driven, so its level is unknown rather than {want}.' if measured is None else
                                 f'{channel} is {verdict["measured"]} instead of {want}.')
        return verdict
    expect = assertion.get('expect') or ''
    verdict['expected'] = expect
    if kind == 'serial_contains':
        verdict['ok'] = bool(expect) and expect in serial
        verdict['detail'] = 'Serial text contained the expected text.' if verdict['ok'] else f'Serial output does not contain {expect!r}.'
        return verdict
    try:
        import re
        verdict['ok'] = bool(expect) and re.search(expect, serial) is not None
        verdict['detail'] = 'Serial text matched the expected pattern.' if verdict['ok'] else f'Serial output does not match {expect!r}.'
    except re.error:
        verdict['detail'] = 'The expected pattern is not a valid regular expression.'
    return verdict


def verify_behavior(results, assertions):
    """Check declared behavior against measured runtime evidence."""
    if not _running(results):
        return {'status': 'error', 'verified': False,
                'error': 'The simulation is not running, so no behavior can be verified. Compile, run, then verify the actual runtime.'}
    if not isinstance(assertions, list) or not assertions or len(assertions) > 12:
        return {'status': 'error', 'error': 'Provide 1 to 12 behavior assertions.'}
    invalid = [assertion for assertion in assertions
               if not isinstance(assertion, dict) or assertion.get('kind') not in KINDS]
    if invalid:
        return {'status': 'error', 'error': 'Assertion kinds must be one of: ' + ', '.join(KINDS) + '.'}
    serial = results.get('serial')
    serial = serial if isinstance(serial, str) else ''
    verdicts = [_check(assertion, results, serial) for assertion in assertions]
    passed = sum(1 for verdict in verdicts if verdict['ok'])
    payload = {
        'status': 'ok', 'verified': passed == len(verdicts), 'passed': passed,
        'total': len(verdicts), 'simulated_ms': _ms(results), 'assertions': verdicts,
        'scope': 'Measured from retained emulator edges and UART text in this run only; a passing verdict is not physical, analog or safety proof.',
    }
    if passed != len(verdicts):
        payload['note'] = 'Report every failed measurement honestly; fix the firmware or wiring, run again, and verify again rather than claiming success.'
    return payload
