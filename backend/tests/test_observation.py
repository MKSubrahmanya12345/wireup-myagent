"""Measurement tests for evidence tools; no browser or model is involved."""

import backend.wireup.hardware.observation as observation

SNAPSHOT = {
    'running': True, 'engine': 'Velxio AVRSimulator / avr8js', 'simulated_ms': 3000.0,
    'cycles': 48000, 'artifact_id': 'artifact-1', 'serial': 'boot\nready\n',
    'pins': {'D13': {'level': True, 'drive': '1'}, 'A0': {'level': None, 'drive': 'z'}},
    'samples': [
        {'pin': 'D13', 'level': True, 'time_ms': 0.0},
        {'pin': 'D13', 'level': False, 'time_ms': 500.0},
        {'pin': 'D13', 'level': True, 'time_ms': 1000.0},
        {'pin': 'D13', 'level': False, 'time_ms': 1500.0},
        {'pin': 'D13', 'level': True, 'time_ms': 2000.0},
    ],
    'peripherals': {'lcd-1': {'status': 'ready', 'columns': 16}},
    'support_warnings': ['lcd-1: model limited'],
    'dropped_samples': 0,
}


def test_read_serial_returns_only_new_text_and_advances_cursor():
    first = observation.read_serial(SNAPSHOT, 0)
    assert first['text'] == 'boot\nready\n'
    assert first['new_chars'] == 11 and first['cursor'] == 11
    assert first['restarted'] is False and first['status'] == 'ok'
    assert observation.read_serial(SNAPSHOT, first['cursor'])['new_chars'] == 0
    assert 'No new console output' in observation.read_serial(SNAPSHOT, first['cursor'])['note']


def test_read_serial_reports_restart_clipping_and_empty_console():
    assert observation.read_serial(SNAPSHOT, 99)['restarted'] is True
    assert observation.read_serial(SNAPSHOT, 99)['text'] == 'boot\nready\n'
    long = {**SNAPSHOT, 'serial': 'x' * (observation.SERIAL_CHARS + 10)}
    clipped = observation.read_serial(long, 0)
    assert clipped['clipped'] is True and len(clipped['text']) == observation.SERIAL_CHARS
    assert clipped['cursor'] == len(long['serial'])
    empty = observation.read_serial({**SNAPSHOT, 'serial': ''}, 0)
    assert empty['text'] == '' and 'written nothing to Serial' in empty['note']


def test_probe_pin_measures_period_frequency_and_duty_from_real_edges():
    payload = observation.probe_pin(SNAPSHOT, 'D13')
    assert payload['pin'] == 'D13' and payload['level'] is True and payload['drive'] == '1'
    assert payload['edges'] == 5
    assert payload['period_ms'] == 1000.0 and payload['frequency_hz'] == 1.0
    assert payload['duty_cycle'] == 0.5 and payload['window_ms'] == 2000.0
    assert payload['recent_edges'][-1] == {'at_ms': 2000.0, 'level': 'high'}


def test_probe_pin_resolves_aliases_and_reports_unknown_state_honestly():
    assert observation.probe_pin(SNAPSHOT, '13')['pin'] == 'D13'
    unknown = observation.probe_pin(SNAPSHOT, 'D9')
    assert unknown['status'] == 'error' and 'D13' in unknown['error']
    floating = observation.probe_pin(SNAPSHOT, 'A0')
    assert floating['edges'] == 0 and floating['level'] is None
    assert 'unknown, not low' in floating['note']


def test_read_instruments_lists_only_channels_the_firmware_drives():
    payload = observation.read_instruments(SNAPSHOT)
    assert payload['driven_pins'] == {'D13': {'level': True, 'drive': '1'}}
    assert payload['undriven_channels'] == 1
    assert payload['peripherals'] == {'lcd-1': {'status': 'ready', 'columns': 16}}
    assert payload['warnings'] == ['lcd-1: model limited']
    assert 'no analog current' in payload['scope']


def test_verify_behavior_accepts_measured_values_within_tolerance():
    payload = observation.verify_behavior(SNAPSHOT, [
        {'kind': 'pin_frequency', 'pin': 'D13', 'frequency_hz': 1.0},
        {'kind': 'pin_toggles', 'pin': 'D13'},
        {'kind': 'pin_level', 'pin': 'D13', 'level': 'high'},
        {'kind': 'serial_contains', 'expect': 'ready'},
        {'kind': 'serial_matches', 'expect': r'^boot\n'},
    ])
    assert payload['verified'] is True and payload['passed'] == payload['total'] == 5
    assert all(item['ok'] for item in payload['assertions'])


def test_verify_behavior_rejects_out_of_tolerance_behavior_with_measured_detail():
    payload = observation.verify_behavior(SNAPSHOT, [
        {'kind': 'pin_frequency', 'pin': 'D13', 'frequency_hz': 2.0},
        {'kind': 'pin_frequency', 'pin': 'D13', 'frequency_hz': 2.0, 'tolerance': 0.6},
        {'kind': 'serial_contains', 'expect': 'failed'},
        {'kind': 'pin_level', 'pin': 'A0', 'level': 'low'},
    ])
    assert payload['verified'] is False and payload['passed'] == 1
    assert payload['assertions'][0]['measured'] == 1.0
    assert 'against 2 Hz' in payload['assertions'][0]['detail']
    assert 'unknown rather than low' in payload['assertions'][3]['detail']


def test_verify_behavior_requires_a_running_simulation_and_valid_assertions():
    stopped = observation.verify_behavior({**SNAPSHOT, 'running': False}, [{'kind': 'pin_toggles', 'pin': 'D13'}])
    assert stopped['status'] == 'error' and stopped['verified'] is False
    assert 'not running' in stopped['error']
    assert observation.verify_behavior(SNAPSHOT, [])['status'] == 'error'
    assert observation.verify_behavior(SNAPSHOT, [{'kind': 'shell', 'pin': 'D13'}])['status'] == 'error'
