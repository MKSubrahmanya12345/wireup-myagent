import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_server import handle_message
from backend.wireup.agent.mcp_tools import (
    TOOL_COUNT,
    TOOL_DEFINITIONS,
    MCPRegistry,
    MCPToolRuntime,
)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def runtime(tmp_path):
    return MCPToolRuntime(service=HardwareService(tmp_path))


def test_catalog_exposes_standalone_opencode_and_preflight_tools():
    names = [tool['name'] for tool in TOOL_DEFINITIONS]
    assert len(names) == len(set(names)) == TOOL_COUNT >= 51
    assert {'status', 'list_projects', 'create_project', 'select_project', 'set_board'}.issubset(names)
    assert {'analyze_preflight', 'generate_bom', 'wire_circuit', 'validate_circuit', 'compile_firmware'}.issubset(names)
    assert {'search_libraries', 'list_libraries', 'install_library', 'uninstall_library', 'set_project_libraries'}.issubset(names)
    # Full hardware simulation & bench instrument MCP tools remain active
    assert {
        'run_simulation',
        'stop_simulation',
        'read_simulation_results',
        'set_component_input',
        'send_serial',
        'read_serial',
        'probe_pin',
        'read_instruments',
        'verify_behavior',
        'run_testbench',
    }.issubset(names)
    # Full Software Box computer-interface MCP tools for OpenCode
    assert {
        'list_software_files',
        'read_software_file',
        'write_software_file',
        'edit_software_file',
        'delete_software_file',
        'run_software_command',
        'manage_software_server',
        'request_software_endpoint',
        'read_software_diagnostics',
        'analyze_software_contract',
        'verify_fullstack',
        'publish_hosted_app',
    }.issubset(names)
    # Retired LangGraph MCQ/feasibility gates are gone
    assert 'ask_project_questions' not in names
    assert 'confirm_requirements' not in names
    assert 'assess_project_feasibility' not in names


def test_status_exposes_opencode_tenant_binding(runtime, monkeypatch):
    monkeypatch.delenv('WIREUP_MCP_OWNER_EMAIL', raising=False)
    monkeypatch.delenv('WIREUP_MCP_OWNER_ID', raising=False)
    assert run(runtime.status())['tenantBound'] is False
    bound = MCPToolRuntime(service=runtime.service, owner_id='12345678-1234-5678-1234-567812345678')
    assert run(bound.status())['tenantBound'] is True

    monkeypatch.setenv('WIREUP_MCP_OWNER_ID', '12345678-1234-5678-1234-567812345678')
    configured = MCPToolRuntime(service=runtime.service)
    assert run(configured.status())['tenantBound'] is True


def test_catalog_schemas_are_self_contained_json():
    for tool in TOOL_DEFINITIONS:
        schema = tool['inputSchema']
        assert schema['type'] == 'object'
        encoded = json.dumps(tool)
        assert '$ref' not in encoded
        assert '$defs' not in encoded


def test_create_select_and_read_project(runtime):
    created = run(runtime.dispatch('create_project', {'name': 'MCP blinky', 'board': 'arduino-uno'}))
    assert created['status'] == 'created'
    assert created['project']['board'] == 'arduino-uno'
    assert created['project']['revision'] == 1
    assert runtime.project_read is True

    selected = run(runtime.dispatch('select_project', {'name': 'MCP blinky'}))
    assert selected['status'] == 'selected'
    assert selected['project']['id'] == created['project']['id']


def test_session_project_is_adopted_from_conversation_id(tmp_path):
    """The dock names a conversation `wireup-<projectId>`; that project must be
    the one edits land on, otherwise the canvas never follows the agent."""
    service = HardwareService(tmp_path)
    open_project = service.create_project('Canvas project', 'unselected')
    # Build through the registry exactly like the HTTP bridge does, so the
    # session id is proven to reach the runtime.
    runtime = MCPRegistry(service=service).get(f"wireup-{open_project['id']}")

    status = run(runtime.status())
    assert status['currentProject']['id'] == open_project['id']

    # A board request must edit the open project, not create a second one.
    result = run(runtime.dispatch('create_project', {'name': 'Arduino', 'board': 'arduino-uno'}))
    assert result['status'] == 'using_open_project'
    assert runtime.project_id == open_project['id']
    assert service.get_project(open_project['id'])['board'] == 'arduino-uno'
    assert service.get_project(open_project['id'])['name'] == 'Canvas project'

    # Component edits land on the same project so the canvas updates.
    run(runtime.dispatch('add_component', {'type': 'led'}))
    components = service.get_project(open_project['id'])['components']
    assert any(part['type'] == 'led' for part in components)


def test_mutations_require_project_selection_and_board(runtime):
    with pytest.raises(ValueError, match='Select or create a project'):
        run(runtime.dispatch('add_component', {'type': 'led'}))

    created = run(runtime.dispatch('create_project', {'name': 'Unselected board'}))
    assert created['project']['board'] == 'unselected'
    # M5: hardware argument rejections are actionable payloads, not exceptions.
    rejected = run(runtime.dispatch('compile_firmware', {}))
    assert rejected['status'] == 'error'
    assert 'board' in rejected['error']['message'].lower()


