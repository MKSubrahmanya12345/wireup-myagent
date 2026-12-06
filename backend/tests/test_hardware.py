import asyncio
import base64
import copy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.wireup.hardware.hardware import (
    ArduinoCompiler, BOARD_CONFIG, ComponentCatalog, DEFAULT_BOARD_SOURCES, DEFAULT_SOURCE, HardwareService, PIN_LAYOUTS,
    RuntimeBridge, TOOLS, calculator, create_router, remote_compiler_supports,
)


class FakeCompiler:
    """Stands in for arduino-cli without one installed.

    It has to model the one thing callers branch on: the artifact format the
    real toolchain produces per board. AVR is Intel HEX; RP2040 and ESP32 are
    raw binaries with a load address.
    """

    async def compile(self, project, config_values=None):
        result = {'status': 'simulation_ready', 'stdout': 'compiled', 'stderr': '', 'errors': [],
                'source_revision': project['firmware']['revision'], 'project_revision': project['revision'],
                'source': project['firmware']['source'],
                'artifact': {'id': 'test-artifact', 'format': 'hex', 'board': project['board'],
                             'source_revision': project['firmware']['revision'],
                             'project_revision': project['revision'], 'hex': ':00000001FF\n'}}
        if BOARD_CONFIG.get(project['board'], {}).get('format') == 'bin':
            result['artifact'].pop('hex')
            result['artifact'].update({'format': 'bin', 'bin': base64.b64encode(bytes(512)).decode('ascii'),
                                       'encoding': 'base64', 'load_address': 0x10000000, 'size_bytes': 512})
        return result


@pytest.fixture
def service(tmp_path):
    return HardwareService(tmp_path / 'projects', compiler=FakeCompiler(), runtime=RuntimeBridge(timeout=0.2))


@pytest.fixture
def client(service):
    app = FastAPI()
    app.include_router(create_router(service))
    with TestClient(app) as test_client:
        yield test_client


def command(client, project, name, args=None, token=None):
    return client.post(f'/api/hardware/project/{project["id"]}/command',
                       json={'name': name, 'args': args or {}, 'runtime_token': token})


def test_set_board_changes_board_in_place_and_reports_dropped_wires(client, service):
    project = service.create_project(board='arduino-nano')
    command(client, project, 'add_component', {'id': 'led1', 'type': 'led'})
    command(client, project, 'add_component', {'id': 'led2', 'type': 'led'})
    command(client, project, 'connect_wire', {'id': 'keep', 'from': {'component': 'board', 'pin': '13'},
                                              'to': {'component': 'led1', 'pin': 'A'}})
    command(client, project, 'connect_wire', {'id': 'drop', 'from': {'component': 'board', 'pin': 'A7'},
                                              'to': {'component': 'led2', 'pin': 'A'}})
    command(client, project, 'compile_firmware')

    result = command(client, project, 'set_board', {'board': 'arduino-uno'})
    assert result.status_code == 200
    body = result.json()
    assert body['board'] == 'arduino-uno'
    assert [wire['id'] for wire in body['wires']] == ['keep']
    assert body['dropped_wires'] == [{'id': 'drop', 'pins': ['A7']}]
    assert body['revision'] > project['revision']
    assert body['firmware']['revision'] == 2
    assert body['compiler']['stale'] is True
    assert next(part for part in body['components'] if part['id'] == 'board')['type'] == 'arduino-uno'

    # Same board is a no-op with a clear error, and the board still cannot be removed.
    assert command(client, project, 'set_board', {'board': 'arduino-uno'}).status_code == 409
    assert command(client, project, 'remove_component', {'id': 'board'}).status_code == 400
    assert command(client, project, 'set_board', {'board': 'nope'}).status_code == 400


@pytest.mark.parametrize('payload', [{}, {'board': 'unselected'}, {'board': 'arduino-uno'}])
def test_project_creation_and_persistence(client, service, payload):
    response = client.post('/api/hardware/projects', json=payload)
    assert response.status_code == 200
    project = response.json()
    assert project['board'] == payload.get('board', 'unselected')
    assert project['wires'] == []
    assert project['history'] == []
    assert project['compiler'] is None
    if project['board'] == 'unselected':
        assert project['components'] == []
        assert project['firmware']['source'] == ''
    else:
        assert project['components'][0]['id'] == 'board'
        assert project['firmware']['source'] == DEFAULT_SOURCE
    assert project['schema_version'] == project['revision'] == 1
    assert len(project['runtime_token']) > 32
    assert '_undo' not in project
    reloaded = HardwareService(service.data_dir).get_project(project['id'])
    assert reloaded == project
    assert client.get('/api/hardware/projects').json()['projects'][0]['id'] == project['id']
    assert client.get(f'/api/hardware/projects/{project["id"]}').json() == project
    assert command(client, project, 'read_project').json() == project
    assert command(client, project, 'read_firmware').json() == project['firmware']
    assert command(client, project, 'read_compiler_errors').json()['status'] == 'not_compiled'


def test_catalog_vendor_and_fallback(client, tmp_path):
    catalog = client.get('/api/hardware/catalog?q=led').json()
    assert any(item['id'] == 'led' and item['pins'] == ['A', 'C'] for item in catalog['components'])
    assert catalog['boards'][0]['id'] == 'arduino-uno'
    assert len(ComponentCatalog().components) >= 10
    assert ComponentCatalog(tmp_path / 'missing.json').origin == 'builtin-fallback'
    assert client.get('/api/hardware/catalog?limit=1000').status_code == 400


def test_component_wire_mutations_revisions_and_undo(client, service):
    project = service.create_project(board='arduino-uno')
    result = command(client, project, 'add_component', {'id': 'led1', 'type': 'led', 'expected_revision': 1})
    assert result.status_code == 200
    assert result.json()['revision'] == 2
    assert command(client, project, 'modify_component', {'id': 'led1', 'x': 42, 'expected_revision': 1}).status_code == 409
    modified = command(client, project, 'modify_component', {'id': 'led1', 'x': 42, 'y': 24, 'rotation': 90}).json()
    assert modified['components'][1]['x'] == 42
    wire_args = {'id': 'wire1', 'from': {'component': 'board', 'pin': '13'},
                 'to': {'component': 'led1', 'pin': 'A'}}
    assert command(client, project, 'connect_wire', wire_args).status_code == 200
    assert command(client, project, 'connect_wire', wire_args).status_code == 409
    bad = copy.deepcopy(wire_args)
    bad['to']['pin'] = 'made-up'
    assert command(client, project, 'connect_wire', bad).status_code == 400
    assert command(client, project, 'remove_component', {'id': 'board'}).status_code == 400
    removed = command(client, project, 'remove_component', {'id': 'led1'}).json()
    assert removed['wires'] == []
    assert len(removed['components']) == 1
    restored = command(client, project, 'undo').json()
    assert restored['revision'] == removed['revision'] + 1
    assert restored['wires'][0]['id'] == 'wire1'
    assert restored['history'][-1]['operation'] == 'undo'
    assert command(client, project, 'remove_wire', {'id': 'wire1'}).json()['wires'] == []
    assert HardwareService(service.data_dir).get_project(project['id'])['wires'] == []


