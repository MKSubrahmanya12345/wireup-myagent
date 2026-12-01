"""Self-contained WireUp MCP tool catalog and execution runtime for OpenCode.

Runs inside the FastAPI backend process so OpenCode agent sessions share the
same project store, Pre-Flight DRC/BOM engine, compiler gate, and browser
runtime bridge as the web Studio — with zero external LangChain/provider keys.
"""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from backend.wireup.firmware.arduino_libraries import (
    bare_lib_name,
    library_manager,
    merge_library_manifests,
    normalize_lib_name,
)
from backend.wireup.hardware.hardware import BOARD_CONFIG, service as default_service
from backend.wireup.hardware.preflight import analyze_preflight, generate_bom_report
from backend.wireup.software.software_hosting import (
    delete_software_file as sw_delete_software_file,
    edit_software_file as sw_edit_software_file,
    enable_software_workspace as sw_enable_software_workspace,
    ensure_software_workspace,
    exec_in_software_box as sw_exec_in_software_box,
    list_software_files as sw_list_software_files,
    manage_project_software_server as sw_manage_software_server,
    publish_hosted_app as sw_publish_hosted_app,
    read_software_diagnostics as sw_read_software_diagnostics,
    read_software_file as sw_read_software_file,
    request_project_software_endpoint as sw_request_software_endpoint,
    write_software_files as sw_write_software_files,
)
from backend.wireup.software.software_verification import (
    analyze_software_contract as sw_analyze_contract,
    verify_fullstack as sw_verify_fullstack,
)

MAX_SESSIONS = 128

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


class _SimulationArgs(_ToolArgs):
    runtime: str | None = Field(default=None, max_length=40)
    artifact_id: str | None = Field(default=None, max_length=80)
    run_id: str | None = Field(default=None, max_length=80)
    expected_revision: int | None = Field(default=None, ge=1)
    source_revision: int | None = Field(default=None, ge=1)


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
}
TOOL_NAMES: tuple[str, ...] = tuple(_SCHEMAS.keys())

_MUTATIONS = frozenset({
    'add_component', 'set_board', 'remove_component', 'modify_component',
    'connect_wire', 'remove_wire', 'wire_circuit',
    'generate_firmware', 'edit_firmware', 'set_project_libraries',
})
_READ_FIRST = _MUTATIONS | frozenset({'compile_firmware'})
_OBSERVATIONS = frozenset({'read_serial', 'probe_pin', 'read_instruments', 'verify_behavior'})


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


def _public(value: Any) -> Any:
    """Strip internal underscore-prefixed keys and secrets from tool payloads."""
    if isinstance(value, dict):
        return {
            key: _public(item)
            for key, item in value.items()
            if not str(key).startswith('_') and key != 'runtime_token'
        }
    if isinstance(value, list):
        return [_public(item) for item in value]
    return value


def _failed(result: Any) -> bool:
    return isinstance(result, dict) and (result.get('status') == 'error' or result.get('success') is False)


def _tool_error(error: Exception) -> str:
    if isinstance(error, HTTPException):
        detail = error.detail
        return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    if isinstance(error, ValidationError):
        parts = []
        for item in error.errors()[:5]:
            loc = '.'.join(str(p) for p in item.get('loc', ()))
            parts.append(f'{loc}: {item.get("msg")}' if loc else str(item.get('msg')))
        return 'Invalid tool arguments: ' + '; '.join(parts)
    return str(error) or type(error).__name__


def _summary(project: dict[str, Any]) -> dict[str, Any]:
    return {
        key: project.get(key)
        for key in ('id', 'name', 'board', 'revision', 'created_at', 'updated_at')
        if project.get(key) is not None
    }


