import asyncio

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.hardware.preflight import analyze_preflight, generate_bom_report


def run(coro):
    return asyncio.run(coro)


def test_clean_led_resistor_circuit_passes_preflight_and_exports_bom(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('Clean Blink', 'arduino-uno')
    run(service.command(project['id'], 'add_component', {'type': 'led', 'id': 'led1', 'properties': {'color': 'green'}}))
    run(service.command(project['id'], 'add_component', {'type': 'resistor', 'id': 'r1', 'properties': {'value': '220'}}))
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': '13'}, 'to': {'component': 'r1', 'pin': '1'}},
        {'from': {'component': 'r1', 'pin': '2'}, 'to': {'component': 'led1', 'pin': 'A'}},
        {'from': {'component': 'led1', 'pin': 'C'}, 'to': {'component': 'board', 'pin': 'GND'}},
    ]}))['project']

    report = analyze_preflight(wired, service.catalog)
    assert report['verdict'] == 'pass'
    assert report['summary']['errors'] == 0
    assert report['summary']['warnings'] == 0

    bom = generate_bom_report(wired, service.catalog)
    assert len(bom['items']) == 3
    assert bom['total_parts'] == 3
    designators = [d for row in bom['items'] for d in row['designators']]
    assert 'MCU1' in designators
    assert 'D1' in designators
    assert 'R1' in designators
    assert '# Clean Blink — Bill of Materials & Bench Guide' in bom['markdown']
    assert 'Designators,Part,Type,Value / Variant,Quantity' in bom['csv']


def test_unprotected_led_flags_error(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('Bare LED', 'arduino-uno')
    run(service.command(project['id'], 'add_component', {'type': 'led', 'id': 'led1'}))
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': '13'}, 'to': {'component': 'led1', 'pin': 'A'}},
        {'from': {'component': 'led1', 'pin': 'C'}, 'to': {'component': 'board', 'pin': 'GND'}},
    ]}))['project']

    report = analyze_preflight(wired, service.catalog)
    codes = {f['code'] for f in report['findings']}
    assert 'LED_NO_RESISTOR' in codes
    assert report['verdict'] == 'fail'


def test_logic_level_5v_into_pico_gpio_flags_error(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('Pico 5V Hazard', 'raspberry-pi-pico')
    run(service.command(project['id'], 'add_component', {'type': 'hc-sr04', 'id': 'ult1'}))
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': 'VBUS'}, 'to': {'component': 'ult1', 'pin': 'VCC'}},
        {'from': {'component': 'board', 'pin': 'GND.1'}, 'to': {'component': 'ult1', 'pin': 'GND'}},
        {'from': {'component': 'board', 'pin': 'GP2'}, 'to': {'component': 'ult1', 'pin': 'TRIG'}},
        {'from': {'component': 'board', 'pin': 'GP3'}, 'to': {'component': 'ult1', 'pin': 'ECHO'}},
    ]}))['project']

    report = analyze_preflight(wired, service.catalog)
    codes = {f['code'] for f in report['findings']}
    assert 'LOGIC_LEVEL_HAZARD' in codes
    assert report['verdict'] == 'fail'


def test_gpio_powering_servo_and_duplicate_i2c_addresses_flag_errors(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('Servo & I2C Hazard', 'arduino-uno')
    run(service.command(project['id'], 'add_component', {'type': 'servo', 'id': 'srv1'}))
    run(service.command(project['id'], 'add_component', {'type': 'ssd1306-i2c-4pin', 'id': 'oled1'}))
    run(service.command(project['id'], 'add_component', {'type': 'ssd1306-i2c-4pin', 'id': 'oled2'}))
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': '8'}, 'to': {'component': 'srv1', 'pin': 'V+'}},
        {'from': {'component': 'board', 'pin': '9'}, 'to': {'component': 'srv1', 'pin': 'PWM'}},
        {'from': {'component': 'board', 'pin': 'GND.1'}, 'to': {'component': 'srv1', 'pin': 'GND'}},
        {'from': {'component': 'board', 'pin': '5V'}, 'to': {'component': 'oled1', 'pin': 'VCC'}},
        {'from': {'component': 'board', 'pin': '5V'}, 'to': {'component': 'oled2', 'pin': 'VCC'}},
        {'from': {'component': 'board', 'pin': 'GND.2'}, 'to': {'component': 'oled1', 'pin': 'GND'}},
        {'from': {'component': 'board', 'pin': 'GND.2'}, 'to': {'component': 'oled2', 'pin': 'GND'}},
        {'from': {'component': 'board', 'pin': 'A4'}, 'to': {'component': 'oled1', 'pin': 'SDA'}},
        {'from': {'component': 'board', 'pin': 'A4'}, 'to': {'component': 'oled2', 'pin': 'SDA'}},
        {'from': {'component': 'board', 'pin': 'A5'}, 'to': {'component': 'oled1', 'pin': 'SCL'}},
        {'from': {'component': 'board', 'pin': 'A5'}, 'to': {'component': 'oled2', 'pin': 'SCL'}},
    ]}))['project']

    report = analyze_preflight(wired, service.catalog)
    codes = {f['code'] for f in report['findings']}
    assert 'GPIO_OVERCURRENT' in codes
    assert 'I2C_ADDRESS_CONFLICT' in codes
    assert report['verdict'] == 'fail'


