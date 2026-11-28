import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_tools import MCPToolRuntime
from backend.wireup.software.software_box import (
    LocalSoftwareRunner,
    SoftwareBoxBridge,
    SoftwareBoxError,
)
from backend.wireup.software.software_hosting import (
    assemble_companion_bundle,
    create_software_router,
    record_software_diagnostics,
)
from backend.wireup.software.software_verification import analyze_software_contract


@pytest.fixture(autouse=True)
def local_software_box(monkeypatch):
    """Never let a developer's remote Software Box URL enter these tests."""
    monkeypatch.setenv('SOFTWARE_BOX_URL', '')


def load_software_box_app(workspace_root: Path):
    server_path = Path(__file__).resolve().parents[2] / 'deployment' / 'software-box' / 'server.py'
    spec = importlib.util.spec_from_file_location('wireup_software_box_server', server_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.runner = LocalSoftwareRunner(workspace_root)
    return module.app


def test_software_box_dockerfile_copies_all_imported_backend_modules():
    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = repo_root / 'deployment' / 'software-box' / 'Dockerfile'
    copied_sources = {
        line.split()[1]
        for line in dockerfile.read_text(encoding='utf-8').splitlines()
        if line.startswith('COPY backend/')
    }

    required = {
        'backend/__init__.py',
        'backend/wireup/__init__.py',
        'backend/wireup/core/__init__.py',
        'backend/wireup/core/logging_config.py',
        'backend/wireup/core/upstream_errors.py',
        'backend/wireup/software/software_box.py',
    }
    assert required <= copied_sources
    assert all((repo_root / source).is_file() for source in required)


@pytest.fixture()
def hw_service(tmp_path):
    return HardwareService(tmp_path)


@pytest.fixture()
def client(hw_service):
    app = FastAPI()
    app.include_router(create_software_router(hw_service))
    with TestClient(app) as c:
        yield c


def test_software_workspace_crud_and_export(client, hw_service):
    proj = hw_service.create_project('Climate Radar', 'arduino-uno')
    pid = proj['id']

    resp = client.get(f'/api/software/projects/{pid}/software')
    assert resp.status_code == 200
    body = resp.json()
    assert body['project_id'] == pid
    assert {'index.html', 'styles.css', 'app.js', 'protocol.json'}.issubset(body['files'].keys())
    assert 'window.wireup' in body['bundle_html']
    assert 'telemetry' in body['bundle_html']

    # Reject path traversal
    bad = client.put(
        f'/api/software/projects/{pid}/software/files',
        json={'files': {'../secret.js': 'alert(1)'}},
    )
    assert bad.status_code == 400

    # Save HTML + JS + Python server.py
    updated = client.put(
        f'/api/software/projects/{pid}/software/files',
        json={
            'title': 'Thermal Telemetry Studio',
            'baud_rate': 9600,
            'files': {
                'index.html': '<html><head></head><body><canvas id="min-chart"></canvas><canvas id="hr-chart"></canvas><script src="app.js"></script></body></html>',
                'app.js': 'const m = document.getElementById("min-chart"); window.wireup.telemetry.series({ metric: "temperature", bucket: "minute" });',
                'server.py': 'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/api/custom-health")\ndef ok():\n    return {"custom": True}\n',
            },
        },
    )
    assert updated.status_code == 200
    up_body = updated.json()
    assert up_body['has_python_backend'] is True
    assert up_body['software_box']['ok'] is True

    # Proxy to live custom server.py route
    proxied = client.post(
        f'/api/software/projects/{pid}/proxy',
        json={'method': 'GET', 'path': '/api/custom-health'},
    )
    assert proxied.status_code == 200
    assert proxied.json()['status_code'] == 200
    assert proxied.json()['json'] == {'custom': True}

    # Export full repository package (including Dockerfile & src/*)
    exp = client.get(f'/api/software/projects/{pid}/export')
    assert exp.status_code == 200
    deploy_files = exp.json()['deploy_files']
    assert 'index.html' in deploy_files
    assert 'server.py' in deploy_files
    assert 'Dockerfile' in deploy_files
    assert 'vercel.json' in deploy_files
    assert 'hardware/sketch.ino' in deploy_files
    assert 'src/app.js' in deploy_files
    assert 'README.md' in deploy_files


def test_timeseries_telemetry_per_minute_and_per_hour_buckets(tmp_path):
    runner = LocalSoftwareRunner(tmp_path)
    try:
        # Auto-seeded query returns populated per-minute AND per-hour temperature series immediately
        seeded = runner.query_telemetry('proj-tempdemo', metric='temperature', bucket='minute', limit=60, autoseed=True)
        assert seeded['ok'] is True
        assert len(seeded['minute_series']) >= 20
        assert len(seeded['hour_series']) >= 12
        assert seeded['latest'] is not None

        # Ingest live sensor points and verify latest + bucket counts update
        ingested = runner.ingest_telemetry(
            'proj-tempdemo',
            [
                {'metric': 'temperature', 'value': 31.4, 'unit': 'C'},
                {'metric': 'temperature', 'value': 32.1, 'unit': 'C'},
            ],
        )
        assert ingested['inserted'] == 2

        after = runner.query_telemetry('proj-tempdemo', metric='temperature', bucket='hour', limit=24, autoseed=False)
        assert after['latest']['value'] == 32.1
        assert after['points'] == after['hour_series']
    finally:
        runner.shutdown()


def test_contract_guard_catches_baud_dom_and_python_errors(hw_service):
    proj = hw_service.create_project('Contract Guard Test', 'arduino-uno')
    proj['firmware']['source'] = 'void setup() { Serial.begin(115200); }\nvoid loop() { Serial.println("{\\"temp\\":25.2}"); }'

    broken_files = {
        'index.html': '<div id="present-id"></div>',
        'app.js': 'const el = document.getElementById("missing-chart-id");',
        'server.py': 'def broken(:\n    pass\n',
    }
    report = analyze_software_contract(proj, broken_files, baud_rate=9600)
    assert report['ok'] is False
    assert report['verdict'] == 'fail'
    codes = {issue['code'] for issue in report['issues']}
    assert 'BAUD_MISMATCH' in codes
    assert 'DOM_ID_MISSING' in codes
    assert 'PYTHON_SYNTAX_ERROR' in codes

    clean_files = {
        'index.html': '<canvas id="minute-chart"></canvas><canvas id="hour-chart"></canvas>',
        'app.js': 'const a = document.getElementById("minute-chart"); const b = document.getElementById("hour-chart");',
    }
    clean_report = analyze_software_contract(proj, clean_files, baud_rate=115200)
    assert clean_report['ok'] is True
    assert clean_report['verdict'] == 'pass'


def test_mcp_fullstack_verify_and_publish_workflow(client, hw_service):
    runtime = MCPToolRuntime(service=hw_service)

    async def run_flow():
        created = await runtime.dispatch('create_project', {'name': 'Temp Graph Site', 'board': 'arduino-uno'})
        pid = created['project']['id']
        await runtime.dispatch(
            'generate_firmware',
            {
                'source': 'void setup() { Serial.begin(9600); }\nvoid loop() { Serial.println("{\\"temperature\\":24.8}"); delay(1000); }',
            },
        )
        await runtime.dispatch(
            'write_software_file',
            {
                'path': 'index.html',
                'content': '<!DOCTYPE html><html><head></head><body><canvas id="min-canvas"></canvas><canvas id="hr-canvas"></canvas><script src="app.js"></script></body></html>',
                'baud_rate': 9600,
                'title': 'Per-Minute & Per-Hour Temperature Monitor',
            },
        )
        await runtime.dispatch(
            'write_software_file',
            {
                'path': 'app.js',
                'content': (
                    'const c1 = document.getElementById("min-canvas");\n'
                    'const c2 = document.getElementById("hr-canvas");\n'
                    'window.wireup.telemetry.series({ metric: "temperature", bucket: "minute", autoseed: true });\n'
                ),
            },
        )
        contract = await runtime.dispatch('analyze_software_contract', {})
        assert contract['verdict'] == 'pass'

        record_software_diagnostics(pid, [], clear=True)
        verified = await runtime.dispatch('verify_fullstack', {})
        assert verified['ok'] is True
        assert verified['verdict'] == 'pass'

        fresh_slug = f'live-temp-graphs-{uuid.uuid4().hex[:6]}'
        published = await runtime.dispatch(
            'publish_hosted_app',
            {'slug': fresh_slug, 'title': 'Live Temp Graphs'},
        )
        return pid, published

    _pid, published = asyncio.run(run_flow())
    slug = published['slug']

    # Public hosted app + public telemetry endpoints work without auth
    pub = client.get(f'/api/hosted-apps/{slug}')
    assert pub.status_code == 200
    assert 'window.wireup' in pub.json()['bundle_html']

    # By default autoseed=False so nothing is pre-faked without real or requested data
    empty_telem = client.get(f'/api/hosted-apps/{slug}/telemetry?metric=temperature&bucket=minute')
    assert empty_telem.status_code == 200
    assert empty_telem.json()['minute_series'] == []

    seeded_telem = client.get(f'/api/hosted-apps/{slug}/telemetry?metric=temperature&bucket=minute&autoseed=true')
    assert seeded_telem.status_code == 200
    assert len(seeded_telem.json()['minute_series']) >= 20
    assert len(seeded_telem.json()['hour_series']) >= 12


def test_opencode_software_box_computer_interface_tools_and_node_server(monkeypatch, hw_service):
    monkeypatch.setenv('SOFTWARE_BOX_TOKEN', 'secret-box-token-should-never-leak')
    monkeypatch.setenv('JWT_SECRET_KEY', 'secret-jwt-key-should-never-leak-to-child')
    runtime = MCPToolRuntime(service=hw_service)

    async def run_agent_coding_session():
        created = await runtime.dispatch('create_project', {'name': 'Agent Coded App', 'board': 'arduino-uno'})
        pid = created['project']['id']

        # 1. OpenCode runs a command inside Software Box: platform secrets are scrubbed & generated files sync back
        cmd_res = await runtime.dispatch(
            'run_software_command',
            {
                'command': (
                    'python3 -c "import os, pathlib; '
                    'print(\'LEAK:\', bool(os.getenv(\'SOFTWARE_BOX_TOKEN\') or os.getenv(\'JWT_SECRET_KEY\'))); '
                    'pathlib.Path(\'schema.sql\').write_text(\'CREATE TABLE readings(v REAL);\\n\')"'
                ),
            },
        )
        assert cmd_res['ok'] is True
        assert cmd_res['exit_code'] == 0
        assert 'LEAK: False' in cmd_res['stdout']
        assert 'schema.sql' in cmd_res['synced_files']

        schema_file = await runtime.dispatch('read_software_file', {'path': 'schema.sql'})
        assert 'CREATE TABLE readings' in schema_file['content']

        # 2. OpenCode writes a Node.js server (`server.js`) and patches it via `edit_software_file`
        await runtime.dispatch(
            'write_software_file',
            {
                'path': 'server.js',
                'content': (
                    'const http = require("http");\n'
                    'const port = Number(process.env.PORT || 3000);\n'
                    'http.createServer((req, res) => {\n'
                    '  res.writeHead(200, { "Content-Type": "application/json" });\n'
                    '  res.end(JSON.stringify({ engine: "draft", url: req.url }));\n'
                    '}).listen(port, "127.0.0.1");\n'
                ),
            },
        )
        await runtime.dispatch(
            'edit_software_file',
            {
                'path': 'server.js',
                'old': 'engine: "draft"',
                'new': 'engine: "node-live"',
            },
        )

        # Ensure server.js is NOT injected into the browser HTML bundle
        ws = await runtime.dispatch('list_software_files', {})
        assert any(f['path'] == 'server.js' for f in ws['files'])
        proj_files = hw_service.get_project(pid)['software']['files']
        bundled = assemble_companion_bundle(proj_files, title='Node App', board='arduino-uno')
        assert 'http.createServer' not in bundled

        # 3. OpenCode starts/restarts the Node server and probes live HTTP endpoints
        srv = await runtime.dispatch('manage_software_server', {'action': 'restart'})
        assert srv['ok'] is True
        assert srv['running'] is True
        assert srv['backend_mode'] == 'node:server.js'

        probe = await runtime.dispatch(
            'request_software_endpoint',
            {'method': 'GET', 'path': '/api/status?source=opencode'},
        )
        assert probe['status_code'] == 200
        assert probe['json'] == {'engine': 'node-live', 'url': '/api/status?source=opencode'}

        stopped = await runtime.dispatch('manage_software_server', {'action': 'stop'})
        assert stopped['running'] is False

    asyncio.run(run_agent_coding_session())


def test_standalone_software_box_container_server_auth_and_health(monkeypatch, tmp_path):
    monkeypatch.setenv('SOFTWARE_BOX_TOKEN', 't' * 40)
    monkeypatch.setenv('SOFTWARE_BOX_WORKSPACE_ROOT', str(tmp_path))
    box_app = load_software_box_app(tmp_path)

    with TestClient(box_app) as box_client:
        # /health is unauthenticated for Render probes
        h = box_client.get('/health')
        assert h.status_code == 200
        assert h.json()['service'] == 'wireup-software-box'
        assert h.json()['token_configured'] is True

        # Protected endpoints reject missing/wrong bearer token
        unauth = box_client.get('/apps/demo-1/telemetry')
        assert unauth.status_code == 401
        assert box_client.post('/apps/demo-1/exec', json={'command': 'echo hi'}).status_code == 401

        exec_ok = box_client.post(
            '/apps/demo-1/exec',
            json={'command': 'python3 -c "print(21 * 2)"'},
            headers={'Authorization': f"Bearer {'t' * 40}"},
        )
        assert exec_ok.status_code == 200
        assert exec_ok.json()['ok'] is True
        assert exec_ok.json()['stdout'].strip() == '42'

        authed = box_client.get(
            '/apps/demo-1/telemetry?metric=temperature&bucket=minute&autoseed=1',
            headers={'Authorization': f"Bearer {'t' * 40}"},
        )
        assert authed.status_code == 200
        assert len(authed.json()['minute_series']) >= 20
        assert len(authed.json()['hour_series']) >= 12


def test_standalone_bundle_embeds_webserial_and_local_telemetry():
    html = assemble_companion_bundle(
        {'index.html': '<html><head></head><body><h1>Standalone</h1></body></html>'},
        title='Standalone Sensor',
        board='arduino-nano',
        baud_rate=9600,
        standalone=True,
    )
    assert 'navigator.serial.requestPort' in html
    assert 'aggregateBuckets' in html


def test_software_enabled_flag_stays_false_until_requested_or_mcp_software_tool_used(hw_service, client):
    """Hardware-only projects keep software.enabled False; explicit enable or MCP software tools flip it True."""
    proj = hw_service.create_project('LED and Push Button', board='arduino-uno')
    pid = proj['id']

    # Newly created hardware project has no software enabled
    fresh = hw_service.get_project(pid)
    assert fresh.get('software') is None

    # Passive read via GET /api/software/projects/{id}/software does NOT enable or mutate the project
    passive = client.get(f'/api/software/projects/{pid}/software')
    assert passive.status_code == 200
    assert passive.json()['enabled'] is False
    assert hw_service.get_project(pid).get('software') is None

    # Hardware-only MCP tools keep software disabled
    rt = MCPToolRuntime(hw_service)
    asyncio.run(rt.dispatch('select_project', {'project_id': pid}))
    asyncio.run(rt.dispatch('read_project', {}))
    asyncio.run(rt.dispatch('add_component', {'type': 'led', 'x': 360, 'y': 160}))
    assert hw_service.get_project(pid).get('software') is None

    # Calling a software MCP tool automatically marks software.enabled = True
    asyncio.run(rt.dispatch('list_software_files', {}))
    updated = hw_service.get_project(pid)
    assert isinstance(updated.get('software'), dict)
    assert updated['software']['enabled'] is True

    # Explicit POST /api/software/projects/{id}/enable also marks software.enabled = True on a fresh project
    proj2 = hw_service.create_project('Temp Sensor + Website', board='arduino-uno')
    enable_resp = client.post(f"/api/software/projects/{proj2['id']}/enable")
    assert enable_resp.status_code == 200
    assert enable_resp.json()['enabled'] is True
    assert hw_service.get_project(proj2['id'])['software']['enabled'] is True


def test_remote_software_box_cloudflare_challenge_is_reported_without_html(monkeypatch):
    import httpx

    import backend.wireup.software.software_box as software_box

    monkeypatch.setenv('SOFTWARE_BOX_URL', 'https://wireup-software-box.onrender.com')
    original_client = httpx.AsyncClient

    def client_with_challenge(*args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(lambda _request: httpx.Response(
            429,
            text='<!doctype html><title>Just a moment...</title><div>cf-chl</div>',
            headers={'server': 'cloudflare', 'cf-ray': 'software-ray'},
        ))
        return original_client(*args, **kwargs)

    monkeypatch.setattr(software_box.httpx, 'AsyncClient', client_with_challenge)
    with pytest.raises(SoftwareBoxError) as error:
        asyncio.run(SoftwareBoxBridge()._remote_request('GET', '/health', wake_on_cold_start=False))

    assert 'Cloudflare browser challenge' in str(error.value)
    assert 'software-ray' in str(error.value)
    assert 'Just a moment' not in str(error.value)


def test_remote_software_box_unreachable_logs_and_errors_keep_cors_headers(tmp_path, monkeypatch):
    """Regression: unreachable/sleeping SOFTWARE_BOX_URL must never cause a CORS-stripped 500 on /logs or /exec."""
    import httpx

    from backend.app import create_app
    from backend.app import hw_service as global_hw_service

    monkeypatch.setenv('WIREUP_ALLOWED_ORIGINS', 'https://www.wireup.space')
    monkeypatch.setenv('SOFTWARE_BOX_URL', 'https://wireup-software-box.onrender.com')
    monkeypatch.setenv('SOFTWARE_BOX_WAKE_DELAYS', '0.01')

    orig_client = httpx.AsyncClient

    def failing_client(*args, **kwargs):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text='Service waking up')

        kwargs['transport'] = httpx.MockTransport(handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', failing_client)

    proj = global_hw_service.create_project('CORS Logs Check', 'arduino-uno')
    pid = proj['id']

    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as cors_client:
        # Passive /logs read degrades gracefully to 200 JSON with CORS headers intact
        logs_res = cors_client.get(
            f'/api/software/projects/{pid}/logs',
            headers={'Origin': 'https://www.wireup.space'},
        )
        assert logs_res.status_code == 200
        assert logs_res.headers.get('access-control-allow-origin') == 'https://www.wireup.space'
        body = logs_res.json()
        assert body['running'] is False
        assert body['logs'] == []

        # Active /exec command returns structured 502 JSON with CORS headers intact (never bare 500)
        exec_res = cors_client.post(
            f'/api/software/projects/{pid}/exec',
            json={'command': 'echo hello'},
            headers={'Origin': 'https://www.wireup.space'},
        )
        assert exec_res.status_code == 502
        assert exec_res.headers.get('access-control-allow-origin') == 'https://www.wireup.space'
        assert 'Software Box' in exec_res.json()['detail']





def test_default_template_is_virtual_first_and_board_aware():
    """Companion template: simulator liveness drives the button; a software-only
    project (board 'unselected') must not claim a target board."""
    from backend.wireup.software.software_hosting import default_software_files

    files = default_software_files('Traffic Light', 'arduino-uno')
    assert 'Target board:' in files['index.html']
    # Virtual-first: the status handler labels the sim link and flips the
    # connect button to an attached state while the simulator streams.
    app_js = files['app.js']
    assert "mode === 'usb' ? 'Physical USB' : 'Simulated MCU (virtual)'" in app_js
    assert "usbBtn.textContent = 'Simulator attached'" in app_js

    software_only = default_software_files('Stock Tracker', 'unselected')
    assert 'Target board:' not in software_only['index.html']
    assert 'Pure software project — no board required' in software_only['index.html']
