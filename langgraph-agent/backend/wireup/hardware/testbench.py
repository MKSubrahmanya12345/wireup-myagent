"""Closed-Loop Agentic Hardware Testbench & Runtime Electrical Sanity Engine.

Bridges OpenCode MCP tools to the attached browser simulator (`HardwareRuntime`)
so the agent can:
  1. Inject live sensor values, button/keypad presses, rotary detents, and UART
     serial commands while firmware runs (`stimulate_component`, `send_serial`).
  2. Execute multi-step stimulus -> settle -> assertion test scenarios in a
     single deterministic tool call (`run_testbench`).
  3. Combine static Pre-Flight DRC (`backend/preflight.py`) with dynamic runtime
     telemetry (`results["peripherals"]`, CPU progress, floating switch checks)
     to catch electrical & wiring defects alongside behavioral regressions.
"""

from __future__ import annotations

import asyncio
import math
import re
from typing import Any

from fastapi import HTTPException

import backend.wireup.hardware.observation as observation
from backend.wireup.hardware.hardware import BOARD_CONFIG
from backend.wireup.hardware.preflight import (
    BOARD_PROFILES,
    _canonical_type,
    _is_mcu_gpio,
    _net_rails,
    analyze_preflight,
    build_electrical_nets,
)

VALID_ACTIONS = frozenset({
    'press',
    'release',
    'click',
    'rotate_cw',
    'rotate_ccw',
    'keypad_press',
    'dial_digit',
})


def _fail(status_code: int, detail: str) -> None:
    raise HTTPException(status_code=status_code, detail=detail)


def _require_browser_target(project: dict[str, Any]) -> dict[str, Any]:
    board = BOARD_CONFIG.get(project.get('board') or '')
    if not board or board.get('simulation') != 'browser':
        _fail(
            503,
            (board or {}).get('unavailable_reason')
            or 'Closed-loop browser testbench requires an Arduino Uno/Nano/Mega or Pico target with an attached browser studio tab.',
        )
    return board


def _sanitize_values(raw_values: Any) -> dict[str, Any]:
    if raw_values is None:
        return {}
    if not isinstance(raw_values, dict):
        _fail(400, 'values must be a JSON object mapping control keys to numbers, booleans, or 8-bit DIP arrays.')
    cleaned: dict[str, Any] = {}
    for key, val in raw_values.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            _fail(400, f'Invalid control key: {key!r}.')
        if isinstance(val, bool):
            cleaned[key] = val
        elif isinstance(val, (int, float)):
            if not math.isfinite(float(val)):
                _fail(400, f'Control value for {key!r} must be finite.')
            cleaned[key] = val
        elif key == 'values' and isinstance(val, list) and len(val) == 8:
            cleaned[key] = [1 if bool(item) else 0 for item in val]
        else:
            _fail(400, f'Unsupported value type for {key!r}; pass finite numbers, booleans, or an 8-element DIP array.')
    return cleaned