def test_firmware_replacement_and_undo(client, service):
    project = service.create_project(board='arduino-uno')
    changed = command(client, project, 'generate_firmware', {'source': 'void setup() {}\nvoid loop() {}'}).json()
    assert changed['firmware']['revision'] == 2
    edited = command(client, project, 'edit_firmware', {'old': 'void loop() {}', 'new': 'void loop() { delay(1); }'}).json()
    assert edited['firmware']['revision'] == 3
    assert 'delay(1)' in edited['firmware']['source']
    restored = command(client, project, 'undo').json()
    assert restored['firmware']['revision'] == 4
    assert restored['firmware']['source'] == changed['firmware']['source']
    assert command(client, project, 'edit_firmware', {'old': 'missing', 'new': 'anything'}).status_code == 400
    for source in ['', '\x00', '#include "../../secret.h"', '#include <C:/secret.h>', 'x' * 100001]:
        assert command(client, project, 'generate_firmware', {'source': source}).status_code == 400


def test_validation_and_paths(client, service):
    project = service.create_project(board='arduino-uno')
    assert command(client, project, 'add_component', {'type': 'arduino-uno'}).status_code == 409
    for args in [{'type': 'does-not-exist'}, {'type': 'led', 'id': '../outside'},
                 {'type': 'led', 'x': 'not-a-number'}, {'type': 'led', 'properties': {'nonexistent': True}}]:
        assert command(client, project, 'add_component', args).status_code == 400
    assert client.post('/api/hardware/projects', json={'board': 'unsupported-board'}).status_code == 400
    assert command(client, project, 'not-a-tool').status_code == 400
    assert command(client, project, 'remove_wire', {'id': 'missing'}).status_code == 404
    assert command(client, project, 'undo').status_code == 409
    with pytest.raises(HTTPException) as error:
        service.get_project('../outside')
    assert error.value.status_code == 400
    # 21 baseline tools + 3 token-efficient observation tools added in M4
    # (inspect_signal_anomalies, summarize_bus_traffic, diff_simulation_runs).
    assert len(TOOLS) == 24


@pytest.mark.parametrize('expression,result', [('2 + 3 * 4', 14), ('(5 - 1) ** 2', 16), ('-10 / 4', -2.5), ('7 % 4', 3)])
def test_calculator(expression, result):
    assert calculator(expression)['result'] == result


@pytest.mark.parametrize('expression', ['__import__("os")', 'open("file")', '2 ** 1000000', '1/0', 'True + 1',
                                        '[1,2]', '1e999', '(-1) ** 0.5', '9' * 257, '1+' * 100 + '1'])
def test_calculator_rejects_unsafe_expressions(expression):
    with pytest.raises(HTTPException) as error:
        calculator(expression)
    assert error.value.status_code == 400


def test_compile_artifact_revision_diagnostics_and_staleness(client, service):
    project = service.create_project(board='arduino-uno')
    compiled = command(client, project, 'compile_firmware').json()
    assert compiled['status'] == 'simulation_ready'
    assert compiled['source_revision'] == compiled['project_revision'] == 1
    assert compiled['source'] == DEFAULT_SOURCE
    assert not compiled['stale']
    artifact = client.get(compiled['artifact']['url'])
    assert artifact.text == ':00000001FF\n'
    assert artifact.headers['x-source-revision'] == '1'
    assert command(client, project, 'read_compiler_errors').json()['status'] == 'simulation_ready'
    command(client, project, 'modify_component', {'id': 'board', 'x': 20})
    response = command(client, project, 'run_simulation', token=project['runtime_token'])
    assert response.status_code == 503
    assert 'No browser runtime' in response.json()['detail']
    command(client, project, 'edit_firmware', {'source': 'void setup(){} void loop(){}'})
    assert command(client, project, 'run_simulation', token=project['runtime_token']).status_code == 409
    assert service.get_project(project['id'])['compiler']['artifact']['project_revision'] == 1
    assert command(client, project, 'compile_firmware', {'expected_revision': 1}).status_code == 409


def test_compile_preserves_snapshot_when_mutated(service):
    project = service.create_project(board='arduino-uno')
    class EditingCompiler(FakeCompiler):
        async def compile(self, snapshot, config_values=None):
            await service.command(project['id'], 'edit_firmware', {'source': 'void setup(){} void loop(){}'})
            return await super().compile(snapshot)
    service.compiler = EditingCompiler()
    result = asyncio.run(service.command(project['id'], 'compile_firmware'))
    assert result['stale']
    assert result['source'] == DEFAULT_SOURCE
    assert result['source_revision'] == 1
    assert service.get_project(project['id'])['firmware']['revision'] == 2


def test_no_runtime_and_authorization(client, service):
    project = service.create_project(board='arduino-uno')
    command(client, project, 'compile_firmware')
    for name in ('run_simulation', 'stop_simulation', 'read_simulation_results'):
        assert command(client, project, name).status_code == 403
        assert command(client, project, name, token='wrong').status_code == 403
        assert command(client, project, name, token=project['runtime_token']).status_code == 503
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(f'/api/hardware/project/{project["id"]}/runtime?token=wrong'):
            pass
    assert error.value.code == 4403