class MCPToolRuntime:
    """Per-MCP-session state machine for OpenCode hardware engineering."""

    def __init__(self, service=None, owner_id: str | None = None, session_id: str | None = None):
        self.service = service or default_service
        self.project_id: str | None = None
        self.owner_id: str | None = owner_id
        self.runtime_token: str | None = None
        self.project_read = False
        self.project_revision: int | None = None
        self.selected_board: str | None = None
        self.compile_attempts = 0
        self.current_compile: dict[str, Any] | None = None
        self.serial_cursor = 0
        self.observation_reads: dict[str, int] = {}
        self.successful_tools: dict[str, int] = {}
        # The dock names a conversation `wireup-<projectId>[-<epoch>]`. Binding
        # here is what makes the agent edit the project that is actually open in
        # the canvas instead of creating a fresh project of its own.
        self.session_id = session_id or ''
        self._session_project_adopted = False

    def _session_project_id(self) -> str | None:
        raw = (self.session_id or '').strip()
        if not raw.startswith('wireup-'):
            return None
        candidate = raw[len('wireup-'):].split('-', 1)[0].strip()
        if not candidate or candidate in {'global', 'default'}:
            return None
        return candidate

    async def adopt_session_project(self) -> None:
        """Select the canvas project named by this conversation, once."""
        if self.project_id or self._session_project_adopted:
            return
        project_id = self._session_project_id()
        if not project_id:
            return
        try:
            await self.select_project(project_id)
        except Exception:
            # A stale/foreign id must not break every tool call; the agent can
            # still fall back to list_projects/select_project. Leave the flag
            # clear so the next tool call can retry once the project is
            # persisted (the canvas may still be writing it).
            self.project_id = None
            return
        self._session_project_adopted = True

    def _reset_project_state(self):
        self.project_read = False
        self.project_revision = None
        self.selected_board = None
        self.compile_attempts = 0
        self.current_compile = None
        self.serial_cursor = 0
        self.observation_reads = {}
        self.successful_tools = {}

    async def _db_rows(self) -> list[dict[str, Any]]:
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import Project as DBProject, User

        async with AsyncSessionLocal() as db:
            query = select(DBProject, User.email).join(User, DBProject.user_id == User.id)
            if self.owner_id:
                import uuid
                query = query.where(DBProject.user_id == uuid.UUID(self.owner_id))
            result = await db.execute(query.order_by(DBProject.updated_at.desc()))
            return [
                {
                    'id': project.id,
                    'name': project.name,
                    'board': project.board,
                    'revision': project.revision,
                    'created_at': project.created_at.isoformat() if project.created_at else None,
                    'updated_at': project.updated_at.isoformat() if project.updated_at else None,
                    'owner_email': email,
                    'owner_id': str(project.user_id),
                }
                for project, email in result.all()
            ]

    async def _json_rows(self) -> list[dict[str, Any]]:
        try:
            result = self.service.list_projects()
        except Exception:
            return []
        return [dict(item) for item in result.get('projects', [])]

    def _owner_filter(self) -> str | None:
        return (
            os.getenv('WIREUP_MCP_OWNER_EMAIL', '').strip()
            or os.getenv('WIREUP_MCP_OWNER_ID', '').strip()
            or None
        )

    async def _resolve_owner_id(self) -> str | None:
        if self.owner_id:
            return self.owner_id
        email = os.getenv('WIREUP_MCP_OWNER_EMAIL', '').strip()
        explicit = os.getenv('WIREUP_MCP_OWNER_ID', '').strip()
        if explicit:
            self.owner_id = explicit
            return explicit
        if not email:
            if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
                raise ValueError('A tenant-bound agent session is required for workspace tools.')
            return None
        from sqlalchemy import select
        from backend.wireup.core.database import AsyncSessionLocal
        from backend.wireup.core.db_models import User

        async with AsyncSessionLocal() as db:
            result = await db.execute(select(User).where(User.email == email))
            user = result.scalar_one_or_none()
            if user is None:
                raise ValueError(f'WIREUP_MCP_OWNER_EMAIL {email!r} does not match a WireUp user.')
            self.owner_id = str(user.id)
            return self.owner_id

    async def list_projects(self) -> dict[str, Any]:
        owner = await self._resolve_owner_id()
        if not owner and os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
            raise ValueError('A tenant-bound agent session is required before listing projects.')
        rows: dict[str, dict[str, Any]] = {}
        try:
            for row in await self._db_rows():
                rows[row['id']] = row
        except Exception:
            pass
        for row in await self._json_rows():
            rows.setdefault(row['id'], row)
        owner = owner or self._owner_filter()
        if owner:
            rows = {
                key: value for key, value in rows.items()
                if value.get('owner_email') == owner or value.get('owner_id') == owner
                or value.get('_user_id') == owner
            }
        values = sorted(rows.values(), key=lambda item: str(item.get('updated_at') or ''), reverse=True)
        return {
            'projects': values,
            'count': len(values),
            'source': 'database' if any('owner_email' in item for item in values) else 'json',
        }

    async def _load_project(self, project_id: str) -> tuple[dict[str, Any], str | None]:
        owner_id = await self._resolve_owner_id()
        if owner_id:
            # Tenant-owned projects must resolve from the owner-filtered database
            # query. An ownerless local JSON mirror is never adopted by a user.
            project = await self.service._load_from_db(project_id, owner_id)
            if project is None:
                # The desktop UI creates a project in the local JSON store before
                # (or without) writing an account row. That is the project the
                # canvas has open, so an unclaimed local copy is this install's
                # project: claim it for the signed-in account and persist it,
                # instead of failing and letting the agent edit a different
                # project the canvas never shows.
                local = None
                try:
                    local = self.service._load(project_id)
                except HTTPException:
                    local = None
                except Exception:
                    local = None
                if local is not None and not local.get('_user_id'):
                    local['_user_id'] = owner_id
                    try:
                        saved = await self.service._save_to_db(local, owner_id)
                    except Exception:
                        saved = False
                    if saved:
                        project = local
            if project is None:
                from backend.wireup.hardware.hardware import fail
                fail(404, 'Project not found on this account. Call list_projects and select one of your projects.')
            # The local project mirror is disposable. Rehydrate it only from the
            # database row already filtered by the authenticated owner.
            self.service._save(project)
            return project, owner_id
        if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
            raise ValueError('A tenant-bound agent session is required to select a project.')
        try:
            project = self.service.get_project(project_id)
        except HTTPException:
            from backend.wireup.hardware.hardware import fail
            loaded = await self.service._load_from_db(project_id)
            if not loaded:
                fail(404, 'Project not found. Call list_projects and select an existing project.')
            self.service._save(loaded)
            project = self.service.get_project(project_id)
            owner_id = loaded.get('_user_id')
        return project, owner_id

    async def _persist(self):
        if not self.project_id or not self.owner_id:
            return
        try:
            project = self.service._load(self.project_id)
            await self.service._save_to_db(project, self.owner_id)
        except Exception:
            pass

    async def select_project(self, project_id: str | None = None, name: str | None = None) -> dict[str, Any]:
        if not project_id and not name:
            raise ValueError('Pass project_id or an exact project name.')
        if not project_id:
            listing = await self.list_projects()
            matches = [
                item for item in listing['projects']
                if str(item.get('name', '')).casefold() == (name or '').strip().casefold()
            ]
            if not matches:
                raise ValueError('No project has that exact name. Call list_projects first.')
            project_id = matches[0]['id']
        project, owner_id = await self._load_project(project_id)
        self.project_id = project['id']
        self.owner_id = owner_id
        self.runtime_token = project.get('runtime_token')
        self._reset_project_state()
        read = await self.execute('read_project', {})
        return {
            'status': 'selected',
            'project': read,
        }

    async def create_project(self, name: str = 'Untitled circuit', board: str = 'unselected') -> dict[str, Any]:
        await self.adopt_session_project()
        session_project = self._session_project_id()
        if session_project:
            # The conversation is bound to the project the canvas has open.
            # Creating a second project would silently detach the agent from
            # what the user is looking at, so apply the request to the open
            # project instead. A genuinely new project can be started from the
            # UI (or from a conversation that is not bound to a project).
            if self.project_id != session_project:
                try:
                    await self.select_project(session_project)
                except Exception:
                    from backend.wireup.hardware.hardware import fail
                    fail(
                        409,
                        f'This conversation is bound to canvas project {session_project}, '
                        'which is not saved yet. Call wireup_status again instead of '
                        'creating a new project.',
                    )
            if board and board != 'unselected':
                result = await self.execute('set_board', {'board': board})
                note = (
                    f'A project is already open in the canvas ({session_project}); '
                    f'applied board {board} to it instead of creating a new project.'
                )
            else:
                result = await self.select_project(session_project)
                note = (
                    f'A project is already open in the canvas ({session_project}); '
                    'kept using it instead of creating a new project.'
                )
            return {
                **result,
                'status': 'using_open_project',
                'note': note,
            }
        owner_id = await self._resolve_owner_id()
        if owner_id:
            project = await self.service.create_project_multitenant(name, board, owner_id)
        else:
            project = self.service.create_project(name, board)
        selected = await self.select_project(project['id'])
        return {
            **selected,
            'status': 'created',
            'owner': owner_id,
        }

    async def status(self) -> dict[str, Any]:
        # The dock names the conversation after the project open in the canvas;
        # adopt it so status reports that project instead of "nothing selected".
        await self.adopt_session_project()
        # Mirror the same explicit owner fallback that workspace tools use, so
        # status does not falsely tell OpenCode to stop when the deployment is
        # configured with a fixed MCP owner.
        if self.owner_id is None and self._owner_filter():
            try:
                await self._resolve_owner_id()
            except Exception:
                pass
        current = None
        if self.project_id:
            try:
                current = _summary(self.service.get_project(self.project_id))
            except Exception:
                current = {'id': self.project_id, 'missing': True}
        return {
            'backend': 'ok',
            'tenantBound': self.owner_id is not None,
            'tools': TOOL_COUNT,
            'agentTools': len(TOOL_NAMES),
            'nativeTools': len(_NATIVE_TOOLS),
            'currentProject': current,
            'projectRead': self.project_read,
            'revision': self.project_revision,
            'browserRuntimeTokenLoaded': bool(self.runtime_token),
            'boards': [
                {
                    'id': key,
                    'name': config.get('name', key),
                    'simulation': config.get('simulation'),
                    'compile': config.get('compile'),
                }
                for key, config in BOARD_CONFIG.items()
            ],
        }

    async def execute(self, name: str, args: dict[str, Any]) -> Any:
        # Bind the project open in the UI before any tool runs. Without this the
        # runtime starts unbound and every "add a board" turned into a brand new
        # project the canvas never followed.
        await self.adopt_session_project()
        if name == 'calculator' and not self.project_id:
            from backend.wireup.hardware.hardware import calculator
            return calculator(args['expression'])

        if name == 'search_libraries':
            res = await library_manager.search_libraries(args['query'])
            limit = args.get('limit', 15)
            slim_libs = []
            for lib in (res.get('libraries') or [])[:limit]:
                if not isinstance(lib, dict):
                    continue
                latest = lib.get('latest') if isinstance(lib.get('latest'), dict) else {}
                slim_libs.append({
                    'name': lib.get('name'),
                    'version': lib.get('version') or latest.get('version'),
                    'author': lib.get('author') or latest.get('author'),
                    'sentence': lib.get('sentence') or latest.get('sentence'),
                    'category': lib.get('category') or latest.get('category'),
                    'provides_includes': lib.get('provides_includes') or latest.get('provides_includes') or [],
                })
            return {
                'success': bool(res.get('success')),
                'count': len(slim_libs),
                'libraries': slim_libs,
                'source': res.get('source'),
                **({'error': res['error']} if res.get('error') else {}),
            }

        if name == 'list_libraries' and not self.project_id:
            installed = await library_manager.list_installed_libraries()
            return {
                'success': bool(installed.get('success', True)),
                'project_libraries': [],
                'installed_libraries': [
                    {
                        'name': (item.get('library') or item).get('name'),
                        'version': (item.get('library') or item).get('version'),
                    }
                    for item in (installed.get('libraries') or [])
                    if isinstance(item, dict)
                ],
                'source': installed.get('source'),
            }

        if name == 'install_library' and not self.project_id:
            return await library_manager.install_library(args['name'], args.get('version'))

        if name not in (
            'search_components',
            'search_example_requirements',
            'get_example_reference',
            'search_libraries',
            'list_libraries',
            'install_library',
            'list_prototype_templates',
            'export_prototype_manifest',
            'list_physical_prototypes',
            'create_physical_prototype',
            'read_physical_prototype',
            'update_physical_prototype',
            'refresh_prototype_manifest',
            'suggest_prototype_mappings',
            'delete_physical_prototype',
            'run_physical_prototype',
            'complete_prototype_run',
            'list_prototype_runs',
        ) and not self.project_id:
            raise ValueError('Select or create a project before using this tool.')
        if name == 'search_components':
            found = self.service.catalog.search(args.get('query', ''), args.get('limit', 20))
            return {
                'components': [
                    {
                        key: value for key, value in item.items()
                        if key in ('id', 'name', 'category', 'pins', 'defaultValues',
                                   'properties', 'connectable', 'supported_board',
                                   'wireup')
                    }
                    for item in found.get('components', [])[:12]
                ],
            }
        if name == 'search_example_requirements':
            from backend.wireup.projects.example_requirements import search_example_requirements
            return search_example_requirements(args['query'], args.get('limit', 3), board=args.get('board'))
        if name == 'get_example_reference':
            from backend.wireup.projects.example_requirements import get_example_reference
            return get_example_reference(args['example_id'], self.service.catalog)

        if name == 'list_libraries':
            project = self.service.get_project(self.project_id)
            installed = await library_manager.list_installed_libraries()
            return {
                'success': bool(installed.get('success', True)),
                'project_id': self.project_id,
                'project_libraries': list(project.get('libraries') or []),
                'installed_libraries': [
                    {
                        'name': (item.get('library') or item).get('name'),
                        'version': (item.get('library') or item).get('version'),
                    }
                    for item in (installed.get('libraries') or [])
                    if isinstance(item, dict)
                ],
                'source': installed.get('source'),
                **({'note': installed['note']} if installed.get('note') else {}),
            }

        if name == 'install_library':
            res = await library_manager.install_library(args['name'], args.get('version'))
            if res.get('success') and args.get('add_to_project', True) and self.project_id:
                project = self.service.get_project(self.project_id)
                merged = merge_library_manifests(
                    project.get('libraries', []),
                    res.get('installed_libraries') or [args['name']],
                )
                if merged != list(project.get('libraries') or []):
                    updated = await self.service.command(
                        self.project_id,
                        'set_libraries',
                        {'libraries': merged},
                        runtime_token=self.runtime_token,
                    )
                    self.project_revision = updated['revision']
                    self.current_compile = None
                    await self._persist()
                    res['project_libraries'] = updated.get('libraries', merged)
                    res['revision'] = updated['revision']
                else:
                    res['project_libraries'] = merged
                    res['revision'] = project['revision']
                # Refund one compile retry slot if the agent just installed a missing dependency.
                if self.compile_attempts > 0:
                    self.compile_attempts = max(0, self.compile_attempts - 1)
            return res

        if name == 'uninstall_library':
            res = await library_manager.uninstall_library(args['name'])
            if args.get('remove_from_project', True) and self.project_id:
                project = self.service.get_project(self.project_id)
                target_norm = normalize_lib_name(bare_lib_name(args['name']))
                filtered = [
                    lib for lib in (project.get('libraries') or [])
                    if normalize_lib_name(bare_lib_name(lib)) != target_norm
                ]
                if filtered != list(project.get('libraries') or []):
                    updated = await self.service.command(
                        self.project_id,
                        'set_libraries',
                        {'libraries': filtered},
                        runtime_token=self.runtime_token,
                    )
                    self.project_revision = updated['revision']
                    self.current_compile = None
                    await self._persist()
                    res = {
                        **res,
                        'success': True,
                        'project_libraries': updated.get('libraries', filtered),
                        'revision': updated['revision'],
                    }
                    res.pop('error', None)
            return res

        if name in {
            'list_prototype_templates', 'export_prototype_manifest', 'list_physical_prototypes',
            'create_physical_prototype', 'read_physical_prototype', 'update_physical_prototype',
            'refresh_prototype_manifest', 'suggest_prototype_mappings', 'delete_physical_prototype',
            'run_physical_prototype', 'complete_prototype_run', 'list_prototype_runs',
        }:
            from backend.wireup.prototype import service as prototype_service
            user_id = self.owner_id or await self._resolve_owner_id()
            if not user_id:
                # dev fallback: first active user
                from sqlalchemy import select
                from backend.wireup.core.database import AsyncSessionLocal
                from backend.wireup.core.db_models import User
                async with AsyncSessionLocal() as db:
                    row = (await db.execute(select(User).where(User.is_active == True).order_by(User.created_at.asc()))).scalars().first()  # noqa: E712
                    user_id = str(row.id) if row else None
            if not user_id:
                raise ValueError('A user account is required for prototype tools. Login/create a user first.')
            if name == 'list_prototype_templates':
                return {'templates': prototype_service.list_templates()}
            if name == 'export_prototype_manifest':
                pid = args.get('project_id') or self.project_id
                if not pid:
                    raise ValueError('Provide project_id or select a project first.')
                return await prototype_service.build_manifest(pid, user_id)
            if name == 'list_physical_prototypes':
                return {'prototypes': await prototype_service.list_prototypes(user_id, args.get('project_id') or self.project_id)}
            if name == 'create_physical_prototype':
                return await prototype_service.create_prototype(args['project_id'], user_id, args.get('name'), args.get('template', 'generic'))
            if name == 'read_physical_prototype':
                return await prototype_service.get_prototype(args['prototype_id'], user_id)
            if name == 'update_physical_prototype':
                patch = {k: v for k, v in args.items() if k != 'prototype_id'}
                return await prototype_service.update_prototype(args['prototype_id'], user_id, patch)
            if name == 'refresh_prototype_manifest':
                return await prototype_service.refresh_manifest(args['prototype_id'], user_id)
            if name == 'suggest_prototype_mappings':
                return await prototype_service.suggest_mappings_for_prototype(args['prototype_id'], user_id)
            if name == 'delete_physical_prototype':
                return await prototype_service.delete_prototype(args['prototype_id'], user_id)
            if name == 'run_physical_prototype':
                return await prototype_service.create_run(args['prototype_id'], user_id, args.get('scenario', {}), args.get('inputs', {}), args.get('assertions', []), args.get('adapter_override'))
            if name == 'complete_prototype_run':
                return await prototype_service.complete_run(args['prototype_id'], args['run_id'], user_id, args.get('status', 'passed'), args.get('observations', {}), args.get('logs', []))
            if name == 'list_prototype_runs':
                return {'runs': await prototype_service.list_runs(args['prototype_id'], user_id)}

        if name in _READ_FIRST and not self.project_read:
            raise ValueError('Call read_project first so you have the latest project state and revision.')
        if name == 'analyze_preflight':
            project = self.service.get_project(self.project_id)
            return analyze_preflight(project)

        if name == 'generate_bom':
            project = self.service.get_project(self.project_id)
            return generate_bom_report(project, self.service.catalog)

        if name == 'list_software_files':
            listed = await sw_list_software_files(
                self.service, self.project_id, enable=True, user_id=self.owner_id,
            )
            self.project_revision = listed['revision']
            return listed

        if name == 'read_software_file':
            read_sw = await sw_read_software_file(
                self.service, self.project_id, args['path'], enable=True, user_id=self.owner_id,
            )
            self.project_revision = read_sw['revision']
            return read_sw

        if name == 'write_software_file':
            written = await sw_write_software_files(
                self.service,
                self.project_id,
                {args['path']: args['content']},
                baud_rate=args.get('baud_rate'),
                title=args.get('title'),
                description=args.get('description'),
                user_id=self.owner_id,
            )
            self.project_revision = written['revision']
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return {
                'project_id': written['project_id'],
                'revision': written['revision'],
                'updated_files': written['updated_files'],
                'baud_rate': written['baud_rate'],
                'sketch_baud_rate': written.get('sketch_baud_rate'),
                'baud_mismatch': written.get('baud_mismatch'),
                'has_python_backend': written.get('has_python_backend'),
                'software_box': written.get('software_box'),
                'title': written['title'],
                'file_list': written['file_list'],
            }

        if name == 'edit_software_file':
            edited = await sw_edit_software_file(
                self.service,
                self.project_id,
                args['path'],
                args['old'],
                args['new'],
                user_id=self.owner_id,
            )
            self.project_revision = edited['revision']
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return {
                'project_id': edited['project_id'],
                'revision': edited['revision'],
                'updated_files': edited['updated_files'],
                'baud_rate': edited['baud_rate'],
                'has_python_backend': edited.get('has_python_backend'),
                'software_box': edited.get('software_box'),
                'file_list': edited['file_list'],
            }

        if name == 'delete_software_file':
            deleted = await sw_delete_software_file(
                self.service, self.project_id, args['path'], user_id=self.owner_id,
            )
            self.project_revision = deleted['revision']
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return {
                'project_id': deleted['project_id'],
                'deleted': deleted['deleted'],
                'revision': deleted['revision'],
                'file_list': deleted['file_list'],
            }

        if name == 'run_software_command':
            exec_res = await sw_exec_in_software_box(
                self.service,
                self.project_id,
                args['command'],
                timeout_s=float(args.get('timeout_s', 25.0)),
                user_id=self.owner_id,
            )
            if isinstance(exec_res.get('revision'), int):
                self.project_revision = exec_res['revision']
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return exec_res

        if name == 'manage_software_server':
            srv_res = await sw_manage_software_server(
                self.service,
                self.project_id,
                args.get('action', 'status'),
                start_command=args.get('start_command'),
                user_id=self.owner_id,
            )
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return srv_res

        if name == 'request_software_endpoint':
            req_res = await sw_request_software_endpoint(
                self.service,
                self.project_id,
                args.get('method', 'GET'),
                args['path'],
                body=args.get('body'),
                user_id=self.owner_id,
            )
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return req_res

        if name == 'read_software_diagnostics':
            return sw_read_software_diagnostics(
                self.project_id, clear=bool(args.get('clear', False)),
            )

        if name == 'analyze_software_contract':
            project = self.service.get_project(self.project_id)
            software = ensure_software_workspace(project)
            return sw_analyze_contract(project, software['files'], software['baud_rate'])

        if name == 'verify_fullstack':
            enabled_info = await sw_enable_software_workspace(
                self.service, self.project_id, user_id=self.owner_id,
            )
            self.project_revision = enabled_info['revision']
            res = await sw_verify_fullstack(
                self.service,
                self.project_id,
                probe_paths=args.get('probe_paths'),
                user_id=self.owner_id,
            )
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return res

        if name == 'publish_hosted_app':
            published = await sw_publish_hosted_app(
                self.service,
                self.project_id,
                slug=args.get('slug'),
                title=args.get('title'),
                description=args.get('description'),
                baud_rate=args.get('baud_rate'),
                allow_flash=bool(args.get('allow_flash', True)),
                owner_id=self.owner_id,
            )
            project = self.service.get_project(self.project_id)
            self.project_revision = project['revision']
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            return published

        if name in ('compile_firmware', 'run_simulation', 'run_testbench'):
            checked = await self.service.command(
                self.project_id, 'validate_circuit', {}, runtime_token=self.runtime_token,
            )
            if checked.get('errors'):
                raise ValueError(
                    'Circuit validation found connection errors. Fix them before compiling or running: '
                    + json.dumps(checked['errors'])
                )

        if self.compile_attempts >= 4 and name == 'compile_firmware':
            raise ValueError('Compilation retry limit reached (at most 4 compile attempts per project session).')

        if name in _READ_FIRST and self.project_revision is not None:
            args = {**args, 'expected_revision': args.get('expected_revision', self.project_revision)}

        if name == 'compile_firmware':
            self.compile_attempts += 1
            self.current_compile = None
        if name == 'read_serial':
            args = {**args, 'cursor': self.serial_cursor}

        service_command = 'set_libraries' if name == 'set_project_libraries' else name
        try:
            result = await self.service.command(
                self.project_id, service_command, args, runtime_token=self.runtime_token,
            )
        except HTTPException as error:
            if name == 'compile_firmware' and error.status_code == 503 and 'busy' in str(error.detail).lower():
                self.compile_attempts -= 1
            raise

        result = _public(result)
        if name == 'read_serial' and isinstance(result, dict) and isinstance(result.get('cursor'), int):
            self.serial_cursor = result['cursor']

        if name in _OBSERVATIONS and not _failed(result) and isinstance(result, dict):
            obs_key = name + ':' + json.dumps(
                {k: v for k, v in args.items() if k != 'cursor'}, sort_keys=True, ensure_ascii=False,
            )
            self.observation_reads[obs_key] = self.observation_reads.get(obs_key, 0) + 1
            if self.observation_reads[obs_key] > 2:
                result = {
                    **result,
                    'note': 'Identical observation read more than twice; act on the measurement rather than polling.',
                }

        if name == 'wire_circuit' and isinstance(result, dict) and 'project' in result:
            self.project_revision = result['project']['revision']
            result = {
                **result,
                'project': {
                    k: v for k, v in result['project'].items()
                    if k in ('id', 'revision', 'board', 'components', 'wires', 'libraries')
                },
            }
        elif name in _MUTATIONS and isinstance(result, dict) and 'revision' in result:
            result = {
                k: v for k, v in result.items()
                if k in ('id', 'revision', 'board', 'components', 'wires', 'libraries', 'dropped_wires')
            }
        elif name == 'read_project' and isinstance(result, dict):
            result = {
                k: v for k, v in result.items()
                if k in ('id', 'name', 'revision', 'board', 'components', 'wires', 'libraries', 'firmware')
            }
            result['firmware'] = {
                k: v for k, v in (result.get('firmware') or {}).items() if k != 'source'
            }
        elif name == 'compile_firmware' and isinstance(result, dict):
            artifact = result.get('artifact')
            result = {k: v for k, v in result.items() if k != 'artifact'} | (
                {
                    'artifact': {
                        k: v for k, v in artifact.items()
                        if k in ('id', 'format', 'board', 'source_revision', 'project_revision', 'url')
                    },
                } if artifact else {}
            )

        if not _failed(result):
            if name == 'read_project':
                self.project_read = True
                self.selected_board = result.get('board') if isinstance(result, dict) else None
            elif name == 'read_firmware' and not self.project_read:
                # Reading the firmware is enough context to act on the project
                # (same gate satisfaction as read_project for software edits).
                self.project_read = True
            if isinstance(result, dict) and isinstance(result.get('revision'), int) and (
                name in ('read_project', 'read_firmware') or name in _MUTATIONS
            ):
                self.project_revision = result['revision']
            if name in _MUTATIONS:
                self.current_compile = None
            elif name == 'compile_firmware':
                self.current_compile = result
            elif name == 'run_simulation':
                self.serial_cursor = 0
                self.observation_reads.clear()
            self.successful_tools[name] = self.successful_tools.get(name, 0) + 1
            if name in _MUTATIONS or name == 'compile_firmware':
                await self._persist()
        return result

    async def dispatch(self, name: str, args: dict[str, Any] | None = None) -> Any:
        args = {} if args is None else args
        if not isinstance(args, dict):
            raise ValueError('Tool arguments must be a JSON object.')

        if name == 'status':
            return await self.status()
        if name == 'list_projects':
            return await self.list_projects()
        if name == 'create_project':
            return await self.create_project(
                args.get('name') or 'Untitled circuit',
                args.get('board') or 'unselected',
            )
        if name == 'select_project':
            return await self.select_project(args.get('project_id'), args.get('name'))

        if name not in _SCHEMAS:
            raise ValueError('Unknown WireUp tool. Use the tools returned by tools/list.')
        validated = _SCHEMAS[name].model_validate(args).model_dump(exclude_none=True, by_alias=True)
        if name == 'edit_firmware' and not (
            ('source' in validated and 'old' not in validated and 'new' not in validated)
            or ('source' not in validated and 'old' in validated and 'new' in validated)
        ):
            raise ValueError('Provide either source or both old and new, not both forms.')
        return await self.execute(name, validated)


