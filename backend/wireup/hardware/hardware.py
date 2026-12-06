import ast
import asyncio
import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import math
import operator
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from starlette.requests import HTTPConnection

from backend.wireup.core.auth import is_primary_admin
from backend.wireup.core.logging_config import get_logger
from backend.wireup.core.upstream_errors import is_cloudflare_challenge, upstream_http_error
from backend.wireup.firmware.firmware_config import (
    apply_firmware_config,
    generate_instructions,
    scan_firmware_config,
    validate_config_values,
)

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SOURCE = '''void setup() {
  pinMode(LED_BUILTIN, OUTPUT);
}

void loop() {
  digitalWrite(LED_BUILTIN, HIGH);
  delay(500);
  digitalWrite(LED_BUILTIN, LOW);
  delay(500);
}
'''
TOOLS = (
    'read_project', 'search_components', 'add_component', 'remove_component',
    'modify_component', 'set_board', 'connect_wire', 'remove_wire', 'generate_firmware',
    'read_firmware', 'edit_firmware', 'compile_firmware', 'run_simulation',
    'stop_simulation', 'read_simulation_results', 'read_compiler_errors', 'calculator',
    'read_serial', 'probe_pin', 'read_instruments', 'verify_behavior',
    'inspect_signal_anomalies', 'summarize_bus_traffic', 'diff_simulation_runs',
)
OBSERVATIONS = ('read_serial', 'probe_pin', 'read_instruments', 'verify_behavior',
                'inspect_signal_anomalies', 'summarize_bus_traffic', 'diff_simulation_runs')
# Browser diagnostics are a bounded log feed, not a data channel.
DIAGNOSTICS_MAX_EVENTS = 40
DIAGNOSTICS_MAX_REQUESTS = 20
DIAGNOSTICS_WINDOW_SECONDS = 60
# Every project owns a folder on the desktop. Hardware sources are canonical in
# wireup-files; the other folders are reserved for future generated surfaces.
PROJECT_SUBDIRS = ('wireup-files', 'android-files', 'website-files')
PROJECT_FILES_SUBDIR = 'wireup-files'
PROJECT_FILE_MAX_BYTES = 2 * 1024 * 1024
PROJECT_FILE_PART = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.-]*$')
BOARDS = [
    {'id': 'arduino-uno', 'name': 'Arduino Uno', 'fqbn': 'arduino:avr:uno',
     'compile': True, 'simulation': 'browser', 'format': 'hex', 'runtime': 'avr8js', 'tagName': 'wokwi-arduino-uno'},
    {'id': 'arduino-nano', 'name': 'Arduino Nano (ATmega328P)', 'fqbn': 'arduino:avr:nano:cpu=atmega328',
     'compile': True, 'simulation': 'browser', 'format': 'hex', 'runtime': 'avr8js', 'tagName': 'wokwi-arduino-nano'},
    {'id': 'arduino-mega', 'name': 'Arduino Mega 2560', 'fqbn': 'arduino:avr:mega:cpu=atmega2560',
     'compile': True, 'simulation': 'browser', 'format': 'hex', 'runtime': 'avr8js-mega', 'tagName': 'wokwi-arduino-mega'},
    {'id': 'pi-pico', 'name': 'Raspberry Pi Pico', 'fqbn': 'rp2040:rp2040:rpipico',
     'compile': True, 'simulation': 'browser', 'format': 'bin', 'runtime': 'rp2040js', 'tagName': 'velxio-pi-pico',
     'compile_timeout_seconds': 300},
]
BOARDS.extend([
    {'id': 'pi-pico-w', 'name': 'Raspberry Pi Pico W', 'fqbn': 'rp2040:rp2040:rpipicow',
     'compile': True, 'simulation': 'browser', 'format': 'bin', 'runtime': 'rp2040js',
     'simulation_scope': 'RP2040 CPU, external GPIO, UART0; no CYW43 radio or onboard LED',
     'tagName': 'velxio-pi-pico-w', 'compile_timeout_seconds': 300, 'wifi': False, 'bluetooth': False,
     'unavailable_reason': 'Pico W CPU and external GPIO/UART0 are supported; CYW43 WiFi/Bluetooth and its onboard LED are not emulated.'},
])
for board_id, name, target, chip, bootloader_offset in [
    ('esp32-devkit-v1', 'ESP32 DevKit V1', 'esp32doit-devkit-v1', 'esp32', 0x1000),
    ('esp32-devkit-c-v4', 'ESP32 DevKit C V4', 'esp32', 'esp32', 0x1000),
    ('esp32-s3', 'ESP32-S3 DevKitC-1', 'esp32s3', 'esp32s3', 0),
    ('esp32-c3', 'ESP32-C3 DevKitM-1', 'esp32c3', 'esp32c3', 0),
]:
    # Classic ESP32 (DevKit V1/C V4) uses native/remote QEMU when either the
    # patched remote QEMU service (REMOTE_SIMULATION_URL) or a local patched
    # qemu-system-xtensa binary (WIREUP_QEMU_XTENSA / vendor/qemu) is available.
    # ESP32-S3/C3 use browser WASM emulation (experimental)
    is_classic_esp32 = chip == 'esp32'
    has_remote_qemu = bool(os.getenv('REMOTE_SIMULATION_URL'))
    try:
        from backend.wireup.simulation.native_esp32 import qemu_executable as _native_esp32_qemu
        _native_esp32_qemu()
        has_native_qemu = True
    except Exception:
        has_native_qemu = False
    has_esp32_qemu = has_remote_qemu or has_native_qemu

    BOARDS.append({'id': board_id, 'name': name, 'fqbn': f'esp32:esp32:{target}',
                   'compile': True,
                   'simulation': 'remote' if (is_classic_esp32 and has_esp32_qemu) else ('browser' if chip in ('esp32c3', 'esp32s3') else 'unavailable'),
                   'format': 'bin', 'runtime': 'esp-emu-wasm' if chip in ('esp32c3', 'esp32s3') else 'qemu',
                   'tagName': 'wokwi-' + board_id, 'chip': chip, 'bootloader_offset': bootloader_offset,
                   'flash_size_bytes': 4 * 1024 * 1024, 'compile_timeout_seconds': 600,
                   'wifi': False, 'bluetooth': False,
                   'simulation_scope': 'Official Espressif WASM CPU, UART0 and sampled external GPIO; no connected sensor buses or real networking' if chip in ('esp32c3', 'esp32s3') else ('Native/remote QEMU emulation with serial UART; GPIO observation not supported' if has_esp32_qemu else None),
                   'unavailable_reason': None if (is_classic_esp32 and has_esp32_qemu) else ('Classic ESP32 requires the compatible patched native Velxio QEMU runtime; the official WASM emulator does not support this chip.' if chip == 'esp32' else None)})
for model in (3, 4, 5):
    BOARDS.append({'id': f'raspberry-pi-{model}', 'name': f'Raspberry Pi {model}', 'fqbn': None,
                   'compile': False, 'simulation': 'unavailable', 'format': None, 'runtime': 'qemu-linux',
                   'tagName': f'velxio-raspberry-pi-{model}',
                   'unavailable_reason': 'Raspberry Pi Linux boards require a native runtime and guest Linux image; Arduino firmware compilation is not supported.'})
BOARD_CONFIG = {board['id']: board for board in BOARDS}
BOARD_ALIASES = {'raspberry-pi-pico': 'pi-pico', 'raspberry-pi-pico-w': 'pi-pico-w',
                 'esp32': 'esp32-devkit-v1'}
# The hosted compiler is deliberately limited to AVR boards and returns Intel
# HEX only; Pico/ESP32 need multi-megabyte binary flash images and are built by
# the local Arduino CLI instead. Keep in sync with BOARD_FQBNS in
# backend/wireup/firmware/compile_service.py.
REMOTE_COMPILER_FQBNS = frozenset({
    'arduino:avr:uno',
    'arduino:avr:nano:cpu=atmega328',
    'arduino:avr:mega:cpu=atmega2560',
})


def remote_compiler_supports(board):
    """Whether a board can be built by the free remote compiler."""
    return board.get('format') == 'hex' and board.get('fqbn') in REMOTE_COMPILER_FQBNS
PIN_LAYOUTS = {
    'arduino-uno': [str(i) for i in range(14)] + [f'A{i}' for i in range(6)]
                   + ['GND.1', 'GND.2', 'GND.3', '5V', '3.3V', 'VIN', 'AREF', 'RESET', 'IOREF', 'A4.2', 'A5.2'],
    'arduino-nano': [str(i) for i in range(14)] + [f'A{i}' for i in range(8)]
                    + ['3.3V', 'AREF', '5V', 'VIN', 'RESET', 'RESET.2', 'RESET.3',
                       'GND.1', 'GND.2', 'GND.3', '12.2', '13.2', '11.2', '5V.2'],
    'arduino-mega': [str(i) for i in range(54)] + [f'A{i}' for i in range(16)]
                    + ['SCL', 'SDA', 'AREF', 'IOREF', 'RESET', '3.3V', '5V', '5V.1', '5V.2', 'VIN']
                    + [f'GND.{i}' for i in range(1, 6)],
    'pi-pico': [f'GP{i}' for i in list(range(23)) + [26, 27, 28]]
               + [f'GND.{i}' for i in range(1, 9)]
               + ['VBUS', 'VSYS', '3V3_EN', '3V3', 'ADC_VREF', 'RUN'],
    'source-dc-voltage': ['+', '-'], 'source-dc-current': ['+', '-'],
    'source-sine-voltage': ['+', '-'], 'source-pulse-voltage': ['+', '-'],
    'source-pwl-voltage': ['+', '-'], 'source-ac-voltage': ['+', '-'], 'ground': ['GND'],
    'led': ['A', 'C'], 'resistor': ['1', '2'], 'capacitor': ['1', '2'], 'inductor': ['1', '2'],
    'pushbutton': ['1.l', '1.r', '2.l', '2.r'], 'potentiometer': ['GND', 'SIG', 'VCC'],
    'buzzer': ['1', '2'], 'servo': ['GND', 'V+', 'PWM'],
    'dht22': ['VCC', 'SDA', 'NC', 'GND'], 'hc-sr04': ['VCC', 'TRIG', 'ECHO', 'GND'],
    'rgb-led': ['R', 'G', 'B', 'COM'], 'neopixel': ['VDD', 'VSS', 'DIN', 'DOUT'],
}
# Pin names match the installed Wokwi DevKit V1 element and vendored Esp32Element wrappers.
PIN_LAYOUTS['slide-potentiometer'] = ['VCC', 'SIG', 'GND']
PIN_LAYOUTS['ssd1306'] = ['DATA', 'CLK', 'DC', 'RST', 'CS', '3V3', 'VIN', 'GND']
PIN_LAYOUTS['ssd1306-i2c-4pin'] = ['GND', 'VCC', 'SCL', 'SDA']
PIN_LAYOUTS['lcd1602-i2c'] = ['GND', 'VCC', 'SDA', 'SCL']
PIN_LAYOUTS['lcd2004-i2c'] = ['GND', 'VCC', 'SDA', 'SCL']
PIN_LAYOUTS['ntc-temperature-sensor'] = ['GND', 'VCC', 'OUT']
PIN_LAYOUTS['photoresistor-sensor'] = ['VCC', 'GND', 'DO', 'AO']
PIN_LAYOUTS['pir-motion-sensor'] = ['VCC', 'OUT', 'GND']
PIN_LAYOUTS['mpu6050'] = ['INT', 'AD0', 'XCL', 'XDA', 'SDA', 'SCL', 'GND', 'VCC']
PIN_LAYOUTS['ds1307'] = ['GND', '5V', 'SDA', 'SCL', 'SQW']
PIN_LAYOUTS['ds3231'] = ['GND', 'VCC', 'SDA', 'SCL']
PIN_LAYOUTS['bmp280'] = ['SDA', 'SCL', 'GND', 'VCC']
PIN_LAYOUTS.update({
    'esp32-devkit-v1': ['VIN', 'GND.2', 'D13', 'D12', 'D14', 'D27', 'D26', 'D25', 'D33', 'D32',
                         'D35', 'D34', 'VN', 'VP', 'EN', '3V3', 'GND.1', 'D15', 'D2', 'D4',
                         'RX2', 'TX2', 'D5', 'D18', 'D19', 'D21', 'RX0', 'TX0', 'D22', 'D23'],
    'esp32-devkit-c-v4': ['3V3', 'EN', 'VP', 'VN', '34', '35', '32', '33', '25', '26', '27',
                           '14', '12', 'GND.1', '13', 'D2', 'D3', 'CMD', '5V', 'GND.2', '23',
                           '22', 'TX', 'RX', '21', 'GND.3', '19', '18', '5', '17', '16', '4',
                           '0', '2', '15', 'D1', 'D0', 'CLK'],
    'esp32-s3': ['3V3.1', '3V3.2', 'RST', '4', '5', '6', '7', '15', '16', '17', '18', '8',
                  '3', '46', '9', '10', '11', '12', '13', '14', '5V', 'GND.1', 'GND.2',
                  'TX', 'RX', '1', '2', '42', '41', '40', '39', '38', '37', '36', '35',
                  '0', '45', '48', '47', '21', '20', '19', 'GND.3', 'GND.4'],
    'esp32-c3': ['GND.1', '3V3.1', '3V3.2', '2', '3', 'GND.2', 'RST', 'GND.3', '0', '1',
                  '10', 'GND.4', '5V.1', '5V.2', 'GND.5', 'GND.6', '19', '18', 'GND.7',
                  '4', '5', '6', '7', 'GND.8', '8', '9', 'GND.9', 'RX', 'TX', 'GND.10'],
    'pi-pico-w': PIN_LAYOUTS['pi-pico'][:],
})
# Linux Pi wrappers share BCM header names, including repeated power/ground labels.
for model in (3, 4, 5):
    PIN_LAYOUTS[f'raspberry-pi-{model}'] = ['3V3', '5V', 'GND', 'ID_SD', 'ID_SC'] + [
        f'GPIO{i}' for i in range(2, 28)]
PIN_ALIASES = {
    'arduino-uno': {**{f'D{i}': str(i) for i in range(14)}, 'GND': 'GND.1', 'TX': '1', 'RX': '0'},
    'pi-pico': {'A0': 'GP26', 'A1': 'GP27', 'A2': 'GP28'},
    'pi-pico-w': {'A0': 'GP26', 'A1': 'GP27', 'A2': 'GP28'},
    'esp32-devkit-v1': {**{pin[1:]: pin for pin in PIN_LAYOUTS['esp32-devkit-v1'] if pin.startswith('D')},
                        '16': 'RX2', '17': 'TX2', '1': 'TX0', '3': 'RX0', '36': 'VP', '39': 'VN',
                        'GND': 'GND.1'},
}


def load_component_pins(path=None):
    path = Path(path) if path else ROOT / 'backend/catalog/component-pins.json'
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema_version') != 1 or not isinstance(data.get('components'), dict):
        raise ValueError('Invalid component pin catalog schema.')
    verified = {}
    for kind, record in data['components'].items():
        if not isinstance(record, dict) or record.get('defined') is not True or record.get('status') != 'verified':
            continue
        pins = record.get('pins')
        if not isinstance(pins, list) or not pins or record.get('pinCount') != len(pins):
            continue
        if any(not isinstance(pin, dict) or not isinstance(pin.get('name'), str) or not pin['name']
               or any(type(pin.get(axis)) not in (int, float) or not math.isfinite(pin[axis]) for axis in ('x', 'y'))
               for pin in pins):
            continue
        names = [pin['name'] for pin in pins]
        if len(set(names)) != len(names):
            continue
        verified[kind] = record
    return verified


EXPLICIT_PIN_LAYOUTS = frozenset(PIN_LAYOUTS)
COMPONENT_PINS = load_component_pins()
# Explicit layouts retain runtime pin names and board aliases.
for _kind, _record in COMPONENT_PINS.items():
    if not PIN_LAYOUTS.get(_kind):
        PIN_LAYOUTS[_kind] = [pin['name'] for pin in _record['pins']]


DEFAULT_BOARD_SOURCES = {
    'esp32-devkit-c-v4': 'void setup() {\n  Serial.begin(115200);\n}\n\nvoid loop() {\n  delay(500);\n}\n',
}
IDENTIFIER = re.compile(r'^[A-Za-z0-9_-]{1,80}$')


def fail(status, message):
    raise HTTPException(status, message)


def now():
    return datetime.now(timezone.utc).isoformat()