@pytest.mark.parametrize('board', ['esp32-devkit-v1', 'esp32-devkit-c-v4', 'esp32-s3', 'esp32-c3', 'arduino-uno'])
def test_runtime_routing_follows_the_board_configuration(service, monkeypatch, board):
    """REMOTE_SIMULATION_URL must not hijack boards configured for the browser runtime.

    Routing used a hard-coded four-board list, so on a deployed backend (where
    REMOTE_SIMULATION_URL is set) ESP32-S3/C3 were sent to the QEMU service while the
    workspace waited for its own browser emulator: Run/Stop/results silently did
    nothing and the LED never blinked. The board configuration, not a second list,
    decides where a board runs.
    """
    monkeypatch.setenv('REMOTE_SIMULATION_URL', 'https://qemu.example')
    project = service.create_project(board=board)
    stored = service._load(project['id'])
    is_esp = board.startswith('esp32')
    artifact = {'id': 'a' * 32, 'format': 'bin' if is_esp else 'hex', 'board': board,
                'source_revision': stored['firmware']['revision'], 'project_revision': stored['revision']}
    artifact['bin' if is_esp else 'hex'] = 'AA==' if is_esp else ':00000001FF'
    stored['compiler'] = {'status': 'simulation_ready', 'artifact': artifact}
    stored['_artifacts'] = {artifact['id']: artifact}
    service._save(stored)

    calls = []

    class FakeRuntime:
        sessions = {}

        async def command(self, project_id, name, args):
            calls.append('browser')
            return {'status': 'acknowledged', 'command': name, 'result': {}}

    async def fake_remote(project, name, artifact=None):
        calls.append('remote-qemu')
        return {'status': 'acknowledged', 'command': name, 'result': {}}

    service.runtime = FakeRuntime()
    monkeypatch.setattr('backend.wireup.simulation.remote_projects.remote_projects.command', fake_remote)
    configured = BOARD_CONFIG[board]['simulation']

    async def run():
        return await service.command(project['id'], 'run_simulation', {}, project['runtime_token'])

    if configured == 'unavailable':
        # No reachable runtime for this board: refuse instead of quietly using QEMU.
        with pytest.raises(HTTPException) as error:
            asyncio.run(run())
        assert error.value.status_code == 503
        assert calls == []
    else:
        asyncio.run(run())
        assert calls == ['remote-qemu' if configured == 'remote' else 'browser']


def test_production_browser_runtime_socket_connects_without_an_authorization_header(service):
    """Regression: a deployed browser must be able to attach the runtime socket.

    Browsers cannot set an Authorization header on a WebSocket handshake, so the
    deployment bearer token can never reach this route. It authenticates with the
    per-project runtime token instead; before this test the ingress answered 401 and
    uvicorn logged "connection rejected (403 Forbidden)" for every retry.
    """
    from backend.wireup.core.security import SecurityMiddleware

    project = service.create_project(board='arduino-uno')
    app = FastAPI()
    app.include_router(create_router(service))
    guarded = SecurityMiddleware(app, production=True, access_token='deploy-token',
                                 allowed_origins=['https://frontend.example'])
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with TestClient(guarded) as deployed:
        # Browser-style handshake: origin header, runtime token in the query string,
        # no Authorization header at all.
        with deployed.websocket_connect(url, headers={'origin': 'https://frontend.example'}) as websocket:
            assert websocket.receive_json()['type'] == 'runtime_connected'
            websocket.send_json({'type': 'ping'})
            assert websocket.receive_json() == {'type': 'pong'}
        # A foreign Origin is still refused, and the token is still required.
        with pytest.raises(WebSocketDisconnect) as error:
            with deployed.websocket_connect(url, headers={'origin': 'https://evil.example'}):
                pass
        assert error.value.code in (4401, 4403)
        with pytest.raises(WebSocketDisconnect) as error:
            with deployed.websocket_connect(
                    f'/api/hardware/project/{project["id"]}/runtime?token=wrong',
                    headers={'origin': 'https://frontend.example'}):
                pass
        assert error.value.code == 4403
        # Ordinary API routes on the same deployment still demand the bearer token.
        assert deployed.get('/api/hardware/projects', headers={'origin': 'https://frontend.example'}).status_code == 401
        assert deployed.get('/api/hardware/projects',
                            headers={'origin': 'https://frontend.example',
                                     'authorization': 'Bearer deploy-token'}).status_code == 200


def test_runtime_websocket_answers_heartbeat(client, service):
    project = service.create_project(board='arduino-uno')
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        assert websocket.receive_json()['type'] == 'runtime_connected'
        websocket.send_json({'type': 'ping'})
        assert websocket.receive_json() == {'type': 'pong'}
        # A heartbeat is not an acknowledgement and must leave pending commands alone.
        assert service.runtime.pending[project['id']] == {}


def test_runtime_websocket_reports_project_missing_after_storage_reset(client, service):
    project = service.create_project(board='arduino-uno')
    # Ephemeral hosting wipes project files on restart/redeploy: the browser must see
    # 4404 (project gone) and not a generic disconnect, because retrying cannot help.
    service._path(project['id']).unlink()
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'):
            pass
    assert error.value.code == 4404


def test_runtime_restores_a_database_backed_project_after_a_disk_wipe(client, service, monkeypatch):
    """A restart/redeploy wipes backend/data/hardware but Postgres keeps the project.

    The runtime socket and the command route must rebuild the JSON copy instead of
    reporting 4404/404, otherwise a project that still exists can never be simulated.
    """
    project = service.create_project(board='arduino-uno')
    stored = service._load(project['id'])

    async def load_from_db(project_id, user_id=None):
        return copy.deepcopy(stored) if project_id == project['id'] else None

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    service._path(project['id']).unlink()  # ephemeral disk wiped

    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        assert websocket.receive_json()['type'] == 'runtime_connected'
        assert service._path(project['id']).is_file()


def test_project_missing_everywhere_still_reports_4404(client, service, monkeypatch):
    project = service.create_project(board='arduino-uno')

    async def load_from_db(project_id, user_id=None):
        return None

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    service._path(project['id']).unlink()
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'):
            pass
    assert error.value.code == 4404


def test_websocket_command_acknowledgement_ownership_and_rejection(client, service):
    project = service.create_project(board='arduino-uno')
    command(client, project, 'compile_firmware')
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        assert websocket.receive_json()['type'] == 'runtime_connected'
        # One runtime per project. A second connection (a page reload, or the
        # same project open in two tabs) takes over: the previous socket is
        # closed with 4410 rather than being refused, so a reload can always
        # reattach instead of being locked out by its own stale session.
        # A wrong runtime token is refused before the socket is accepted, so a
        # stranger cannot attach to — or drive — someone else's simulation.
        with pytest.raises(WebSocketDisconnect) as error:
            with client.websocket_connect(url.replace(project['runtime_token'], 'not-the-token')):
                pass
        assert error.value.code == 4403
        with ThreadPoolExecutor() as pool:
            for name in ('run_simulation', 'read_simulation_results', 'stop_simulation'):
                response = pool.submit(command, client, project, name, None, project['runtime_token'])
                message = websocket.receive_json()
                assert message['name'] == name
                if name == 'run_simulation':
                    assert message['args']['artifact']['hex'] == ':00000001FF\n'
                websocket.send_json({'type': 'ack', 'id': 'wrong-id', 'ok': True, 'result': {'fake': True}})
                websocket.send_json({'type': 'ack', 'id': message['id'], 'ok': True, 'result': {'serial': 'real browser result'}})
                result = response.result().json()
                assert result['status'] == 'acknowledged'
                assert result['result']['serial'] == 'real browser result'
            response = pool.submit(command, client, project, 'run_simulation', None, project['runtime_token'])
            message = websocket.receive_json()
            websocket.send_json({'type': 'ack', 'id': message['id'], 'ok': False, 'error': 'Emulator failed'})
            assert response.result().status_code == 502


