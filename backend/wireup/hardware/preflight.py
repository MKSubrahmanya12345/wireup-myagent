"""Pre-Flight Electrical DRC, Power Budget & Bill of Materials (BOM) Engine.

Deterministic graph-based electrical checker and BOM generator for WireUp
projects. Evaluates net connectivity, 5V/3.3V logic-level hazards, LED series
current, I2C address collisions, per-rail regulator current budgets, and
grouped Bills of Materials with bench assembly checklists.
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any

from fastapi import APIRouter, Depends

from backend.wireup.accounts.hardware_auth import get_current_user_optional

# ---------------------------------------------------------------------------
# Board electrical profiles
# ---------------------------------------------------------------------------
BOARD_PROFILES: dict[str, dict[str, Any]] = {
    'arduino-uno': {
        'name': 'Arduino Uno (ATmega328P)',
        'logic_v': 5.0,
        'five_volt_tolerant': True,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 450.0, '3.3V': 150.0},
    },
    'arduino-nano': {
        'name': 'Arduino Nano (ATmega328P)',
        'logic_v': 5.0,
        'five_volt_tolerant': True,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 400.0, '3.3V': 50.0},
    },
    'arduino-mega': {
        'name': 'Arduino Mega 2560',
        'logic_v': 5.0,
        'five_volt_tolerant': True,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 450.0, '3.3V': 150.0},
    },
    'pi-pico': {
        'name': 'Raspberry Pi Pico (RP2040)',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 12.0,
        'rails': {'5V': 500.0, '3.3V': 300.0},
    },
    'pi-pico-w': {
        'name': 'Raspberry Pi Pico W (RP2040)',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 12.0,
        'rails': {'5V': 500.0, '3.3V': 250.0},
    },
    'esp32-devkit-v1': {
        'name': 'ESP32 DevKit V1',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 500.0, '3.3V': 250.0},
    },
    'esp32-devkit-c-v4': {
        'name': 'ESP32 DevKit C V4',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 500.0, '3.3V': 250.0},
    },
    'esp32-s3': {
        'name': 'ESP32-S3 DevKitC-1',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 500.0, '3.3V': 250.0},
    },
    'esp32-c3': {
        'name': 'ESP32-C3 DevKitM-1',
        'logic_v': 3.3,
        'five_volt_tolerant': False,
        'gpio_max_ma': 20.0,
        'rails': {'5V': 500.0, '3.3V': 250.0},
    },
}

# Component electrical models: typical/peak current (mA), voltage limits, default I2C address, designator prefix
PART_SPECS: dict[str, dict[str, Any]] = {
    'led': {'prefix': 'D', 'typ_ma': 12.0, 'peak_ma': 20.0, 'vf': 2.0},
    'rgb-led': {'prefix': 'D', 'typ_ma': 25.0, 'peak_ma': 45.0, 'vf': 2.1},
    'led-bar-graph': {'prefix': 'D', 'typ_ma': 40.0, 'peak_ma': 100.0, 'vf': 2.0},
    'neopixel': {'prefix': 'LED', 'typ_ma': 20.0, 'peak_ma': 60.0, 'vcc_pins': ('VDD', 'VCC'), 'gnd_pins': ('VSS', 'GND')},
    'led-ring': {'prefix': 'LED', 'typ_ma': 120.0, 'peak_ma': 480.0, 'vcc_pins': ('VCC', 'VDD', '5V'), 'gnd_pins': ('GND', 'VSS')},
    'neopixel-matrix': {'prefix': 'LED', 'typ_ma': 200.0, 'peak_ma': 900.0, 'vcc_pins': ('VCC', 'VDD', '5V'), 'gnd_pins': ('GND', 'VSS')},
    'resistor': {'prefix': 'R', 'typ_ma': 0.0, 'peak_ma': 0.0},
    'capacitor': {'prefix': 'C', 'typ_ma': 0.0, 'peak_ma': 0.0},
    'inductor': {'prefix': 'L', 'typ_ma': 0.0, 'peak_ma': 0.0},
    'pushbutton': {'prefix': 'SW', 'typ_ma': 0.0, 'peak_ma': 0.5},
    'slide-switch': {'prefix': 'SW', 'typ_ma': 0.0, 'peak_ma': 0.5},
    'dip-switch-8': {'prefix': 'SW', 'typ_ma': 0.0, 'peak_ma': 1.0},
    'potentiometer': {'prefix': 'RV', 'typ_ma': 0.5, 'peak_ma': 1.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'slide-potentiometer': {'prefix': 'RV', 'typ_ma': 0.5, 'peak_ma': 1.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'servo': {'prefix': 'M', 'typ_ma': 140.0, 'peak_ma': 500.0, 'min_v': 4.8, 'max_v': 6.0, 'vcc_pins': ('V+', 'VCC'), 'gnd_pins': ('GND',)},
    'buzzer': {'prefix': 'BZ', 'typ_ma': 15.0, 'peak_ma': 30.0},
    'hc-sr04': {
        'prefix': 'U', 'typ_ma': 15.0, 'peak_ma': 20.0, 'min_v': 4.5, 'max_v': 5.5,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',), 'five_volt_outputs': ('ECHO',),
    },
    'dht22': {'prefix': 'U', 'typ_ma': 1.5, 'peak_ma': 2.5, 'min_v': 3.3, 'max_v': 5.5, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'bmp280': {
        'prefix': 'U', 'typ_ma': 1.0, 'peak_ma': 2.0, 'min_v': 1.8, 'max_v': 3.6,
        'vcc_pins': ('VCC', 'VDD'), 'gnd_pins': ('GND',), 'i2c_default': '0x76',
    },
    'mpu6050': {
        'prefix': 'U', 'typ_ma': 3.8, 'peak_ma': 5.0, 'min_v': 3.0, 'max_v': 5.0,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',), 'i2c_default': '0x68',
    },
    'ds1307': {
        'prefix': 'U', 'typ_ma': 1.5, 'peak_ma': 2.0, 'min_v': 4.5, 'max_v': 5.5,
        'vcc_pins': ('5V', 'VCC'), 'gnd_pins': ('GND',), 'i2c_default': '0x68',
    },
    'ds3231': {
        'prefix': 'U', 'typ_ma': 0.5, 'peak_ma': 1.5, 'min_v': 2.3, 'max_v': 5.5,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',), 'i2c_default': '0x68',
    },
    'ssd1306': {
        'prefix': 'DISP', 'typ_ma': 18.0, 'peak_ma': 30.0, 'min_v': 3.0, 'max_v': 5.0,
        'vcc_pins': ('VCC', 'VDD', 'VIN', '3V3'), 'gnd_pins': ('GND',), 'i2c_default': '0x3c',
    },
    'ssd1306-i2c-4pin': {
        'prefix': 'DISP', 'typ_ma': 18.0, 'peak_ma': 30.0, 'min_v': 3.0, 'max_v': 5.0,
        'vcc_pins': ('VCC', 'VDD'), 'gnd_pins': ('GND',), 'i2c_default': '0x3c',
    },
    'velxio-ssd1306-i2c-4pin': {
        'prefix': 'DISP', 'typ_ma': 18.0, 'peak_ma': 30.0, 'min_v': 3.0, 'max_v': 5.0,
        'vcc_pins': ('VCC', 'VDD'), 'gnd_pins': ('GND',), 'i2c_default': '0x3c',
    },
    'lcd1602-i2c': {
        'prefix': 'DISP', 'typ_ma': 25.0, 'peak_ma': 40.0, 'min_v': 4.5, 'max_v': 5.5,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',), 'i2c_default': '0x27',
    },
    'lcd2004-i2c': {
        'prefix': 'DISP', 'typ_ma': 35.0, 'peak_ma': 55.0, 'min_v': 4.5, 'max_v': 5.5,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',), 'i2c_default': '0x27',
    },
    'ili9341': {
        'prefix': 'DISP', 'typ_ma': 45.0, 'peak_ma': 75.0, 'min_v': 3.0, 'max_v': 3.6,
        'vcc_pins': ('VCC',), 'gnd_pins': ('GND',),
    },
    'pir-motion-sensor': {'prefix': 'U', 'typ_ma': 1.0, 'peak_ma': 2.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'photoresistor-sensor': {'prefix': 'U', 'typ_ma': 1.5, 'peak_ma': 3.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'ntc-temperature-sensor': {'prefix': 'U', 'typ_ma': 0.5, 'peak_ma': 1.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'ky-040': {'prefix': 'SW', 'typ_ma': 2.0, 'peak_ma': 4.0, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',)},
    'nrf24l01-plus': {
        'prefix': 'U', 'typ_ma': 11.3, 'peak_ma': 13.5,
        'min_v': 1.9, 'max_v': 3.6, 'vcc_pins': ('VCC',), 'gnd_pins': ('GND',),
    },
    'dc-motor': {'prefix': 'M', 'typ_ma': 0.0, 'peak_ma': 1200.0},
    'battery-lipo-2s': {'prefix': 'BT', 'typ_ma': 0.0, 'peak_ma': 0.0, 'vcc_pins': ('+',), 'gnd_pins': ('−',)},
    'reg-buck-5v': {'prefix': 'U', 'typ_ma': 0.0, 'peak_ma': 0.0, 'vcc_pins': ('VIN',), 'gnd_pins': ('GND',)},
    'motor-driver-tb6612fng': {
        'prefix': 'U', 'typ_ma': 0.0, 'peak_ma': 0.0,
        'vcc_pins': ('VCC', 'VM'), 'gnd_pins': ('GND',),
    },
}

_UNIT_SCALE = {
    '': 1.0,
    'r': 1.0,
    'ohm': 1.0,
    'ohms': 1.0,
    'Ω': 1.0,
    'k': 1_000.0,
    'kohm': 1_000.0,
    'kΩ': 1_000.0,
    'm': 1_000_000.0,
    'meg': 1_000_000.0,
    'mohm': 1_000_000.0,
    'mΩ': 1_000_000.0,
}


def parse_ohms(raw: Any, default: float = 220.0) -> float:
    """Parse resistor values like '220', '1k', '4.7kΩ', '10K', or '47R' into ohms."""
    if isinstance(raw, (int, float)) and raw > 0:
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return default
    text = raw.strip().replace(' ', '')
    # Handle 4k7 notation
    inline = re.fullmatch(r'(\d+)([kKmMrR])(\d+)', text)
    if inline:
        whole, scale_char, frac = inline.groups()
        mult = 1_000.0 if scale_char.lower() == 'k' else (1_000_000.0 if scale_char == 'M' else 1.0)
        return float(f'{whole}.{frac}') * mult
    match = re.fullmatch(r'([0-9]*\.?[0-9]+)\s*([a-zA-ZΩ]*)', text)
    if not match:
        return default
    number = float(match.group(1))
    suffix = match.group(2)
    scale = _UNIT_SCALE.get(suffix) or _UNIT_SCALE.get(suffix.lower())
    if scale is None:
        return default
    return max(0.0, number * scale)


def _canonical_type(raw_type: str) -> str:
    return (raw_type or '').removeprefix('wokwi-')


def _pin_rail(board_id: str | None, pin: str) -> str | None:
    upper = pin.upper()
    if upper == 'GND' or upper.startswith('GND.'):
        return 'GND'
    if upper in ('5V', '5V.1', '5V.2', 'VBUS'):
        return '5V'
    if upper in ('3.3V', '3V3'):
        return '3.3V'
    if upper in ('VIN', 'VSYS'):
        return 'VIN'
    return None


def _is_mcu_gpio(board_id: str | None, pin: str) -> bool:
    if not board_id or _pin_rail(board_id, pin) is not None:
        return False
    upper = pin.upper()
    if upper in ('RESET', 'RESET.2', 'RESET.3', 'AREF', 'IOREF', '3V3_EN', 'ADC_VREF', 'RUN'):
        return False
    return True


def _breadboard_strip_key(component_id: str, pin: str) -> str | None:
    """Group breadboard pins into electrically connected internal strips."""
    # Power rails: tp.1..tp.50, tn.1..tn.50, bp.1..bp.50, bn.1..bn.50
    rail_match = re.fullmatch(r'(tp|tn|bp|bn)\.\d+', pin)
    if rail_match:
        return f'{component_id}:{rail_match.group(1)}'
    # Terminal strips: e.g. t1a..t1e (top half) and b1f..b1j (bottom half) or 1t.a..1t.e
    col_match = re.fullmatch(r'(\d+)([tb])\.[a-j]', pin)
    if col_match:
        return f'{component_id}:strip:{col_match.group(1)}{col_match.group(2)}'
    alt_match = re.fullmatch(r'([tb])(\d+)[a-j]', pin)
    if alt_match:
        return f'{component_id}:strip:{alt_match.group(1)}{alt_match.group(2)}'
    return None


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, item: str) -> str:
        root = item
        while self.parent.get(root, root) != root:
            root = self.parent[root]
        curr = item
        while curr != root:
            nxt = self.parent.get(curr, root)
            self.parent[curr] = root
            curr = nxt
        self.parent.setdefault(root, root)
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def build_electrical_nets(project: dict[str, Any]) -> dict[str, list[tuple[str, str]]]:
    """Group connected component pins into electrical nets (including breadboard strips)."""
    uf = _UnionFind()
    components = {c['id']: c for c in project.get('components', []) if isinstance(c, dict) and 'id' in c}
    endpoints: set[tuple[str, str]] = set()

    for wire in project.get('wires', []):
        src = wire.get('from') or {}
        dst = wire.get('to') or {}
        sc, sp = src.get('component'), src.get('pin')
        dc, dp = dst.get('component'), dst.get('pin')
        if not (sc and sp and dc and dp):
            continue
        a = f'{sc}:{sp}'
        b = f'{dc}:{dp}'
        endpoints.add((sc, sp))
        endpoints.add((dc, dp))
        uf.union(a, b)

    # Tie breadboard strip pins together when multiple wires land on the same strip
    strip_roots: dict[str, str] = {}
    for comp_id, pin in list(endpoints):
        comp = components.get(comp_id) or {}
        if 'breadboard' in _canonical_type(comp.get('type', '')):
            key = _breadboard_strip_key(comp_id, pin)
            if key:
                node = f'{comp_id}:{pin}'
                if key in strip_roots:
                    uf.union(strip_roots[key], node)
                else:
                    strip_roots[key] = node

    grouped: dict[str, list[tuple[str, str]]] = {}
    for comp_id, pin in sorted(endpoints):
        root = uf.find(f'{comp_id}:{pin}')
        grouped.setdefault(root, []).append((comp_id, pin))
    return grouped


def _net_rails(
    net_members: list[tuple[str, str]],
    board_id: str | None,
    components: dict[str, dict[str, Any]],
) -> set[str]:
    rails: set[str] = set()
    for comp_id, pin in net_members:
        comp = components.get(comp_id) or {}
        ctype = _canonical_type(comp.get('type', ''))
        if comp_id == 'board' or ctype in BOARD_PROFILES:
            rail = _pin_rail(board_id, pin)
            if rail:
                rails.add(rail)
        elif ctype == 'ground':
            rails.add('GND')
        elif ctype == 'source-dc-voltage' and pin == '+':
            volts = float((comp.get('properties') or {}).get('voltage', 5.0) or 5.0)
            rails.add('5V' if abs(volts - 5.0) < 0.6 else ('3.3V' if abs(volts - 3.3) < 0.4 else f'{volts:g}V'))
        elif ctype == 'source-dc-voltage' and pin == '-':
            rails.add('GND')
    return rails


def analyze_preflight(project: dict[str, Any], catalog: Any = None) -> dict[str, Any]:
    """Run deterministic Electrical DRC + Power Rail Budget analysis on a project."""
    board_id = project.get('board')
    if board_id in ('none', 'unselected', ''):
        board_id = None
    profile = BOARD_PROFILES.get(board_id or '')
    components_list = [c for c in project.get('components', []) if isinstance(c, dict) and 'id' in c]
    components = {c['id']: c for c in components_list}
    nets = build_electrical_nets(project)

    # Map (comp_id, pin) -> net_id and net_id -> rails/gpios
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

    findings: list[dict[str, Any]] = []

    # 1. Check direct rail-to-rail or rail-to-GND shorts
    for net_id, rails in net_rails_map.items():
        if len(rails) >= 2:
            sorted_rails = sorted(rails)
            findings.append({
                'code': 'RAIL_SHORT',
                'severity': 'error',
                'title': f'Power rail short detected ({" <-> ".join(sorted_rails)})',
                'detail': f'{net_id} directly ties {" and ".join(sorted_rails)} together without a load.',
                'fix': 'Remove the wire shorting the power/ground rails before powering the board.',
            })

    # Build resistor adjacency: net_a <-> (resistor_id, ohms) <-> net_b
    resistor_bridges: dict[str, list[tuple[str, float, str]]] = {}
    for comp in components_list:
        if _canonical_type(comp.get('type', '')) == 'resistor':
            n1 = pin_to_net.get((comp['id'], '1'))
            n2 = pin_to_net.get((comp['id'], '2'))
            ohms = parse_ohms((comp.get('properties') or {}).get('value'), default=220.0)
            if n1 and n2 and n1 != n2:
                resistor_bridges.setdefault(n1, []).append((comp['id'], ohms, n2))
                resistor_bridges.setdefault(n2, []).append((comp['id'], ohms, n1))

    # Track power rail currents (typical & peak mA)
    rail_typ_ma: dict[str, float] = {'5V': 0.0, '3.3V': 0.0}
    rail_peak_ma: dict[str, float] = {'5V': 0.0, '3.3V': 0.0}
    gpio_peak_ma = 0.0
    i2c_devices: list[tuple[str, str, str]] = []  # (address, comp_id, ctype)

    # 2. Per-component DRC & current estimation
    for comp in components_list:
        cid = comp['id']
        ctype = _canonical_type(comp.get('type', ''))
        if cid == 'board' or ctype in BOARD_PROFILES or 'breadboard' in ctype:
            continue
        spec = PART_SPECS.get(ctype, {})
        props = comp.get('properties') or {}

        # 2a. LED series-resistor & GPIO overcurrent check
        if ctype == 'led':
            anode_net = pin_to_net.get((cid, 'A'))
            cathode_net = pin_to_net.get((cid, 'C'))
            if anode_net and cathode_net:
                a_rails = net_rails_map.get(anode_net, set())
                c_rails = net_rails_map.get(cathode_net, set())
                a_gpios = net_gpios_map.get(anode_net, [])
                c_gpios = net_gpios_map.get(cathode_net, [])

                direct_drive = (bool(a_gpios or ('5V' in a_rails) or ('3.3V' in a_rails))
                                and bool(c_gpios or ('GND' in c_rails)))
                if direct_drive:
                    findings.append({
                        'code': 'LED_NO_RESISTOR',
                        'severity': 'error',
                        'component': cid,
                        'title': f'LED "{cid}" has no current-limiting resistor',
                        'detail': f'"{cid}" connects directly between a drive pin/rail and ground, which will exceed safe diode and GPIO current.',
                        'fix': 'Insert a 220 Ω – 1 kΩ resistor in series with the LED anode or cathode.',
                    })
                else:
                    # Check series resistor path on either anode or cathode side
                    series_ohms: float | None = None
                    drive_v = profile['logic_v'] if profile else 5.0
                    driven_by_gpio = False
                    for side_net, other_net in ((anode_net, cathode_net), (cathode_net, anode_net)):
                        for _, ohms, far_net in resistor_bridges.get(side_net, []):
                            far_rails = net_rails_map.get(far_net, set())
                            far_gpios = net_gpios_map.get(far_net, [])
                            other_rails = net_rails_map.get(other_net, set())
                            other_gpios = net_gpios_map.get(other_net, [])
                            if (far_gpios or far_rails) and (other_gpios or other_rails):
                                series_ohms = ohms
                                driven_by_gpio = bool(far_gpios or other_gpios)
                                if '5V' in (far_rails | other_rails) and not driven_by_gpio:
                                    drive_v = 5.0
                                elif '3.3V' in (far_rails | other_rails) and not driven_by_gpio:
                                    drive_v = 3.3
                                break
                    if series_ohms is not None:
                        if series_ohms <= 1.0:
                            findings.append({
                                'code': 'LED_ZERO_OHM',
                                'severity': 'error',
                                'component': cid,
                                'title': f'Series resistor for LED "{cid}" is effectively 0 Ω',
                                'detail': f'Resistor value ({series_ohms:g} Ω) will not limit LED current.',
                                'fix': 'Use at least 150 Ω (3.3V) or 220 Ω (5V).',
                            })
                        else:
                            led_ma = max(0.0, (drive_v - spec.get('vf', 2.0)) / series_ohms) * 1000.0
                            max_pin = profile['gpio_max_ma'] if profile else 20.0
                            if driven_by_gpio and led_ma > max_pin:
                                findings.append({
                                    'code': 'LED_OVERCURRENT',
                                    'severity': 'warning',
                                    'component': cid,
                                    'title': f'LED "{cid}" draws ~{led_ma:.1f} mA (board GPIO limit is {max_pin:g} mA)',
                                    'detail': f'With {series_ohms:g} Ω at {drive_v:g} V, GPIO current exceeds recommended continuous drive.',
                                    'fix': f'Increase the series resistor to >= {int(((drive_v - 2.0) / (max_pin / 1000.0)) + 20)} Ω.',
                                })
                            rail_key = '3.3V' if drive_v <= 3.6 else '5V'
                            rail_typ_ma[rail_key] += led_ma
                            rail_peak_ma[rail_key] += led_ma
                            if driven_by_gpio:
                                gpio_peak_ma += led_ma
                continue

        # 2b. Check power/ground attachment & supply voltage compatibility for active parts
        vcc_pins = spec.get('vcc_pins', ())
        gnd_pins = spec.get('gnd_pins', ())
        supply_rail: str | None = None
        has_gnd = False

        for vp in vcc_pins:
            vnet = pin_to_net.get((cid, vp))
            if vnet:
                for r in net_rails_map.get(vnet, set()):
                    if r in ('5V', '3.3V', 'VIN'):
                        supply_rail = r
                vp_gpios = net_gpios_map.get(vnet, [])
                max_pin_ma = profile['gpio_max_ma'] if profile else 20.0
                if vp_gpios and float(spec.get('peak_ma', 0.0)) > max_pin_ma and not supply_rail:
                    findings.append({
                        'code': 'GPIO_OVERCURRENT',
                        'severity': 'error',
                        'component': cid,
                        'title': f'High-current part "{cid}" ({ctype}) powered from GPIO ({", ".join(vp_gpios)})',
                        'detail': f'"{cid}" draws up to {spec.get("peak_ma", 0):g} mA peak, exceeding GPIO pin drive limit ({max_pin_ma:g} mA).',
                        'fix': f'Move "{cid}:{vp}" from GPIO {", ".join(vp_gpios)} to an appropriate power rail or external supply.',
                    })
        for gp in gnd_pins:
            gnet = pin_to_net.get((cid, gp))
            if gnet and 'GND' in net_rails_map.get(gnet, set()):
                has_gnd = True

        if (vcc_pins or gnd_pins) and not (supply_rail and has_gnd):
            # Only warn if the component has at least one wire or active parts exist on canvas
            findings.append({
                'code': 'UNPOWERED_PART',
                'severity': 'warning',
                'component': cid,
                'title': f'"{cid}" ({ctype}) is missing power or ground',
                'detail': f'Active component "{cid}" needs both supply ({"/".join(vcc_pins) or "VCC"}) and ground ({"/".join(gnd_pins) or "GND"}) wired.',
                'fix': f'Connect {"/".join(vcc_pins) or "VCC"} to an appropriate board supply rail and {"/".join(gnd_pins) or "GND"} to GND.',
            })

        supply_volts = 5.0 if supply_rail == '5V' else (3.3 if supply_rail == '3.3V' else None)
        max_v = spec.get('max_v')
        min_v = spec.get('min_v')
        if supply_volts is not None and max_v is not None and supply_volts > max_v + 0.05:
            findings.append({
                'code': 'OVERVOLTAGE_SUPPLY',
                'severity': 'error',
                'component': cid,
                'title': f'3.3V device "{cid}" ({ctype}) is wired to {supply_rail}',
                'detail': f'"{cid}" is rated up to {max_v:g} V max, but its supply pin is connected to {supply_rail} ({supply_volts:g} V).',
                'fix': f'Move "{cid}" supply from {supply_rail} to the 3.3V rail.',
            })
        elif supply_volts is not None and min_v is not None and supply_volts < min_v - 0.05:
            findings.append({
                'code': 'UNDERVOLTAGE_SUPPLY',
                'severity': 'warning',
                'component': cid,
                'title': f'"{cid}" ({ctype}) requires >= {min_v:g} V (wired to {supply_rail})',
                'detail': f'"{cid}" may brown out or fail to operate reliably from {supply_volts:g} V.',
                'fix': 'Power this component from 5V (and level-shift any 5V output signals if using a 3.3V MCU).',
            })

        # 2c. 5V peripheral signal output into non-5V-tolerant 3.3V MCU GPIO
        if profile and not profile['five_volt_tolerant'] and supply_rail == '5V':
            for out_pin in spec.get('five_volt_outputs', ()):
                out_net = pin_to_net.get((cid, out_pin))
                if out_net and net_gpios_map.get(out_net):
                    gpios = ', '.join(net_gpios_map[out_net])
                    findings.append({
                        'code': 'LOGIC_LEVEL_HAZARD',
                        'severity': 'error',
                        'component': cid,
                        'title': f'5V signal "{cid}:{out_pin}" wired directly to 3.3V GPIO ({gpios})',
                        'detail': f'{profile["name"]} GPIOs are NOT 5V-tolerant. Driving {gpios} directly from a 5V {ctype} {out_pin} pin can permanently damage the MCU.',
                        'fix': f'Insert a resistor voltage divider (e.g., 1 kΩ series + 2 kΩ to GND) or logic level shifter on {cid}:{out_pin}.',
                    })

        # 2d. Servo surge warning on onboard MCU 5V rail
        if ctype == 'servo' and supply_rail in ('5V', '3.3V'):
            findings.append({
                'code': 'SERVO_RAIL_SURGE',
                'severity': 'warning',
                'component': cid,
                'title': f'Servo "{cid}" draws stall surges from the MCU {supply_rail} rail',
                'detail': 'Hobby servos pull 400–600 mA on startup/stall, which can reset the microcontroller over USB.',
                'fix': 'Works in browser simulation, but on physical hardware use a separate 5V supply with common GND (plus a 100 µF–470 µF decoupling capacitor).',
            })

        # 2e. Track I2C bus addresses on shared SDA/SCL (or DATA/CLK) nets.
        # A part wired for SPI (e.g. an SSD1306 module with protocol=spi) keeps
        # an i2cAddress property in the catalog, but that address is unused and
        # must not be counted against the I2C bus.
        protocol = str(props.get('protocol') or '').strip().lower()
        if 'i2c_default' in spec and protocol != 'spi':
            sda_net = pin_to_net.get((cid, 'SDA')) or pin_to_net.get((cid, 'DATA'))
            scl_net = pin_to_net.get((cid, 'SCL')) or pin_to_net.get((cid, 'CLK'))
            if sda_net and scl_net:
                raw_addr = str(props.get('address') or props.get('i2cAddress') or spec['i2c_default']).strip().lower()
                if not raw_addr.startswith('0x'):
                    try:
                        raw_addr = hex(int(raw_addr))
                    except ValueError:
                        pass
                i2c_devices.append((raw_addr, cid, ctype))

        # 2f. Accumulate rail current budget
        active_rail = supply_rail if supply_rail in ('5V', '3.3V') else (
            '3.3V' if (profile and profile['logic_v'] <= 3.6) else '5V'
        )
        if supply_rail in ('5V', '3.3V'):
            rail_typ_ma[active_rail] += float(spec.get('typ_ma', 0.0))
            rail_peak_ma[active_rail] += float(spec.get('peak_ma', 0.0))

    # 3. Check duplicate I2C addresses
    by_addr: dict[str, list[tuple[str, str]]] = {}
    for addr, cid, ctype in i2c_devices:
        by_addr.setdefault(addr, []).append((cid, ctype))
    for addr, entries in sorted(by_addr.items()):
        if len(entries) > 1:
            labels = ', '.join(f'{cid} ({ctype})' for cid, ctype in entries)
            findings.append({
                'code': 'I2C_ADDRESS_CONFLICT',
                'severity': 'error',
                'title': f'I²C address collision at {addr.upper()}',
                'detail': f'Multiple I²C devices share address {addr.upper()}: {labels}.',
                'fix': 'Change one device’s AD0/address jumper property (for example 0x76 -> 0x77 or 0x68 -> 0x69) or use a multiplexer.',
            })

    # 4. Evaluate rail current budgets against board limits
    rail_budgets: list[dict[str, Any]] = []
    for rail_name in ('5V', '3.3V'):
        limit_ma = (profile or {}).get('rails', {}).get(rail_name, 500.0 if rail_name == '5V' else 150.0)
        typ = round(rail_typ_ma[rail_name], 1)
        peak = round(rail_peak_ma[rail_name], 1)
        utilization_pct = round((peak / limit_ma) * 100.0, 1) if limit_ma > 0 else 0.0
        status = 'overload' if peak > limit_ma else ('caution' if peak > limit_ma * 0.75 else 'ok')
        if status == 'overload':
            findings.append({
                'code': f'RAIL_OVERLOAD_{rail_name.replace(".", "_")}',
                'severity': 'warning',
                'title': f'{rail_name} rail peak draw ({peak:g} mA) exceeds board budget ({limit_ma:g} mA)',
                'detail': f'Estimated peak current on {rail_name} is {peak:g} mA (typical {typ:g} mA) vs {limit_ma:g} mA safe regulator/USB budget.',
                'fix': f'Feed high-current loads on {rail_name} from an external regulated supply sharing a common GND.',
            })
        rail_budgets.append({
            'rail': rail_name,
            'typical_ma': typ,
            'peak_ma': peak,
            'limit_ma': limit_ma,
            'utilization_pct': utilization_pct,
            'status': status,
        })

    errors = [f for f in findings if f['severity'] == 'error']
    warnings = [f for f in findings if f['severity'] == 'warning']
    verdict = 'fail' if errors else ('caution' if warnings else 'pass')

    return {
        'project_id': project.get('id'),
        'revision': project.get('revision', 1),
        'board': board_id,
        'board_profile': profile,
        'verdict': verdict,
        'summary': {
            'errors': len(errors),
            'warnings': len(warnings),
            'nets': len(nets),
            'components': len(components_list),
            'wires': len(project.get('wires', [])),
            'gpio_peak_ma': round(gpio_peak_ma, 1),
        },
        'rails': rail_budgets,
        'findings': findings,
    }


def generate_bom_report(project: dict[str, Any], catalog=None) -> dict[str, Any]:
    """Generate a grouped Bill of Materials, wiring table, CSV, Markdown, and bench checklist."""
    board_id = project.get('board')
    components_list = [c for c in project.get('components', []) if isinstance(c, dict) and 'id' in c]

    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    counters: dict[str, int] = {}

    # Include selected board first if not already in components_list
    has_board_comp = any(c.get('id') == 'board' or _canonical_type(c.get('type', '')) in BOARD_PROFILES for c in components_list)
    ordered_parts: list[dict[str, Any]] = []
    if board_id and board_id not in ('none', 'unselected') and not has_board_comp:
        ordered_parts.append({'id': 'board', 'type': board_id, 'properties': {}})
    ordered_parts.extend(components_list)

    id_to_designator: dict[str, str] = {}

    for comp in ordered_parts:
        cid = comp['id']
        ctype = _canonical_type(comp.get('type', ''))
        props = comp.get('properties') or {}

        if cid == 'board' or ctype in BOARD_PROFILES:
            prefix = 'MCU'
            display_name = BOARD_PROFILES.get(ctype, {}).get('name') or BOARD_PROFILES.get(board_id or '', {}).get('name') or ctype
            value_spec = ctype or (board_id or 'board')
        else:
            spec = PART_SPECS.get(ctype, {})
            prefix = spec.get('prefix', 'PART')
            cat_entry = (catalog.components.get(ctype) if catalog and hasattr(catalog, 'components') else None) or {}
            display_name = cat_entry.get('name') or ctype.replace('-', ' ').title()
            val = (
                props.get('value')
                or props.get('resistance')
                or props.get('capacitance')
                or props.get('color')
                or props.get('address')
                or ''
            )
            if ctype == 'resistor' and not val:
                val = '220 Ω'
            elif ctype == 'resistor' and str(val).isdigit():
                val = f'{val} Ω'
            value_spec = str(val).strip() or 'Standard'

        counters[prefix] = counters.get(prefix, 0) + 1
        designator = f'{prefix}{counters[prefix]}'
        id_to_designator[cid] = designator

        key = (display_name, value_spec)
        if key not in grouped:
            grouped[key] = {
                'part': display_name,
                'type': ctype,
                'value': value_spec,
                'quantity': 0,
                'designators': [],
                'component_ids': [],
            }
        grouped[key]['quantity'] += 1
        grouped[key]['designators'].append(designator)
        grouped[key]['component_ids'].append(cid)

    items = list(grouped.values())

    # Build wiring table
    wiring_rows: list[dict[str, str]] = []
    for idx, wire in enumerate(project.get('wires', []), start=1):
        src = wire.get('from') or {}
        dst = wire.get('to') or {}
        sc, sp = str(src.get('component', '')), str(src.get('pin', ''))
        dc, dp = str(dst.get('component', '')), str(dst.get('pin', ''))
        wiring_rows.append({
            'step': idx,
            'from': f'{id_to_designator.get(sc, sc)} ({sc}) : {sp}',
            'to': f'{id_to_designator.get(dc, dc)} ({dc}) : {dp}',
            'color': str(wire.get('color') or 'auto'),
        })

    # CSV export
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(['Designators', 'Part', 'Type', 'Value / Variant', 'Quantity'])
    for row in items:
        writer.writerow([' '.join(row['designators']), row['part'], row['type'], row['value'], row['quantity']])
    csv_text = csv_buf.getvalue()

    # Bench safety checklist
    preflight = analyze_preflight(project)
    checklist = [
        'Unplug USB and external power supplies completely before placing or moving jumper wires.',
        'Check multimeter continuity between 5V/3.3V and GND — verify there is NO beep (no rail short) before powering on.',
    ]
    if preflight['board_profile'] and not preflight['board_profile']['five_volt_tolerant']:
        checklist.append(
            f'{preflight["board_profile"]["name"]} uses 3.3V logic ONLY — verify no 5V sensor output drives a GPIO directly.'
        )
    if any(r['type'] == 'led' for r in items):
        checklist.append('Verify LED polarity (longer lead = Anode A, flat rim/shorter lead = Cathode C) and series resistor values.')
    if any(r['type'] == 'servo' for r in items):
        checklist.append('Use an external 5V supply for physical servos and tie external GND to MCU GND.')
    checklist.append('Power on via USB, verify the board enumerates cleanly, then upload firmware.')

    # Markdown export
    project_name = project.get('name') or 'Untitled Circuit'
    md_lines = [
        f'# {project_name} — Bill of Materials & Bench Guide',
        '',
        f'- **Board:** {(preflight["board_profile"] or {}).get("name", board_id or "None")}',
        f'- **Pre-Flight DRC:** `{preflight["verdict"].upper()}` '
        f'({preflight["summary"]["errors"]} errors, {preflight["summary"]["warnings"]} warnings)',
        '',
        '## Bill of Materials',
        '',
        '| Designators | Part | Value / Variant | Qty |',
        '| --- | --- | --- | ---: |',
    ]
    for row in items:
        md_lines.append(f'| {", ".join(row["designators"])} | {row["part"]} | {row["value"]} | {row["quantity"]} |')

    if wiring_rows:
        md_lines.extend([
            '',
            '## Bench Wiring Table',
            '',
            '| # | From | To |',
            '| ---: | --- | --- |',
        ])
        for w in wiring_rows:
            md_lines.append(f'| {w["step"]} | `{w["from"]}` | `{w["to"]}` |')

    md_lines.extend(['', '## Pre-Power Bench Checklist', ''])
    for item in checklist:
        md_lines.append(f'- [ ] {item}')

    return {
        'project_id': project.get('id'),
        'name': project_name,
        'revision': project.get('revision', 1),
        'board': board_id,
        'verdict': preflight['verdict'],
        'items': items,
        'total_parts': sum(r['quantity'] for r in items),
        'wiring': wiring_rows,
        'checklist': checklist,
        'csv': csv_text,
        'markdown': '\n'.join(md_lines) + '\n',
    }


def create_preflight_router(hardware_service) -> APIRouter:
    router = APIRouter(prefix='/api/hardware', tags=['preflight'])

    async def _load_authorized_project(project_id: str, current_user):
        if current_user is None:
            return hardware_service.get_project(project_id)
        return await hardware_service.get_project_multitenant(project_id, str(current_user.id))

    @router.get('/projects/{project_id}/preflight')
    async def get_preflight(project_id: str, current_user=Depends(get_current_user_optional)):
        project = await _load_authorized_project(project_id, current_user)
        return analyze_preflight(project)

    @router.get('/projects/{project_id}/bom')
    async def get_bom(project_id: str, format: str = 'json', current_user=Depends(get_current_user_optional)):
        project = await _load_authorized_project(project_id, current_user)
        report = generate_bom_report(project, hardware_service.catalog)
        if format.lower() == 'csv':
            from fastapi.responses import Response
            return Response(content=report['csv'], media_type='text/csv; charset=utf-8')
        return report

    return router