def test_rail_budget_flags_regulator_overload(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('NeoPixel Overload', 'arduino-uno')
    run(service.command(project['id'], 'add_component', {
        'type': 'neopixel-matrix',
        'id': 'mat1',
    }))
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': '5V'}, 'to': {'component': 'mat1', 'pin': 'VCC'}},
        {'from': {'component': 'board', 'pin': 'GND.1'}, 'to': {'component': 'mat1', 'pin': 'GND'}},
        {'from': {'component': 'board', 'pin': '6'}, 'to': {'component': 'mat1', 'pin': 'DIN'}},
    ]}))['project']

    report = analyze_preflight(wired, service.catalog)
    codes = {f['code'] for f in report['findings']}
    assert 'RAIL_OVERLOAD_5V' in codes
    rail_5v = next(r for r in report['rails'] if r['rail'] == '5V')
    assert rail_5v['peak_ma'] > 500
    assert rail_5v['status'] == 'overload'


def test_spi_ssd1306_panels_do_not_flag_i2c_address_conflict(tmp_path):
    service = HardwareService(tmp_path)
    project = service.create_project('SPI Quad OLED', 'arduino-mega')
    batch = []
    for index, (cs, dc) in enumerate(((40, 41), (42, 43), (44, 45), (46, 47))):
        oid = f'oled{index}'
        run(service.command(project['id'], 'add_component', {
            'type': 'ssd1306', 'id': oid, 'properties': {'protocol': 'spi', 'i2cAddress': '0x3c'},
        }))
        batch.extend([
            {'from': {'component': 'board', 'pin': '51'}, 'to': {'component': oid, 'pin': 'DATA'}},
            {'from': {'component': 'board', 'pin': '52'}, 'to': {'component': oid, 'pin': 'CLK'}},
            {'from': {'component': 'board', 'pin': str(cs)}, 'to': {'component': oid, 'pin': 'CS'}},
            {'from': {'component': 'board', 'pin': str(dc)}, 'to': {'component': oid, 'pin': 'DC'}},
            {'from': {'component': 'board', 'pin': '5V'}, 'to': {'component': oid, 'pin': 'VIN'}},
            {'from': {'component': 'board', 'pin': 'GND.1'}, 'to': {'component': oid, 'pin': 'GND'}},
        ])
    wired = run(service.command(project['id'], 'wire_circuit', {'batch': batch}))['project']

    report = analyze_preflight(wired, service.catalog)
    codes = {f['code'] for f in report['findings']}
    assert 'I2C_ADDRESS_CONFLICT' not in codes


def test_http_preflight_and_bom_endpoints():
    with TestClient(create_app()) as client:
        created = client.post('/api/hardware/projects', json={'name': 'HTTP DRC Test', 'board': 'arduino-uno'}).json()
        pid = created['id']

        pf = client.get(f'/api/hardware/projects/{pid}/preflight')
        assert pf.status_code == 200
        assert pf.json()['board'] == 'arduino-uno'
        assert pf.json()['verdict'] == 'pass'

        bom = client.get(f'/api/hardware/projects/{pid}/bom')
        assert bom.status_code == 200
        assert bom.json()['total_parts'] == 1

        csv_resp = client.get(f'/api/hardware/projects/{pid}/bom?format=csv')
        assert csv_resp.status_code == 200
        assert 'text/csv' in csv_resp.headers['content-type']
        assert 'Arduino Uno' in csv_resp.text