def test_runtime_reconnect_takes_over_the_session():
    """One runtime per project: a reconnect replaces the previous socket.

    A browser reload used to be locked out by its own dead session (the second
    connection was refused), which left the workspace with a runtime it could
    never talk to again. Taking over is the opposite choice, and it is what
    `RuntimeBridge.attach` implements — asserted here at the unit level
    because two live websockets on one TestClient cannot be driven at once.
    """

    class FakeSocket:
        def __init__(self):
            self.closed = None
            self.sent = []

        async def close(self, code=1000, reason=''):
            self.closed = (code, reason)

        async def send_json(self, payload):
            self.sent.append(payload)

    bridge = RuntimeBridge(timeout=0.2)
    first, second = FakeSocket(), FakeSocket()
    asyncio.run(bridge.attach('project-1', first))
    asyncio.run(bridge.attach('project-1', second))
    assert bridge.sessions['project-1'] is second
    assert first.closed == (4410, 'Replaced by new connection')
    assert second.closed is None


def test_runtime_timeout_and_disconnect(client, service):
    project = service.create_project(board='arduino-uno')
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        websocket.receive_json()
        assert command(client, project, 'read_simulation_results', token=project['runtime_token']).status_code == 504
        assert service.runtime.pending[project['id']] == {}
        with ThreadPoolExecutor() as pool:
            response = pool.submit(command, client, project, 'stop_simulation', None, project['runtime_token'])
            websocket.receive_json()
            websocket.close()
            assert response.result().status_code == 503


def test_undo_persists_to_the_database(service, monkeypatch):
    """Regression: 'undo' was missing from the hard-coded persist list.

    It rewrites the JSON mirror (firmware, components, wires) while the database kept
    the old row, and the 2 s poll reads the database first. The UI was therefore served
    a project that differed from the one the browser runtime was executing, which looked
    exactly like "the circuit or firmware changed, so the simulation stopped".
    """
    project = service.create_project(board='arduino-uno')
    user = 'a' * 32
    saved = []

    async def load_from_db(project_id, user_id=None):
        # Simulate a stale row: report the revision we last persisted.
        row = saved[-1] if saved else None
        return copy.deepcopy(row) if row is not None else None

    async def save_to_db(project_dict, user_id):
        saved.append(copy.deepcopy(project_dict))
        return True

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr(service, '_save_to_db', save_to_db)

    async def run():
        await service.command_multitenant(project['id'], 'generate_firmware',
                                          {'source': 'void setup(){}\nvoid loop(){}\n'},
                                          project['runtime_token'], user)
        first = service._load(project['id'])
        await service.command_multitenant(project['id'], 'undo', {}, project['runtime_token'], user)
        return first, service._load(project['id'])

    before_undo, after_undo = asyncio.run(run())
    assert saved, 'a mutation must be persisted'
    assert saved[-1]['revision'] == after_undo['revision'], 'undo must reach the database'
    assert saved[-1]['firmware'] == after_undo['firmware'], 'the undone firmware must be persisted'
    assert after_undo['revision'] != before_undo['revision']


def test_read_only_commands_do_not_write_the_database(service, monkeypatch):
    project = service.create_project(board='arduino-uno')
    saved = []

    async def load_from_db(project_id, user_id=None):
        return service._load(project_id)

    async def save_to_db(project_dict, user_id):
        saved.append(project_dict['revision'])
        return True

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr(service, '_save_to_db', save_to_db)
    asyncio.run(service.command_multitenant(project['id'], 'read_project', {}, project['runtime_token'], 'a' * 32))
    assert saved == []


def test_a_compile_reaches_the_database_so_the_artifact_is_never_stale(service, monkeypatch):
    """Regression: the server log showed three successful compiles and no Run at all.

    compile_firmware writes project['compiler'] and the JSON mirror but is not a mutation,
    so it does not bump project['revision']. Persistence keyed on the revision therefore
    dropped every compile result: Postgres kept the pre-compile row, get_project_multitenant
    served it back (the mirror-wins repair only fires when the mirror revision is higher),
    the client's artifact-is-current test never passed, and the Run button stayed disabled
    with "Compile the current firmware for this board before running".

    Hosted disks are ephemeral, so this also meant a flash request after a restart had no
    artifact to serve.
    """
    project = service.create_project(board='arduino-uno')
    user = 'a' * 32
    saved = []
    mirror = copy.deepcopy(service._load(project['id']))
    mirror['_user_id'] = user
    service._save(mirror)
    saved.append(copy.deepcopy(mirror))

    async def load_from_db(project_id, user_id=None):
        return copy.deepcopy(saved[-1])

    async def save_to_db(project_dict, user_id):
        saved.append(copy.deepcopy(project_dict))
        return True

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr(service, '_save_to_db', save_to_db)

    async def run():
        await service.command_multitenant(project['id'], 'compile_firmware', {}, project['runtime_token'], user)
        return await service.get_project_multitenant(project['id'], user)

    served = asyncio.run(run())
    assert served['revision'] == project['revision'], 'compiling is not a mutation'
    # Exactly what the workspace's artifactIsCurrent() checks before it enables Run.
    compiler = served.get('compiler') or {}
    artifact = compiler.get('artifact') or {}
    assert compiler.get('status') in ('simulation_ready', 'compilation_complete'), \
        'the client needs a completed compile status'
    assert artifact, 'the compile result must survive the round trip to Postgres'
    assert artifact['source_revision'] == served['firmware']['revision'], \
        'a stale artifact keeps the Run button disabled forever'
    assert artifact['board'] == served['board']