def test_wire_validate_preflight_bom_and_firmware_flow(runtime):
    run(runtime.dispatch('create_project', {'name': 'Wire flow', 'board': 'arduino-uno'}))
    run(runtime.dispatch('add_component', {'type': 'led'}))
    project = run(runtime.dispatch('add_component', {'type': 'resistor', 'x': 300, 'properties': {'value': '220'}}))
    led = next(part for part in project['components'] if part['type'] == 'led')['id']
    resistor = next(part for part in project['components'] if part['type'] == 'resistor')['id']

    wired = run(runtime.dispatch('wire_circuit', {'batch': [
        {'from': {'component': 'board', 'pin': '13'}, 'to': {'component': resistor, 'pin': '1'}},
        {'from': {'component': resistor, 'pin': '2'}, 'to': {'component': led, 'pin': 'A'}},
        {'from': {'component': led, 'pin': 'C'}, 'to': {'component': 'board', 'pin': 'GND'}},
    ]}))
    assert len(wired['project']['wires']) == 3

    validated = run(runtime.dispatch('validate_circuit', {}))
    assert validated['valid'] is True
    assert validated['errors'] == []

    preflight = run(runtime.dispatch('analyze_preflight', {}))
    assert preflight['verdict'] == 'pass'
    assert preflight['summary']['errors'] == 0

    bom = run(runtime.dispatch('generate_bom', {}))
    assert len(bom['items']) == 3
    assert bom['total_parts'] == 3
    assert 'csv' in bom and 'Designators' in bom['csv']

    written = run(runtime.dispatch('generate_firmware', {
        'source': 'void setup(){pinMode(13,OUTPUT);}void loop(){digitalWrite(13,HIGH);}',
    }))
    assert written['revision'] == 5
    assert runtime.service.get_project(runtime.project_id)['firmware']['revision'] == 2


def test_unknown_tool_and_bad_arguments_are_reported(runtime):
    with pytest.raises(ValueError, match='Unknown WireUp tool'):
        run(runtime.dispatch('not_a_tool', {}))
    with pytest.raises(Exception, match='bounded finite numeric arithmetic'):
        run(runtime.dispatch('calculator', {'expression': '__import__("os")'}))


