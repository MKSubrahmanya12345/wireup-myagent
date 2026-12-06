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


# --- Milestone 4: token-efficient summaries (anomalies, bus traffic, diffs) ---

BUS_SNAPSHOT = {
    'running': True, 'engine': 'Velxio AVRSimulator / avr8js', 'simulated_ms': 3000.0,
    'cycles': 48000, 'artifact_id': 'artifact-2',
    'pins': {
        'SCL': {'level': True, 'drive': '1'}, 'SDA': {'level': True, 'drive': '1'},
        'D8': {'level': True, 'drive': '1'}, 'A0': {'level': None, 'drive': 'z'},
    },
    'samples': [
        {'pin': 'SCL', 'level': True, 'time_ms': 0.0},
        {'pin': 'SCL', 'level': False, 'time_ms': 10.0},
        {'pin': 'SCL', 'level': True, 'time_ms': 20.0},
        {'pin': 'SCL', 'level': False, 'time_ms': 30.0},
        {'pin': 'SCL', 'level': True, 'time_ms': 40.0},
        {'pin': 'SDA', 'level': True, 'time_ms': 0.0},
        {'pin': 'SDA', 'level': False, 'time_ms': 15.0},
    ],
    'dropped_samples': 0,
}


def test_inspect_signal_anomalies_summarizes_transitions_without_raw_dump():
    payload = observation.inspect_signal_anomalies(SNAPSHOT)
    assert payload['status'] == 'ok' and payload['running'] is True
    assert payload['toggling_pins'] == {'D13': {'edges': 5, 'level': 'high'}}
    assert payload['total_transitions'] == 5
    assert payload['stuck_lines'] == []
    assert payload['floating_channels'] == {'count': 1, 'examples': ['A0']}
    # No sample list is echoed back; the payload stays a bounded summary.
    assert 'samples' not in payload


def test_inspect_signal_anomalies_flags_driven_but_static_lines():
    payload = observation.inspect_signal_anomalies(BUS_SNAPSHOT)
    stuck = {item['pin']: item for item in payload['stuck_lines']}
    # D8 is driven high but never toggles -> stuck; SCL/SDA toggle -> not stuck.
    assert set(stuck) == {'D8'}
    assert stuck['D8']['level'] == 'high' and 'bus' not in stuck['D8']
    assert payload['toggling_pins'] == {
        'SCL': {'edges': 5, 'level': 'high'}, 'SDA': {'edges': 2, 'level': 'high'},
    }


def test_inspect_signal_anomalies_names_stuck_bus_lines():
    stuck_bus = {
        **BUS_SNAPSHOT,
        'samples': [{'pin': 'SDA', 'level': True, 'time_ms': 0.0},
                    {'pin': 'SDA', 'level': False, 'time_ms': 5.0}],
    }
    payload = observation.inspect_signal_anomalies(stuck_bus)
    stuck = {item['pin']: item for item in payload['stuck_lines']}
    assert stuck['SCL']['bus'] == 'i2c'
    assert 'no bus activity' in payload['note']


def test_inspect_signal_anomalies_reports_brownouts_only_when_runtime_provides_them():
    payload = observation.inspect_signal_anomalies(SNAPSHOT)
    assert payload['brownouts'] == []
    assert 'analog supply sag' in payload['scope']
    sagging = {**SNAPSHOT, 'brownouts': [{'at_ms': 1200.0, 'duration_ms': 40.0}]}
    assert observation.inspect_signal_anomalies(sagging)['brownouts'] == [
        {'at_ms': 1200.0, 'duration_ms': 40.0}
    ]


def test_summarize_bus_traffic_groups_i2c_lines_with_clock_frequency():
    payload = observation.summarize_bus_traffic(BUS_SNAPSHOT)
    assert payload['status'] == 'ok'
    assert len(payload['buses']) == 1
    i2c = payload['buses'][0]
    assert i2c['protocol'] == 'i2c'
    assert i2c['lines']['scl']['pin'] == 'SCL'
    assert i2c['lines']['scl']['edges'] == 5
    assert i2c['lines']['scl']['frequency_hz'] == 50.0
    assert i2c['lines']['sda']['edges'] == 2
    assert i2c['lines']['scl']['stuck'] is False