def test_a_compiled_artifact_survives_a_disk_wipe(client, service, monkeypatch):
    """The hex lived only in the ephemeral mirror, so a redeploy made Flash/download 404.

    The artifact route falls back to the project row, which can only serve the artifact if
    the compile was persisted in the first place.
    """
    project = service.create_project(board='arduino-uno')
    row = {'data': None}

    async def load_from_db(project_id, user_id=None):
        return copy.deepcopy(row['data']) if row['data'] is not None else None

    async def save_to_db(project_dict, user_id):
        row['data'] = copy.deepcopy(project_dict)
        return True

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr(service, '_save_to_db', save_to_db)
    asyncio.run(service.command_multitenant(project['id'], 'compile_firmware', {},
                                            project['runtime_token'], 'a' * 32))
    assert row['data'] and row['data']['compiler']['artifact'], 'the compile must reach the row'

    service._path(project['id']).unlink()  # redeploy wipes backend/data/hardware
    response = client.get(f'/api/hardware/project/{project["id"]}/artifacts/test-artifact')
    assert response.status_code == 200
    assert response.text == ':00000001FF\n'


def test_stale_database_copy_is_repaired_from_the_newer_mirror(service, monkeypatch):
    """An already-drifted row must heal on read instead of serving stale firmware."""
    project = service.create_project(board='arduino-uno')
    user = 'a' * 32
    service._save(service._load(project['id']))  # mirror = revision 1
    stale_row = copy.deepcopy(service._load(project['id']))
    service._load(project['id'])

    # Move the mirror ahead, as an un-persisted mutation would.
    mirror = service._load(project['id'])
    mirror['revision'] = 7
    mirror['firmware']['revision'] = 4
    mirror['firmware']['source'] = 'void setup(){} void loop(){}' + chr(10)
    mirror['_user_id'] = user
    service._save(mirror)
    service._write_project_source(mirror, mirror['firmware']['source'])

    repaired = []

    async def load_from_db(project_id, user_id=None):
        return copy.deepcopy(stale_row)

    async def save_to_db(project_dict, user_id):
        repaired.append(project_dict['revision'])
        return True

    monkeypatch.setattr(service, '_load_from_db', load_from_db)
    monkeypatch.setattr(service, '_save_to_db', save_to_db)
    served = asyncio.run(service.get_project_multitenant(project['id'], user))
    assert served['revision'] == 7
    assert served['firmware']['revision'] == 4
    assert repaired == [7], 'the stale row must be repaired'


def test_browser_diagnostics_are_logged_with_the_project_and_token(client, service, caplog):
    """The simulator runs in the page, so its failures only reach the log by reporting."""
    import logging as _logging
    project = service.create_project(board='arduino-uno')
    body = {'runtime_token': project['runtime_token'],
            'summary': {'board': 'arduino-uno', 'running': False, 'progress': 'stalled'},
            'events': [{'at': 120, 'level': 'error', 'code': 'emulator-halt', 'detail': 'TypeError: boom'},
                       {'at': 130, 'level': 'warn', 'code': 'socket-close', 'detail': 'code=1006'}]}
    with caplog.at_level(_logging.INFO, logger='wireup.browser'):
        response = client.post(f'/api/hardware/project/{project["id"]}/diagnostics', json=body)
    assert response.status_code == 200
    assert response.json() == {'accepted': 2}
    assert 'browser diagnostics' in caplog.text
    assert 'emulator-halt' in caplog.text and 'TypeError: boom' in caplog.text
    assert 'board=arduino-uno' in caplog.text


def test_browser_diagnostics_require_the_project_runtime_token(client, service):
    project = service.create_project(board='arduino-uno')
    response = client.post(f'/api/hardware/project/{project["id"]}/diagnostics',
                           json={'runtime_token': 'wrong', 'summary': {}, 'events': []})
    assert response.status_code == 403


def test_browser_diagnostics_are_bounded_and_rate_limited(client, service):
    project = service.create_project(board='arduino-uno')
    url = f'/api/hardware/project/{project["id"]}/diagnostics'

    def report(events):
        return client.post(url, json={'runtime_token': project['runtime_token'], 'summary': {}, 'events': events})

    # An oversized batch is refused rather than written to the log.
    too_many = [{'at': index, 'level': 'info', 'code': 'tick'} for index in range(41)]
    assert report(too_many).status_code == 400
    # A client that keeps hammering is throttled, so the log cannot be amplified.
    codes = [report([{'at': 1, 'level': 'warn', 'code': 'tick'}]).status_code for _ in range(21)]
    assert codes[-1] == 429
    assert codes[0] == 200


def test_every_command_and_refusal_is_logged(client, service, caplog):
    """The server log must answer "was Run even sent?" without a browser console."""
    import logging as _logging
    project = service.create_project(board='arduino-uno')
    with caplog.at_level(_logging.INFO, logger='wireup.command'):
        # A read-only command is logged on arrival.
        response = client.post(f'/api/hardware/project/{project["id"]}/command',
                               json={'name': 'read_project', 'args': {}, 'runtime_token': project['runtime_token']})
        assert response.status_code == 200
        assert 'command read_project' in caplog.text
        # A refusal is logged with the status, and still returned to the client.
        refused = client.post(f'/api/hardware/project/{project["id"]}/command',
                              json={'name': 'run_simulation', 'args': {}, 'runtime_token': project['runtime_token']})
        assert refused.status_code == 409
        assert 'command run_simulation refused' in caplog.text and '409' in caplog.text


def test_relay_without_an_attached_socket_is_logged(service, caplog):
    """An unattached workspace used to fail silently with 503."""
    import logging as _logging
    project = service.create_project(board='arduino-uno')
    with caplog.at_level(_logging.WARNING, logger='wireup.runtime'):
        with pytest.raises(HTTPException) as error:
            asyncio.run(service.runtime.command(project['id'], 'read_simulation_results', {}))
    assert error.value.status_code == 503
    assert 'no browser runtime is attached' in caplog.text


def test_missing_compiler(service, monkeypatch):
    monkeypatch.delenv('REMOTE_COMPILE_URL', raising=False)
    # ArduinoCompiler falls back to PATH and ARDUINO_CLI_PATH when the explicit
    # executable is missing; hide both so this really is a "no toolchain" run.
    monkeypatch.delenv('ARDUINO_CLI_PATH', raising=False)
    monkeypatch.setenv('PATH', '')
    service.compiler = ArduinoCompiler(executable='Z:/missing/arduino-cli.exe')
    assert service.compiler.executable is None
    project = service.create_project(board='arduino-uno')
    with pytest.raises(HTTPException) as error:
        asyncio.run(service.command(project['id'], 'compile_firmware'))
    assert error.value.status_code == 503
    # The message must name both supported fixes: the failure is otherwise a dead
    # end on a deployed backend that has neither a toolchain nor a compiler URL.
    assert 'REMOTE_COMPILE_URL' in error.value.detail and 'ARDUINO_CLI_PATH' in error.value.detail
    assert service.get_project(project['id'])['compiler']['errors']


