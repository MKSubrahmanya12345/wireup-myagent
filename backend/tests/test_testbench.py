"""Tests for the Closed-Loop Agentic Hardware Testbench & Runtime Electrical Sanity."""

from __future__ import annotations

import json
from typing import Any

import pytest

import backend.wireup.hardware.observation as observation
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_tools import MCPToolRuntime, TOOL_DEFINITIONS
from backend.wireup.hardware.testbench import check_electrical_sanity


class FakeBrowserRuntime:
    """In-memory stand-in for the browser WebSocket runtime channel."""

    def __init__(self) -> None:
        self.running = False
        self.simulated_ms = 0.0
        self.serial = ''
        self.pins: dict[str, dict[str, Any]] = {
            'D2': {'level': True, 'drive': 'input'},
            'D8': {'level': False, 'drive': 'mcu'},
            'D13': {'level': False, 'drive': 'mcu'},
        }
        self.samples: list[dict[str, Any]] = []
        self.peripherals: dict[str, dict[str, Any]] = {
            'dht1': {
                'type': 'dht22',
                'attached': True,
                'values': {'temperature': 25.0, 'humidity': 50.0},
            },
            'servo1': {
                'type': 'servo',
                'attached': True,
                'values': {'angle': 0},
            },
        }
        self.commands_received: list[tuple[str, dict[str, Any]]] = []

    def snapshot(self) -> dict[str, Any]:
        return {
            'running': self.running,
            'simulated_ms': self.simulated_ms,
            'cycles': int(self.simulated_ms * 16_000),
            'serial': self.serial,
            'pins': self.pins,
            'samples': list(self.samples),
            'peripherals': self.peripherals,
        }

    async def command(self, project_id: str, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        args = args or {}
        self.commands_received.append((name, args))
        if name == 'run_simulation':
            self.running = True
            self.simulated_ms = 250.0
            self.serial = 'BOOT OK\nTEMP=25.0 NORMAL\n'
            self.pins['D8'] = {'level': False, 'drive': 'mcu'}
        elif name == 'stop_simulation':
            self.running = False
        elif name == 'stimulate_component':
            self.simulated_ms += 120.0
            cid = args['component_id']
            vals = args.get('values') or {}
            if cid in self.peripherals:
                self.peripherals[cid]['values'].update(vals)
            # Simulate thermostat logic: fan pin D8 turns HIGH and servo moves to 90° above 30 °C
            temp = self.peripherals['dht1']['values'].get('temperature', 25.0)
            if temp >= 30.0:
                self.pins['D8'] = {'level': True, 'drive': 'mcu'}
                self.peripherals['servo1']['values']['angle'] = 90
                self.serial += f'TEMP={temp:.1f} ALARM_HIGH\n'
            else:
                self.pins['D8'] = {'level': False, 'drive': 'mcu'}
                self.peripherals['servo1']['values']['angle'] = 0
                self.serial += f'TEMP={temp:.1f} NORMAL\n'
            if args.get('action') == 'click':
                self.serial += 'BTN_CLICKED\n'
        elif name == 'send_serial':
            self.simulated_ms += 60.0
            cmd = (args.get('data') or '').strip()
            self.serial += f'ACK:{cmd}\n'
        elif name == 'read_simulation_results':
            self.simulated_ms += 10.0
        return {'status': 'acknowledged', 'command': name, 'result': self.snapshot()}


def _build_thermostat_project(tmp_path) -> tuple[HardwareService, dict[str, Any], FakeBrowserRuntime]:
    fake_rt = FakeBrowserRuntime()
    svc = HardwareService(tmp_path / 'projects', runtime=fake_rt)
    created = svc.create_project('Thermostat Bench', board='arduino-uno')
    pid = created['id']
    token = created['runtime_token']

    for comp in (
        {'type': 'dht22', 'id': 'dht1', 'x': 240, 'y': 120},
        {'type': 'servo', 'id': 'servo1', 'x': 380, 'y': 120},
        {'type': 'pushbutton', 'id': 'btn1', 'x': 240, 'y': 260},
    ):
        project = svc.get_project(pid)
        svc._mutate(pid, 'add_component', {**comp, 'expected_revision': project['revision']})

    for wire in (
        {'from': {'component': 'dht1', 'pin': 'VCC'}, 'to': {'component': 'board', 'pin': '5V'}},
        {'from': {'component': 'dht1', 'pin': 'GND'}, 'to': {'component': 'board', 'pin': 'GND.1'}},
        {'from': {'component': 'dht1', 'pin': 'SDA'}, 'to': {'component': 'board', 'pin': '2'}},
        {'from': {'component': 'servo1', 'pin': 'V+'}, 'to': {'component': 'board', 'pin': '5V'}},
        {'from': {'component': 'servo1', 'pin': 'GND'}, 'to': {'component': 'board', 'pin': 'GND.2'}},
        {'from': {'component': 'servo1', 'pin': 'PWM'}, 'to': {'component': 'board', 'pin': '9'}},
        {'from': {'component': 'btn1', 'pin': '1.l'}, 'to': {'component': 'board', 'pin': '4'}},
        {'from': {'component': 'btn1', 'pin': '2.l'}, 'to': {'component': 'board', 'pin': 'GND.1'}},
    ):
        project = svc.get_project(pid)
        svc._mutate(pid, 'connect_wire', {**wire, 'expected_revision': project['revision']})

    project = svc.get_project(pid)
    svc._mutate(
        pid,
        'generate_firmware',
        {
            'source': 'void setup() { pinMode(4, INPUT_PULLUP); pinMode(8, OUTPUT); Serial.begin(9600); }\nvoid loop() {}\n',
            'expected_revision': project['revision'],
        },
    )

    # Seed a matching compiled artifact so run_simulation passes the artifact freshness gate
    raw = svc._load(pid)
    artifact = {
        'id': 'art_bench_1',
        'board': 'arduino-uno',
        'format': 'hex',
        'program': ':00000001FF',
        'hex': ':00000001FF',
        'source_revision': raw['firmware']['revision'],
    }
    raw['_artifacts']['art_bench_1'] = artifact
    raw['compiler'] = {'status': 'simulation_ready', 'artifact': artifact, 'errors': []}
    svc._save(raw)

    final_proj = svc.get_project(pid)
    final_proj['runtime_token'] = token
    return svc, final_proj, fake_rt


def test_mcp_tool_schemas_inline_without_refs():
    serialized = json.dumps(TOOL_DEFINITIONS)
    assert '"$ref"' not in serialized
    assert '"$defs"' not in serialized
    names = {tool['name'] for tool in TOOL_DEFINITIONS}
    assert {'set_component_input', 'send_serial', 'run_testbench'}.issubset(names)


def test_observation_supports_serial_regex_and_peripheral_value():
    snap = {
        'running': True,
        'simulated_ms': 420.0,
        'serial': 'BOOT\nTEMP=36.5 ALARM_HIGH\n',
        'pins': {'D8': {'level': True, 'drive': 'mcu'}},
        'samples': [],
        'peripherals': {
            'servo1': {'type': 'servo', 'attached': True, 'values': {'angle': 90}},
            'oled1': {'type': 'ssd1306', 'attached': False, 'warning': 'SDA not wired', 'values': {}},
        },
    }
    res = observation.verify_behavior(
        snap,
        [
            {'kind': 'serial_regex', 'expect': r'TEMP=36\.\d+\s+ALARM_HIGH'},
            {'kind': 'peripheral_value', 'component': 'servo1', 'key': 'angle', 'equals': 90},
            {'kind': 'peripheral_value', 'component': 'servo1', 'key': 'angle', 'min': 85, 'max': 95},
        ],
    )
    assert res['verified'] is True
    assert res['passed'] == 3

    unattached = observation.verify_behavior(
        snap,
        [{'kind': 'peripheral_value', 'component': 'oled1', 'key': 'contrast', 'equals': 255}],
    )
    assert unattached['verified'] is False
    assert 'unattached' in unattached['assertions'][0]['detail'].lower()


@pytest.mark.anyio
async def test_mcp_closed_loop_run_testbench_and_live_stimulus(tmp_path):
    svc, proj, fake_rt = _build_thermostat_project(tmp_path)
    mcp = MCPToolRuntime(service=svc)
    await mcp.dispatch('select_project', {'project_id': proj['id']})
    mcp.runtime_token = proj['runtime_token']

    report = await mcp.dispatch(
        'run_testbench',
        {
            'boot_ms': 0,
            'steps': [
                {
                    'name': 'Cool baseline (22 C)',
                    'stimulus': {'component_id': 'dht1', 'values': {'temperature': 22.0}},
                    'settle_ms': 0,
                    'assertions': [
                        {'kind': 'pin_level', 'pin': 'D8', 'level': 'low'},
                        {'kind': 'serial_contains', 'expect': 'NORMAL'},
                        {'kind': 'peripheral_value', 'component': 'servo1', 'key': 'angle', 'equals': 0},
                    ],
                },
                {
                    'name': 'Overheat alarm (37.5 C) + button click',
                    'stimuli': [
                        {'component_id': 'dht1', 'values': {'temperature': 37.5}},
                        {'component_id': 'btn1', 'action': 'click', 'hold_ms': 30},
                    ],
                    'settle_ms': 0,
                    'assertions': [
                        {'kind': 'pin_level', 'pin': 'D8', 'level': 'high'},
                        {'kind': 'serial_regex', 'expect': r'TEMP=37\.5 ALARM_HIGH'},
                        {'kind': 'serial_contains', 'expect': 'BTN_CLICKED'},
                        {'kind': 'peripheral_value', 'component': 'servo1', 'key': 'angle', 'equals': 90},
                    ],
                },
                {
                    'name': 'Serial command ACK',
                    'serial_tx': 'STATUS?',
                    'settle_ms': 0,
                    'assertions': [
                        {'kind': 'serial_contains', 'expect': 'ACK:STATUS?'},
                    ],
                },
            ],
        },
    )

    assert report['verified'] is True
    assert report['steps_passed'] == 3
    assert report['electrical_sanity']['errors'] == 0
    assert report['electrical_sanity']['verdict'] == 'caution'

    # Interactive single-shot MCP tools also work directly while running
    stim_res = await mcp.dispatch(
        'set_component_input',
        {'component_id': 'dht1', 'values': {'temperature': 19.0}, 'settle_ms': 0},
    )
    assert stim_res['status'] == 'ok'
    assert stim_res['peripheral']['values']['temperature'] == 19.0

    tx_res = await mcp.dispatch('send_serial', {'data': 'PING', 'wait_ms': 0})
    assert tx_res['status'] == 'ok'
    assert 'ACK:PING' in tx_res['reply']
    assert fake_rt.running is True


def test_electrical_sanity_flags_unattached_peripherals_and_floating_buttons(tmp_path):
    svc, proj, _ = _build_thermostat_project(tmp_path)
    # Remove INPUT_PULLUP from firmware so btn1 (wired to GND without pull-up resistor) floats
    svc._mutate(
        proj['id'],
        'generate_firmware',
        {
            'source': 'void setup() { pinMode(4, INPUT); }\nvoid loop() {}\n',
            'expected_revision': svc.get_project(proj['id'])['revision'],
        },
    )
    updated_proj = svc.get_project(proj['id'])
    runtime_results = {
        'running': True,
        'peripherals': {
            'dht1': {
                'type': 'dht22',
                'attached': False,
                'warning': 'Requires VCC wired to the selected board’s 5V rail.',
                'values': {},
            },
        },
    }
    sanity = check_electrical_sanity(updated_proj, runtime_results)
    assert sanity['verdict'] == 'fail'
    codes = {item['code'] for item in sanity['findings']}
    assert 'PERIPHERAL_UNATTACHED' in codes
    assert 'BUTTON_FLOATING_INPUT' in codes