def test_summarize_bus_traffic_flags_stuck_clock_lines():
    stalled = {
        **BUS_SNAPSHOT,
        'samples': [{'pin': 'SDA', 'level': True, 'time_ms': 0.0},
                    {'pin': 'SDA', 'level': False, 'time_ms': 5.0}],
    }
    payload = observation.summarize_bus_traffic(stalled)
    i2c = payload['buses'][0]
    assert i2c['lines']['scl']['stuck'] is True
    assert 'stuck' in i2c['note']


def test_summarize_bus_traffic_accepts_explicit_pin_mapping_and_uart_tail():
    snapshot = {
        **SNAPSHOT,
        'serial': 'boot\nready\n',
        'pins': {**SNAPSHOT['pins'], 'D1': {'level': True, 'drive': '1'}},
    }
    payload = observation.summarize_bus_traffic(snapshot, signals=[
        {'name': 'uart0', 'protocol': 'uart', 'pins': {'tx': 'D1'}},
    ])
    bus = payload['buses'][0]
    assert bus['name'] == 'uart0' and bus['protocol'] == 'uart'
    assert bus['lines']['tx']['pin'] == 'D1'
    assert bus['serial']['buffer_chars'] == 11
    assert bus['serial']['tail'] == 'boot\nready\n'


def test_summarize_bus_traffic_reports_no_buses_honestly():
    payload = observation.summarize_bus_traffic(SNAPSHOT)
    assert payload['buses'] == []
    assert 'signals' in payload['note']


def test_diff_simulation_runs_reports_pin_level_clock_and_serial_deltas():
    baseline = {**BUS_SNAPSHOT, 'serial': 'boot\n'}
    current = {
        'running': True, 'engine': BUS_SNAPSHOT['engine'], 'simulated_ms': 4000.0,
        'artifact_id': 'artifact-3',
        'pins': {
            'SCL': {'level': True, 'drive': '1'}, 'SDA': {'level': True, 'drive': '1'},
            'D8': {'level': False, 'drive': '1'}, 'A0': {'level': None, 'drive': 'z'},
        },
        'samples': [
            {'pin': 'SCL', 'level': True, 'time_ms': 0.0},
            {'pin': 'SCL', 'level': False, 'time_ms': 5.0},
            {'pin': 'SCL', 'level': True, 'time_ms': 10.0},
            {'pin': 'SCL', 'level': False, 'time_ms': 15.0},
            {'pin': 'SCL', 'level': True, 'time_ms': 20.0},
            {'pin': 'SCL', 'level': False, 'time_ms': 25.0},
        ],
        'serial': 'boot\nready\n',
        'dropped_samples': 0,
    }
    payload = observation.diff_simulation_runs(baseline, current)
    assert payload['status'] == 'ok'
    assert payload['pins']['SCL'] == {'baseline_edges': 5, 'current_edges': 6, 'delta': 1}
    assert payload['level_changes']['D8'] == {'from': 'high', 'to': 'low'}
    assert payload['frequency_deltas']['SCL'] == {'baseline_hz': 50.0, 'current_hz': 100.0}
    assert payload['serial']['chars_delta'] == 6
    assert payload['serial']['added_lines'] == ['ready']
    assert payload['simulated_ms_delta'] == 1000.0


def test_diff_simulation_runs_reports_no_differences():
    payload = observation.diff_simulation_runs(SNAPSHOT, dict(SNAPSHOT))
    assert payload['status'] == 'ok'
    assert 'No differences detected' in payload['note']


def test_diff_simulation_runs_requires_baseline_and_current():
    missing_baseline = observation.diff_simulation_runs(None, SNAPSHOT)
    assert missing_baseline['status'] == 'error'
    assert 'baseline' in missing_baseline['error']
    missing_current = observation.diff_simulation_runs(SNAPSHOT, None)
    assert missing_current['status'] == 'error'
