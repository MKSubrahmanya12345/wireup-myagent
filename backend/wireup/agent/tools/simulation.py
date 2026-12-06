"""Domain registry for simulation, runtime observation and bench tools."""

from __future__ import annotations

DOMAIN = 'simulation'

NAMES = (
    'run_simulation',
    'stop_simulation',
    'read_simulation_results',
    'set_component_input',
    'send_serial',
    'read_serial',
    'probe_pin',
    'read_instruments',
    'verify_behavior',
    'inspect_signal_anomalies',
    'summarize_bus_traffic',
    'diff_simulation_runs',
    'run_testbench',
    'calculator',
)

DESCRIPTION = 'Run the firmware simulation, drive inputs, read serial/GPIO and verify behavior.'
