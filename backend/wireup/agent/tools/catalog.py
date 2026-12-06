"""WireUp MCP tool catalog: schemas, descriptions, and the unified registry.

This module is the single source of truth for the MCP tool catalog (tool
schemas, human descriptions, native tool definitions and the assembled
``TOOL_DEFINITIONS`` list). It is intentionally free of any runtime or
session state so it can be imported safely by the stdio server, the HTTP
transport, the OpenCode agent box and the Bedrock provider without pulling
in database or compiler dependencies.

Domain scoping lives in the sibling ``wiring.py``, ``simulation.py``,
``firmware.py``, ``faults.py`` and ``software.py`` modules; ``__init__.py``
aggregates them into ``DOMAIN_OF`` and the scoped-discovery helpers.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

INSTRUCTIONS = """WireUp provides MCP tools for hardware, simulation, and physical prototyping.

Tool sets:
- OpenCode native tools (write/edit/terminal, read, grep, glob, web): write ALL code with these, into the project directory under the configured WireUp projects root (~/wireup-projects by default, or WIREUP_PROJECTS_DIR). Never write code through a WireUp tool.
- WireUp MCP tools (wireup_*): use them for project selection, board, components, wiring, compile, simulation, serial output, verification, and physical prototyping/physics-sim bridge workflows.

Work as a coordinated team: the build agent may launch canvas, code and verify subagents in parallel for independent scopes, but the build agent owns the final answer and keeps circuit mutations serialized. Loop: think -> write code with OpenCode tools -> run the WireUp compile/simulation/verification tools -> read the result -> fix the code -> repeat until it passes -> report.

Revision is single-source-of-truth: refresh with wireup_status / wireup_read_project before every mutation or verification step, pass the fresh expected_revision, and never reuse a revision reported to another agent. On a revision conflict, re-read and retry instead of forcing an overwrite of another agent's change. Handoffs must include the revision observed by the agent that performed the step.

WireUp exposes MCP TOOLS, not resources or templates. An empty resources/list is normal. Call wireup_status, then wireup_list_projects / wireup_select_project if no project is selected. If wireup_* tools are missing, report a disconnected MCP instead of claiming the backend has no tools. Don't guess pin names or component IDs; use wireup_search_components.

To change the board of the existing project, call wireup_set_board with the new board id. It keeps wiring and marks the firmware stale. NEVER create a new project, call add_component with a board type, or try to remove the board component — those paths fail or lose the project and its browser runtime attachment. After any board or firmware change, call compile_firmware before run_simulation.

When wireup_status reports a currentProject, that project is the one open in the canvas: every board, component, wiring, firmware and simulation change must target it. NEVER call wireup_create_project in that situation — use wireup_set_board / wireup_add_component / wireup_modify_component so the canvas updates. Only call wireup_create_project when there is no current project and the user asked for one.