def test_run_without_an_artifact_is_refused_and_logged(service, caplog):
    import logging as _logging
    project = service.create_project(board='arduino-uno')
    with caplog.at_level(_logging.WARNING, logger='wireup.runtime'):
        with pytest.raises(HTTPException) as error:
            asyncio.run(service.command(project['id'], 'run_simulation', {}, project['runtime_token']))
    assert error.value.status_code == 409
    assert 'no compiled artifact' in caplog.text


def test_catalog_properties_are_normalized_and_validated(client, service):
    project = service.create_project(board='arduino-uno')
    added = command(client, project, 'add_component', {'id': 'led1', 'type': 'led',
                                                     'properties': {'brightness': 0.5, 'value': True, 'color': 'green'}})
    assert added.status_code == 200
    assert added.json()['components'][1]['properties']['brightness'] == 0.5
    assert command(client, project, 'modify_component', {'id': 'led1', 'properties': {'color': 'invalid'}}).status_code == 400
    assert command(client, project, 'modify_component', {'id': 'led1', 'properties': {'value': 'true'}}).status_code == 400
    assert command(client, project, 'calculator', {'expression': '1000 / 220'}).json()['result'] == 1000 / 220
    assert command(client, project, 'search_components', {'query': 'led', 'limit': 2}).status_code == 200


def test_runtime_tokens_cannot_cross_projects(client, service):
    first, second = service.create_project(board='arduino-uno'), service.create_project(board='arduino-uno')
    response = command(client, second, 'stop_simulation', token=first['runtime_token'])
    assert response.status_code == 403
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(f'/api/hardware/project/{second["id"]}/runtime?token={first["runtime_token"]}'):
            pass
    assert error.value.code == 4403


def test_revision_compare_and_swap_is_atomic(service):
    project = service.create_project(board='arduino-uno')
    def mutate(component_id):
        try:
            return asyncio.run(service.command(project['id'], 'add_component',
                                                {'id': component_id, 'type': 'led', 'expected_revision': 1}))
        except HTTPException as error:
            return error.status_code
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(mutate, ['led1', 'led2']))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert results.count(409) == 1
    assert service.get_project(project['id'])['revision'] == 2


@pytest.mark.parametrize('board,valid,invalid', [('arduino-nano', 'A7', 'A8'),
                                                ('arduino-mega', '53', '54'),
                                                ('pi-pico', 'GP28', 'GP25')])
def test_supported_board_projects_and_pins(client, service, board, valid, invalid):
    response = client.post('/api/hardware/projects', json={'board': board})
    assert response.status_code == 200
    project = response.json()
    assert project['components'][0]['type'] == board
    assert HardwareService(service.data_dir).get_project(project['id'])['board'] == board
    command(client, project, 'add_component', {'id': 'led1', 'type': 'led'})
    wire = {'from': {'component': 'board', 'pin': valid}, 'to': {'component': 'led1', 'pin': 'A'}}
    assert command(client, project, 'connect_wire', wire).status_code == 200
    wire['from']['pin'] = invalid
    assert command(client, project, 'connect_wire', wire).status_code == 400
    assert command(client, project, 'add_component', {'type': 'arduino-nano'}).status_code == 409


def test_exact_board_catalog_and_legacy_uno_alias(client, service):
    catalog = service.catalog
    assert set(BOARD_CONFIG) == {'arduino-uno', 'arduino-nano', 'arduino-mega', 'pi-pico', 'pi-pico-w',
                                 'esp32-devkit-v1', 'esp32-devkit-c-v4', 'esp32-s3', 'esp32-c3',
                                 'raspberry-pi-3', 'raspberry-pi-4', 'raspberry-pi-5'}
    assert 'GND.5' in catalog.components['arduino-mega']['pins']
    assert 'RESET.3' in catalog.components['arduino-nano']['pins']
    assert len(catalog.components['pi-pico']['pins']) == 40
    assert 'GP23' not in catalog.components['pi-pico']['pins']
    assert 'AGND' not in catalog.components['pi-pico']['pins']
    assert catalog.components['esp32-devkit-v1']['simulation'] in ('remote', 'unavailable')
    for board in BOARD_CONFIG:
        assert catalog.components[board]['supported_board']
        assert catalog.components[board]['tagName'] == BOARD_CONFIG[board]['tagName']
    project = service.create_project(board='arduino-uno')
    command(client, project, 'add_component', {'id': 'led1', 'type': 'led'})
    response = command(client, project, 'connect_wire', {'from': {'component': 'board', 'pin': 'D13'},
                                                       'to': {'component': 'led1', 'pin': 'A'}})
    assert response.json()['wires'][0]['from']['pin'] == '13'


@pytest.mark.parametrize('board', ['arduino-nano', 'arduino-mega', 'pi-pico'])
def test_multiboard_runtime_artifact_bridge(client, service, board):
    project = service.create_project(board=board)
    compiled = command(client, project, 'compile_firmware').json()
    artifact = compiled['artifact']
    download = client.get(artifact['url'])
    if board == 'pi-pico':
        assert artifact['format'] == 'bin'
        assert download.content == base64.b64decode(artifact['bin'])
        assert download.headers['content-type'] == 'application/octet-stream'
        assert 'sketch.ino.bin' in download.headers['content-disposition']
    else:
        assert artifact['format'] == 'hex'
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        websocket.receive_json()
        with ThreadPoolExecutor() as pool:
            response = pool.submit(command, client, project, 'run_simulation', None, project['runtime_token'])
            message = websocket.receive_json()
            assert message['args']['project']['board'] == board
            assert 'runtime_token' not in message['args']['project']
            assert message['args']['artifact']['format'] == artifact['format']
            websocket.send_json({'type': 'ack', 'id': message['id'], 'ok': True, 'result': {'board': board}})
            assert response.result().json()['result']['board'] == board