def _validate_stimulus(project: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        _fail(400, 'Each stimulus must be an object.')
    comp_id = raw.get('component_id')
    if not isinstance(comp_id, str) or not comp_id.strip():
        _fail(400, 'stimulus.component_id is required.')
    comp_ids = {c.get('id') for c in (project.get('components') or []) if isinstance(c, dict)}
    if comp_id not in comp_ids:
        _fail(404, f'Component {comp_id!r} does not exist in this project (available: {sorted(c for c in comp_ids if c)}).')

    values = _sanitize_values(raw.get('values'))
    action = raw.get('action')
    if action is not None and action not in VALID_ACTIONS:
        _fail(400, f'Unsupported action {action!r}; choose from {sorted(VALID_ACTIONS)}.')
    if not values and action is None:
        _fail(400, f'Stimulus for {comp_id!r} must specify `values` and/or `action`.')

    payload: dict[str, Any] = {'component_id': comp_id}
    if values:
        payload['values'] = values
    if action is not None:
        payload['action'] = action
    if raw.get('hold_ms') is not None:
        hold_ms = raw['hold_ms']
        if not isinstance(hold_ms, int) or isinstance(hold_ms, bool) or not (20 <= hold_ms <= 2000):
            _fail(400, 'hold_ms must be an integer between 20 and 2000.')
        payload['hold_ms'] = hold_ms
    if raw.get('steps') is not None:
        steps = raw['steps']
        if not isinstance(steps, int) or isinstance(steps, bool) or not (1 <= steps <= 20):
            _fail(400, 'steps must be an integer between 1 and 20.')
        payload['steps'] = steps
    if action == 'keypad_press':
        key = raw.get('key')
        if not isinstance(key, str) or len(key) != 1:
            _fail(400, 'keypad_press requires a single-character `key` (e.g. "1", "#", "A").')
        payload['key'] = key
    if action == 'dial_digit':
        digit = raw.get('digit')
        if not isinstance(digit, int) or isinstance(digit, bool) or not (0 <= digit <= 9):
            _fail(400, 'dial_digit requires an integer `digit` from 0 to 9.')
        payload['digit'] = digit
    return payload


def _check_floating_buttons(project: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect tactile pushbuttons wired without a valid pull-up / pull-down reference."""
    board_id = project.get('board')
    if not board_id or board_id in ('none', 'unselected'):
        return []
    components_list = [c for c in (project.get('components') or []) if isinstance(c, dict) and 'id' in c]
    components = {c['id']: c for c in components_list}
    buttons = [
        c for c in components_list
        if _canonical_type(c.get('type', '')) in ('pushbutton', 'pushbutton-6mm')
    ]
    if not buttons:
        return []

    nets = build_electrical_nets(project)
    pin_to_net: dict[tuple[str, str], str] = {}
    net_rails_map: dict[str, set[str]] = {}
    net_gpios_map: dict[str, list[str]] = {}
    for idx, (_, members) in enumerate(sorted(nets.items()), start=1):
        net_id = f'NET_{idx}'
        for ep in members:
            pin_to_net[ep] = net_id
        net_rails_map[net_id] = _net_rails(members, board_id, components)
        net_gpios_map[net_id] = [
            pin for comp_id, pin in members
            if (comp_id == 'board' or _canonical_type((components.get(comp_id) or {}).get('type', '')) in BOARD_PROFILES)
            and _is_mcu_gpio(board_id, pin)
        ]

    # Track nets tied to a power/ground rail through a pull resistor (1k..1M)
    pulled_up_nets: set[str] = set()
    pulled_down_nets: set[str] = set()
    for comp in components_list:
        if _canonical_type(comp.get('type', '')) != 'resistor':
            continue
        n1 = pin_to_net.get((comp['id'], '1'))
        n2 = pin_to_net.get((comp['id'], '2'))
        if not n1 or not n2 or n1 == n2:
            continue
        r1, r2 = net_rails_map.get(n1, set()), net_rails_map.get(n2, set())
        if ('5V' in r1 or '3.3V' in r1):
            pulled_up_nets.add(n2)
        if ('5V' in r2 or '3.3V' in r2):
            pulled_up_nets.add(n1)
        if 'GND' in r1:
            pulled_down_nets.add(n2)
        if 'GND' in r2:
            pulled_down_nets.add(n1)

    firmware_src = str(((project.get('firmware') or {}).get('source')) or '')
    uses_internal_pullup = bool(re.search(r'\bINPUT_PULLUP\b', firmware_src))

    findings: list[dict[str, Any]] = []
    for btn in buttons:
        bid = btn['id']
        side1_nets = {pin_to_net[(bid, p)] for p in ('1.l', '1.r', '1') if (bid, p) in pin_to_net}
        side2_nets = {pin_to_net[(bid, p)] for p in ('2.l', '2.r', '2') if (bid, p) in pin_to_net}
        all_nets = side1_nets | side2_nets
        if len(side1_nets) == 0 or len(side2_nets) == 0:
            findings.append({
                'code': 'BUTTON_OPEN_CONTACT',
                'severity': 'warning',
                'component': bid,
                'title': f'Pushbutton `{bid}` has only one contact side wired',
                'detail': f'`{bid}` requires one side (`1.l`/`1.r`) on an MCU GPIO and the opposite side (`2.l`/`2.r`) on GND or VCC.',
                'fix': f'Wire `{bid}` across side 1 and side 2 so pressing the button closes the circuit.',
            })
            continue

        gpio_nets = [n for n in all_nets if net_gpios_map.get(n)]
        rail_sides = set().union(*(net_rails_map.get(n, set()) for n in all_nets))
        if not gpio_nets:
            continue
        if 'GND' in rail_sides:
            has_pullup = uses_internal_pullup or any(n in pulled_up_nets for n in gpio_nets)
            if not has_pullup:
                findings.append({
                    'code': 'BUTTON_FLOATING_INPUT',
                    'severity': 'warning',
                    'component': bid,
                    'title': f'Pushbutton `{bid}` switches to GND without INPUT_PULLUP or pull-up resistor',
                    'detail': f'`{bid}` pulls {", ".join(net_gpios_map[gpio_nets[0]])} to GND when pressed, '
                              'but the pin floats when released because neither `INPUT_PULLUP` nor an external pull-up resistor was detected.',
                    'fix': 'Configure the pin with `pinMode(pin, INPUT_PULLUP)` in firmware or add a 10 kΩ resistor to VCC.',
                })
        elif '5V' in rail_sides or '3.3V' in rail_sides:
            has_pulldown = any(n in pulled_down_nets for n in gpio_nets)
            if not has_pulldown:
                findings.append({
                    'code': 'BUTTON_MISSING_PULLDOWN',
                    'severity': 'warning',
                    'component': bid,
                    'title': f'Pushbutton `{bid}` switches to VCC without a pull-down resistor',
                    'detail': f'`{bid}` drives {", ".join(net_gpios_map[gpio_nets[0]])} HIGH when pressed, '
                              'but AVR/Arduino GPIOs lack internal pull-downs (`INPUT_PULLDOWN`) so the input floats when released.',
                    'fix': 'Add a 10 kΩ pull-down resistor to GND, or rewire the button to GND and use `INPUT_PULLUP`.',
                })
    return findings


def check_electrical_sanity(
    project: dict[str, Any],
    results: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Combine static Pre-Flight DRC with live simulator peripheral & CPU telemetry."""
    preflight = analyze_preflight(project)
    findings: list[dict[str, Any]] = list(preflight.get('findings') or [])
    findings.extend(_check_floating_buttons(project))

    unattached_peripherals: list[dict[str, Any]] = []
    if isinstance(results, dict):
        peripherals = results.get('peripherals')
        if isinstance(peripherals, dict):
            for comp_id, state in sorted(peripherals.items()):
                if not isinstance(state, dict):
                    continue
                if not state.get('attached'):
                    reason = state.get('warning') or 'Peripheral failed to attach in browser simulator.'
                    unattached_peripherals.append({
                        'component': comp_id,
                        'type': state.get('type'),
                        'reason': reason,
                    })
                    findings.append({
                        'code': 'PERIPHERAL_UNATTACHED',
                        'severity': 'error',
                        'component': comp_id,
                        'title': f'Peripheral `{comp_id}` ({state.get("type")}) is not electrically attached in simulation',
                        'detail': str(reason),
                        'fix': f'Check power rails (VCC/GND) and signal pins on `{comp_id}` against catalog pin names.',
                    })
                elif state.get('warning'):
                    findings.append({
                        'code': 'PERIPHERAL_BUS_WARNING',
                        'severity': 'warning',
                        'component': comp_id,
                        'title': f'Bus/timing diagnostic on `{comp_id}`',
                        'detail': str(state['warning']),
                        'fix': 'Resolve shared chip-select or bus address conflicts.',
                    })
        if results.get('progress') == 'stalled':
            findings.append({
                'code': 'CPU_STALLED',
                'severity': 'error',
                'title': 'Simulated MCU clock is stalled',
                'detail': 'No guest CPU cycles advanced during the observation window.',
                'fix': 'Restart the simulation or inspect firmware for tight sleep/halt instructions.',
            })
        if not results.get('running') and results.get('stop_reason'):
            findings.append({
                'code': 'SIMULATION_STOPPED',
                'severity': 'warning',
                'title': 'Simulation stopped unexpectedly',
                'detail': str(results['stop_reason']),
                'fix': 'Press Run or call `run_simulation` after resolving the reported stop reason.',
            })

    errors = [f for f in findings if f.get('severity') == 'error']
    warnings = [f for f in findings if f.get('severity') == 'warning']
    verdict = 'fail' if errors else ('caution' if warnings else 'pass')
    return {
        'verdict': verdict,
        'errors': len(errors),
        'warnings': len(warnings),
        'findings': findings,
        'unattached_peripherals': unattached_peripherals,
        'rail_budgets': preflight.get('rail_budgets', []),
    }


async def _read_snapshot(service, project_id: str) -> dict[str, Any]:
    ack = await service.runtime.command(
        project_id,
        'read_simulation_results',
        {'sample_limit': observation.MAX_SAMPLES},
    )
    results = ack.get('result') if isinstance(ack, dict) else None
    if not isinstance(results, dict):
        _fail(502, 'The browser runtime returned no observation snapshot.')
    return results


async def stimulate_component(
    service,
    project: dict[str, Any],
    args: dict[str, Any],
    runtime_token: str | None,
) -> dict[str, Any]:
    """Send a live sensor/button/encoder/keypad stimulus to the running browser simulator."""
    service.authorize_runtime(project, runtime_token)
    _require_browser_target(project)
    payload = _validate_stimulus(project, args)
    settle_ms = args.get('settle_ms', 150)
    if not isinstance(settle_ms, int) or isinstance(settle_ms, bool) or not (0 <= settle_ms <= 3000):
        _fail(400, 'settle_ms must be an integer between 0 and 3000.')

    ack = await service.runtime.command(project['id'], 'stimulate_component', payload)
    results = ack.get('result') if isinstance(ack, dict) else None
    if settle_ms > 0:
        await asyncio.sleep(settle_ms / 1000.0)
        results = await _read_snapshot(service, project['id'])
    elif not isinstance(results, dict):
        results = await _read_snapshot(service, project['id'])

    comp_id = payload['component_id']
    peripheral = ((results.get('peripherals') or {}) if isinstance(results, dict) else {}).get(comp_id)
    serial_text = str(results.get('serial') or '')
    return {
        'status': 'ok',
        'component_id': comp_id,
        'applied': {k: v for k, v in payload.items() if k != 'component_id'},
        'settle_ms': settle_ms,
        'simulated_ms': results.get('simulated_ms'),
        'peripheral': peripheral,
        'serial_tail': serial_text[-500:],
    }


async def send_serial_input(
    service,
    project: dict[str, Any],
    args: dict[str, Any],
    runtime_token: str | None,
) -> dict[str, Any]:
    """Transmit UART text into the running MCU and optionally wait for serial reply."""
    service.authorize_runtime(project, runtime_token)
    _require_browser_target(project)
    data = args.get('data')
    if not isinstance(data, str) or not data or len(data) > 2048:
        _fail(400, 'send_serial requires a non-empty `data` string up to 2048 characters.')
    append_newline = bool(args.get('append_newline', True))
    wait_ms = args.get('wait_ms', 250)
    if not isinstance(wait_ms, int) or isinstance(wait_ms, bool) or not (0 <= wait_ms <= 4000):
        _fail(400, 'wait_ms must be an integer between 0 and 4000.')

    before = await _read_snapshot(service, project['id'])
    cursor = len(str(before.get('serial') or ''))
    await service.runtime.command(
        project['id'],
        'send_serial',
        {'data': data, 'append_newline': append_newline},
    )
    if wait_ms > 0:
        await asyncio.sleep(wait_ms / 1000.0)
    after = await _read_snapshot(service, project['id'])
    reply = observation.read_serial(after, cursor)
    return {
        'status': 'ok',
        'sent': data + ('\n' if append_newline else ''),
        'wait_ms': wait_ms,
        'simulated_ms': after.get('simulated_ms'),
        'reply': reply.get('text', ''),
        'new_chars': reply.get('new_chars', 0),
    }


async def run_testbench(
    service,
    project: dict[str, Any],
    args: dict[str, Any],
    runtime_token: str | None,
) -> dict[str, Any]:
    """Execute a multi-step closed-loop stimulus -> settle -> assertion testbench."""
    service.authorize_runtime(project, runtime_token)
    _require_browser_target(project)

    steps = args.get('steps')
    if not isinstance(steps, list) or not (1 <= len(steps) <= 10):
        _fail(400, 'run_testbench requires 1 to 10 test steps.')

    restart = bool(args.get('restart', True))
    stop_when_done = bool(args.get('stop_when_done', False))
    boot_ms = args.get('boot_ms', 250)
    if not isinstance(boot_ms, int) or isinstance(boot_ms, bool) or not (0 <= boot_ms <= 3000):
        _fail(400, 'boot_ms must be an integer between 0 and 3000.')

    # Validate all stimuli upfront before starting/mutating runtime state
    normalized_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            _fail(400, f'Step {idx} must be an object.')
        raw_stimuli = step.get('stimuli')
        single_stimulus = step.get('stimulus')
        stim_list: list[dict[str, Any]] = []
        if single_stimulus is not None:
            stim_list.append(_validate_stimulus(project, single_stimulus))
        if raw_stimuli is not None:
            if not isinstance(raw_stimuli, list) or len(raw_stimuli) > 8:
                _fail(400, f'Step {idx}: stimuli must be a list of up to 8 items.')
            stim_list.extend(_validate_stimulus(project, item) for item in raw_stimuli)

        serial_tx = step.get('serial_tx')
        if serial_tx is not None and (not isinstance(serial_tx, str) or len(serial_tx) > 2048):
            _fail(400, f'Step {idx}: serial_tx must be a string up to 2048 characters.')

        settle_ms = step.get('settle_ms', 300)
        if not isinstance(settle_ms, int) or isinstance(settle_ms, bool) or not (0 <= settle_ms <= 4000):
            _fail(400, f'Step {idx}: settle_ms must be an integer between 0 and 4000.')

        assertions = step.get('assertions') or []
        if not isinstance(assertions, list) or len(assertions) > 12:
            _fail(400, f'Step {idx}: assertions must be a list of 0 to 12 items.')

        normalized_steps.append({
            'index': idx,
            'name': str(step.get('name') or f'Step {idx}')[:120],
            'stimuli': stim_list,
            'serial_tx': serial_tx,
            'append_newline': bool(step.get('append_newline', True)),
            'settle_ms': settle_ms,
            'step_serial_only': bool(step.get('step_serial_only', True)),
            'assertions': assertions,
        })

    # Start or verify running simulation
    current = await _read_snapshot(service, project['id'])
    if restart or not current.get('running'):
        await service.command(project['id'], 'run_simulation', {}, runtime_token=runtime_token)
        if boot_ms > 0:
            await asyncio.sleep(boot_ms / 1000.0)
        current = await _read_snapshot(service, project['id'])

    step_reports: list[dict[str, Any]] = []
    all_steps_passed = True

    for spec in normalized_steps:
        step_cursor = len(str(current.get('serial') or ''))
        for stim in spec['stimuli']:
            await service.runtime.command(project['id'], 'stimulate_component', stim)
        if spec['serial_tx'] is not None:
            await service.runtime.command(
                project['id'],
                'send_serial',
                {'data': spec['serial_tx'], 'append_newline': spec['append_newline']},
            )
        if spec['settle_ms'] > 0:
            await asyncio.sleep(spec['settle_ms'] / 1000.0)

        current = await _read_snapshot(service, project['id'])
        full_serial = str(current.get('serial') or '')
        step_serial = full_serial[step_cursor:]

        eval_snapshot = (
            {**current, 'serial': step_serial}
            if spec['step_serial_only']
            else current
        )
        if spec['assertions']:
            verdict = observation.verify_behavior(eval_snapshot, spec['assertions'])
            step_ok = bool(verdict.get('verified'))
            assertion_results = verdict.get('assertions', [])
            step_error = verdict.get('error')
        else:
            step_ok = bool(current.get('running'))
            assertion_results = []
            step_error = None if step_ok else 'Simulation is not running.'

        if not step_ok:
            all_steps_passed = False

        step_reports.append({
            'step': spec['index'],
            'name': spec['name'],
            'ok': step_ok,
            'simulated_ms': current.get('simulated_ms'),
            'stimuli_applied': len(spec['stimuli']),
            **({'serial_tx': spec['serial_tx']} if spec['serial_tx'] is not None else {}),
            'serial_delta': step_serial[-400:],
            'assertions': assertion_results,
            **({'error': step_error} if step_error else {}),
        })

    electrical = check_electrical_sanity(project, current)
    if stop_when_done:
        await service.command(project['id'], 'stop_simulation', {}, runtime_token=runtime_token)

    overall_verified = all_steps_passed and electrical['errors'] == 0
    return {
        'status': 'ok',
        'verified': overall_verified,
        'steps_passed': sum(1 for s in step_reports if s['ok']),
        'steps_total': len(step_reports),
        'steps': step_reports,
        'electrical_sanity': electrical,
        'scope': (
            'Closed-loop digital & peripheral model testbench over the attached browser emulator '
            'combined with heuristic electrical DRC; does not replace physical bench current/thermal testing.'
        ),
        **(
            {
                'remediation': (
                    'Inspect failed step assertions (`serial_delta`, `measured` vs `expected`) and '
                    '`electrical_sanity.findings` (especially `PERIPHERAL_UNATTACHED` or DRC errors), '
                    'fix wiring or firmware, recompile if firmware changed, and re-run `run_testbench`.'
                )
            }
            if not overall_verified
            else {}
        ),
    }