For the MicroPython emulator, firmware must publish /wireup/state as key|value lines, with booted|true in the first state, before it loops.
"""


# ---------------------------------------------------------------------------
# Strict self-contained Pydantic tool schemas (no $ref/$defs in output)
# ---------------------------------------------------------------------------
class _ToolArgs(BaseModel):
    model_config = ConfigDict(extra='forbid')


class _EmptyArgs(_ToolArgs):
    pass


class _SearchComponentsArgs(_ToolArgs):
    query: str = Field(default='', max_length=120)
    limit: int = Field(default=20, ge=1, le=50)


class _SearchExamplesArgs(_ToolArgs):
    query: str = Field(min_length=1, max_length=200)
    board: str | None = Field(default=None, max_length=80)
    limit: int = Field(default=3, ge=1, le=10)


class _ExampleRefArgs(_ToolArgs):
    example_id: str = Field(min_length=1, max_length=120)


class _AddComponentArgs(_ToolArgs):
    type: str = Field(min_length=1, max_length=128)
    id: str | None = Field(default=None, min_length=1, max_length=80)
    x: float | None = None
    y: float | None = None
    rotation: float | None = None
    properties: dict[str, str | int | float | bool] | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class _SetBoardArgs(_ToolArgs):
    board: str = Field(min_length=1, max_length=128)
    x: float | None = None
    y: float | None = None
    rotation: float | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class _RemoveComponentArgs(_ToolArgs):
    id: str = Field(min_length=1, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)


class _ModifyComponentArgs(_ToolArgs):
    id: str = Field(min_length=1, max_length=80)
    x: float | None = None
    y: float | None = None
    rotation: float | None = None
    properties: dict[str, str | int | float | bool] | None = None
    expected_revision: int | None = Field(default=None, ge=1)


class _WireEndpoint(_ToolArgs):
    component: str = Field(min_length=1, max_length=80)
    pin: str = Field(min_length=1, max_length=80)


class _ConnectWireArgs(_ToolArgs):
    from_: _WireEndpoint = Field(alias='from')
    to: _WireEndpoint
    color: str | None = Field(default=None, max_length=20)
    id: str | None = Field(default=None, min_length=1, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)


class _RemoveWireArgs(_ToolArgs):
    id: str = Field(min_length=1, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)


class _WireBatchItem(_ToolArgs):
    from_: _WireEndpoint = Field(alias='from')
    to: _WireEndpoint
    color: str | None = Field(default=None, max_length=20)


class _WireCircuitArgs(_ToolArgs):
    batch: list[_WireBatchItem] = Field(min_length=1, max_length=120)
    expected_revision: int | None = Field(default=None, ge=1)


class _GenerateFirmwareArgs(_ToolArgs):
    source: str = Field(min_length=1, max_length=200_000)
    expected_revision: int | None = Field(default=None, ge=1)


class _EditFirmwareArgs(_ToolArgs):
    source: str | None = Field(default=None, min_length=1, max_length=200_000)
    old: str | None = Field(default=None, min_length=1, max_length=100_000)
    new: str | None = Field(default=None, max_length=100_000)
    expected_revision: int | None = Field(default=None, ge=1)


class _CompileArgs(_ToolArgs):
    expected_revision: int | None = Field(default=None, ge=1)
    # When true the tool returns a task_id + poll_interval_ms immediately and runs
    # the compile in the background (see backend.wireup.agent.task_manager).
    async_run: bool = Field(default=False, alias='async')


class _SimulationArgs(_ToolArgs):
    runtime: str | None = Field(default=None, max_length=40)
    artifact_id: str | None = Field(default=None, max_length=80)
    run_id: str | None = Field(default=None, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)
    source_revision: int | None = Field(default=None, ge=1)
    # When true the tool returns a task_id + poll_interval_ms immediately and runs
    # the simulation in the background (see backend.wireup.agent.task_manager).
    async_run: bool = Field(default=False, alias='async')


class _ReadSerialArgs(_ToolArgs):
    wait_ms: int = Field(default=0, ge=0, le=5000)


class _ProbePinArgs(_ToolArgs):
    pin: str = Field(min_length=1, max_length=40)


class _BehaviorAssertion(_ToolArgs):
    kind: Literal[
        'pin_toggles',
        'pin_frequency',
        'pin_level',
        'serial_contains',
        'serial_matches',
        'serial_regex',
        'peripheral_value',
    ]
    pin: str | None = Field(default=None, max_length=40)
    min_edges: int | None = Field(default=None, ge=1, le=10000)
    frequency_hz: float | None = Field(default=None, gt=0)
    tolerance: float | None = Field(default=None, ge=0, le=1)
    level: Literal['high', 'low'] | None = None
    expect: str | None = Field(default=None, max_length=1000)
    component: str | None = Field(default=None, max_length=80)
    key: str | None = Field(default=None, max_length=64)
    equals: float | int | str | bool | None = None
    min: float | None = None
    max: float | None = None


class _VerifyBehaviorArgs(_ToolArgs):
    assertions: list[_BehaviorAssertion] = Field(min_length=1, max_length=12)


class _SetComponentInputArgs(_ToolArgs):
    component_id: str = Field(min_length=1, max_length=80)
    values: dict[str, float | int | bool | list[int]] | None = None
    action: Literal[
        'press',
        'release',
        'click',
        'rotate_cw',
        'rotate_ccw',
        'keypad_press',
        'dial_digit',
    ] | None = None
    hold_ms: int | None = Field(default=None, ge=20, le=2000)
    steps: int | None = Field(default=None, ge=1, le=20)
    key: str | None = Field(default=None, min_length=1, max_length=1)
    digit: int | None = Field(default=None, ge=0, le=9)
    settle_ms: int = Field(default=150, ge=0, le=3000)


class _SendSerialArgs(_ToolArgs):
    data: str = Field(min_length=1, max_length=2048)
    append_newline: bool = True
    wait_ms: int = Field(default=250, ge=0, le=4000)


class _TestbenchStimulus(_ToolArgs):
    component_id: str = Field(min_length=1, max_length=80)
    values: dict[str, float | int | bool | list[int]] | None = None
    action: Literal[
        'press',
        'release',
        'click',
        'rotate_cw',
        'rotate_ccw',
        'keypad_press',
        'dial_digit',
    ] | None = None
    hold_ms: int | None = Field(default=None, ge=20, le=2000)
    steps: int | None = Field(default=None, ge=1, le=20)
    key: str | None = Field(default=None, min_length=1, max_length=1)
    digit: int | None = Field(default=None, ge=0, le=9)


class _TestbenchStep(_ToolArgs):
    name: str | None = Field(default=None, max_length=120)
    stimulus: _TestbenchStimulus | None = None
    stimuli: list[_TestbenchStimulus] | None = Field(default=None, max_length=8)
    serial_tx: str | None = Field(default=None, max_length=2048)
    append_newline: bool = True
    settle_ms: int = Field(default=300, ge=0, le=4000)
    step_serial_only: bool = True
    assertions: list[_BehaviorAssertion] = Field(default_factory=list, max_length=12)


class _RunTestbenchArgs(_ToolArgs):
    steps: list[_TestbenchStep] = Field(min_length=1, max_length=10)
    restart: bool = True
    boot_ms: int = Field(default=250, ge=0, le=3000)
    stop_when_done: bool = False


class _CalculatorArgs(_ToolArgs):
    expression: str = Field(min_length=1, max_length=200)


class _SearchLibrariesArgs(_ToolArgs):
    query: str = Field(min_length=1, max_length=120)
    limit: int = Field(default=15, ge=1, le=50)


class _InstallLibraryArgs(_ToolArgs):
    name: str = Field(min_length=1, max_length=128)
    version: str | None = Field(default=None, max_length=32)
    add_to_project: bool = True


class _UninstallLibraryArgs(_ToolArgs):
    name: str = Field(min_length=1, max_length=128)
    remove_from_project: bool = True


class _SetLibrariesArgs(_ToolArgs):
    libraries: list[str] = Field(default_factory=list, max_length=64)
    expected_revision: int | None = Field(default=None, ge=1)


class _ReadSoftwareFileArgs(_ToolArgs):
    path: str = Field(min_length=1, max_length=80)


class _WriteSoftwareFileArgs(_ToolArgs):
    path: str = Field(min_length=1, max_length=80)
    content: str = Field(max_length=120000)
    baud_rate: Literal[9600, 19200, 38400, 57600, 115200] | None = None
    title: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1000)


class _DeleteSoftwareFileArgs(_ToolArgs):
    path: str = Field(min_length=1, max_length=80)


class _EditSoftwareFileArgs(_ToolArgs):
    path: str = Field(min_length=1, max_length=80)
    old: str = Field(min_length=1, max_length=60000)
    new: str = Field(max_length=120000)


class _RunSoftwareCommandArgs(_ToolArgs):
    command: str = Field(min_length=1, max_length=4000)
    timeout_s: float = Field(default=25.0, ge=1.0, le=60.0)


class _ManageSoftwareServerArgs(_ToolArgs):
    action: Literal['start', 'restart', 'stop', 'status', 'logs'] = 'status'
    start_command: str | None = Field(default=None, max_length=500)


class _RequestSoftwareEndpointArgs(_ToolArgs):
    method: Literal['GET', 'POST', 'PUT', 'DELETE', 'PATCH'] = 'GET'
    path: str = Field(min_length=1, max_length=256)
    body: str | dict[str, Any] | list[Any] | None = None


class _ReadSoftwareDiagnosticsArgs(_ToolArgs):
    clear: bool = False


class _PublishHostedAppArgs(_ToolArgs):
    slug: str | None = Field(default=None, min_length=3, max_length=63)
    title: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    baud_rate: Literal[9600, 19200, 38400, 57600, 115200] | None = None
    allow_flash: bool = True


class _VerifyFullstackArgs(_ToolArgs):
    probe_paths: list[str] | None = Field(default=None, max_length=6)


class _PrototypeProjectArgs(_ToolArgs):
    project_id: str | None = Field(default=None, max_length=64)


class _CreatePrototypeArgs(_ToolArgs):
    project_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    template: str = Field(default='generic', max_length=80)


class _PrototypeIdArgs(_ToolArgs):
    prototype_id: str = Field(min_length=1, max_length=64)


class _UpdatePrototypeArgs(_ToolArgs):
    prototype_id: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    template: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=32)
    mappings: list[dict[str, Any]] | None = None
    scene: dict[str, Any] | None = None
    adapter: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    test_intents: list[dict[str, Any]] | None = None


class _RunPrototypeArgs(_ToolArgs):
    prototype_id: str = Field(min_length=1, max_length=64)
    scenario: dict[str, Any] = Field(default_factory=dict)
    inputs: dict[str, Any] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    adapter_override: dict[str, Any] | None = None


class _CompletePrototypeRunArgs(_ToolArgs):
    prototype_id: str = Field(min_length=1, max_length=64)
    run_id: str = Field(min_length=1, max_length=64)
    status: str = Field(default='passed', max_length=32)
    observations: dict[str, Any] = Field(default_factory=dict)
    logs: list[dict[str, Any]] = Field(default_factory=list)


class _SummarizeBusArgs(_ToolArgs):
    signals: list[dict[str, Any]] | None = None


class _GetTaskStatusArgs(_ToolArgs):
    task_id: str = Field(min_length=1, max_length=64)


class _CancelTaskArgs(_ToolArgs):
    task_id: str = Field(min_length=1, max_length=64)


_SCHEMAS: dict[str, type[BaseModel]] = {    'read_project': _EmptyArgs,
    'search_components': _SearchComponentsArgs,
    'search_example_requirements': _SearchExamplesArgs,
    'get_example_reference': _ExampleRefArgs,
    'search_libraries': _SearchLibrariesArgs,
    'list_libraries': _EmptyArgs,
    'install_library': _InstallLibraryArgs,
    'uninstall_library': _UninstallLibraryArgs,
    'set_project_libraries': _SetLibrariesArgs,
    'add_component': _AddComponentArgs,
    'set_board': _SetBoardArgs,
    'remove_component': _RemoveComponentArgs,
    'modify_component': _ModifyComponentArgs,
    'connect_wire': _ConnectWireArgs,
    'remove_wire': _RemoveWireArgs,
    'wire_circuit': _WireCircuitArgs,
    'validate_circuit': _EmptyArgs,
    'analyze_preflight': _EmptyArgs,
    'generate_bom': _EmptyArgs,
    'generate_firmware': _GenerateFirmwareArgs,
    'read_firmware': _EmptyArgs,
    'edit_firmware': _EditFirmwareArgs,
    'compile_firmware': _CompileArgs,
    'read_compiler_errors': _EmptyArgs,
    'run_simulation': _SimulationArgs,
    'stop_simulation': _SimulationArgs,
    'read_simulation_results': _SimulationArgs,
    'set_component_input': _SetComponentInputArgs,
    'send_serial': _SendSerialArgs,
    'read_serial': _ReadSerialArgs,
    'probe_pin': _ProbePinArgs,
    'read_instruments': _EmptyArgs,
    'verify_behavior': _VerifyBehaviorArgs,
    'inspect_signal_anomalies': _EmptyArgs,
    'summarize_bus_traffic': _SummarizeBusArgs,
    'diff_simulation_runs': _EmptyArgs,
    'run_testbench': _RunTestbenchArgs,
    'list_software_files': _EmptyArgs,
    'read_software_file': _ReadSoftwareFileArgs,
    'write_software_file': _WriteSoftwareFileArgs,
    'edit_software_file': _EditSoftwareFileArgs,
    'delete_software_file': _DeleteSoftwareFileArgs,
    'run_software_command': _RunSoftwareCommandArgs,
    'manage_software_server': _ManageSoftwareServerArgs,
    'request_software_endpoint': _RequestSoftwareEndpointArgs,
    'read_software_diagnostics': _ReadSoftwareDiagnosticsArgs,
    'analyze_software_contract': _EmptyArgs,
    'verify_fullstack': _VerifyFullstackArgs,
    'publish_hosted_app': _PublishHostedAppArgs,
    'calculator': _CalculatorArgs,
    'list_prototype_templates': _EmptyArgs,
    'export_prototype_manifest': _PrototypeProjectArgs,
    'list_physical_prototypes': _PrototypeProjectArgs,
    'create_physical_prototype': _CreatePrototypeArgs,
    'read_physical_prototype': _PrototypeIdArgs,
    'update_physical_prototype': _UpdatePrototypeArgs,
    'refresh_prototype_manifest': _PrototypeIdArgs,
    'suggest_prototype_mappings': _PrototypeIdArgs,
    'delete_physical_prototype': _PrototypeIdArgs,
    'run_physical_prototype': _RunPrototypeArgs,
    'complete_prototype_run': _CompletePrototypeRunArgs,
    'list_prototype_runs': _PrototypeIdArgs,
    'get_task_status': _GetTaskStatusArgs,
    'cancel_task': _CancelTaskArgs,
}
_DESCRIPTIONS: dict[str, str] = {
    'read_project': 'Read the selected project board, revision, placed components, wires, and firmware metadata.',
    'search_components': 'Search the hardware component catalog for exact component types, pins, and default properties.',
    'search_example_requirements': 'Search analyzed reference designs for board, pinout, and library hints.',
    'get_example_reference': 'Inspect a specific reference design by example_id.',
    'search_libraries': 'Search the Arduino Library Index (7,000+ libraries) by library name, chip, or `.h` header file (e.g. `Adafruit_GFX.h`, `SSD1306`, `DHT`).',
    'list_libraries': 'List libraries declared in the selected project manifest alongside libraries installed on the compiler.',
    'install_library': 'Install an Arduino library (or resolve from a `.h` header name like `Adafruit_GFX.h`) and record it in the active project manifest.',
    'uninstall_library': 'Remove an Arduino library from the active project manifest and user sketchbook.',
    'set_project_libraries': 'Set the selected project `libraries` manifest list (`Name` or `Name@version`).',
    'add_component': 'Add a component from the catalog (or replace an unwired MCU board) and advance revision.',
    'set_board': "Change the selected project's board in place, e.g. arduino-nano -> arduino-uno. Keeps wires whose board pin exists on the new layout; reports any dropped_wires. Never create a new project or call remove_component on the board. Recompile afterwards.",
    'remove_component': 'Remove a non-board component and any attached wires.',
    'modify_component': 'Move, rotate, or update properties on an existing component.',
    'connect_wire': 'Connect a single validated wire between two component pins.',
    'remove_wire': 'Remove a wire by id.',
    'wire_circuit': 'Atomically validate and connect a batch of wires in one revision step.',
    'validate_circuit': 'Run basic connection/rail topology validation on the selected project.',
    'analyze_preflight': 'Run WireUp Pre-Flight Electrical DRC & Power Rail Budget check (5V/3.3V hazards, LED series current, I2C collisions, regulator mA load).',
    'generate_bom': 'Generate a grouped Bill of Materials (BOM), wiring table, and pre-power bench safety checklist.',
    'generate_firmware': 'Write complete firmware source code to the selected project. Call select_project first; prefer native OpenCode file writes for authoring source on disk.',
    'read_firmware': 'Read the full firmware source code and revision.',
    'edit_firmware': 'Edit firmware either by replacing exact `old` text with `new` or supplying full `source`.',
    'compile_firmware': 'Compile the project firmware with Arduino CLI / remote compiler and store the binary artifact.',
    'read_compiler_errors': 'Read the latest compiler output and diagnostics.',
    'run_simulation': 'Start firmware simulation on the attached browser runtime (or configured remote QEMU runtime).',
    'stop_simulation': 'Stop the active simulation run.',
    'read_simulation_results': 'Read raw simulation state, cycles, serial buffer, and GPIO levels.',
    'set_component_input': 'Drive live sensor values (temperature, humidity, distance, lux, weight, BPM, ADC) or tactile actions (press/click button, keypad key, rotary detent, dial digit) in the running browser simulator.',
    'send_serial': 'Transmit UART text to the running MCU RX line and read incremental serial output.',
    'read_serial': 'Read incremental UART serial text written since the previous read_serial call.',
    'probe_pin': 'Measure digital edge count, duty cycle, and frequency on a specific pin.',
    'read_instruments': 'List all driven pins and active peripheral states in the running browser emulator.',
    'verify_behavior': 'Verify 1-12 declared pin, serial, or peripheral_value assertions against live runtime measurements.',
    'inspect_signal_anomalies': 'Concise anomaly summary of the running simulation: per-pin transition counts, driven-but-static (stuck) bus lines, floating channels, and runtime-reported brownouts — instead of raw waveform dumps.',
    'summarize_bus_traffic': 'Summarize I2C/SPI/UART bus lines (SCL/SDA/SCK/MOSI/MISO/CS/TX/RX) as concise per-line edge counts, clock frequency and stuck-line flags; pass signals to map explicit pins.',
    'diff_simulation_runs': 'Diff the current simulation snapshot against the previously retained observation baseline: pin-transition deltas, level changes, clock-frequency deltas, added serial lines and peripheral value changes.',
    'run_testbench': 'Execute 1-10 closed-loop stimulus -> settle -> assertion steps plus static & runtime electrical sanity checks.',
    'list_software_files': 'List companion web/backend software files (`index.html`, `styles.css`, `app.js`, `server.py`, `server.js`, `protocol.json`), baud rate, and live hosted slug for the selected project.',
    'read_software_file': 'Read the source of a companion software file in the selected project.',
    'write_software_file': 'Create or overwrite a companion software file (`index.html`, `styles.css`, `app.js`, `server.py`, `app.py`, `server.js`, `protocol.json`, `.sql`, `.sh`, etc.) inside the WireUp Software Box.',
    'edit_software_file': 'Surgically patch an existing companion software file by replacing exact `old` text with `new` text.',
    'delete_software_file': 'Delete a non-entry companion software file from the selected project.',
    'run_software_command': 'Execute a shell, Python (`python3`, `pytest`), Node.js (`node`), or `sqlite3` command inside the isolated WireUp Software Box workspace and sync any created/updated source files back to the project.',
    'manage_software_server': 'Start, restart, stop, or inspect status and stdout/stderr logs of the project backend server (`server.py`, `app.py`, `server.js`, or custom `start_command`) in the WireUp Software Box.',
    'request_software_endpoint': 'Send an HTTP request (`GET`, `POST`, `PUT`, `DELETE`, `PATCH`) directly to the project Software Box server to test API endpoints and inspect status_code + JSON/text response.',
    'read_software_diagnostics': 'Read live JS console errors, warnings, and unhandled rejections captured from the companion software preview iframe.',
    'analyze_software_contract': 'Check static contract alignment across firmware (`Serial.begin` baud, JSON keys), HTML DOM IDs vs JS selectors, JS/Python syntax, and `/api/*` backend routes.',
    'verify_fullstack': 'Boot/reload the project inside the WireUp Software Box, check contract alignment, probe live HTTP routes, and inspect server logs + browser JS diagnostics.',
    'publish_hosted_app': 'Bundle and publish the companion web + Software Box app (plus optional compiled `.hex` for 1-click browser WebSerial flashing) to a live `/apps/<slug>` URL. Returns `app_url`, the absolute public link — hand it to the user.',
    'calculator': 'Evaluate a mathematical electronics expression (Ohm’s law, RC constants, voltage dividers).',
    'list_prototype_templates': 'List available physical-prototype templates (generic, RC car, robot arm, etc.) for physics simulation planning.',
    'export_prototype_manifest': 'Export a sim-agnostic physical prototype manifest from a WireUp project (components, wires, signals, firmware hash, test intents).',
    'list_physical_prototypes': 'List physical prototypes owned by the current user, optionally filtered by project_id.',
    'create_physical_prototype': 'Create a physical prototype from a WireUp project and template. Returns manifest, mappings, scene, and adapter config.',
    'read_physical_prototype': 'Read a physical prototype including manifest, signal mappings, scene config, adapter config, and metadata.',
    'update_physical_prototype': 'Update a physical prototype name/template/status/mappings/scene/adapter/metadata/test intents.',
    'refresh_prototype_manifest': 'Rebuild a physical prototype manifest from the latest WireUp project revision.',
    'suggest_prototype_mappings': 'Suggest signal-to-physical-target mappings for a prototype based on its template and inferred signals.',
    'delete_physical_prototype': 'Delete a physical prototype and its run history.',
    'run_physical_prototype': 'Run a physical prototype scenario. Mock adapter executes locally; external adapters return a bridge contract with expected callback for Velxio/Webots/Gazebo/custom runtimes.',
    'complete_prototype_run': 'Report completion for an externally executed prototype run (bridge callback).',
    'list_prototype_runs': 'List run history for a physical prototype.',
    'get_task_status': 'Poll the status/progress/result of a background task started by compile_firmware or run_simulation (with async=true). Returns working/completed/failed/cancelled.',
    'cancel_task': 'Cancel a running background task (compile/simulation/fault sweep) started with async=true. Completed or failed tasks cannot be cancelled.',
}
TOOL_NAMES: tuple[str, ...] = tuple(_SCHEMAS.keys())

_MUTATIONS = frozenset({
    'add_component', 'set_board', 'remove_component', 'modify_component',
    'connect_wire', 'remove_wire', 'wire_circuit',
    'generate_firmware', 'edit_firmware', 'set_project_libraries',
})
_READ_FIRST = _MUTATIONS | frozenset({'compile_firmware'})
_OBSERVATIONS = frozenset({
    'read_serial', 'probe_pin', 'read_instruments', 'verify_behavior',
    'inspect_signal_anomalies', 'summarize_bus_traffic', 'diff_simulation_runs',
})


def _inline_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return a self-contained JSON Schema (no $ref/$defs) for MCP clients."""
    schema = model.model_json_schema(by_alias=True)
    definitions = schema.get('$defs', {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get('$ref')
            if isinstance(ref, str):
                return resolve(definitions.get(ref.rsplit('/', 1)[-1], {}))
            return {
                key: resolve(value)
                for key, value in node.items()
                if key not in ('$defs', 'title')
            }
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    resolved = resolve(schema)
    resolved.setdefault('type', 'object')
    return resolved


def _object(properties: dict[str, Any] | None = None, required: tuple[str, ...] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        'type': 'object',
        'properties': properties or {},
        'additionalProperties': False,
    }
    if required:
        schema['required'] = list(required)
    return schema


_NATIVE_TOOLS: tuple[tuple[str, str, dict[str, Any]], ...] = (
    (
        'status',
        'Show backend health, selected project, current revision, and supported boards.',
        _object(),
    ),
    (
        'list_projects',
        'List WireUp projects visible to this backend (id, name, board, revision, owner).',
        _object(),
    ),
    (
        'create_project',
        'Create and select a new hardware project. Pass a catalog board id (e.g. arduino-uno) or unselected.',
        _object({
            'name': {'type': 'string', 'maxLength': 120},
            'board': {'type': 'string', 'maxLength': 128},
        }),
    ),
    (
        'select_project',
        'Select an existing project by project_id or exact name, read it, and make it active.',
        _object({
            'project_id': {'type': 'string', 'maxLength': 80},
            'name': {'type': 'string', 'maxLength': 120},
        }),
    ),
)


def tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {'name': name, 'description': description, 'inputSchema': schema}
        for name, description, schema in _NATIVE_TOOLS
    ]
    for name in TOOL_NAMES:
        tools.append({
            'name': name,
            'description': _DESCRIPTIONS[name],
            'inputSchema': _inline_schema(_SCHEMAS[name]),
        })
    return tools


TOOL_DEFINITIONS = tool_definitions()
TOOL_COUNT = len(TOOL_DEFINITIONS)