def identifier(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        fail(400, 'Invalid identifier.')
    return value


def public(project):
    return copy.deepcopy({key: value for key, value in project.items() if not key.startswith('_')})


# The fields _save_to_db writes into the Postgres row. Persistence is decided by
# comparing exactly these, so "unchanged" means "the row would be identical".
PERSISTED_FIELDS = ('components', 'wires', 'firmware', 'libraries', 'software', 'history', '_undo', 'compiler', '_artifacts')


def persisted_state(project):
    return {key: project.get(key) for key in PERSISTED_FIELDS}


def numeric(value):
    if type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1000000:
        fail(400, 'Coordinates must be finite numbers within +/-1000000.')
    return value


def source_text(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode('utf-8')) > 100000:
        fail(400, 'Firmware must contain 1 to 100000 bytes of source.')
    if '\x00' in value:
        fail(400, 'Firmware cannot contain NUL bytes.')
    # Headers may name installed libraries, but never host files outside the sketch.
    for match in re.finditer(r'^\s*#\s*include\s*([<"])([^>"\n]+)[>"]', value, re.MULTILINE):
        header = match.group(2)
        if '..' in header or '\\' in header or header.startswith('/') or ':' in header:
            fail(400, 'Unsafe firmware include path.')
    return value


def project_file_relative(value):
    """Validate a viewer-supplied relative path inside wireup-files."""
    if not isinstance(value, str) or not value.strip() or len(value) > 400:
        fail(400, 'Invalid project file path.')
    normalized = value.replace('\\', '/').strip('/')
    parts = [part for part in normalized.split('/') if part]
    if not parts or len(parts) > 16:
        fail(400, 'Invalid project file path.')
    for part in parts:
        if part in ('.', '..') or not PROJECT_FILE_PART.fullmatch(part):
            fail(400, 'Invalid project file path.')
    return Path(*parts), '/'.join(parts)


def atomic_write_text(path, value):
    """Replace a text file atomically so readers never observe a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(value, encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def config_fingerprint(values):
    """Bind a compiled artifact to the *values* used, without storing them."""
    clean = {key: str(values[key]) for key in sorted(values or {})}
    payload = json.dumps(clean, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def calculator(expression):
    if not isinstance(expression, str) or not expression.strip() or len(expression) > 256:
        fail(400, 'Calculator expression must contain 1 to 256 characters.')
    binary = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
              ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
              ast.Mod: operator.mod, ast.Pow: operator.pow}
    try:
        tree = ast.parse(expression, mode='eval')
        if sum(1 for _ in ast.walk(tree)) > 64:
            raise ValueError()
        def evaluate(node, depth=0):
            if depth > 16:
                raise ValueError()
            if isinstance(node, ast.Constant) and type(node.value) in (int, float):
                result = node.value
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                result = evaluate(node.operand, depth + 1) * (-1 if isinstance(node.op, ast.USub) else 1)
            elif isinstance(node, ast.BinOp) and type(node.op) in binary:
                left, right = evaluate(node.left, depth + 1), evaluate(node.right, depth + 1)
                if isinstance(node.op, ast.Pow) and abs(right) > 100:
                    raise ValueError()
                result = binary[type(node.op)](left, right)
            else:
                raise ValueError()
            if type(result) not in (int, float) or not math.isfinite(result) or abs(result) > 1e100:
                raise ValueError()
            return result
        return {'expression': expression, 'result': evaluate(tree.body)}
    except (ValueError, SyntaxError, TypeError, ArithmeticError, RecursionError):
        fail(400, 'Only bounded finite numeric arithmetic is supported.')


SPICE_SOURCE_SCHEMAS = {
    'source-dc-voltage': ('DC Voltage Source', [('voltage', 5, -1000000, 1000000, 'V')]),
    'source-dc-current': ('DC Current Source', [('current', 0.001, -1000000, 1000000, 'A')]),
    'source-sine-voltage': ('Sine Voltage Source', [
        ('offset', 0, -1000000, 1000000, 'V'), ('amplitude', 5, 0, 1000000, 'V'),
        ('frequency', 1000, 0.000001, 1000000, 'Hz'), ('delay', 0, 0, 1000000, 's'),
        ('damping', 0, 0, 1000000, '1/s'), ('phase', 0, -360, 360, 'degrees')]),
    'source-pulse-voltage': ('Pulse Voltage Source', [
        ('low', 0, -1000000, 1000000, 'V'), ('high', 5, -1000000, 1000000, 'V'),
        ('delay', 0, 0, 1000000, 's'), ('rise', 0.000001, 0.000000000001, 1000000, 's'),
        ('fall', 0.000001, 0.000000000001, 1000000, 's'), ('width', 0.0005, 0.000000000001, 1000000, 's'),
        ('period', 0.001, 0.000000000001, 1000000, 's')]),
    'source-pwl-voltage': ('Piecewise Linear Voltage Source', []),
    'source-ac-voltage': ('AC Voltage Source', [
        ('voltage', 0, -1000000, 1000000, 'V'), ('magnitude', 1, 0, 1000000, 'V'),
        ('phase', 0, -360, 360, 'degrees')]),
    'ground': ('SPICE Ground', []),
}
SPICE_PASSIVE_DEFAULTS = {'resistor': '1000', 'capacitor': '1u', 'inductor': '1m'}
SPICE_VALUE_PATTERN = r'(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?(?:[TtGgKkMmUuNnPpFf]|[Mm][Ee][Gg])?'
SPICE_VALUE_TOKEN = re.compile(SPICE_VALUE_PATTERN + r'\Z')


def spice_catalog_entries():
    entries = []
    for kind, (name, fields) in SPICE_SOURCE_SCHEMAS.items():
        properties = [{'name': key, 'type': 'number', 'defaultValue': default,
                       'min': minimum, 'max': maximum, 'unit': unit, 'control': 'number'}
                      for key, default, minimum, maximum, unit in fields]
        if kind == 'source-pwl-voltage':
            properties.append({'name': 'points', 'type': 'number-pairs',
                               'defaultValue': [[0, 0], [0.001, 5], [0.002, 0]],
                               'minItems': 2, 'maxItems': 256, 'timeMin': 0, 'timeMax': 1000000,
                               'valueMin': -1000000, 'valueMax': 1000000})
        entries.append({'id': kind, 'name': name, 'category': 'analog', 'tagName': '',
                        'tags': ['spice', 'schematic', 'source' if kind != 'ground' else 'ground'],
                        'properties': properties, 'defaultValues': {field['name']: copy.deepcopy(field['defaultValue']) for field in properties},
                        'pinCount': len(PIN_LAYOUTS[kind]), 'schematic_only': True,
                        'spice_model': kind, 'schema_version': 1})
    return entries


def validate_spice_properties(entry, supplied, existing=None):
    descriptors = {field['name']: field for field in entry['properties']}
    values = copy.deepcopy(entry.get('defaultValues', {}))
    values.update(existing or {})
    values.update(supplied)
    for key, value in supplied.items():
        descriptor = descriptors.get(key)
        if descriptor is None:
            fail(400, f'Unknown property {key} for {entry["id"]}.')
        if descriptor['type'] == 'number':
            if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
                fail(400, f'Property {key} must be a finite JSON number.')
            if not descriptor['min'] <= value <= descriptor['max']:
                fail(400, f'Property {key} is outside its allowed range.')
        elif descriptor['type'] == 'number-pairs':
            if not isinstance(value, list) or not 2 <= len(value) <= 256:
                fail(400, 'PWL points must contain 2 to 256 numeric [time, voltage] pairs.')
            previous = -1
            for point in value:
                if not isinstance(point, list) or len(point) != 2 or any(type(number) not in (int, float) or (type(number) is float and not math.isfinite(number)) for number in point):
                    fail(400, 'PWL points must contain finite numeric [time, voltage] pairs.')
                timestamp, voltage = point
                if not 0 <= timestamp <= 1000000 or not -1000000 <= voltage <= 1000000 or timestamp <= previous:
                    fail(400, 'PWL times must increase strictly within bounds; voltages must be within bounds.')
                previous = timestamp
        elif descriptor.get('format') == 'spice-value':
            if not isinstance(value, str) or len(value) > 48 or not SPICE_VALUE_TOKEN.fullmatch(value):
                fail(400, 'Passive value must be a strict positive SPICE engineering-number string.')
            suffix_match = re.search(r'(?i)(meg|[tgkmunpf])\Z', value)
            suffix = suffix_match.group().lower() if suffix_match else ''
            number = float(value[:suffix_match.start()] if suffix_match else value)
            scale = {'t': 1e12, 'g': 1e9, 'meg': 1e6, 'k': 1e3, 'm': 1e-3,
                     'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15}.get(suffix, 1)
            magnitude = number * scale
            if not math.isfinite(magnitude) or not descriptor['min'] <= magnitude <= descriptor['max']:
                fail(400, 'Passive value is outside its allowed positive range.')
    if entry['id'] == 'source-pulse-voltage' and values['rise'] + values['width'] + values['fall'] > values['period']:
        fail(400, 'Pulse rise + width + fall must not exceed period.')
    return copy.deepcopy(supplied)


def components_metadata_path(path=None):
    """Locate the component metadata in dev, installed, and packaged layouts.

    The historical vendor path is not shipped in every payload; the same file is
    available under frontend/public (installer) or frontend/dist (bare dist).
    Without this fallback the packaged backend cannot load its own starter
    templates and dies at import time with "Unknown component type ...".
    """
    if path:
        return Path(path)
    candidates = (
        ROOT / 'vendor/velxio/frontend/public/components-metadata.json',
        ROOT / 'frontend/public/components-metadata.json',
        ROOT / 'frontend/dist/components-metadata.json',
    )
    return next((candidate for candidate in candidates if candidate.is_file()), candidates[0])


class ComponentCatalog:
    def __init__(self, path=None):
        path = components_metadata_path(path)
        self.origin = str(path) if path.is_file() else 'builtin-fallback'
        if path.is_file():
            items = json.loads(path.read_text(encoding='utf-8')).get('components', [])
        else:
            items = [{'id': key, 'name': key.replace('-', ' ').title(), 'category': 'boards' if key in BOARD_CONFIG else 'other'} for key in PIN_LAYOUTS]
        present = {item['id'] for item in items}
        items.extend({**board, 'category': 'boards', 'properties': [], 'defaultValues': {}}
                     for board in BOARDS if board['id'] not in present)
        source_entries = {item['id']: item for item in spice_catalog_entries()}
        for item in items:
            if item['id'] in source_entries:
                item.update(copy.deepcopy(source_entries.pop(item['id'])))
            if item['id'] in SPICE_PASSIVE_DEFAULTS:
                default = item.get('defaultValues', {}).get('value', SPICE_PASSIVE_DEFAULTS[item['id']])
                bounds = (1e-6, 1e12) if item['id'] == 'resistor' else (1e-15, 1e6)
                item.update({'properties': [{'name': 'value', 'type': 'string', 'format': 'spice-value',
                                              'pattern': SPICE_VALUE_PATTERN, 'min': bounds[0], 'max': bounds[1],
                                              'defaultValue': default, 'control': 'text'}],
                             'defaultValues': {'value': default}, 'spice_model': item['id'], 'schema_version': 1,
                             'pinCount': 2})
        items.extend(source_entries.values())
        present = {item['id'] for item in items}
        for kind, default in SPICE_PASSIVE_DEFAULTS.items():
            if kind not in present:
                minimum, maximum = (1e-6, 1e12) if kind == 'resistor' else (1e-15, 1e6)
                items.append({'id': kind, 'name': kind.title(), 'tagName': 'wokwi-' + kind,
                              'category': 'passive', 'pinCount': 2, 'spice_model': kind, 'schema_version': 1,
                              'defaultValues': {'value': default},
                              'properties': [{'name': 'value', 'type': 'string', 'format': 'spice-value',
                                              'pattern': SPICE_VALUE_PATTERN, 'min': minimum, 'max': maximum,
                                              'defaultValue': default, 'control': 'text'}]})
        self.components = {}
        for item in items:
            if item['id'] in BOARD_ALIASES:
                continue
            entry = copy.deepcopy(item)
            from backend.wireup.hardware.sensor_controls import add_sensor_controls
            add_sensor_controls(entry)
            if 'preset' in entry.get('tags', []) and entry.get('tagName') in ('wokwi-resistor','wokwi-capacitor','velxio-capacitor-electrolytic','wokwi-inductor'):
                entry['simulation_supported'] = True
                entry['simulation_scope'] = 'Existing ngspice passive model for DC/transient electrical analysis; not a digital MCU peripheral.'
                entry['spice_model'] = 'resistor' if entry['tagName'] == 'wokwi-resistor' else 'inductor' if entry['tagName'] == 'wokwi-inductor' else 'capacitor'
            # Generated decorators sometimes label numeric and boolean defaults as strings.
            for descriptor in entry.get('properties', []):
                default = descriptor.get('defaultValue')
                if descriptor.get('type') == 'string' and not descriptor.get('options'):
                    if type(default) is bool:
                        descriptor['type'] = 'boolean'
                    elif type(default) in (int, float):
                        descriptor['type'] = 'number'
            if item['id'] in ('ntc-temperature-sensor', 'photoresistor-sensor'):
                name, default, minimum, maximum = ('temperature', 25, -40, 125) if item['id'] == 'ntc-temperature-sensor' else ('lux', 500, 0, 1000)
                entry.setdefault('defaultValues', {})[name] = default
                if not any(prop['name'] == name for prop in entry.setdefault('properties', [])):
                    entry['properties'].append({'name':name,'type':'number','min':minimum,'max':maximum,'defaultValue':default,'control':'range'})
            if item['id'] == 'ssd1306' and not any(prop['name'] == 'protocol' for prop in entry.setdefault('properties', [])):
                entry['properties'].append({'name':'protocol','type':'select','options':['i2c','spi'],'defaultValue':'i2c','control':'select'})
            if item['id'] == 'hc-sr04':
                entry.setdefault('defaultValues', {})['distance'] = 10
                if not any(prop['name'] == 'distance' for prop in entry.setdefault('properties', [])):
                    entry['properties'].append({'name': 'distance', 'type': 'number', 'min': 2, 'max': 400, 'defaultValue': 10, 'control': 'range', 'unit': 'cm'})
            if item['id'] == 'bmp280':
                for name, default, minimum, maximum in [('temperature', 24, -40, 85), ('pressure', 1013.25, 300, 1100)]:
                    entry.setdefault('defaultValues', {})[name] = default
                    if not any(prop['name'] == name for prop in entry.setdefault('properties', [])):
                        entry['properties'].append({'name':name,'type':'number','min':minimum,'max':maximum,'defaultValue':default,'control':'range'})
                entry['properties'].append({'name':'i2cAddress','type':'select','options':['0x76','0x77'],'defaultValue':'0x76','control':'select'})
                entry['defaultValues']['i2cAddress'] = '0x76'
            if item['id'] == 'dht22':
                for name, default, minimum, maximum in [('temperature', 25, -40, 80), ('humidity', 50, 0, 100)]:
                    entry.setdefault('defaultValues', {})[name] = default
                    if not any(prop['name'] == name for prop in entry.setdefault('properties', [])):
                        entry['properties'].append({'name': name, 'type': 'number', 'min': minimum, 'max': maximum, 'defaultValue': default, 'control': 'range'})
            if item['id'] in ('neopixel', 'led-ring', 'neopixel-matrix'):
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = 'Original WS2812 pulse decoder with 5V/ground and Uno DIN GPIO; direct single/ring/matrix frames. DOUT chaining and power/current analysis are not implemented.'
            if item['id'] in ('membrane-keypad', 'ili9341', 'led-bar-graph'):
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = {
                    'membrane-keypad': 'Original passive 4x4 matrix model; eight distinct Uno D2-D13 GPIOs. No extra supply pins. Other column counts are unavailable.',
                    'ili9341': 'Original write-only SPI RGB565 display model with rotation; Uno MOSI11/SCK13 and distinct CS/D-C, 3.3V supply/backlight. Readback, touch and RST electrical behavior are not modeled.',
                    'led-bar-graph': 'Original ten-channel digital indicator; every used anode requires a distinct GPIO through a current-limiting resistor and its cathode to ground. No analog-current model.',
                }[item['id']]
            if item['id'] == 'dip-switch-8':
                entry['simulation_boards'] = ['arduino-uno', 'arduino-nano', 'arduino-mega']
                entry['simulation_scope'] = 'Independent grounded contacts: each used A pin to a distinct AVR GPIO and matching B pin to GND, with INPUT_PULLUP firmware. Contact bounce and other wiring modes are not modeled.'
            if item['id'] == 'slide-switch':
                entry['simulation_boards'] = ['arduino-uno', 'arduino-nano', 'arduino-mega']
                entry['simulation_scope'] = 'Rail-selected digital input: pin 1 to GND, pin 3 to 5V, pin 2 to a digital GPIO. Open-contact modes and contact bounce are not modeled.'
            if item['id'] == 'ky-040':
                entry['simulation_boards'] = ['arduino-uno', 'arduino-nano']
                entry['simulation_scope'] = 'Original rotary encoder digital pulses and active-low switch; requires distinct CLK/DT/SW GPIO and 5V/GND. Pulse spacing uses browser timers, not mechanical contact physics.'
            if item['id'] == 'analog-joystick':
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = 'Existing dual ADC axes and active-low pushbutton model; requires distinct VERT/HORZ ADC pins and SEL GPIO.'
            if item['id'] in ('gas-sensor','flame-sensor','big-sound-sensor','small-sound-sensor'):
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = 'Existing simplified ADC sensor model on Uno A0-A5; DOUT is only a GPIO-driven indicator, not a modeled sensor comparator.'
            if item['id'] in ('ntc-temperature-sensor', 'photoresistor-sensor', 'pir-motion-sensor'):
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = 'Existing Uno ADC/input model. NTC uses the original beta divider; photoresistor AO uses a simplified light-to-voltage mapping; PIR pulse uses browser wall time.'
            if item['id'] in ('ssd1306', 'ssd1306-i2c-4pin', 'lcd1602-i2c', 'lcd2004-i2c', 'mpu6050', 'ds1307', 'ds3231', 'bmp280'):
                entry['simulation_boards'] = ['arduino-uno']
                entry['simulation_scope'] = ('Existing Velxio SSD1306 I2C or hardware SPI model on Uno. SPI uses MOSI11/SCK13 plus distinct CS/DC GPIO; correct supply/ground are required.' if item['id'] == 'ssd1306' else 'Existing Velxio I2C model on Uno A4/SDA and A5/SCL; requires correct power, ground and address. Other interfaces and chip features are not certified.')
            extracted = COMPONENT_PINS.get(item['id'])
            matching_pins = extracted if extracted and extracted['tagName'] == entry.get('tagName') else None
            if matching_pins:
                entry['pinInfo'] = copy.deepcopy(matching_pins['pins'])
                entry['pin_provenance'] = 'backend/catalog/component-pins.json'
                for mode in ('pins', 'protocol'):
                    if mode in matching_pins.get('properties', {}):
                        entry.setdefault('defaultValues', {})[mode] = copy.deepcopy(matching_pins['properties'][mode])
            explicit = item['id'] in EXPLICIT_PIN_LAYOUTS
            entry['pins'] = copy.deepcopy(item.get('pins') or PIN_LAYOUTS.get(item['id'], [])) if explicit or matching_pins or item.get('pins') else []
            entry['connectable'] = bool(entry['pins'])
            if matching_pins and not explicit:
                entry['pinCount'] = len(entry['pins'])
            if item['id'] in ('potentiometer', 'servo', 'hc-sr04', 'slide-potentiometer', 'rgb-led', 'dht22'):
                entry['simulation_boards'] = ['arduino-uno', 'arduino-nano', 'arduino-mega', 'pi-pico', 'pi-pico-w'] if item['id'] == 'potentiometer' else ['arduino-uno'] if item['id'] == 'slide-potentiometer' else ['arduino-uno', 'arduino-nano', 'arduino-mega']
                entry['simulation_scope'] = {'potentiometer': 'ADC input from the Wokwi control; Nano A6/A7 are analog-only', 'slide-potentiometer': 'ADC input from the original slider control', 'rgb-led': 'Common-cathode digital/PWM channels; each channel requires a current-limiting resistor; no analog current model', 'dht22': 'Timed DHT22 protocol read by the Adafruit library; temperature/humidity controls, no physical environment model', 'servo': 'Angle from GPIO pulse widths; no torque or supply-current model', 'hc-sr04': 'Timed trigger/echo distance response; no acoustic interference model'}[item['id']]
            entry['pin_aliases'] = PIN_ALIASES.get(item['id'], {})
            entry['supported_board'] = item['id'] in BOARD_CONFIG if item.get('category') == 'boards' else None
            if item['id'] in BOARD_CONFIG:
                entry.update(BOARD_CONFIG[item['id']])
                entry['category'] = 'boards'
                entry['supported_board'] = True
                entry['aliases'] = [alias for alias, canonical in BOARD_ALIASES.items() if canonical == item['id']]
                entry['pinCount'] = len(entry['pins'])
            elif item.get('category') == 'boards':
                entry['compile'] = False
                entry['simulation'] = 'unavailable'
                entry['unavailable_reason'] = 'ESP32 requires QEMU, which is not configured.' if 'esp32' in item['id'] else 'This board runtime is not supported.'
            self.components[item['id']] = entry

    def search(self, query='', limit=50):
        if not isinstance(query, str) or len(query) > 200 or type(limit) is not int or not 1 <= limit <= 200:
            fail(400, 'Invalid component search query or limit.')
        needle = query.strip().casefold().removeprefix('wokwi-')
        def score(item):
            identity = str(item.get('id', '')).casefold()
            name = str(item.get('name', '')).casefold()
            tags = ' '.join(str(tag) for tag in item.get('tags', [])).casefold()
            if not needle:
                return 1
            if needle == identity or needle == name or needle in item.get('aliases', []):
                return 100
            if identity.startswith(needle) or name.startswith(needle):
                return 50
            if needle in identity or needle in name:
                return 20
            words = re.findall(r'[a-z]+', needle)
            if words and any(word == identity or word == name for word in words):
                return 30
            if needle in tags or needle in str(item.get('description', '')).casefold():
                return 5
            return 0
        matches = sorted((item for item in self.components.values() if score(item)), key=lambda item: (-score(item), str(item.get('name', item['id']))))
        return {'components': copy.deepcopy(matches[:limit]), 'boards': copy.deepcopy(BOARDS), 'origin': self.origin}


class ArduinoCompiler:
    def __init__(self, executable=None, timeout=None, output_limit=256000):
        candidates = []
        if executable:
            candidates.append(executable)
        env_path = os.getenv('ARDUINO_CLI_PATH')
        if env_path:
            candidates.append(env_path)
        candidates.append(shutil.which('arduino-cli'))
        # Common Render / local locations
        candidates.extend([
            '/opt/render/project/src/bin/arduino-cli',
            str(Path(__file__).resolve().parents[4] / 'bin' / 'arduino-cli'),
            str(Path.cwd() / 'bin' / 'arduino-cli'),
        ])
        resolved = None
        for candidate in candidates:
            if candidate and Path(candidate).is_file():
                resolved = candidate
                break
        self.executable = resolved
        self.timeout = timeout
        self.output_limit = output_limit

    async def _terminate(self, process):
        if process.returncode is not None:
            return
        if os.name == 'nt':
            killer = await asyncio.create_subprocess_exec(
                str(Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/taskkill.exe'),
                '/PID', str(process.pid), '/T', '/F',
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), 5)
            except TimeoutError:
                killer.kill()
                await killer.wait()
        else:
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await asyncio.wait_for(process.wait(), 5)

    def _esp32_artifact(self, output, build, board, binary):
        if len(binary) != board['flash_size_bytes']:
            fail(502, 'Compiler did not produce a complete ESP32 merged flash image.')
        segments = []
        for name, offset, filename in [
            ('bootloader', board['bootloader_offset'], 'sketch.ino.bootloader.bin'),
            ('partitions', 0x8000, 'sketch.ino.partitions.bin'),
            ('boot_app0', 0xe000, 'boot_app0.bin'),
            ('application', 0x10000, 'sketch.ino.bin'),
        ]:
            path = output / filename
            if not path.is_file():
                path = build / filename
            if not path.is_file() or not 0 < path.stat().st_size <= len(binary) - offset:
                fail(502, f'Compiler produced no valid ESP32 {name} segment.')
            data = path.read_bytes()
            if binary[offset:offset + len(data)] != data:
                fail(502, f'ESP32 merged flash image does not match its {name} segment.')
            if name in ('bootloader', 'application'):
                chip_id = {'esp32': 0, 'esp32s3': 9, 'esp32c3': 5}[board['chip']]
                if len(data) < 24 or data[0] != 0xe9 or int.from_bytes(data[12:14], 'little') != chip_id:
                    fail(502, f'Compiler produced an invalid {board["chip"]} {name} image.')
            if name == 'partitions' and not data.startswith(b'\xaa\x50'):
                fail(502, 'Compiler produced an invalid ESP32 partition table.')
            segments.append({'name': name, 'filename': filename, 'offset': offset, 'size_bytes': len(data)})
        if any(first['offset'] + first['size_bytes'] > second['offset'] for first, second in zip(segments, segments[1:])):
            fail(502, 'Compiler produced overlapping ESP32 flash segments.')
        return {'bin': base64.b64encode(binary).decode('ascii'), 'encoding': 'base64',
                'load_address': 0, 'size_bytes': len(binary), 'image_kind': 'merged-flash',
                'chip': board['chip'], 'flash_size_bytes': len(binary), 'flash_segments': segments}

    async def _compile_remote(self, project, board, remote_url, config_values=None):
        import httpx

        token = os.getenv('REMOTE_COMPILE_TOKEN', '')
        try:
            parsed = urlsplit(remote_url)
            parsed.port  # Validate an explicitly configured port as well as the host.
        except ValueError:
            fail(503, 'REMOTE_COMPILE_URL is not a valid HTTPS service URL.')
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment):
            fail(503, 'REMOTE_COMPILE_URL must be an HTTPS service URL without credentials, query or fragment.')
        if not 32 <= len(token) <= 256 or any(not 33 <= ord(char) <= 126 for char in token):
            fail(503, 'Configure the same 32-256 character REMOTE_COMPILE_TOKEN on both services.')
        if not remote_compiler_supports(board):
            fail(400, f'{board["name"]} must be compiled with the local Arduino CLI; '
                      'the remote compiler supports Arduino Uno, Nano and Mega only.')
        source = source_text(project['firmware']['source'])
        build_source = apply_firmware_config(source, config_values)
        applied_config_ids = [
            field.id for field in scan_firmware_config(source)
            if isinstance(config_values, dict) and field.id in config_values
        ]
        declared_libraries = list(project.get('libraries') or [])
        payload_with_libs = {
            'board': project['board'],
            'source': build_source,
            'fqbn': board['fqbn'],
            'libraries': declared_libraries,
            'auto_install': True,
        }
        base_remote = remote_url.rstrip('/')
        raw_delays = os.getenv('WIREUP_REMOTE_WAKE_DELAYS', '1.5,2.5,4,5,6,6,6')
        wake_delays = [float(x) for x in raw_delays.split(',') if x.strip()]
        try:
            # Includes the compiler service's cold start. Never follow redirects with a secret.
            async with asyncio.timeout(220):
                async with httpx.AsyncClient(timeout=httpx.Timeout(200, connect=10),
                                             follow_redirects=False, trust_env=False) as client:
                    async def _wait_for_compiler_health() -> tuple[bool, int | None, str | None]:
                        last_health_code: int | None = None
                        last_health_message: str | None = None
                        for delay in wake_delays:
                            await asyncio.sleep(delay)
                            try:
                                h = await client.get(
                                    f'{base_remote}/health', timeout=8.0,
                                    headers={'accept': 'application/json', 'user-agent': 'WireUp-Compiler-Health/1.0'},
                                )
                                last_health_code = h.status_code
                                if h.status_code == 200:
                                    return True, 200, None
                                if is_cloudflare_challenge(h.status_code, h.headers, h.content) or h.status_code == 429:
                                    last_health_message = upstream_http_error(
                                        'Firmware compiler health endpoint', h.status_code, h.headers, h.content,
                                    )
                                    return False, h.status_code, last_health_message
                            except httpx.HTTPError:
                                continue
                        return False, last_health_code, last_health_message

                    async def _post_compile_once(json_body):
                        async with client.stream(
                            'POST',
                            base_remote + '/compile',
                            headers={
                                'Authorization': f'Bearer {token}',
                                'accept': 'application/json',
                                'user-agent': 'WireUp-Compiler-Bridge/1.0',
                            },
                            json=json_body,
                        ) as response:
                            if response.status_code == 422 and 'libraries' in json_body:
                                return None, 422, None
                            if response.status_code == 429:
                                blocked = bytearray()
                                async for chunk in response.aiter_bytes():
                                    blocked.extend(chunk[:8192 - len(blocked)])
                                    if len(blocked) >= 8192:
                                        break
                                if is_cloudflare_challenge(429, response.headers, blocked):
                                    fail(503, upstream_http_error(
                                        'Firmware compiler', 429, response.headers, blocked,
                                    ))
                                fail(503, 'Firmware compiler is rate-limited (HTTP 429). Retry shortly.')
                            if response.status_code in (401, 403):
                                fail(503, 'Remote compiler authentication failed. Check REMOTE_COMPILE_TOKEN on both services.')
                            if response.status_code in (408, 504):
                                fail(504, 'Remote Arduino compilation timed out. Retry shortly.')
                            if response.status_code == 422:
                                fail(400, 'Remote compiler rejected the firmware source or libraries.')
                            if response.status_code != 200:
                                err_buf = bytearray()
                                async for chunk in response.aiter_bytes():
                                    if len(err_buf) < 8192:
                                        err_buf.extend(chunk[:8192 - len(err_buf)])
                                detail: str | None = None
                                is_json_app_error = False
                                if 'application/json' in (response.headers.get('content-type') or '').lower():
                                    try:
                                        parsed_err = json.loads(err_buf)
                                        if isinstance(parsed_err, dict) and isinstance(parsed_err.get('detail'), str):
                                            detail = parsed_err['detail']
                                            is_json_app_error = True
                                    except ValueError:
                                        pass
                                # Gateway-level 502/503 (e.g. Render proxy during cold start) is retryable
                                if response.status_code in (502, 503) and not is_json_app_error:
                                    return None, response.status_code, None
                                msg = f'Remote compiler unavailable (HTTP {response.status_code}' + (f': {detail}' if detail else '') + '). Check its Render logs.'
                                fail(503, msg)
                            content = bytearray()
                            async for chunk in response.aiter_bytes():
                                if len(content) + len(chunk) > 4_000_000:
                                    fail(502, 'Remote compiler response exceeded the safe limit.')
                                content.extend(chunk)
                            return json.loads(content), 200, None

                    async def _post_compile(json_body):
                        try:
                            data_out, code_out, _ = await _post_compile_once(json_body)
                        except (httpx.ConnectError, httpx.RemoteProtocolError):
                            data_out, code_out = None, 502
                        if code_out in (502, 503) and data_out is None:
                            get_logger('wireup.compiler').info(
                                'remote compiler at %s returned HTTP %s; polling /health for cold-start recovery',
                                parsed.hostname, code_out,
                            )
                            woke, health_code, health_message = await _wait_for_compiler_health()
                            if woke:
                                data_out, code_out, _ = await _post_compile_once(json_body)
                            if code_out in (502, 503) and data_out is None:
                                health_note = f' (/health HTTP {health_code})' if health_code is not None else ' (/health unreachable)'
                                if health_message:
                                    health_note += f': {health_message}'
                                fail(
                                    503,
                                    f'Remote compiler unavailable (HTTP {code_out}{health_note}). '
                                    f'Ensure wireup-compiler is deployed from latest main on Render and check its Deploy/Runtime logs.',
                                )
                        return data_out, code_out

                    data, status_code = await _post_compile(payload_with_libs)
                    if status_code == 422 and data is None:
                        # Rolling-deploy compatibility with older compiler instances
                        data, _ = await _post_compile({
                            'board': project['board'],
                            'source': build_source,
                            'fqbn': board['fqbn'],
                        })
        except (httpx.TimeoutException, TimeoutError):
            fail(504, 'Remote compiler timed out. It may be waking up; retry shortly.')
        except (httpx.RequestError, httpx.InvalidURL):
            fail(503, 'Cannot reach the remote compiler. Check REMOTE_COMPILE_URL and its Render status.')
        except ValueError:
            fail(502, 'Remote compiler returned an invalid response.')
        if (not isinstance(data, dict) or data.get('status') not in ('error', 'simulation_ready')
                or not all(isinstance(data.get(key), str) for key in ('stdout', 'stderr'))
                or not isinstance(data.get('errors'), list)
                or not all(isinstance(error, str) for error in data['errors'])):
            fail(502, 'Remote compiler returned an invalid result.')
        auto_installed = [
            item for item in (data.get('auto_installed_libraries') or [])
            if isinstance(item, str) and item.strip()
        ]
        result = {'status': data['status'], 'stdout': data['stdout'], 'stderr': data['stderr'],
                  'errors': data['errors'], 'artifact': None, 'source': source, 'compile_source': source,
                  'config_fields_applied': applied_config_ids,
                  'source_revision': project['firmware']['revision'], 'project_revision': project['revision'],
                  'board': project['board'], 'fqbn': board['fqbn'], 'compiled_at': now(),
                  'simulation': board['simulation'], 'runtime': board['runtime'],
                  'unavailable_reason': board.get('unavailable_reason'),
                  'auto_installed_libraries': auto_installed}
        if data['status'] == 'simulation_ready':
            artifact = data.get('artifact')
            if (not isinstance(artifact, dict) or artifact.get('board') != project['board']
                    or artifact.get('format') != 'hex' or artifact.get('fqbn') != board['fqbn']
                    or not isinstance(artifact.get('hex'), str) or len(artifact['hex']) > 2_000_000
                    or not artifact['hex'].startswith(':') or not artifact['hex'].rstrip().endswith(':00000001FF')
                    or data['errors']):
                fail(502, 'Remote compiler produced no valid HEX artifact.')
            result['artifact'] = {'id': uuid.uuid4().hex, 'format': 'hex', 'board': project['board'],
                                  'fqbn': board['fqbn'], 'hex': artifact['hex'],
                                  'source_revision': project['firmware']['revision'],
                                  'project_revision': project['revision'],
                                  'config_fields_applied': applied_config_ids,
                                  'config_fingerprint': config_fingerprint(
                                      {key: config_values[key] for key in applied_config_ids if key in config_values}
                                  )}
        # HardwareService owns saving, stale-revision checks and artifact URLs, just as for local builds.
        return result

    async def compile(self, project, config_values=None):
        board = BOARD_CONFIG.get(project['board'])
        if board is None:
            fail(400, 'Unsupported compiler board.')
        if not board['compile']:
            fail(400, board['unavailable_reason'])
        source = source_text(project['firmware']['source'])
        try:
            config_values = validate_config_values(source, config_values)
        except ValueError as error:
            fail(400, str(error))
        applied_config_ids = [
            field.id for field in scan_firmware_config(source) if field.id in config_values
        ]
        remote_url = os.getenv('REMOTE_COMPILE_URL', '').strip()
        # The hosted service is AVR/HEX only. Sending a Pico or ESP32 there
        # always failed with "not enabled", even though the local Arduino CLI
        # has the rp2040/esp32 cores and the artifact validation these boards
        # need. Use the remote service only for boards it can actually build.
        if remote_url and remote_compiler_supports(board):
            return await self._compile_remote(project, board, remote_url, config_values)
        if not self.executable or not Path(self.executable).is_file():
            if remote_url:
                platform_id = ':'.join(board['fqbn'].split(':')[:2])
                fail(503, f'The remote compiler supports Arduino Uno, Nano and Mega only. '
                          f'Compiling {board["name"]} requires a local Arduino CLI with the '
                          f'{platform_id} core installed (set ARDUINO_CLI_PATH if arduino-cli '
                          f'is not on PATH).')
            fail(503, 'No compiler is configured: set REMOTE_COMPILE_URL to the compiler service, '
                      'or install Arduino CLI and set ARDUINO_CLI_PATH.')
        compile_source = '#define Serial Serial1\n' + source if board['runtime'] == 'rp2040js' else source
        # Submitted values exist only in this temporary build input. The result
        # keeps the canonical project source, so no secret is persisted.
        build_source = apply_firmware_config(source, config_values)
        if board['runtime'] == 'rp2040js':
            build_source = '#define Serial Serial1\n' + build_source
        from backend.wireup.firmware.arduino_libraries import (
            ArduinoLibraryManager,
            extract_missing_headers,
        )

        local_libs = ArduinoLibraryManager(cli_path=str(self.executable))
        auto_installed: list[str] = []
        try:
            newly = await local_libs.ensure_libraries_for_source(
                build_source,
                declared_libraries=list(project.get('libraries') or []),
            )
            for item in newly:
                if item not in auto_installed:
                    auto_installed.append(item)
        except Exception:
            pass

        async def _compile_once():
            with tempfile.TemporaryDirectory(prefix='wireup-compile-') as directory:
                sketch = Path(directory) / 'sketch'
                sketch.mkdir()
                # Carry the rest of wireup-files into the sketch so local includes
                # resolve. The selected file is written last as sketch.ino. The
                # service supplies the directory on the compile snapshot so the
                # compiler remains usable independently of the service.
                source_dir_raw = project.get('_project_files_dir')
                source_dir = Path(source_dir_raw).expanduser().resolve() if source_dir_raw else None
                if source_dir and source_dir.is_dir():
                    for item in source_dir.rglob('*'):
                        if item.is_symlink() or not item.is_file():
                            continue
                        try:
                            relative = project_file_relative(item.relative_to(source_dir).as_posix())[1]
                        except HTTPException:
                            continue
                        if relative == 'sketch.ino':
                            continue
                        destination = sketch / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(item, destination)
                (sketch / 'sketch.ino').write_text(build_source, encoding='utf-8')
                output = Path(directory) / 'output'
                # Fall back to arduino-cli's default data directory when the
                # configured one does not contain the requested core (e.g. a
                # user installed esp32 into ~/.arduino15 while the app points at
                # a bundled directory). This keeps compilation working locally.
                compile_env = os.environ.copy()
                data_dir = compile_env.get('ARDUINO_DIRECTORIES_DATA')
                if data_dir and board.get('fqbn'):
                    parts = board['fqbn'].split(':')
                    if len(parts) >= 2:
                        package, platform_family = parts[0], parts[1]
                        if not (Path(data_dir) / 'packages' / package / 'hardware' / platform_family).is_dir():
                            compile_env.pop('ARDUINO_DIRECTORIES_DATA', None)
                            compile_env.pop('ARDUINO_DIRECTORIES_DOWNLOADS', None)
                try:
                    process = await asyncio.create_subprocess_exec(
                        str(self.executable), 'compile', '--fqbn', board['fqbn'],
                        '--output-dir', str(output), '--build-path', str(Path(directory) / 'build'), str(sketch),
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                        env=compile_env,
                        **({'start_new_session': True} if os.name != 'nt' else {}),
                    )
                except OSError:
                    fail(503, 'Arduino CLI could not be started.')

                async def drain(stream):
                    data = bytearray()
                    while chunk := await stream.read(8192):
                        if len(data) + len(chunk) > self.output_limit:
                            raise ValueError('Compiler output exceeded the safe limit.')
                        data.extend(chunk)
                    return data.decode('utf-8', errors='replace')

                tasks = [asyncio.create_task(drain(process.stdout)), asyncio.create_task(drain(process.stderr)),
                         asyncio.create_task(process.wait())]
                try:
                    deadline = self.timeout if self.timeout is not None else board.get('compile_timeout_seconds', 90)
                    stdout, stderr, code = await asyncio.wait_for(asyncio.gather(*tasks), deadline)
                except (TimeoutError, ValueError, asyncio.CancelledError) as error:
                    await asyncio.shield(self._terminate(process))
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    if isinstance(error, TimeoutError):
                        fail(504, 'Arduino compilation timed out.')
                    fail(502, str(error))
                artifact_format = board['format']
                artifact_path = output / ('sketch.ino.merged.bin' if board.get('chip') else f'sketch.ino.{artifact_format}')
                successful = code == 0 and artifact_path.is_file()
                result = {'status': ('simulation_ready' if board['simulation'] == 'browser' else 'compilation_complete') if successful else 'error',
                          'simulation': board['simulation'], 'runtime': board['runtime'],
                          'unavailable_reason': board.get('unavailable_reason'),
                          'stdout': stdout, 'stderr': stderr, 'errors': [] if code == 0 else stderr.splitlines(),
                          'source_revision': project['firmware']['revision'], 'project_revision': project['revision'],
                          'source': source, 'compile_source': compile_source,
                          'config_fields_applied': applied_config_ids, 'fqbn': board['fqbn'],
                          'board': project['board'], 'artifact': None, 'compiled_at': now(),
                          'auto_installed_libraries': list(auto_installed)}
                if successful:
                    if artifact_path.stat().st_size > board.get('flash_size_bytes', 2000000):
                        fail(502, 'Compiled artifact exceeded the safe limit.')
                    artifact = {'id': uuid.uuid4().hex, 'format': artifact_format, 'board': project['board'],
                                'fqbn': board['fqbn'], 'source_revision': project['firmware']['revision'],
                                'project_revision': project['revision'],
                                'config_fields_applied': applied_config_ids,
                                'config_fingerprint': config_fingerprint(
                                    {key: config_values[key] for key in applied_config_ids if key in config_values}
                                )}
                    if artifact_format == 'hex':
                        hex_text = artifact_path.read_text(encoding='ascii')
                        if not hex_text.startswith(':') or ':00000001FF' not in hex_text:
                            fail(502, 'Compiler did not produce a valid Intel HEX artifact.')
                        artifact['hex'] = hex_text
                    elif board.get('chip'):
                        artifact.update(self._esp32_artifact(output, Path(directory) / 'build', board, artifact_path.read_bytes()))
                    else:
                        binary = artifact_path.read_bytes()
                        if len(binary) < 264:
                            fail(502, 'Compiler produced an incomplete RP2040 flash image.')
                        stack = int.from_bytes(binary[256:260], 'little')
                        entry = int.from_bytes(binary[260:264], 'little')
                        if not (0x20000000 <= stack <= 0x20042000 and entry & 1 and 0x10000100 <= entry < 0x10200000):
                            fail(502, 'Compiler produced an invalid RP2040 flash vector table.')
                        artifact.update({'bin': base64.b64encode(binary).decode('ascii'), 'encoding': 'base64',
                                         'load_address': 0x10000000, 'size_bytes': len(binary)})
                    result['artifact'] = artifact
                elif code == 0:
                    result['errors'] = [f'Arduino CLI produced no {artifact_path.name} artifact.']
                return code, result

        code, result = await _compile_once()
        attempted_headers: set[str] = set()
        rounds = 0
        while code != 0 and rounds < 3 and extract_missing_headers(result.get('stderr')):
            rounds += 1
            newly = await local_libs.auto_install_from_stderr(result.get('stderr') or '', attempted_headers)
            if not newly:
                break
            for item in newly:
                if item not in auto_installed:
                    auto_installed.append(item)
            code, result = await _compile_once()
        result['auto_installed_libraries'] = list(auto_installed)
        return result


class RuntimeBridge:
    def __init__(self, timeout=10):
        self.timeout = timeout
        self.sessions = {}
        self.pending = {}

    async def attach(self, project_id, websocket):
        # If there's an existing connection, close it and replace with the new one
        if project_id in self.sessions:
            old_websocket = self.sessions[project_id]
            try:
                await old_websocket.close(code=4410, reason='Replaced by new connection')
            except Exception:
                pass  # Old socket already closed
            # Clean up old pending commands
            for future in self.pending.get(project_id, {}).values():
                if not future.done():
                    future.set_exception(HTTPException(503, 'Browser runtime replaced by new connection.'))
        self.sessions[project_id] = websocket
        self.pending[project_id] = {}
        return True

    def detach(self, project_id, websocket):
        if self.sessions.get(project_id) is not websocket:
            return
        self.sessions.pop(project_id, None)
        for future in self.pending.pop(project_id, {}).values():
            if not future.done():
                future.set_exception(HTTPException(503, 'Browser runtime disconnected.'))

    def acknowledge(self, project_id, message):
        if not isinstance(message, dict) or message.get('type') != 'ack':
            return
        correlation = message.get('id')
        if not isinstance(correlation, str):
            return
        future = self.pending.get(project_id, {}).get(correlation)
        if future and not future.done():
            if message.get('ok') is True and isinstance(message.get('result'), dict):
                future.set_result(message['result'])
            else:
                error = str(message.get('error', 'Browser runtime rejected the command.'))[:2000]
                future.set_exception(HTTPException(502, error))

    async def command(self, project_id, name, args):
        if len(self.pending.get(project_id, {})) >= 32:
            fail(429, 'Too many pending browser runtime commands.')
        websocket = self.sessions.get(project_id)
        if not websocket:
            get_logger('wireup.runtime').warning(
                '%s for %s cannot be relayed: no browser runtime is attached '
                '(the workspace socket is closed or was attached to another instance)', name, project_id)
            fail(503, 'No browser runtime is connected to this project.')
        correlation = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending[project_id][correlation] = future
        logger = get_logger('wireup.runtime')
        try:
            await asyncio.wait_for(websocket.send_json({'type': 'command', 'id': correlation, 'name': name,
                                                        'args': args, 'project_id': project_id}), self.timeout)
            logger.info('relayed %s to the browser runtime for %s', name, project_id)
            result = await asyncio.wait_for(future, self.timeout)
            return {'status': 'acknowledged', 'command': name, 'id': correlation, 'result': result}
        except TimeoutError:
            logger.warning('browser runtime did not acknowledge %s for %s within %ss', name, project_id, self.timeout)
            fail(504, 'Browser runtime acknowledgement timed out.')
        except (WebSocketDisconnect, RuntimeError, OSError) as error:
            logger.warning('browser runtime relay for %s failed for %s: %s', name, project_id, error)
            fail(503, 'Browser runtime disconnected.')
        finally:
            self.pending.get(project_id, {}).pop(correlation, None)
            if not future.done():
                future.cancel()


class HardwareService:
    def __init__(self, data_dir=None, compiler=None, runtime=None, catalog=None, native=None, projects_root=None):
        if data_dir:
            self.data_dir = Path(data_dir).expanduser().resolve()
        elif os.getenv('WIREUP_DATA_DIR'):
            self.data_dir = (Path(os.environ['WIREUP_DATA_DIR']).expanduser() / 'hardware').resolve()
        else:
            self.data_dir = ROOT / 'backend/data/hardware'
        if projects_root:
            self.projects_root = Path(projects_root).expanduser().resolve()
        elif os.getenv('WIREUP_PROJECTS_DIR'):
            self.projects_root = Path(os.environ['WIREUP_PROJECTS_DIR']).expanduser().resolve()
        elif self.data_dir.resolve() == (ROOT / 'backend/data/hardware').resolve():
            self.projects_root = (Path.home() / 'wireup-projects').resolve()
        else:
            # Tests and embedded services with a private data dir also get a
            # private project tree instead of writing into the user's home.
            self.projects_root = (self.data_dir.parent / 'wireup-projects').resolve()
        self.compiler = compiler or ArduinoCompiler()
        self.runtime = runtime or RuntimeBridge()
        from backend.wireup.simulation.native_esp32 import NativeESP32
        self.native = native or NativeESP32()
        self.catalog = catalog or ComponentCatalog()
        self.lock = threading.RLock()
        self.compile_gate = asyncio.Semaphore(1)
        self.diagnostics_window = {}
        # Last observation snapshot per project; the diff_simulation_runs tool
        # compares a fresh snapshot against this baseline. Bounded to one entry
        # per active project.
        self._snapshot_history = {}

    def _project_root(self, project_id):
        return self.projects_root / identifier(project_id)

    def _project_files_dir(self, project_id):
        return self._project_root(project_id) / 'wireup-files'

    def _opencode_config(self, project):
        """OpenCode config for this project root.

        OpenCode starts in the project folder, so this is the config it reads.
        It overrides the global config's old wireup-myagent bridge and points
        the build agent at the live WireUp MCP server for this backend. The
        build agent coordinates parallel, scope-limited V2 subagents.
        """
        project_id = identifier(project['id'])
        root = self._project_root(project_id)
        timeouts = {'startup': 45000, 'catalog': 30000, 'execution': 600000}
        server = {
            'type': 'remote',
            'url': os.getenv('WIREUP_MCP_URL', '').strip() or 'http://127.0.0.1:8000/api/mcp/http',
            'oauth': False,
            'timeout': dict(timeouts),
        }
        if os.getenv('WIREUP_MCP_TOKEN', '').strip():
            server['headers'] = {'Authorization': 'Bearer {env:WIREUP_MCP_TOKEN}'}

        def rule(action, effect, resource='*'):
            return {'action': action, 'resource': resource, 'effect': effect}

        def mcp_rules(names, effect):
            return [rule(f'wireup_{name}', effect) for name in names]

        # Permission actions for MCP tools are `<server>_<tool>` in V2.
        canvas_mcp = (
            'status', 'read_project', 'read_firmware', 'search_components',
            'search_example_requirements', 'get_example_reference',
            'add_component', 'set_board', 'remove_component', 'modify_component',
            'connect_wire', 'remove_wire', 'wire_circuit', 'validate_circuit',
        )
        verify_mcp = (
            'status', 'read_project', 'read_firmware', 'validate_circuit',
            'analyze_preflight', 'generate_bom', 'compile_firmware',
            'read_compiler_errors', 'run_simulation', 'stop_simulation',
            'read_simulation_results', 'read_serial', 'probe_pin',
            'read_instruments', 'verify_behavior', 'run_testbench',
            'inspect_signal_anomalies', 'summarize_bus_traffic', 'diff_simulation_runs',
            'list_software_files', 'read_software_file', 'read_software_diagnostics',
            'analyze_software_contract', 'verify_fullstack',
        )
        # Code agents author files natively; they must not mutate circuit or
        # project state, compile, drive a runtime, or publish anything.
        code_denied_mcp = (
            'create_project', 'select_project', 'install_library', 'uninstall_library',
            'set_project_libraries', 'add_component', 'set_board', 'remove_component',
            'modify_component', 'connect_wire', 'remove_wire', 'wire_circuit',
            'generate_firmware', 'edit_firmware', 'compile_firmware',
            'run_simulation', 'stop_simulation', 'set_component_input', 'send_serial',
            'run_testbench', 'write_software_file', 'edit_software_file',
            'delete_software_file', 'run_software_command', 'manage_software_server',
            'request_software_endpoint', 'publish_hosted_app',
        )
        context = (
            f'WireUp project {project_id}. Project root: {root}. '
            f'All project files live under {root} in wireup-files, android-files and website-files.'
        )
        revision_rules = (
            'Revision is single-source-of-truth: refresh with wireup_status / wireup_read_project '
            'before every mutation or verification step, pass the fresh expected_revision, and never '
            'reuse a revision reported to another agent. On a revision conflict, re-read and retry '
            "instead of forcing an overwrite of another agent's change."
        )

        agents = {
            'build': {
                'mode': 'primary',
                'description': 'Coordinate the WireUp build: clarify the first step, delegate disjoint work in parallel, and own the final answer.',
                'permissions': [rule('subagent', 'allow')],
            },
            'canvas': {
                'mode': 'subagent',
                'description': 'Change the circuit/canvas with wireup_* circuit tools only. Never writes files.',
                'system': '\n'.join([
                    context,
                    'You are the canvas subagent. Use only wireup_* circuit/canvas tools to inspect and change the board, components and wires. Do not write, edit, patch or shell out to project files; another agent owns the code.',
                    revision_rules,
                    'Report the exact circuit changes and the resulting revision to the build agent.',
                ]),
                'permissions': [
                    rule('edit', 'deny'),
                    rule('shell', 'deny'),
                    rule('subagent', 'deny'),
                    rule('wireup_*', 'deny'),
                    *mcp_rules(canvas_mcp, 'allow'),
                ],
            },
            'code': {
                'mode': 'subagent',
                'description': 'Write native file edits only inside wireup-files, android-files and website-files. Never mutates the circuit.',
                'system': '\n'.join([
                    context,
                    'You are the code subagent. Write code with native write/edit/patch tools only inside wireup-files, android-files and website-files under the project root. Never mutate circuit, firmware-in-project, compilation or runtime state with a wireup_* tool; report file changes to the build agent.',
                    revision_rules,
                ]),
                'permissions': [
                    rule('edit', 'deny'),
                    rule('edit', 'allow', 'wireup-files/*'),
                    rule('edit', 'allow', 'android-files/*'),
                    rule('edit', 'allow', 'website-files/*'),
                    rule('shell', 'deny'),
                    rule('subagent', 'deny'),
                    *mcp_rules(code_denied_mcp, 'deny'),
                ],
            },
            'verify': {
                'mode': 'subagent',
                'description': 'Compile, simulate, read serial/preflight and report results. Never mutates project or circuit state.',
                'system': '\n'.join([
                    context,
                    'You are the verification subagent. Only compile, simulate, read serial/instruments and run preflight/verification tools. Do not edit files, change the circuit, or drive project mutations; report the observed output and revision to the build agent.',
                    revision_rules,
                ]),
                'permissions': [
                    rule('edit', 'deny'),
                    rule('shell', 'deny'),
                    rule('subagent', 'deny'),
                    rule('wireup_*', 'deny'),
                    *mcp_rules(verify_mcp, 'allow'),
                ],
            },
        }

        return {
            '$schema': 'https://opencode.ai/config.json',
            'default_agent': 'build',
            'instructions': [
                f'WireUp project {project_id}. Project root: {root}.',
                f'All files for this project live under {root} in wireup-files, android-files and website-files. Edit files only inside this root.',
                'Use wireup_* MCP tools from the WireUp MCP server for board, components, wiring, firmware, compilation, simulation, serial output and verification against the live WireUp backend.',
                'Do not use the old ../wireup checkout or the wireup-myagent MCP bridge. This project config is the only WireUp config to trust.',
                'Before doing any work, first talk with me and keep clarifying until you have completely understood the basic first step of my request. Do not implement anything until that step is clear. Then begin with only that first step.',
                'You are the build agent. Launch the canvas, code and verify subagents in parallel through the subagent/task tool when their scopes are independent: canvas owns circuit/canvas mutations, code owns file edits under the three project directories, verify owns compile/simulate/serial/preflight. Keep circuit mutations serialized through canvas; never let two agents mutate the same revision.',
                revision_rules,
                "When a subagent hands work back, carry its reported revision into the next step and re-read project state before building on it. Never assume a child saw a parent's uncommitted change.",
            ],
            'permissions': [
                rule('*', 'allow'),
                rule('subagent', 'allow', 'canvas'),
                rule('subagent', 'allow', 'code'),
                rule('subagent', 'allow', 'verify'),
            ],
            'agents': agents,
            'mcp': {'timeout': dict(timeouts), 'servers': {'wireup': server}},
        }

    def _ensure_opencode_config(self, project):
        root = self._project_root(identifier(project['id']))
        path = root / 'opencode.jsonc'
        content = json.dumps(self._opencode_config(project), indent=2, ensure_ascii=False) + '\n'
        if not path.is_file() or path.read_text(encoding='utf-8') != content:
            atomic_write_text(path, content)

    def _ensure_project_files(self, project):
        """Create the per-project folder tree without importing another project's files."""
        project_id = identifier(project['id'])
        root = self._project_root(project_id)
        for name in PROJECT_SUBDIRS:
            (root / name).mkdir(parents=True, exist_ok=True)
        self._ensure_opencode_config(project)
        files = root / 'wireup-files'
        filename = self._source_filename(project)
        path = files / filename
        marker = root / '.wireup-files-migrated'

        if not marker.exists():
            # Only migrate a folder explicitly named for this project, and only
            # when its firmware matches this project's own source. A stray
            # folder is never proof of ownership: importing one would seed every
            # new project with somebody else's hardcoded firmware.
            current_source = project.get('firmware', {}).get('source', '')
            candidates = (
                self.projects_root / re.sub(r'[^A-Za-z0-9_-]', '-', str(project.get('name') or '')),
                self.projects_root / project_id,
            )
            legacy = None
            if isinstance(current_source, str) and current_source:
                for candidate in candidates:
                    if not candidate.is_dir() or candidate == root or (candidate / 'wireup-files').is_dir():
                        continue
                    source_path = self._legacy_source(candidate, filename)
                    if source_path.is_file() and source_path.read_text(encoding='utf-8') == current_source:
                        legacy = candidate
                        break
            if legacy is not None:
                self._copy_legacy_files(legacy, files)
            atomic_write_text(marker, '1')

        source = project.get('firmware', {}).get('source', '')
        # A prompt-created project has no firmware yet. Leave the folders empty
        # so the agent writes the first file from the user's request.
        if isinstance(source, str) and source and not path.is_file():
            atomic_write_text(path, source)
        return path

    def _legacy_source(self, directory: Path, filename: str) -> Path:
        for candidate in (directory / 'firmware' / filename, directory / filename, directory / 'firmware' / 'sketch.ino'):
            if candidate.is_file():
                return candidate
        return directory / 'firmware' / filename

    def _copy_legacy_files(self, legacy: Path, files: Path):
        """Copy a legacy project folder into wireup-files, flattening firmware/."""
        for source_file in legacy.rglob('*'):
            if not source_file.is_file():
                continue
            relative = source_file.relative_to(legacy)
            if relative.parts[0] == 'firmware':
                relative = Path(*relative.parts[1:]) if len(relative.parts) > 1 else Path(source_file.name)
            destination = files / relative
            if destination.exists():
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, destination)

    def _source_filename(self, project):
        filename = str(project.get('firmware', {}).get('filename') or 'sketch.ino')
        filename = Path(filename).name
        return filename if re.fullmatch(r'[A-Za-z0-9_.-]+', filename) else 'sketch.ino'

    def _project_source_path(self, project):
        return self._ensure_project_files(project)

    def _sync_project_source(self, project):
        """Use the desktop file as the firmware source of truth."""
        path = self._project_source_path(project)
        if not path.is_file():
            # A new project has no firmware file yet; that is valid and must not
            # overwrite a source that was saved in the project record.
            return project
        source = path.read_text(encoding='utf-8')
        if source != project['firmware'].get('source', ''):
            project['firmware']['source'] = source
            project['firmware']['revision'] = int(project['firmware'].get('revision', 1)) + 1
            project['revision'] = int(project.get('revision', 1)) + 1
            project['updated_at'] = now()
            self._save(project)
        return project

    def _write_project_source(self, project, source):
        path = self._project_source_path(project)
        value = source if isinstance(source, str) else ''
        if not path.is_file() or path.read_text(encoding='utf-8') != value:
            atomic_write_text(path, value)

    def _project_file_path(self, project, relative, *, must_exist=False):
        """Resolve a validated project-file path and keep symlinks inside the project."""
        relative_path, relative_name = project_file_relative(relative)
        base = self._project_files_dir(project['id']).resolve()
        absolute = (base / relative_path).resolve()
        try:
            absolute.relative_to(base)
        except ValueError:
            fail(400, 'Project file path escapes its directory.')
        if must_exist and not absolute.is_file():
            fail(404, 'Project file not found.')
        return absolute, relative_name

    def list_project_files(self, project):
        base = self._project_files_dir(project['id']).resolve()
        if not base.is_dir():
            return []
        files = []
        for item in base.rglob('*'):
            if item.is_symlink() or not item.is_file():
                continue
            try:
                item.resolve().relative_to(base)
            except ValueError:
                continue
            relative = item.relative_to(base).as_posix()
            if project_file_relative(relative)[1] == relative:
                files.append(relative)
        return sorted(files)

    def read_project_file(self, project, relative):
        path, _ = self._project_file_path(project, relative, must_exist=True)
        try:
            if path.stat().st_size > PROJECT_FILE_MAX_BYTES:
                fail(400, 'Project file is too large to read.')
            return path.read_text(encoding='utf-8')
        except UnicodeDecodeError:
            fail(400, 'Project file is not UTF-8 text.')

    def write_project_file(self, project_id, relative, content, expected_revision=None, set_firmware=False):
        """Atomically save a project file and mirror firmware files in one update."""
        if not isinstance(content, str) or len(content.encode('utf-8')) > PROJECT_FILE_MAX_BYTES:
            fail(400, f'Project file must be under {PROJECT_FILE_MAX_BYTES} bytes.')
        with self.lock:
            project = self._sync_project_source(self._load(project_id))
            self._check_revision(project, {'expected_revision': expected_revision})
            path, relative_name = self._project_file_path(project, relative)
            is_firmware = bool(set_firmware) or relative_name == self._source_filename(project)
            if is_firmware:
                source_text(content)
            atomic_write_text(path, content)
            if is_firmware and (project['firmware'].get('filename') != relative_name
                                or project['firmware'].get('source') != content):
                project['firmware']['filename'] = relative_name
                project['firmware']['source'] = content
                project['firmware']['revision'] = int(project['firmware'].get('revision', 1)) + 1
                project['revision'] = int(project.get('revision', 1)) + 1
                project['updated_at'] = now()
                if project.get('compiler'):
                    project['compiler']['stale'] = True
                project['history'] = (project['history'] + [
                    {'revision': project['revision'], 'operation': 'edit_firmware', 'timestamp': project['updated_at']}
                ])[-200:]
                self._save(project)
            return public(project)

    def delete_project_file(self, project_id, relative, expected_revision=None):
        with self.lock:
            project = self._sync_project_source(self._load(project_id))
            self._check_revision(project, {'expected_revision': expected_revision})
            path, relative_name = self._project_file_path(project, relative, must_exist=True)
            if relative_name == self._source_filename(project):
                fail(409, 'The canonical firmware file cannot be deleted.')
            path.unlink()
            return public(project)

    def _path(self, project_id):
        return self.data_dir / f'{identifier(project_id)}.json'

    def _load(self, project_id):
        path = self._path(project_id)
        if not path.is_file():
            fail(404, 'Project not found.')
        loaded = json.loads(path.read_text(encoding='utf-8'))
        loaded.setdefault('libraries', [])
        return loaded

    def _save(self, project):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        destination = self._path(project['id'])
        temporary = destination.with_suffix(f'.{uuid.uuid4().hex}.tmp')
        try:
            temporary.write_text(json.dumps(project, ensure_ascii=False, allow_nan=False), encoding='utf-8')
            for attempt in range(4):
                try:
                    os.replace(temporary, destination)
                    break
                except PermissionError:
                    if os.name != 'nt' or attempt == 3:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        finally:
            temporary.unlink(missing_ok=True)

    def create_project(self, name='Untitled circuit', board='unselected'):
        if not isinstance(board, str):
            fail(400, 'Unsupported board. Select a board from the hardware catalog.')
        board = BOARD_ALIASES.get(board.removeprefix('wokwi-'), board.removeprefix('wokwi-'))
        if board != 'unselected' and board not in BOARD_CONFIG:
            fail(400, 'Unsupported board. Select a board from the hardware catalog.')
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            fail(400, 'Project name must contain 1 to 120 characters.')
        project = {'id': uuid.uuid4().hex, 'schema_version': 1, 'revision': 1, 'name': name.strip(),
                   'board': board, 'components': [] if board == 'unselected' else [{'id': 'board', 'type': board, 'x': 120, 'y': 100,
                                                   'rotation': 0, 'properties': {}}], 'wires': [], 'libraries': [],
                   'firmware': {'filename': 'main.py' if board.startswith('raspberry-pi-') else 'sketch.ino', 'source': '' if board == 'unselected' or board.startswith('raspberry-pi-') else DEFAULT_BOARD_SOURCES.get(board, DEFAULT_SOURCE), 'revision': 1},
                   'history': [], '_undo': [], 'compiler': None, '_artifacts': {},
                   'runtime_token': secrets.token_urlsafe(32), 'created_at': now(), 'updated_at': now()}
        with self.lock:
            self._ensure_project_files(project)
            self._save(project)
        return public(project)

    def get_project(self, project_id):
        with self.lock:
            return public(self._sync_project_source(self._load(project_id)))

    def list_projects(self):
        with self.lock:
            projects = []
            if self.data_dir.is_dir():
                for path in sorted(self.data_dir.glob('*.json')):
                    project = self._load(path.stem)
                    projects.append({key: project[key] for key in ('id', 'name', 'board', 'revision', 'created_at', 'updated_at')})
            return {'projects': projects}

    def delete_project(self, project_id):
        with self.lock:
            project = self._load(project_id)
            if self.native.active(project_id):
                fail(409, 'Stop the native ESP32 runtime before deleting this project.')
            if project_id in self.runtime.sessions:
                fail(409, 'This project is open in a hardware workspace. Close its workspace before deleting it.')
            self._path(project_id).unlink()
            shutil.rmtree(self._project_root(project_id), ignore_errors=True)
            return {'deleted': project['id']}

    def record_browser_diagnostics(self, project_id, payload):
        """Log a browser's runtime diagnostics and return how many lines were accepted.

        The simulator runs in the page, so a halt or a refused start is invisible to this
        server. Bounding and rate limiting keeps a misbehaving or hostile client from
        turning the log into a write amplifier. Nothing is persisted.
        """
        summary = payload.summary if isinstance(payload.summary, dict) else {}
        events = payload.events if isinstance(payload.events, list) else []
        if len(events) > DIAGNOSTICS_MAX_EVENTS:
            fail(400, f'At most {DIAGNOSTICS_MAX_EVENTS} diagnostic events are accepted per request.')
        with self.lock:
            now = time.monotonic()
            window = self.diagnostics_window.setdefault(project_id, [])
            while window and now - window[0] > DIAGNOSTICS_WINDOW_SECONDS:
                window.pop(0)
            if len(window) >= DIAGNOSTICS_MAX_REQUESTS:
                fail(429, 'Too many diagnostics reports for this project.')
            window.append(now)
        logger = get_logger('wireup.browser')
        def sanitize(value, limit):
            return re.sub(r'[^A-Za-z0-9_.:-]', '_', str(value))[:limit]
        safe_summary = ' '.join(f'{sanitize(key, 40)}={sanitize(value, 80)}'
                                for key, value in list(summary.items())[:12])
        logger.info('browser diagnostics for %s: %s', project_id, safe_summary or 'no summary')
        accepted = 0
        for event in events[:DIAGNOSTICS_MAX_EVENTS]:
            if not isinstance(event, dict):
                continue
            level = str(event.get('level', 'info'))[:8]
            code = sanitize(event.get('code', 'unknown'), 40)
            at = event.get('at')
            detail = str(event.get('detail', ''))[:300].replace('\n', ' ')
            if level == 'error':
                logger.error('browser %s +%sms %s %s', project_id, at, code, detail)
            elif level == 'warn':
                logger.warning('browser %s +%sms %s %s', project_id, at, code, detail)
            else:
                logger.info('browser %s +%sms %s %s', project_id, at, code, detail)
            accepted += 1
        return {'accepted': accepted}

    def authorize_runtime(self, project, token):
        if not isinstance(token, str) or not hmac.compare_digest(project['runtime_token'], token):
            fail(403, 'A matching project runtime token is required.')

    def _check_revision(self, project, args):
        revision = args.get('expected_revision')
        if revision is not None and (type(revision) is not int or revision != project['revision']):
            fail(409, f'Project revision conflict; current revision is {project["revision"]}.')

    def _properties(self, kind, supplied, existing=None):
        if not isinstance(supplied, dict) or len(json.dumps(supplied, allow_nan=False)) > 16000:
            fail(400, 'Component properties must be a bounded JSON object.')
        entry = self.catalog.components[kind]
        if entry.get('spice_model'):
            return validate_spice_properties(entry, supplied, existing)
        descriptors = {item['name']: item for item in entry.get('properties', [])}
        for key, value in supplied.items():
            descriptor = descriptors.get(key)
            if descriptor is None:
                fail(400, f'Unknown property {key} for {kind}.')
            typ = descriptor.get('type')
            if typ == 'number':
                numeric(value)
                if value < descriptor.get('min', -1000000) or value > descriptor.get('max', 1000000):
                    fail(400, f'Property {key} is outside its allowed range.')
            elif typ == 'boolean' and type(value) is not bool:
                fail(400, f'Property {key} must be boolean.')
            elif typ in ('string', 'color', 'select') and not isinstance(value, str):
                fail(400, f'Property {key} must be a string.')
            if descriptor.get('options') and value not in descriptor['options']:
                fail(400, f'Invalid option for {key}.')
        return copy.deepcopy(supplied)

    def _component(self, project, component_id):
        identifier(component_id)
        for item in project['components']:
            if item['id'] == component_id:
                return item
        fail(404, 'Component not found.')

    def _endpoint(self, project, endpoint):
        if not isinstance(endpoint, dict) or set(endpoint) != {'component', 'pin'}:
            fail(400, 'Wire endpoint must contain component and pin.')
        component = self._component(project, endpoint['component'])
        pin = endpoint['pin']
        if not isinstance(pin, str):
            fail(400, 'Pin names must be strings.')
        pin = PIN_ALIASES.get(component['type'], {}).get(pin, pin)
        available = self.catalog.components[component['type']]['pins']
        if component['type'] in BOARD_CONFIG and pin not in available:
            candidates = []
            digital = re.fullmatch(r'D(\d+)', pin)
            if digital:
                candidates.append(digital.group(1))
            elif pin.isdecimal():
                candidates.append('D' + pin)
            if pin == 'GND':
                candidates.append('GND.1')
            if pin == '3V3':
                candidates.append('3.3V')
            elif pin == '3.3V':
                candidates.append('3V3')
            pin = next((candidate for candidate in candidates if candidate in available), pin)
        if pin not in available:
            fail(400, 'Unknown component pin or unavailable pin layout.')
        return {'component': endpoint['component'], 'pin': pin}

    def _mutate(self, project_id, name, args):
        with self.lock:
            project = self._sync_project_source(self._load(project_id))
            self._check_revision(project, args)
            snapshot = {
                key: copy.deepcopy(project.get(key, [] if key == 'libraries' else None))
                for key in ('name', 'board', 'components', 'wires', 'firmware', 'libraries')
            }
            if name == 'set_board':
                # Change the board in place. Wires whose board pin exists on the
                # new layout are kept; the rest are reported in dropped_wires
                # instead of silently vanishing. Never create a new project for
                # a board change: that loses the runtime attachment and history.
                kind = args.get('board')
                if isinstance(kind, str):
                    kind = BOARD_ALIASES.get(kind.removeprefix('wokwi-'), kind.removeprefix('wokwi-'))
                if kind not in BOARD_CONFIG:
                    fail(400, 'Unknown board. Choose one from the hardware catalog.')
                previous = project['board']
                if kind == previous:
                    fail(409, 'This project already uses that board.')
                available = set(self.catalog.components.get(kind, {}).get('pins', []))
                dropped, kept = [], []
                for wire in project['wires']:
                    missing = [end['pin'] for end in (wire['from'], wire['to'])
                               if end['component'] == 'board' and end['pin'] not in available]
                    if missing:
                        dropped.append({'id': wire['id'], 'pins': missing})
                    else:
                        kept.append(wire)
                project['wires'] = kept
                placement = {key: numeric(args[key]) for key in ('x', 'y', 'rotation') if key in args}
                board = next((part for part in project['components'] if part['id'] == 'board'), None)
                if board is None:
                    board = {'id': 'board', 'type': kind, 'x': 120, 'y': 100,
                             'rotation': 0, 'properties': {}}
                    project['components'].append(board)
                board.update(type=kind, properties={}, **placement)
                project['board'] = kind
                if (not project['firmware']['source']
                        or project['firmware']['source'] == DEFAULT_BOARD_SOURCES.get(previous, DEFAULT_SOURCE)):
                    project['firmware']['source'] = (
                        '' if kind.startswith('raspberry-pi-') else DEFAULT_BOARD_SOURCES.get(kind, DEFAULT_SOURCE)
                    )
                    project['firmware']['filename'] = 'main.py' if kind.startswith('raspberry-pi-') else 'sketch.ino'
                    project['firmware']['revision'] += 1
                project['_undo'] = (project['_undo'] + [snapshot])[-50:]
                project['revision'] += 1
                if project['compiler']:
                    project['compiler']['stale'] = True
                project['updated_at'] = now()
                project['history'] = (project['history'] + [
                    {'revision': project['revision'], 'operation': 'replace_board', 'timestamp': project['updated_at']}
                ])[-200:]
                # The filename may have changed; seed the new canonical file before
                # saving so the next disk sync cannot overwrite the sketch with empty text.
                self._write_project_source(project, project['firmware']['source'])
                self._save(project)
                return {**public(project), 'dropped_wires': dropped}
            if name == 'add_component':
                kind = args.get('type')
                if isinstance(kind, str):
                    kind = BOARD_ALIASES.get(kind.removeprefix('wokwi-'), kind.removeprefix('wokwi-'))
                if not isinstance(kind, str) or kind not in self.catalog.components:
                    fail(400, 'Unknown component type.')
                if self.catalog.components[kind].get('category') == 'boards' or kind in BOARD_CONFIG:
                    if kind not in BOARD_CONFIG:
                        fail(400, 'This board is not available for placement. Select a board from the hardware catalog.')
                    board = next((part for part in project['components'] if part['id'] == 'board'), None)
                    if board is None:
                        board = {'id': 'board', 'type': kind, 'x': numeric(args.get('x', 120)), 'y': numeric(args.get('y', 100)), 'rotation': numeric(args.get('rotation', 0)), 'properties': {}}
                        project['components'].append(board)
                    if kind == project['board']:
                        fail(409, 'This microcontroller is already placed in the project.')
                    if any(wire['from']['component'] == 'board' or wire['to']['component'] == 'board' for wire in project['wires']):
                        fail(409, 'Remove wires attached to the current board before replacing the microcontroller.')
                    if not project['firmware']['source'] or project['firmware']['source'] == DEFAULT_BOARD_SOURCES.get(project['board'], DEFAULT_SOURCE):
                        project['firmware']['source'] = '' if kind.startswith('raspberry-pi-') else DEFAULT_BOARD_SOURCES.get(kind, DEFAULT_SOURCE)
                        project['firmware']['filename'] = 'main.py' if kind.startswith('raspberry-pi-') else 'sketch.ino'
                    placement = {key: numeric(args[key]) for key in ('x', 'y', 'rotation') if key in args}
                    board.update(type=kind, properties={}, **placement)
                    project['board'] = kind
                    project['firmware']['revision'] += 1
                    project['_undo'] = (project['_undo'] + [snapshot])[-50:]
                    project['revision'] += 1
                    if project['compiler']:
                        project['compiler']['stale'] = True
                    project['updated_at'] = now()
                    project['history'] = (project['history'] + [{'revision': project['revision'], 'operation': 'replace_board', 'timestamp': project['updated_at']}])[-200:]
                    self._write_project_source(project, project['firmware']['source'])
                    self._save(project)
                    return public(project)
                if len(project['components']) >= 200:
                    fail(400, 'Project component limit reached.')
                component_id = identifier(args.get('id', uuid.uuid4().hex))
                if any(item['id'] == component_id for item in project['components']):
                    fail(409, 'Component identifier already exists.')
                properties = copy.deepcopy(self.catalog.components[kind].get('defaultValues', {}))
                properties.update(self._properties(kind, args.get('properties', {})))
                placement_index = max(0, len(project['components']) - 1)
                project['components'].append({'id': component_id, 'type': kind, 'x': numeric(args.get('x', 380 + (placement_index % 3) * 180)),
                                               'y': numeric(args.get('y', 100 + (placement_index // 3) * 140)), 'rotation': numeric(args.get('rotation', 0)),
                                               'properties': properties})
            elif name in ('remove_component', 'modify_component'):
                component = self._component(project, args.get('id'))
                if name == 'remove_component':
                    if component['id'] == 'board':
                        fail(400, 'The project board cannot be removed.')
                    project['components'].remove(component)
                    project['wires'] = [wire for wire in project['wires'] if all(wire[end]['component'] != component['id'] for end in ('from', 'to'))]
                else:
                    for key in ('x', 'y', 'rotation'):
                        if key in args:
                            component[key] = numeric(args[key])
                    if 'properties' in args:
                        component['properties'].update(self._properties(component['type'], args['properties'], component['properties']))
            elif name == 'connect_wire':
                if len(project['wires']) >= 500:
                    fail(400, 'Project wire limit reached.')
                start, end = self._endpoint(project, args.get('from')), self._endpoint(project, args.get('to'))
                if start == end:
                    fail(400, 'A wire must connect two distinct pins.')
                if any((wire['from'] == start and wire['to'] == end) or (wire['from'] == end and wire['to'] == start) for wire in project['wires']):
                    fail(409, 'This wire connection already exists.')
                wire_id = identifier(args.get('id', uuid.uuid4().hex))
                if any(wire['id'] == wire_id for wire in project['wires']):
                    fail(409, 'Wire identifier already exists.')
                color = args.get('color', '#22c55e')
                if not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}|[a-zA-Z]{1,20}', color):
                    fail(400, 'Invalid wire color.')
                project['wires'].append({'id': wire_id, 'from': start, 'to': end, 'color': color})
            elif name == 'remove_wire':
                wire_id = identifier(args.get('id'))
                wire = next((item for item in project['wires'] if item['id'] == wire_id), None)
                if wire is None:
                    fail(404, 'Wire not found.')
                project['wires'].remove(wire)
            elif name in ('generate_firmware', 'edit_firmware'):
                source = args.get('source')
                if source is None and name == 'edit_firmware':
                    old, new = args.get('old'), args.get('new')
                    current = project['firmware']['source']
                    if not isinstance(old, str) or not old or not isinstance(new, str) or current.count(old) != 1:
                        fail(400, 'Firmware edit must match exactly one nonempty source segment.')
                    source = current.replace(old, new, 1)
                project['firmware']['source'] = source_text(source)
                project['firmware']['revision'] += 1
            elif name == 'set_libraries':
                from backend.wireup.firmware.arduino_libraries import normalize_manifest_list
                try:
                    project['libraries'] = normalize_manifest_list(args.get('libraries', []))
                except ValueError as error:
                    fail(400, str(error))
            elif name == 'undo':
                if not project['_undo']:
                    fail(409, 'There is no mutation to undo.')
                restored = project['_undo'].pop()
                source_revision = project['firmware']['revision']
                changed_source = (restored['firmware']['source'] != project['firmware']['source'] or restored['firmware']['filename'] != project['firmware']['filename'] or restored['board'] != project['board'])
                project.update(restored)
                project['firmware']['revision'] = source_revision + int(changed_source)
            else:
                fail(400, 'Unknown mutation.')
            if name != 'undo':
                project['_undo'] = (project['_undo'] + [snapshot])[-50:]
            project['revision'] += 1
            if project['compiler']:
                project['compiler']['stale'] = True
            project['updated_at'] = now()
            project['history'] = (project['history'] + [{'revision': project['revision'], 'operation': name,
                                                       'timestamp': project['updated_at']}])[-200:]
            if (project['firmware'].get('source') != snapshot['firmware'].get('source')
                    or project['firmware'].get('filename') != snapshot['firmware'].get('filename')):
                self._write_project_source(project, project['firmware']['source'])
            self._save(project)
            return public(project)

    def get_artifact(self, project_id, artifact_id):
        identifier(artifact_id)
        with self.lock:
            artifact = self._load(project_id)['_artifacts'].get(artifact_id)
            if artifact is None:
                fail(404, 'Artifact not found.')
            return copy.deepcopy(artifact)

    async def _observe(self, project, name, args, runtime_token):
        """Read the browser runtime without changing the project."""
        import backend.wireup.hardware.observation as observation
        self.authorize_runtime(project, runtime_token)
        board = BOARD_CONFIG.get(project['board'])
        if not board or board['simulation'] != 'browser':
            fail(503, (board or {}).get('unavailable_reason')
                 or 'This target has no browser runtime to observe; report the limitation instead of claiming measurements.')
        pin = args.get('pin') if name == 'probe_pin' else None
        cursor = args.get('cursor') if name == 'read_serial' else None
        cursor = cursor if type(cursor) is int and cursor >= 0 else 0
        wait = args.get('wait_ms') if name == 'read_serial' else None
        wait = wait if type(wait) is int and 0 <= wait <= 5000 else 0
        deadline = time.monotonic() + wait / 1000

        async def snapshot():
            return await self.runtime.command(project['id'], 'read_simulation_results',
                                              {'pin': pin, 'sample_limit': observation.MAX_SAMPLES})

        async def observed():
            acknowledged = await snapshot()
            results = acknowledged.get('result') if isinstance(acknowledged, dict) else None
            if not isinstance(results, dict):
                fail(502, 'The browser runtime returned no observation snapshot.')
            return results

        results = await observed()
        while name == 'read_serial' and not observation.read_serial(results, cursor)['new_chars']:
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.25)
            results = await observed()
        if name == 'read_serial':
            payload = observation.read_serial(results, cursor)
        elif name == 'probe_pin':
            payload = observation.probe_pin(results, args.get('pin'))
        elif name == 'read_instruments':
            payload = observation.read_instruments(results)
        elif name == 'inspect_signal_anomalies':
            payload = observation.inspect_signal_anomalies(results)
        elif name == 'summarize_bus_traffic':
            payload = observation.summarize_bus_traffic(results, args.get('signals'))
        elif name == 'diff_simulation_runs':
            payload = observation.diff_simulation_runs(self._snapshot_history.get(project['id']), results)
        else:
            payload = observation.verify_behavior(results, args.get('assertions'))
        # Keep the freshest snapshot as the diff baseline for the next
        # diff_simulation_runs call (replaces any older baseline).
        self._snapshot_history[project['id']] = results
        return payload

    async def command(self, project_id, name, args=None, runtime_token=None, user_id=None):
        args = {} if args is None else args
        if not isinstance(args, dict):
            fail(400, 'Command args must be an object.')
        try:
            encoded = json.dumps(args, allow_nan=False)
        except (ValueError, TypeError):
            fail(400, 'Command args must contain finite JSON values.')
        if len(encoded) > 200000:
            fail(400, 'Command arguments are too large.')
        if name not in TOOLS and name not in (
            'undo', 'wire_circuit', 'validate_circuit', 'set_libraries',
            'set_component_input', 'send_serial', 'run_testbench',
        ):
            fail(400, 'Unknown hardware command.')
        project = self.get_project(project_id)
        if name == 'wire_circuit':
            from backend.wireup.hardware.circuit_wiring import wire_circuit
            return await wire_circuit(self, project_id, args)
        if name == 'validate_circuit':
            from backend.wireup.hardware.circuit_wiring import validate_circuit
            return await validate_circuit(self, project_id)
        if name == 'set_component_input':
            from backend.wireup.hardware.testbench import stimulate_component
            return await stimulate_component(self, project, args, runtime_token)
        if name == 'send_serial':
            from backend.wireup.hardware.testbench import send_serial_input
            return await send_serial_input(self, project, args, runtime_token)
        if name == 'run_testbench':
            from backend.wireup.hardware.testbench import run_testbench
            return await run_testbench(self, project, args, runtime_token)
        if name == 'read_project':
            return project
        if name == 'search_components':
            return self.catalog.search(args.get('query', ''), args.get('limit', 50))
        if name == 'read_firmware':
            return project['firmware']
        if name == 'calculator':
            return calculator(args.get('expression'))
        if name == 'read_compiler_errors':
            return project['compiler'] or {'status': 'not_compiled', 'errors': []}
        if name in OBSERVATIONS:
            return await self._observe(project, name, args, runtime_token)
        if name == 'compile_firmware':
            # Work on the real project, never the public() copy: _sync_project_source
            # may save, and stripping _undo/_artifacts here would corrupt the mirror.
            with self.lock:
                project = self._sync_project_source(self._load(project_id))
                board_config = BOARD_CONFIG.get(project['board'])
                rejection = (None if board_config is None else
                             board_config['unavailable_reason'] if not board_config['compile'] else '')
                if board_config is None:
                    rejection = 'Select a board before compiling firmware.'
                if rejection:
                    project['compiler'] = {
                        'status': 'error', 'stdout': '', 'stderr': rejection,
                        'errors': [rejection], 'source': project['firmware'].get('source', ''),
                        'source_revision': project['firmware'].get('revision', 1),
                        'project_revision': project.get('revision', 1), 'board': project['board'],
                        'artifact': None, 'compiled_at': now(),
                    }
                    self._save(project)
                    fail(400, rejection)
                requested_path = args.get('source_path')
                if requested_path is None:
                    source_path = self._project_source_path(project)
                    source = source_text(source_path.read_text(encoding='utf-8')) if source_path.is_file() else ''
                else:
                    path, relative_name = self._project_file_path(project, requested_path, must_exist=True)
                    try:
                        source = source_text(path.read_text(encoding='utf-8'))
                    except UnicodeDecodeError:
                        fail(400, 'The compile source must be UTF-8 text.')
                    if relative_name != self._source_filename(project):
                        project['firmware']['filename'] = relative_name
                        project['firmware']['source'] = source
                        project['firmware']['revision'] = int(project['firmware'].get('revision', 1)) + 1
                        project['revision'] = int(project.get('revision', 1)) + 1
                        project['updated_at'] = now()
                        self._save(project)
            self._check_revision(project, args)
            config_values = {}
            try:
                config_values = validate_config_values(source, args.get('config_values'))
            except ValueError as error:
                fail(400, str(error))
            compilation_error = None
            compile_project = copy.deepcopy(project)
            compile_project['firmware']['source'] = source
            compile_project['_project_files_dir'] = str(self._project_files_dir(project['id']))
            try:
                try:
                    await asyncio.wait_for(self.compile_gate.acquire(), 10)
                except TimeoutError:
                    fail(503, 'Compiler is busy. Retry shortly.')
                try:
                    result = await self.compiler.compile(compile_project, config_values)
                finally:
                    self.compile_gate.release()
            except HTTPException as error:
                if error.status_code == 503 and 'busy' in str(error.detail).lower():
                    raise
                compilation_error = error
                result = {'status': 'error', 'stdout': '', 'stderr': str(error.detail),
                          'errors': [str(error.detail)], 'source': source,
                          'source_revision': project['firmware']['revision'],
                          'project_revision': project['revision'], 'board': project['board'],
                          'artifact': None, 'compiled_at': now()}
            with self.lock:
                latest = self._load(project_id)
                result['stale'] = latest['revision'] != project['revision'] or latest['firmware']['revision'] != project['firmware']['revision']
                if result.get('artifact'):
                    artifact = result['artifact']
                    artifact['source'] = source
                    artifact['url'] = f'/api/hardware/project/{project_id}/artifacts/{artifact["id"]}'
                    latest['_artifacts'][artifact['id']] = copy.deepcopy(artifact)
                    # Retain a bounded set of original-revision artifacts.
                    latest['_artifacts'] = dict(list(latest['_artifacts'].items())[-10:])
                latest['compiler'] = result
                if result.get('auto_installed_libraries'):
                    from backend.wireup.firmware.arduino_libraries import merge_library_manifests
                    latest['libraries'] = merge_library_manifests(
                        latest.get('libraries', []),
                        result['auto_installed_libraries'],
                    )
                result['libraries'] = list(latest.get('libraries', []))
                self._save(latest)
            compiler_log = get_logger('wireup.compiler')
            if result.get('artifact'):
                artifact_size = result['artifact'].get('size_bytes') or len(result['artifact'].get('hex') or result['artifact'].get('bin') or '')
                compiler_log.info('compiled %s for %s: %s-byte %s artifact, source r%s', project['board'], project_id,
                                  artifact_size, result['artifact'].get('format'), project['firmware']['revision'])
            else:
                compiler_log.warning('compile failed for %s on %s: %s', project_id, project['board'],
                                     '; '.join(str(item) for item in (result.get('errors') or []))[:500] or result.get('status'))
            if compilation_error:
                raise compilation_error
            return copy.deepcopy(result)
        if name in ('run_simulation', 'stop_simulation', 'read_simulation_results'):
            self.authorize_runtime(project, runtime_token)
            board = BOARD_CONFIG.get(project['board'])
            try:
                from backend.wireup.simulation.native_esp32 import qemu_executable as _native_qemu_executable
                _native_qemu_executable()
                _has_native_esp32_qemu = True
            except Exception:
                _has_native_esp32_qemu = False
            if args.get('runtime') == 'qemu-native' or (
                not bool(os.getenv('REMOTE_SIMULATION_URL'))
                and _has_native_esp32_qemu
                and project['board'] in ('esp32-devkit-v1', 'esp32-devkit-c-v4')
                and project_id not in getattr(self.runtime, 'sessions', {})
            ):
                from backend.wireup.simulation.native_esp32 import RunRequest, StopRequest
                revision_args = {'runtime_token': runtime_token, 'expected_revision': args.get('expected_revision', project['revision']),
                                 'source_revision': args.get('source_revision', project['firmware']['revision'])}
                if type(revision_args['expected_revision']) is not int:
                    fail(409, 'Project revision conflict. Reload the current project.')
                self._check_revision(project, revision_args)
                if type(revision_args['source_revision']) is not int or revision_args['source_revision'] != project['firmware']['revision']:
                    fail(409, 'Firmware revision conflict. Reload the current project.')
                for key in ('artifact_id', 'run_id'):
                    if args.get(key) is not None:
                        identifier(args[key])
                if name == 'run_simulation':
                    result = await self.native.run(self, project_id, RunRequest(**revision_args, artifact_id=args.get('artifact_id')))
                elif name == 'stop_simulation':
                    result = await self.native.stop(self, project_id, StopRequest(**revision_args, run_id=args.get('run_id')))
                else:
                    result = await self.native.results(self, project_id, runtime_token,
                                                       revision_args['expected_revision'], revision_args['source_revision'],
                                                       run_id=args.get('run_id'))
                return {'status': 'acknowledged', 'command': name, 'result': result}
            # The board configuration is the single source of truth for where a board
            # simulates. Routing by a separate hard-coded list put ESP32-S3/C3 on the
            # remote QEMU service while the browser waited for its own WASM emulator,
            # so Run/Stop/results silently did nothing. Only boards whose configured
            # simulation is 'remote' may use the QEMU service.
            remote = bool(os.getenv('REMOTE_SIMULATION_URL')) and bool(board) and board['simulation'] == 'remote'
            native_quemu = (
                not remote and _has_native_esp32_qemu
                and project['board'] in ('esp32-devkit-v1', 'esp32-devkit-c-v4')
                and project_id not in getattr(self.runtime, 'sessions', {})
                and bool(board) and board['simulation'] == 'remote'
            )
            native_adapter = project['board'] in ('esp32-devkit-v1', 'esp32-devkit-c-v4') and project_id in getattr(self.runtime, 'sessions', {})
            if not board or (board['simulation'] not in ('browser', 'remote') and not remote and not native_quemu and not native_adapter):
                fail(503, board['unavailable_reason'] if board else 'This board has no configured runtime.')
            runtime_args = {}
            if name == 'run_simulation':
                if project['board'] == 'pi-pico-w' and re.search(r'\b(?:WiFi|Bluetooth|cyw43|LED_BUILTIN)\b', project['firmware']['source'], re.I):
                    fail(503, 'Pico W browser simulation supports external GPIO and UART0 only. This firmware uses the unimplemented CYW43 radio or onboard LED; use external GPIO firmware or real hardware.')
                compiled = project['compiler']
                artifact_id = args.get('artifact_id')
                if artifact_id:
                    artifact = self.get_artifact(project_id, artifact_id)
                elif compiled and compiled.get('artifact'):
                    artifact = compiled['artifact']
                else:
                    get_logger('wireup.runtime').warning(
                        'run_simulation refused for %s: no compiled artifact (board=%s); compile_firmware first',
                        project_id, project['board'])
                    fail(409, 'Compile firmware successfully before running the browser simulator.')
                if artifact['source_revision'] != project['firmware']['revision']:
                    get_logger('wireup.runtime').warning(
                        'run_simulation refused for %s: artifact r%s is stale against firmware r%s',
                        project_id, artifact['source_revision'], project['firmware']['revision'])
                    fail(409, 'Compiled artifact is stale. Recompile the current project.')
                if artifact['board'] != project['board'] or artifact['format'] != BOARD_CONFIG[project['board']]['format']:
                    fail(409, 'Compiled artifact does not match the project board.')
                runtime_project = copy.deepcopy(project)
                runtime_project.pop('runtime_token', None)
                runtime_args = {'project': runtime_project, 'artifact': artifact}
            if remote:
                from backend.wireup.simulation.remote_projects import remote_projects
                get_logger('wireup.runtime').info('runtime %s for %s routed to remote-qemu (board=%s)', name, project_id, project['board'])
                if user_id:
                    return await remote_projects.command(
                        project, name, runtime_args.get('artifact'), user_id=user_id,
                    )
                return await remote_projects.command(project, name, runtime_args.get('artifact'))
            get_logger('wireup.runtime').info('runtime %s for %s routed to the browser runtime (board=%s)', name, project_id, project['board'])
            return await self.runtime.command(project_id, name, runtime_args)
        return self._mutate(project_id, name, args)
    
    # ========================================================================
    # MULTI-TENANT METHODS - Database-backed with JSON fallback
    # ========================================================================
    
    async def _load_from_db(self, project_id: str, user_id: str | None = None) -> dict | None:
        """Load project from PostgreSQL with optional user filtering."""
        try:
            from sqlalchemy import select

            from backend.wireup.core.database import AsyncSessionLocal
            from backend.wireup.core.db_models import Project as DBProject
            from backend.wireup.core.logging_config import get_logger
            
            logger = get_logger('wireup.db')
            
            async with AsyncSessionLocal() as db:
                query = select(DBProject).where(DBProject.id == project_id)
                if user_id is not None:
                    query = query.where(DBProject.user_id == user_id)
                
                result = await db.execute(query)
                db_project = result.scalar_one_or_none()
                
                if db_project is None:
                    return None
                
                # Reconstruct full project dict
                project = {
                    'id': db_project.id,
                    'name': db_project.name,
                    'board': db_project.board,
                    'revision': db_project.revision,
                    'runtime_token': db_project.runtime_token,
                    'created_at': db_project.created_at.isoformat(),
                    'updated_at': db_project.updated_at.isoformat(),
                    'schema_version': 1,
                    '_user_id': str(db_project.user_id),  # Store for access control
                    **db_project.data
                }
                project.setdefault('libraries', [])
                
                logger.debug(f"Loaded project {project_id} from database")
                return project
        except Exception as e:
            from backend.wireup.core.logging_config import get_logger
            logger = get_logger('wireup.db')
            logger.warning(f"DB load failed for {project_id}: {e}")
            return None
    
    async def _save_to_db(self, project: dict, user_id: str) -> bool:
        """Save project to PostgreSQL."""
        try:
            from sqlalchemy import select

            from backend.wireup.core.database import AsyncSessionLocal
            from backend.wireup.core.db_models import Project as DBProject
            from backend.wireup.core.logging_config import get_logger
            
            logger = get_logger('wireup.db')
            
            async with AsyncSessionLocal() as db:
                # Extract database fields
                data = {
                    'components': project.get('components', []),
                    'wires': project.get('wires', []),
                    'firmware': project.get('firmware', {}),
                    'libraries': project.get('libraries', []),
                    'software': project.get('software'),
                    'history': project.get('history', []),
                    '_undo': project.get('_undo', []),
                    'compiler': project.get('compiler'),
                    '_artifacts': project.get('_artifacts', {}),
                }
                
                result = await db.execute(select(DBProject).where(DBProject.id == project['id']))
                existing = result.scalar_one_or_none()
                
                if existing:
                    # Never let a caller supplied user_id reassign or overwrite a
                    # different tenant's database row.
                    if str(existing.user_id) != str(uuid.UUID(user_id)):
                        logger.warning('Refused cross-tenant project write for %s', project['id'])
                        return False
                    existing.name = project['name']
                    existing.board = project['board']
                    existing.revision = project['revision']
                    existing.data = data
                    existing.runtime_token = project.get('runtime_token')
                    existing.updated_at = datetime.now(timezone.utc)
                else:
                    db_project = DBProject(
                        id=project['id'],
                        user_id=uuid.UUID(user_id),
                        name=project['name'],
                        board=project['board'],
                        revision=project['revision'],
                        data=data,
                        runtime_token=project.get('runtime_token'),
                        created_at=datetime.now(timezone.utc),
                        updated_at=datetime.now(timezone.utc)
                    )
                    db.add(db_project)
                
                await db.commit()
                logger.info(f"Saved project {project['id']} to database")
                return True
        except Exception as e:
            from backend.wireup.core.logging_config import get_logger
            logger = get_logger('wireup.db')
            logger.error(f"DB save failed for {project['id']}: {e}")
            return False
    
    async def create_project_multitenant(self, name='Untitled circuit', board='unselected', user_id=None):
        """Create project with multi-tenant support."""
        # Use original validation logic
        if not isinstance(board, str):
            fail(400, 'Unsupported board. Select a board from the hardware catalog.')
        board = BOARD_ALIASES.get(board.removeprefix('wokwi-'), board.removeprefix('wokwi-'))
        if board != 'unselected' and board not in BOARD_CONFIG:
            fail(400, 'Unsupported board. Select a board from the hardware catalog.')
        if not isinstance(name, str) or not name.strip() or len(name) > 120:
            fail(400, 'Project name must contain 1 to 120 characters.')
        
        project = {
            'id': uuid.uuid4().hex, 'schema_version': 1, 'revision': 1, 'name': name.strip(),
            'board': board,
            'components': [] if board == 'unselected' else [{'id': 'board', 'type': board, 'x': 120, 'y': 100, 'rotation': 0, 'properties': {}}],
            'wires': [],
            'libraries': [],
            'firmware': {
                'filename': 'main.py' if board.startswith('raspberry-pi-') else 'sketch.ino',
                'source': '' if board == 'unselected' or board.startswith('raspberry-pi-') else DEFAULT_BOARD_SOURCES.get(board, DEFAULT_SOURCE),
                'revision': 1
            },
            'history': [], '_undo': [], 'compiler': None, '_artifacts': {},
            'runtime_token': secrets.token_urlsafe(32),
            'created_at': now(), 'updated_at': now(),
            '_user_id': user_id
        }
        
        # Postgres is authoritative for tenant-owned projects. Never leave a
        # JSON-only "created" project behind when the durable write fails.
        if user_id and not await self._save_to_db(project, user_id):
            fail(503, 'Project could not be saved to persistent storage.')
        with self.lock:
            self._ensure_project_files(project)
            self._save(project)

        return public(project)
    
    async def restore_project_from_db(self, project_id: str, user_id: str | None = None) -> dict | None:
        """Recreate the JSON copy of a database-owned project.

        Hosted disks are ephemeral: the JSON file survives neither a restart, a
        redeploy nor a spin-down, while the Postgres row still keeps the project.
        Commands and the runtime socket read that JSON copy, so without this restore
        a project that is still visible in the UI could never be simulated again.
        """
        project = await self._load_from_db(project_id, user_id)
        if project is None:
            return None
        try:
            with self.lock:
                self._ensure_project_files(project)
                self._save(project)
        except Exception as error:
            from backend.wireup.core.logging_config import get_logger
            get_logger('wireup.db').warning(f'Could not restore the JSON copy of {project_id}: {error}')
        return project

    async def get_project_multitenant(self, project_id, user_id):
        """Get project with access control."""
        with self.lock:
            # Try DB first
            project = await self._load_from_db(project_id, user_id)

            if project is None:
                # A legacy JSON mirror is migratable only when it carries an
                # explicit matching owner. Ownerless mirrors are not a tenant.
                try:
                    project = self._load(project_id)
                    if (user_id and str(project.get('_user_id') or '') != str(user_id)
                            and os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production'):
                        fail(404, "Project not found or you don't have permission to access it")
                    if user_id and not await self._save_to_db(project, user_id):
                        fail(503, 'Project could not be migrated to persistent storage.')
                except HTTPException:
                    raise
                except Exception:
                    fail(404, "Project not found or you don't have permission to access it")
            elif user_id:
                # Commands write the JSON mirror; the database is only a copy. If the copy
                # is behind (drift from an older build, or a write that failed), the mirror
                # is the newer truth: serve it and repair the row instead of handing back a
                # stale project.
                mirror = None
                try:
                    mirror = self._load(project_id)
                except HTTPException:
                    mirror = None
                if mirror is not None and mirror.get('revision', 0) > project.get('revision', 0):
                    owner = mirror.get('_user_id')
                    if owner is None or owner == user_id:
                        mirror = self._sync_project_source(mirror)
                        await self._save_to_db(mirror, user_id)
                        return public(mirror)

            project = self._sync_project_source(project)
            if user_id:
                await self._save_to_db(project, user_id)
            return public(project)
    
    async def list_projects_multitenant(self, user_id: str, is_admin: bool = False):
        """List projects with user isolation."""
        try:
            from sqlalchemy import select

            from backend.wireup.core.database import AsyncSessionLocal
            from backend.wireup.core.db_models import Project as DBProject
            from backend.wireup.core.db_models import User
            
            async with AsyncSessionLocal() as db:
                if is_admin:
                    result = await db.execute(
                        select(DBProject, User.email)
                        .join(User, DBProject.user_id == User.id)
                        .order_by(DBProject.updated_at.desc())
                    )
                    rows = result.all()
                    projects = [
                        {
                            'id': p.id, 'name': p.name, 'board': p.board, 'revision': p.revision,
                            'created_at': p.created_at.isoformat(), 'updated_at': p.updated_at.isoformat(),
                            'owner_email': email
                        }
                        for p, email in rows
                    ]
                else:
                    result = await db.execute(
                        select(DBProject)
                        .where(DBProject.user_id == user_id)
                        .order_by(DBProject.updated_at.desc())
                    )
                    projects = [
                        {
                            'id': p.id, 'name': p.name, 'board': p.board, 'revision': p.revision,
                            'created_at': p.created_at.isoformat(), 'updated_at': p.updated_at.isoformat()
                        }
                        for p in result.scalars().all()
                    ]
                
                return {'projects': projects}
        except Exception as e:
            from backend.wireup.core.logging_config import get_logger
            logger = get_logger('wireup.db')
            logger.error(f"Failed to list projects: {e}")
            # Database outages must not turn a tenant-filtered listing into a
            # global JSON listing. list_projects() returns public summaries, so
            # ownership has to be read from the full mirror before filtering.
            fallback = []
            for item in self.list_projects().get('projects', []):
                try:
                    mirror = self._load(item['id'])
                except (HTTPException, KeyError):
                    continue
                if is_admin or str(mirror.get('_user_id') or '') == str(user_id):
                    fallback.append(item)
            return {'projects': fallback}
    
    async def delete_project_multitenant(self, project_id, user_id):
        """Delete project with access control."""
        with self.lock:
            # Verify ownership
            project = await self._load_from_db(project_id, user_id)
            if project is None:
                fail(403, "Project not found or you don't have permission to delete it")
            
            # Check runtime state
            if self.native.active(project_id):
                fail(409, 'Stop the native ESP32 runtime before deleting this project.')
            if project_id in self.runtime.sessions:
                fail(409, 'This project is open in a hardware workspace. Close its workspace before deleting it.')
            from backend.wireup.simulation.remote_projects import remote_projects
            if any(
                key == project_id or (isinstance(key, tuple) and key[-1] == project_id)
                for key in remote_projects.sessions
            ):
                fail(409, 'Stop the remote simulation before deleting this project.')
            
            # Remove the durable row before touching local files. If that write
            # fails, keep the mirror and folder so the project still exists.
            db_deleted = False
            try:
                from sqlalchemy import select

                from backend.wireup.core.database import AsyncSessionLocal
                from backend.wireup.core.db_models import Project as DBProject

                async with AsyncSessionLocal() as db:
                    result = await db.execute(
                        select(DBProject).where(DBProject.id == project_id, DBProject.user_id == user_id)
                    )
                    db_project = result.scalar_one_or_none()
                    if db_project:
                        await db.delete(db_project)
                        await db.commit()
                        db_deleted = True
            except Exception as error:
                get_logger('wireup.db').error(f'Failed to delete project {project_id} from database: {error}')
            if not db_deleted:
                fail(503, 'Project could not be deleted from persistent storage.')

            self._path(project_id).unlink(missing_ok=True)
            shutil.rmtree(self._project_root(project_id), ignore_errors=True)
            return {'deleted': project_id}
    
    async def command_multitenant(self, project_id, name, args=None, runtime_token=None, user_id=None):
        """Execute command with access control."""
        # Load project with user filtering
        project = await self._load_from_db(project_id, user_id)
        if project is None:
            # JSON fallback is permitted only for an explicitly owned legacy
            # mirror; missing owner metadata never means "all users".
            try:
                project = self._load(project_id)
                if (os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production'
                        and (not user_id or str(project.get('_user_id') or '') != str(user_id))):
                    fail(404, "Project not found or you don't have permission to access it")
            except HTTPException:
                raise
            except Exception:
                fail(404, "Project not found or you don't have permission to access it")
        
        if not self._path(project_id).is_file():
            # Database-owned project whose ephemeral JSON mirror was wiped.
            await self.restore_project_from_db(project_id, user_id)

        # Execute command using original logic
        before = persisted_state(project)
        result = await self.command(project_id, name, args, runtime_token, user_id=user_id)

        # Persist whenever the command changed anything that lives in the row, instead of
        # keying on project['revision']. Compiling is not a mutation: it writes
        # project['compiler'] and the JSON mirror but does not bump the revision, so a
        # revision-based rule dropped every compile result on the floor. Postgres then kept
        # the pre-compile row, the 2 s project poll served it back, the client's
        # "artifact is current" test never passed, and the Run button stayed disabled with
        # "Compile the current firmware for this board before running" no matter how many
        # times the user compiled. Read-only commands still change nothing and still write
        # nothing, and 'undo' is covered without a hard-coded list of mutating names.
        if user_id:
            try:
                updated_project = self._load(project_id)
            except HTTPException:
                updated_project = None
            if updated_project is not None and persisted_state(updated_project) != before:
                await self._save_to_db(updated_project, user_id)

        return result


class CreateProject(BaseModel):
    name: str = Field(default='Untitled circuit', min_length=1, max_length=120)
    board: str = 'unselected'


class HardwareCommand(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    args: dict = Field(default_factory=dict)
    runtime_token: str | None = Field(default=None, max_length=200)


class FirmwareConfigInstructionsRequest(BaseModel):
    field_id: str = Field(min_length=1, max_length=80, pattern=r'^[a-z0-9_-]+$')


class ProjectFileWrite(BaseModel):
    content: str = Field(max_length=PROJECT_FILE_MAX_BYTES)
    expected_revision: int | None = None
    set_firmware: bool = False


class BrowserDiagnostics(BaseModel):
    """A browser's own account of a runtime session.

    The simulator runs in the page, so its failures (close codes, halts, refused starts)
    never reached the server log. This carries them in, bounded and rate limited.
    """
    runtime_token: str = Field(max_length=200)
    summary: dict = Field(default_factory=dict)
    events: list = Field(default_factory=list)


def local_connection(connection):
    security = connection.scope.get('wireup.security', {})
    if security.get('production'):
        trusted = not security.get('origin_present') or security.get('trusted_origin')
        # The browser runtime socket cannot send an Authorization header, so the
        # ingress marked it for query-string runtime-token authentication. The route
        # still verifies that token (authorize_runtime) before accepting.
        if security.get('runtime_socket'):
            return bool(trusted)
        return bool(security.get('authentication_required') and security.get('authenticated') and trusted)
    def loopback(host):
        if host in ('localhost', 'testclient', 'testserver'):
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False
    if connection.client is None or not loopback(connection.client.host):
        return False
    try:
        host = urlsplit('http://' + connection.headers.get('host', '')).hostname
        origin = connection.headers.get('origin')
        if not host or not loopback(host):
            return False
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme not in ('http', 'https') or not loopback(parsed.hostname):
                return False
    except ValueError:
        return False
    return True


def create_router(hardware_service):
    # Import multi-tenant auth dependencies
    from backend.wireup.accounts.hardware_auth import get_current_user_optional
    
    async def local_or_jwt_auth(connection: HTTPConnection, response: Response):
        """Allow hardware API access for local connections OR JWT-authenticated users."""
        if getattr(connection, 'method', None) == 'OPTIONS' or connection.scope.get('method') == 'OPTIONS':
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Referrer-Policy'] = 'no-referrer'
            return
        from fastapi.security import HTTPBearer
        from sqlalchemy import select

        from backend.wireup.core.database import get_db
        from backend.wireup.core.db_models import User
        
        security = connection.scope.get('wireup.security', {})
        is_production = security.get('production', False)
        authenticated_user = None
        
        # In production, try JWT authentication
        if is_production:
            security_scheme = HTTPBearer(auto_error=False)
            try:
                creds = await security_scheme(connection)
                if creds:
                    from backend.wireup.core.auth import decode_access_token
                    
                    # Decode and validate JWT token
                    payload = decode_access_token(creds.credentials)
                    user_id = payload.get("sub")
                    
                    if user_id:
                        # Get database session and fetch user
                        async for db in get_db():
                            result = await db.execute(select(User).where(User.id == user_id))
                            user = result.scalar_one_or_none()
                            if user and user.is_active:
                                authenticated_user = user
                            break
            except Exception:
                pass  # JWT auth failed, will check local connection
            
            # If JWT auth succeeded, allow access
            if authenticated_user is not None:
                response.headers['Cache-Control'] = 'no-store'
                response.headers['Referrer-Policy'] = 'no-referrer'
                return
        
        # Otherwise require local connection
        if not local_connection(connection):
            if connection.scope['type'] == 'websocket':
                await connection.close(code=4403)
            fail(403, 'Hardware API requires authentication or local-only access.')
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
    
    api = APIRouter(prefix='/api/hardware', tags=['hardware'], dependencies=[Depends(local_or_jwt_auth)])

    async def _project_for_firmware_config(project_id, user_id):
        if user_id:
            return await hardware_service.get_project_multitenant(project_id, user_id)
        try:
            return hardware_service.get_project(project_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            restored = await hardware_service.restore_project_from_db(project_id)
            if restored is None:
                raise
            return restored

    async def _project_file_access(project_id, user_id):
        """Authorize a project-file request without depending on the public copy."""
        return await _project_for_firmware_config(project_id, user_id)

    @api.get('/project/{project_id}/files')
    async def list_project_files(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        project = await _project_file_access(project_id, user_id)
        return {'project': project_id, 'files': hardware_service.list_project_files(project)}

    @api.get('/project/{project_id}/files/{file_path:path}')
    async def read_project_file(
        project_id: str,
        file_path: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        project = await _project_file_access(project_id, user_id)
        return PlainTextResponse(
            hardware_service.read_project_file(project, file_path),
            headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'},
        )

    @api.put('/project/{project_id}/files/{file_path:path}')
    async def write_project_file(
        project_id: str,
        file_path: str,
        payload: ProjectFileWrite,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _project_file_access(project_id, user_id)
        updated = await asyncio.to_thread(
            hardware_service.write_project_file,
            project_id, file_path, payload.content, payload.expected_revision, payload.set_firmware,
        )
        return {'ok': True, 'bytes': len(payload.content.encode('utf-8')), 'project': updated}

    @api.delete('/project/{project_id}/files/{file_path:path}')
    async def delete_project_file(
        project_id: str,
        file_path: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _project_file_access(project_id, user_id)
        updated = await asyncio.to_thread(hardware_service.delete_project_file, project_id, file_path)
        return {'ok': True, 'project': updated}

    # ---- Interactive PTY shell (normal bash terminal) ----
    @api.post('/project/{project_id}/terminal')
    async def create_terminal(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        await _project_file_access(project_id, user_id)
        from backend.wireup.hardware.terminal_pty import create_session
        cwd = str(hardware_service._project_root(project_id))
        import os
        os.makedirs(cwd, exist_ok=True)
        session = await asyncio.to_thread(create_session, cwd)
        return {'session': session.id, 'cwd': cwd}

    @api.get('/project/{project_id}/terminal/{session_id}/output')
    async def terminal_output(
        project_id: str,
        session_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        from backend.wireup.hardware.terminal_pty import get_session
        session = get_session(session_id)
        if session is None:
            raise HTTPException(404, 'Terminal session not found.')
        data = await asyncio.to_thread(session.read)
        import base64
        return {'data': base64.b64encode(data).decode('ascii')}

    @api.post('/project/{project_id}/terminal/{session_id}/input')
    async def terminal_input(
        project_id: str,
        session_id: str,
        payload: dict,
        current_user=Depends(get_current_user_optional),
    ):
        from backend.wireup.hardware.terminal_pty import get_session
        session = get_session(session_id)
        if session is None:
            raise HTTPException(404, 'Terminal session not found.')
        raw = payload.get('data', '')
        import base64
        try:
            decoded = base64.b64decode(raw)
        except Exception:
            decoded = (raw or '').encode()
        await asyncio.to_thread(session.write, decoded)
        return {'ok': True}

    @api.post('/project/{project_id}/terminal/{session_id}/resize')
    async def terminal_resize(
        project_id: str,
        session_id: str,
        payload: dict,
        current_user=Depends(get_current_user_optional),
    ):
        from backend.wireup.hardware.terminal_pty import get_session
        session = get_session(session_id)
        if session is None:
            raise HTTPException(404, 'Terminal session not found.')
        rows = max(1, min(200, int(payload.get('rows', 24))))
        cols = max(20, min(400, int(payload.get('cols', 80))))
        await asyncio.to_thread(session.resize, rows, cols)
        return {'ok': True}

    @api.delete('/project/{project_id}/terminal/{session_id}')
    async def terminal_close(
        project_id: str,
        session_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        from backend.wireup.hardware.terminal_pty import drop_session
        dropped = await asyncio.to_thread(drop_session, session_id)
        return {'ok': dropped}

    @api.post('/projects')
    async def create_project(
        payload: CreateProject,
        current_user = Depends(get_current_user_optional)
    ):
        user_id = str(current_user.id) if current_user else None
        return await hardware_service.create_project_multitenant(payload.name, payload.board, user_id)

    @api.get('/projects')
    async def list_projects(current_user = Depends(get_current_user_optional)):
        if current_user is None:
            return await asyncio.to_thread(hardware_service.list_projects)
        is_admin = is_primary_admin(current_user)
        return await hardware_service.list_projects_multitenant(str(current_user.id), is_admin)

    @api.get('/projects/{project_id}')
    async def get_project(
        project_id: str,
        current_user = Depends(get_current_user_optional)
    ):
        if current_user is None:
            return hardware_service.get_project(project_id)
        return await hardware_service.get_project_multitenant(project_id, str(current_user.id))

    @api.delete('/projects/{project_id}')
    async def delete_project(
        project_id: str,
        current_user = Depends(get_current_user_optional)
    ):
        if current_user is None:
            if await hardware_service._load_from_db(project_id) is not None:
                fail(409, 'Sign in to delete this database-owned project.')
            return hardware_service.delete_project(project_id)
        return await hardware_service.delete_project_multitenant(project_id, str(current_user.id))

    @api.get('/catalog')
    async def catalog(q: str = '', limit: int = 50):
        return hardware_service.catalog.search(q, limit)

    @api.post('/project/{project_id}/command')
    async def command(
        project_id: str,
        payload: HardwareCommand,
        current_user = Depends(get_current_user_optional)
    ):
        # One line per command, so the server log can answer "was Run even sent?" without
        # anyone having to read a browser console. Commands are user-driven, not polled.
        command_log = get_logger('wireup.command')
        command_log.info('command %s for %s', payload.name, project_id)
        try:
            if current_user is None:
                return await hardware_service.command(
                    project_id, payload.name, payload.args, payload.runtime_token,
                )
            return await hardware_service.command_multitenant(
                project_id, payload.name, payload.args, payload.runtime_token, str(current_user.id)
            )
        except HTTPException as error:
            command_log.warning('command %s refused for %s: %s %s', payload.name, project_id,
                                error.status_code, str(error.detail)[:200])
            raise

    @api.get('/project/{project_id}/artifacts/{artifact_id}')
    async def artifact(
        project_id: str,
        artifact_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        user_id = str(current_user.id) if current_user else None
        if user_id:
            await hardware_service.get_project_multitenant(project_id, user_id)
        try:
            result = hardware_service.get_artifact(project_id, artifact_id)
        except HTTPException as error:
            if error.status_code != 404:
                raise
            await hardware_service.restore_project_from_db(project_id, user_id)
            result = hardware_service.get_artifact(project_id, artifact_id)
        headers = {'Content-Disposition': f'attachment; filename="sketch.ino.{result["format"]}"',
                   'X-Source-Revision': str(result['source_revision']),
                   'X-Project-Revision': str(result['project_revision']),
                   'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'}
        if result['format'] == 'bin':
            return Response(base64.b64decode(result['bin'], validate=True), media_type='application/octet-stream', headers=headers)
        return PlainTextResponse(result['hex'], headers=headers)

    @api.post('/project/{project_id}/firmware-config/scan')
    async def firmware_config_scan(
        project_id: str,
        current_user=Depends(get_current_user_optional),
    ):
        """List user-specific literals in the canonical firmware source."""
        user_id = str(current_user.id) if current_user else None
        project = await _project_for_firmware_config(project_id, user_id)
        fields = [field.to_dict() for field in scan_firmware_config(source_text(project['firmware']['source']))]
        return {'fields': fields, 'count': len(fields)}

    @api.post('/project/{project_id}/firmware-config/instructions')
    async def firmware_config_instructions(
        project_id: str,
        payload: FirmwareConfigInstructionsRequest,
        current_user=Depends(get_current_user_optional),
    ):
        """Return AI-written, non-secret guidance from the local OpenCode server."""
        user_id = str(current_user.id) if current_user else None
        project = await _project_for_firmware_config(project_id, user_id)
        source = source_text(project['firmware']['source'])
        field = next((item for item in scan_firmware_config(source) if item.id == payload.field_id), None)
        if field is None:
            fail(404, 'That firmware config field is no longer in the sketch.')
        result = await generate_instructions(field.to_dict(), project['board'])
        return {'field_id': field.id, **result}

    @api.post('/project/{project_id}/diagnostics')
    async def diagnostics(
        project_id: str,
        payload: BrowserDiagnostics,
        current_user=Depends(get_current_user_optional),
    ):
        """Accept an authorized browser runtime's bounded event log."""
        user_id = str(current_user.id) if current_user else None
        project = None
        if user_id:
            project = await hardware_service.get_project_multitenant(project_id, user_id)
        else:
            try:
                project = hardware_service.get_project(project_id)
            except HTTPException as error:
                if error.status_code != 404:
                    raise
                project = await hardware_service.restore_project_from_db(project_id)
        if project is None:
            raise HTTPException(404, 'Project not found on this service.')
        hardware_service.authorize_runtime(project, payload.runtime_token)
        return hardware_service.record_browser_diagnostics(project_id, payload)

    @api.websocket('/project/{project_id}/runtime')
    async def runtime(websocket: WebSocket, project_id: str):
        try:
            try:
                project = hardware_service.get_project(project_id)
            except HTTPException as missing:
                if missing.status_code != 404:
                    raise
                # The JSON copy is gone (ephemeral disk after a restart or redeploy).
                # Postgres may still own the project, so restore it before giving up:
                # otherwise the workspace can never reattach its runtime.
                project = await hardware_service.restore_project_from_db(project_id)
                if project is None:
                    raise
            hardware_service.authorize_runtime(project, websocket.query_params.get('token'))
        except HTTPException as error:
            # 4403 = token/authorization rejected, 4404 = this backend instance no
            # longer has the project (ephemeral disks are wiped on restart/redeploy).
            if error.status_code == 403:
                await websocket.close(code=4403, reason='Runtime authorization failed')
            else:
                await websocket.close(code=4404, reason='Project not found on this service')
            return
        await websocket.accept()
        await hardware_service.runtime.attach(project_id, websocket)
        try:
            await websocket.send_json({'type': 'runtime_connected', 'project_id': project_id})
            while True:
                raw = await websocket.receive_text()
                if len(raw) > 256000:
                    await websocket.close(code=4400)
                    break
                try:
                    message = json.loads(raw)
                except ValueError:
                    await websocket.close(code=4400)
                    break
                # Application-level heartbeat: the browser pings so a free-plan host
                # sees traffic and so a silently killed socket is detected quickly.
                if isinstance(message, dict) and message.get('type') == 'ping':
                    await websocket.send_json({'type': 'pong'})
                    continue
                hardware_service.runtime.acknowledge(project_id, message)
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            hardware_service.runtime.detach(project_id, websocket)

    from backend.wireup.hardware.board_flash import create_router as create_flash_router
    api.include_router(create_flash_router(hardware_service, prefix=''))
    from backend.wireup.simulation.native_esp32 import create_router as create_native_router
    api.include_router(create_native_router(hardware_service))
    return api


service = HardwareService()
router = create_router(service)