class MCPRegistry:
    """Bounded per-OpenCode-session runtimes."""

    def __init__(self, service=None):
        self.service = service
        self._sessions: OrderedDict[tuple[str, str], MCPToolRuntime] = OrderedDict()
        # get()/reset() are synchronous, but a JSON-RPC batch can now fan out
        # read-only tool calls. Guard creation and eviction so two subagents in
        # the same session cannot race on the runtime map.
        self._lock = threading.Lock()

    def get(self, session_id: str | None = None, owner_id: str | None = None) -> MCPToolRuntime:
        key = (session_id or 'default', owner_id or 'anonymous')
        with self._lock:
            runtime = self._sessions.get(key)
            if runtime is not None:
                self._sessions.move_to_end(key)
                return runtime
            runtime = MCPToolRuntime(service=self.service, owner_id=owner_id, session_id=session_id)
            self._sessions[key] = runtime
            while len(self._sessions) > MAX_SESSIONS:
                self._sessions.popitem(last=False)
            return runtime

    async def reset(self, session_id: str | None = None):
        target = session_id or 'default'
        with self._lock:
            for key in list(self._sessions):
                if key[0] == target:
                    self._sessions.pop(key, None)


def error_payload(error: Exception) -> dict[str, Any]:
    return {'ok': False, 'error': _tool_error(error)}


def success_payload(result: Any) -> dict[str, Any]:
    return {'ok': not _failed(result), 'result': result}