def test_local_only_token_exposure(client, service):
    project = service.create_project(board='arduino-uno')
    path = f'/api/hardware/projects/{project["id"]}'
    response = client.get(path)
    assert response.json()['runtime_token'] == project['runtime_token']
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['referrer-policy'] == 'no-referrer'
    assert 'runtime_token' not in client.get('/api/hardware/projects').text
    assert client.get(path, headers={'Origin': 'https://evil.example'}).status_code == 403
    assert client.get(path, headers={'Host': 'evil.example'}).status_code == 403
    assert client.get(path, headers={'Origin': 'null'}).status_code == 403
    assert client.get(path, headers={'Origin': 'http://localhost:5173'}).status_code == 200
    app = FastAPI()
    app.include_router(create_router(service))
    with TestClient(app, client=('203.0.113.5', 50000)) as remote:
        assert remote.get(path).status_code == 403
        assert remote.post('/api/hardware/projects', json={}).status_code == 403
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect(f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}',
                                      headers={'Origin': 'https://evil.example'}):
            pass
    assert error.value.code == 4403


class FakeStream:
    def __init__(self, data):
        self.data = data

    async def read(self, size):
        data, self.data = self.data[:size], self.data[size:]
        return data


class FakeProcess:
    pid = 99999999
    def __init__(self, code=1, output=b'', hang=False):
        self.stdout = FakeStream(output)
        self.stderr = FakeStream(b'sketch.ino:2: error: bad syntax\n')
        self.returncode = None
        self.code = code
        self.hang = hang
        self.killed = False
        self.done = asyncio.Event()

    async def wait(self):
        if self.hang:
            await self.done.wait()
        self.returncode = self.code
        return self.code

    def kill(self):
        self.killed = True
        self.done.set()


def test_compiler_failure_diagnostics_no_shell(tmp_path, monkeypatch):
    # These assertions stub the local CLI; a .env loaded by another test module
    # must not silently send this AVR board to the hosted compiler instead.
    monkeypatch.delenv('REMOTE_COMPILE_URL', raising=False)
    executable = tmp_path / 'arduino-cli.exe'
    executable.touch()
    process = FakeProcess()
    captured = {}
    async def launch(*args, **kwargs):
        captured.update(args=args, kwargs=kwargs)
        return process
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    project = HardwareService(tmp_path / 'projects').create_project(board='arduino-uno')
    result = asyncio.run(ArduinoCompiler(executable=str(executable)).compile(project))
    assert result['status'] == 'error'
    assert 'bad syntax' in result['errors'][0]
    assert result['artifact'] is None
    assert captured['args'][1:4] == ('compile', '--fqbn', 'arduino:avr:uno')
    assert 'shell' not in captured['kwargs']
    assert not Path(captured['args'][-1]).exists()


@pytest.mark.parametrize('mode,status', [('timeout', 504), ('output', 502), ('cancel', None)])
def test_compiler_timeout_output_limit_and_cancellation(tmp_path, monkeypatch, mode, status):
    monkeypatch.delenv('REMOTE_COMPILE_URL', raising=False)
    executable = tmp_path / 'arduino-cli.exe'
    executable.touch()
    process = FakeProcess(output=b'x' * 100 if mode == 'output' else b'', hang=True)
    async def launch(*args, **kwargs):
        return process
    async def terminate(self, proc):
        proc.kill()
        await proc.wait()
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    monkeypatch.setattr(ArduinoCompiler, '_terminate', terminate)
    project = HardwareService(tmp_path / 'projects').create_project(board='arduino-uno')
    compiler = ArduinoCompiler(executable=str(executable), timeout=0.03, output_limit=20 if mode == 'output' else 1000)
    async def run():
        task = asyncio.create_task(compiler.compile(project))
        if mode == 'cancel':
            await asyncio.sleep(0.005)
            task.cancel()
        await task
    with pytest.raises(asyncio.CancelledError if mode == 'cancel' else HTTPException) as error:
        asyncio.run(run())
    if status:
        assert error.value.status_code == status
    assert process.killed


@pytest.mark.parametrize('valid,status', [(True, None), (False, 502)])
def test_pico_compiler_artifact_loader_contract(tmp_path, monkeypatch, valid, status):
    executable = tmp_path / 'arduino-cli.exe'
    executable.touch()
    binary = bytearray(512)
    if valid:
        binary[256:260] = (0x20041000).to_bytes(4, 'little')
        binary[260:264] = (0x10000101).to_bytes(4, 'little')
    captured = {}
    async def launch(*args, **kwargs):
        captured['args'] = args
        captured['source'] = (Path(args[-1]) / 'sketch.ino').read_text(encoding='utf-8')
        output = Path(args[args.index('--output-dir') + 1])
        output.mkdir()
        (output / 'sketch.ino.bin').write_bytes(binary)
        return FakeProcess(code=0)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    project = HardwareService(tmp_path / 'projects').create_project(board='pi-pico')
    compiler = ArduinoCompiler(executable=str(executable))
    if status:
        with pytest.raises(HTTPException) as error:
            asyncio.run(compiler.compile(project))
        assert error.value.status_code == status
    else:
        result = asyncio.run(compiler.compile(project))
        assert base64.b64decode(result['artifact']['bin']) == binary
        assert result['compile_source'] == captured['source'] == '#define Serial Serial1\n' + DEFAULT_SOURCE
    assert captured['args'][3] == 'rp2040:rp2040:rpipico'


@pytest.mark.parametrize('board', [key for key, config in BOARD_CONFIG.items() if config['compile']])
def test_real_arduino_cli_blink(tmp_path, board):
    compiler = ArduinoCompiler()
    if not compiler.executable:
        pytest.skip('Arduino CLI is not installed.')
    service = HardwareService(tmp_path / 'real', compiler=compiler)
    project = service.create_project(board=board)
    result = asyncio.run(service.command(project['id'], 'compile_firmware'))
    config = BOARD_CONFIG[board]
    assert result['status'] == ('simulation_ready' if config['simulation'] == 'browser' else 'compilation_complete'), result['stderr']
    assert result['fqbn'] == config['fqbn']
    assert result['artifact']['format'] == config['format']
    if config['runtime'] == 'rp2040js':
        binary = base64.b64decode(result['artifact']['bin'], validate=True)
        assert len(binary) > 264
        assert result['artifact']['load_address'] == 0x10000000
        assert result['compile_source'] == '#define Serial Serial1\n' + DEFAULT_SOURCE
        stack = int.from_bytes(binary[256:260], 'little')
        entry = int.from_bytes(binary[260:264], 'little')
        assert 0x20000000 <= stack <= 0x20042000
        assert entry & 1 and 0x10000100 <= entry < 0x10200000
    elif config.get('chip'):
        binary = base64.b64decode(result['artifact']['bin'], validate=True)
        assert len(binary) == 4 * 1024 * 1024
        assert binary[config['bootloader_offset']] == binary[0x10000] == 0xe9
        assert binary[0x8000:0x8002] == b'\xaa\x50'
        assert result['artifact']['load_address'] == 0
        assert result['artifact']['image_kind'] == 'merged-flash'
        assert result['compile_source'] == project['firmware']['source']
    else:
        assert result['artifact']['hex'].startswith(':')
        assert ':00000001FF' in result['artifact']['hex']
    assert result['artifact']['source_revision'] == 1
    assert result['source'] == DEFAULT_BOARD_SOURCES.get(board, DEFAULT_SOURCE)