def test_stdio_initialize_and_tools_list():
    initialized = handle_message({
        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
        'params': {'protocolVersion': '2025-06-18'},
    })
    assert initialized['result']['protocolVersion'] == '2025-06-18'
    assert initialized['result']['serverInfo']['name'] == 'wireup'
    assert initialized['result']['instructions'].startswith('WireUp provides MCP tools')

    listed = handle_message({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'})
    assert len(listed['result']['tools']) == len(TOOL_DEFINITIONS)

    notification = handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
    assert notification is None

    unknown = handle_message({'jsonrpc': '2.0', 'id': 3, 'method': 'no/such/method'})
    assert unknown['error']['code'] == -32601


def test_stdio_tool_call_forwards_session_and_formats_errors():
    seen = {}

    def fake_call(name, arguments, session_id):
        seen.update(name=name, arguments=arguments, session_id=session_id)
        return {'ok': True, 'result': {'answer': 4}}

    response = handle_message({
        'jsonrpc': '2.0', 'id': 9, 'method': 'tools/call',
        'params': {'name': 'calculator', 'arguments': {'expression': '2+2'},
                   '_meta': {'ai.opencode/sessionID': 'ses_test'}},
    }, call=fake_call)
    assert seen == {'name': 'calculator', 'arguments': {'expression': '2+2'}, 'session_id': 'ses_test'}
    assert response['result']['isError'] is False
    assert response['result']['structuredContent'] == {'answer': 4}

    failed = handle_message({
        'jsonrpc': '2.0', 'id': 10, 'method': 'tools/call',
        'params': {'name': 'read_project', 'arguments': {}},
    }, call=lambda *_: {'ok': False, 'error': 'No project selected.'})
    assert failed['result']['isError'] is True
    assert 'No project selected' in failed['result']['content'][0]['text']


@pytest.mark.parametrize('meta_key', ['ai.opencode/sessionID', 'sessionID', 'session_id'])
def test_stdio_tool_call_accepts_opencode_session_metadata_aliases(meta_key):
    seen = []

    response = handle_message({
        'jsonrpc': '2.0', 'id': 11, 'method': 'tools/call',
        'params': {'name': 'status', 'arguments': {}, '_meta': {meta_key: 'ses_bound'}},
    }, call=lambda name, arguments, session_id: seen.append(session_id) or {'ok': True, 'result': {}})

    assert seen == ['ses_bound']
    assert response['result']['isError'] is False


def test_http_bridge_exposes_catalog_and_calls_tools():
    with TestClient(create_app()) as client:
        catalog = client.get('/api/mcp/tools')
        assert catalog.status_code == 200
        assert catalog.json()['count'] == len(TOOL_DEFINITIONS)
        assert catalog.json()['instructions']

        response = client.post('/api/mcp/call', json={
            'name': 'calculator',
            'arguments': {'expression': '6*7'},
            'session_id': 'pytest-session',
        })
        assert response.status_code == 200
        assert response.json() == {'ok': True, 'result': {'expression': '6*7', 'result': 42}}

        failed = client.post('/api/mcp/call', json={
            'name': 'read_project', 'arguments': {}, 'session_id': 'pytest-session',
        })
        assert failed.status_code == 200
        assert failed.json()['ok'] is False
        assert 'select or create a project' in failed.json()['error'].lower()

        missing = client.post('/api/mcp/call', json={
            'name': 'nope', 'arguments': {}, 'session_id': 'pytest-session',
        })
        assert missing.json()['ok'] is False


def test_mcp_runtimes_keep_same_opencode_session_separate_by_tenant(tmp_path):
    from backend.wireup.agent.mcp_tools import MCPRegistry

    registry = MCPRegistry(service=HardwareService(tmp_path))
    ada = registry.get('same-session', owner_id='12345678-1234-5678-1234-567812345678')
    grace = registry.get('same-session', owner_id='87654321-4321-8765-4321-876543218765')
    assert ada is not grace
    assert ada.owner_id != grace.owner_id
    assert ada.project_id is None and grace.project_id is None


def test_production_mcp_workspace_tools_require_a_conversation_owner(tmp_path, monkeypatch):
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')
    runtime = MCPToolRuntime(service=HardwareService(tmp_path))
    with pytest.raises(ValueError, match='tenant-bound'):
        run(runtime.dispatch('create_project', {'name': 'No owner', 'board': 'arduino-uno'}))
    with pytest.raises(ValueError, match='tenant-bound'):
        run(runtime.dispatch('list_projects', {}))


# --- Milestone 5: unified validation + self-correcting error payloads --------


def test_out_of_range_argument_returns_schema_issues_and_bounds(runtime):
    payload = run(runtime.dispatch('read_serial', {'wait_ms': 9999}))
    assert payload['status'] == 'error'
    assert payload['error']['kind'] == 'invalid_tool_arguments'
    assert payload['error']['issues'][0]['path'] == 'wait_ms'
    assert payload['error']['issues'][0]['input'] == 9999
    assert payload['schema']['wait_ms']['maximum'] == 5000
    assert 'Do not repeat' in payload['recovery']


def test_wrong_argument_type_is_a_payload_never_an_exception(runtime):
    payload = run(runtime.dispatch('probe_pin', {'pin': ['D13']}))
    assert payload['error']['kind'] == 'invalid_tool_arguments'
    assert payload['error']['issues'][0]['path'] == 'pin'
    assert payload['recovery'].startswith('Call probe_pin again')


def test_invalid_board_argument_lists_valid_boards(runtime):
    payload = run(runtime.dispatch('create_project', {'name': 'Blinker', 'board': 'mega-r3'}))
    assert payload['error']['kind'] == 'invalid_hardware_argument'
    assert payload['error']['tool'] == 'create_project'
    assert 'Unsupported board' in payload['error']['message']
    assert 'arduino-uno' in payload['valid_options']['boards']
    assert payload['valid_options']['board_aliases']['esp32'] == 'esp32-devkit-v1'
    assert 'valid options' in payload['recovery']


def test_unknown_component_pin_lists_component_and_board_pins(runtime):
    run(runtime.dispatch('create_project', {'name': 'Blinker', 'board': 'arduino-uno'}))
    run(runtime.dispatch('add_component', {'id': 'led1', 'type': 'led'}))
    payload = run(runtime.dispatch('connect_wire', {
        'from': {'component': 'board', 'pin': 'Z44'},
        'to': {'component': 'led1', 'pin': 'A'},
    }))
    assert payload['error']['kind'] == 'invalid_hardware_argument'
    assert 'Unknown component pin' in payload['error']['message']
    assert payload['valid_options']['component_pins']['led'] == ['A', 'C']
    assert 'arduino-uno' in payload['valid_options']['component_pins']
    assert '13' in payload['valid_options']['board_pins']['pins']
    assert payload['valid_options']['board_pins']['board'] == 'arduino-uno'


def test_actionable_payload_flows_through_http_dispatch(tmp_path):
    """The Bedrock and OpenCode paths both dispatch via mcp_http.dispatch; the
    self-correcting payload must survive that hop with ok=False."""
    from backend.wireup.agent.mcp_http import dispatch as http_dispatch

    service = HardwareService(tmp_path)
    registry = MCPRegistry(service=service)
    session_id = 'validation-session'
    registry.get(session_id)
    payload = run(http_dispatch('create_project', {'name': 'X', 'board': 'mega-r3'}, session_id))
    assert payload['ok'] is False
    assert payload['result']['error']['kind'] == 'invalid_hardware_argument'
    assert 'arduino-uno' in payload['result']['valid_options']['boards']