def test_observation_tools_translate_the_browser_runtime_without_mutating(client, service):
    project = service.create_project(board='arduino-uno')
    command(client, project, 'compile_firmware')
    snapshot = {
        'running': True, 'engine': 'Velxio AVRSimulator / avr8js', 'simulated_ms': 2000.0,
        'serial': 'ready\n', 'pins': {'D13': {'level': True, 'drive': '1'}},
        'samples': [{'pin': 'D13', 'level': True, 'time_ms': 0.0},
                    {'pin': 'D13', 'level': False, 'time_ms': 500.0},
                    {'pin': 'D13', 'level': True, 'time_ms': 1000.0},
                    {'pin': 'D13', 'level': False, 'time_ms': 1500.0},
                    {'pin': 'D13', 'level': True, 'time_ms': 2000.0}],
        'peripherals': {}, 'support_warnings': [], 'dropped_samples': 0,
    }
    url = f'/api/hardware/project/{project["id"]}/runtime?token={project["runtime_token"]}'
    with client.websocket_connect(url) as websocket:
        assert websocket.receive_json()['type'] == 'runtime_connected'
        with ThreadPoolExecutor() as pool:
            for name, args, read in (
                ('read_serial', None, {'pin': None, 'sample_limit': 512}),
                ('probe_pin', {'pin': 'D13'}, {'pin': 'D13', 'sample_limit': 512}),
                ('read_instruments', None, {'pin': None, 'sample_limit': 512}),
                ('verify_behavior', {'assertions': [{'kind': 'pin_frequency', 'pin': 'D13', 'frequency_hz': 1.0}]},
                 {'pin': None, 'sample_limit': 512}),
            ):
                response = pool.submit(command, client, project, name, args, project['runtime_token'])
                message = websocket.receive_json()
                assert message['name'] == 'read_simulation_results' and message['args'] == read
                websocket.send_json({'type': 'ack', 'id': message['id'], 'ok': True, 'result': snapshot})
                payload = response.result().json()
                assert payload['status'] == 'ok'
                if name == 'read_serial':
                    assert payload['text'] == 'ready\n' and payload['cursor'] == 6
                if name == 'probe_pin':
                    assert payload['frequency_hz'] == 1.0
                if name == 'read_instruments':
                    assert payload['driven_pins'] == {'D13': {'level': True, 'drive': '1'}}
                if name == 'verify_behavior':
                    assert payload['verified'] is True
    assert service.get_project(project['id'])['revision'] == 1


def test_production_tenant_routes_reject_ownerless_legacy_project_mirrors(service, monkeypatch):
    """A JSON project with no recorded tenant must not be adopted by any account."""
    import asyncio
    from fastapi import HTTPException

    project = service.create_project(board='arduino-uno')
    monkeypatch.setenv('WIREUP_DEPLOYMENT', 'production')

    async def no_database_row(project_id, user_id=None):
        return None

    monkeypatch.setattr(service, '_load_from_db', no_database_row)
    with pytest.raises(HTTPException) as read_error:
        asyncio.run(service.get_project_multitenant(project['id'], '12345678-1234-5678-1234-567812345678'))
    assert read_error.value.status_code == 404
    with pytest.raises(HTTPException) as write_error:
        asyncio.run(service.command_multitenant(
            project['id'], 'generate_firmware', {'source': 'void setup(){} void loop(){}'},
            project['runtime_token'], '12345678-1234-5678-1234-567812345678',
        ))
    assert write_error.value.status_code == 404


@pytest.mark.parametrize('board_id,expected', [
    ('arduino-uno', True),
    ('arduino-nano', True),
    ('arduino-mega', True),
    ('pi-pico', False),
    ('pi-pico-w', False),
    ('esp32-devkit-v1', False),
    ('esp32-devkit-c-v4', False),
    ('esp32-s3', False),
    ('esp32-c3', False),
])
def test_remote_compiler_supports_only_avr_boards(board_id, expected):
    """Pico/ESP32 must never be routed to the AVR-only hosted compiler."""
    assert remote_compiler_supports(BOARD_CONFIG[board_id]) is expected


def test_remote_url_does_not_hijack_pico_compilation(service, monkeypatch, tmp_path):
    """A configured REMOTE_COMPILE_URL must not block Pico/ESP32 compilation."""
    monkeypatch.setenv('REMOTE_COMPILE_URL', 'https://compiler.example.onrender.com')
    monkeypatch.delenv('ARDUINO_CLI_PATH', raising=False)
    monkeypatch.setenv('PATH', '')
    compiler = ArduinoCompiler(executable=str(tmp_path / 'missing-arduino-cli'))
    assert compiler.executable is None
    calls = []

    async def remote_should_not_run(*args, **kwargs):
        calls.append('remote')
        raise AssertionError('Pico/ESP32 was sent to the AVR-only compiler')

    monkeypatch.setattr(compiler, '_compile_remote', remote_should_not_run)
    project = service.create_project(board='pi-pico')
    with pytest.raises(HTTPException) as error:
        asyncio.run(compiler.compile(project))
    assert calls == []
    assert error.value.status_code == 503
    assert 'local Arduino CLI' in error.value.detail
    assert 'rp2040:rp2040' in error.value.detail


def test_remote_url_is_still_used_for_avr(service, monkeypatch, tmp_path):
    """AVR boards keep using the free hosted compiler when it is configured."""
    monkeypatch.setenv('REMOTE_COMPILE_URL', 'https://compiler.example.onrender.com')
    compiler = ArduinoCompiler(executable=str(tmp_path / 'missing-arduino-cli'))

    async def fake_remote(project, board, url, config_values=None):
        return {'marker': 'remote', 'board': board['id'], 'url': url}

    monkeypatch.setattr(compiler, '_compile_remote', fake_remote)
    result = asyncio.run(compiler.compile(service.create_project(board='arduino-uno')))
    assert result['marker'] == 'remote'
    assert result['board'] == 'arduino-uno'
