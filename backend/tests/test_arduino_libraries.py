"""Tests for Velxio-derived Arduino Library Manager, auto-install on compile, and MCP tools."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.wireup.firmware.arduino_libraries import (
    ArduinoLibraryManager,
    extract_missing_headers,
    extract_sketch_includes,
    merge_library_manifests,
    normalize_lib_name,
    rank_search_candidates_for_header,
    resolve_known_header,
)
from backend.wireup.firmware.compile_service import app as compiler_app
from backend.wireup.hardware.hardware import HardwareService
from backend.wireup.agent.mcp_tools import MCPToolRuntime

VALID_INTEL_HEX = ":100000000C9434000C943E000C943E000C943E0082\n:00000001FF\n"


def _make_fake_arduino_cli(tmp_path: Path) -> tuple[Path, Path]:
    """Create a realistic fake `arduino-cli` binary supporting `lib` and `compile`."""
    state_file = tmp_path / "installed_libs.json"
    state_file.write_text(json.dumps(["Servo", "LiquidCrystal"]), encoding="utf-8")

    cli_script = tmp_path / "fake-arduino-cli"
    cli_script.write_text(
        f"""#!/usr/bin/env python3
import json, pathlib, re, sys

state_path = pathlib.Path({str(state_file)!r})
installed = json.loads(state_path.read_text(encoding="utf-8"))

def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())

args = sys.argv[1:]
if not args:
    sys.exit(0)

if args[:2] == ["lib", "update-index"]:
    sys.exit(0)

if args[:2] == ["lib", "list"]:
    payload = {{
        "installed_libraries": [
            {{"library": {{"name": name, "version": "1.0.0", "author": "Test"}}}}
            for name in installed
        ]
    }}
    print(json.dumps(payload))
    sys.exit(0)

if args[:2] == ["lib", "search"]:
    query = args[2]
    libs = [
        {{
            "name": "Adafruit GFX Library",
            "releases": {{
                "1.11.11": {{
                    "author": "Adafruit",
                    "sentence": "Core graphics library",
                    "provides_includes": ["Adafruit_GFX.h"],
                }}
            }},
        }},
        {{
            "name": "CustomWidgetsLib",
            "releases": {{
                "2.0.1": {{
                    "author": "WireUp",
                    "sentence": "Custom widget helper",
                    "provides_includes": ["CustomWidget.h"],
                }}
            }},
        }},
    ]
    matched = [
        lib for lib in libs
        if query.lower().removesuffix(".h") in json.dumps(lib).lower()
    ]
    print(json.dumps({{"libraries": matched}}))
    sys.exit(0)

if args[:2] == ["lib", "install"]:
    spec = args[2].split("@")[0]
    if norm(spec) not in {{norm(x) for x in installed}}:
        installed.append(spec)
        state_path.write_text(json.dumps(installed), encoding="utf-8")
    print(f"Installed {{spec}}")
    sys.exit(0)

if args[:2] == ["lib", "uninstall"]:
    spec = args[2].split("@")[0]
    if norm(spec) not in {{norm(x) for x in installed}}:
        print(f"Library {{spec}} is not installed")
        sys.exit(0)
    installed = [x for x in installed if norm(x) != norm(spec)]
    state_path.write_text(json.dumps(installed), encoding="utf-8")
    print(f"Uninstalled {{spec}}")
    sys.exit(0)

if args[0] == "compile":
    sketch_dir = pathlib.Path(args[-1])
    out_idx = args.index("--output-dir") + 1
    out_dir = pathlib.Path(args[out_idx])
    out_dir.mkdir(parents=True, exist_ok=True)
    source = (sketch_dir / "sketch.ino").read_text(encoding="utf-8")
    norms = {{norm(x) for x in installed}}

    if "#include <Adafruit_GFX.h>" in source and norm("Adafruit GFX Library") not in norms:
        sys.stderr.write(
            f"{{sketch_dir}}/sketch.ino:8:10: fatal error: Adafruit_GFX.h: No such file or directory\\n"
            " #include <Adafruit_GFX.h>\\n"
            "          ^~~~~~~~~~~~~~~~\\n"
            "compilation terminated.\\n"
        )
        sys.exit(1)

    if "#include <CustomWidget.h>" in source and norm("CustomWidgetsLib") not in norms:
        sys.stderr.write(
            f"{{sketch_dir}}/sketch.ino:3:10: fatal error: CustomWidget.h: No such file or directory\\n"
            "compilation terminated.\\n"
        )
        sys.exit(1)

    (out_dir / "sketch.ino.hex").write_text({VALID_INTEL_HEX!r}, encoding="ascii")
    print("Sketch uses 2410 bytes (7%) of program storage space.")
    sys.exit(0)

sys.exit(1)
""",
        encoding="utf-8",
    )
    cli_script.chmod(cli_script.stat().st_mode | stat.S_IEXEC)
    return cli_script, state_file


def test_header_extraction_and_comment_stripping():
    sketch = """
    // #include <CommentedOut.h>
    /* #include <BlockCommented.h> */
    #include <Wire.h>
    #include <Adafruit_GFX.h>
    #include <Adafruit_SSD1306.h>
    """
    includes = extract_sketch_includes(sketch)
    assert includes == ["Adafruit_GFX.h", "Adafruit_SSD1306.h"]
    assert resolve_known_header("Adafruit_GFX.h") == ["Adafruit GFX Library", "Adafruit BusIO"]

    stderr = (
        "/tmp/wireup-compile-poygqucj/sketch/sketch.ino:8:10: "
        "fatal error: Adafruit_GFX.h: No such file or directory\n"
    )
    assert extract_missing_headers(stderr) == ["Adafruit_GFX.h"]


def test_rank_search_candidates_prefers_exact_provides_includes():
    candidates = [
        {"name": "Random GFX Fork", "latest": {"version": "0.1.0", "provides_includes": ["Other.h"]}},
        {
            "name": "Adafruit GFX Library",
            "author": "Adafruit",
            "latest": {"version": "1.11.11", "provides_includes": ["Adafruit_GFX.h"]},
        },
    ]
    assert rank_search_candidates_for_header("Adafruit_GFX.h", candidates)[0] == "Adafruit GFX Library"


def test_remote_compile_service_auto_installs_adafruit_gfx_and_unknown_headers(monkeypatch, tmp_path):
    cli_script, state_file = _make_fake_arduino_cli(tmp_path)
    token = "t" * 40
    monkeypatch.setenv("REMOTE_COMPILE_TOKEN", token)
    monkeypatch.setenv("ARDUINO_CLI_PATH", str(cli_script))

    sketch = """
    #include <Wire.h>
    #include <Adafruit_GFX.h>
    #include <CustomWidget.h>
    void setup() {}
    void loop() {}
    """

    with TestClient(compiler_app) as client:
        res = client.post(
            "/compile",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "board": "arduino-uno",
                "fqbn": "arduino:avr:uno",
                "source": sketch,
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "simulation_ready", body
        assert "Adafruit GFX Library" in body["auto_installed_libraries"]
        assert "CustomWidgetsLib" in body["auto_installed_libraries"]
        assert body["artifact"]["hex"].startswith(":10000000")

        # Verify `/libraries/list` and `/libraries/search` on the compiler service
        listed = client.get("/libraries/list", headers={"Authorization": f"Bearer {token}"})
        assert listed.status_code == 200
        installed_norms = {
            normalize_lib_name(item["library"]["name"])
            for item in listed.json()["libraries"]
        }
        assert normalize_lib_name("Adafruit GFX Library") in installed_norms
        assert normalize_lib_name("CustomWidgetsLib") in installed_norms


def test_hardware_service_and_mcp_library_tools_end_to_end(monkeypatch, tmp_path):
    cli_script, _ = _make_fake_arduino_cli(tmp_path)
    monkeypatch.setenv("ARDUINO_CLI_PATH", str(cli_script))
    monkeypatch.delenv("REMOTE_COMPILE_URL", raising=False)

    svc = HardwareService(tmp_path / "projects")
    svc.compiler.executable = str(cli_script)
    runtime = MCPToolRuntime(service=svc)

    # 1. Agent searches libraries before selecting a project
    searched = asyncio.run(runtime.dispatch("search_libraries", {"query": "Adafruit_GFX.h"}))
    assert searched["success"] is True
    assert any(lib["name"] == "Adafruit GFX Library" for lib in searched["libraries"])

    # 2. Agent creates a project and installs by header name ("Adafruit_GFX.h")
    created = asyncio.run(runtime.dispatch("create_project", {"name": "OLED Demo", "board": "arduino-uno"}))
    assert created["project"]["libraries"] == []

    installed = asyncio.run(runtime.dispatch("install_library", {"name": "Adafruit_GFX.h"}))
    assert installed["success"] is True
    assert installed["resolved_from_header"] == "Adafruit_GFX.h"
    assert "Adafruit GFX Library" in installed["project_libraries"]

    # 3. Agent writes sketch with BOTH Adafruit_GFX.h AND an undeclared CustomWidget.h, then compiles
    sketch = """
    #include <Adafruit_GFX.h>
    #include <CustomWidget.h>
    void setup() {}
    void loop() {}
    """
    asyncio.run(runtime.dispatch("generate_firmware", {"source": sketch}))
    compiled = asyncio.run(runtime.dispatch("compile_firmware", {}))
    assert compiled["status"] == "simulation_ready"
    assert "CustomWidgetsLib" in compiled["auto_installed_libraries"]
    assert "CustomWidgetsLib" in compiled["libraries"]

    # 4. Listing libraries reflects both project manifest and compiler sketchbook
    listed = asyncio.run(runtime.dispatch("list_libraries", {}))
    assert "Adafruit GFX Library" in listed["project_libraries"]
    assert "CustomWidgetsLib" in listed["project_libraries"]

    # 5. Removing from project manifest works cleanly
    removed = asyncio.run(runtime.dispatch("uninstall_library", {"name": "CustomWidgetsLib"}))
    assert removed["success"] is True
    assert "CustomWidgetsLib" not in removed["project_libraries"]


def test_http_libraries_endpoints_update_project_manifest(monkeypatch, tmp_path):
    cli_script, _ = _make_fake_arduino_cli(tmp_path)
    monkeypatch.setenv("ARDUINO_CLI_PATH", str(cli_script))
    monkeypatch.delenv("REMOTE_COMPILE_URL", raising=False)

    with TestClient(create_app()) as client:
        proj = client.post("/api/hardware/projects", json={"name": "Lib HTTP Test", "board": "arduino-uno"}).json()
        pid = proj["id"]

        search_res = client.get("/api/libraries/search?q=Adafruit_GFX.h")
        assert search_res.status_code == 200
        assert any(item["name"] == "Adafruit GFX Library" for item in search_res.json()["libraries"])

        install_res = client.post(
            "/api/libraries/install",
            json={"name": "Adafruit_GFX.h", "project_id": pid},
        )
        assert install_res.status_code == 200
        payload = install_res.json()
        assert payload["success"] is True
        assert "Adafruit GFX Library" in payload["project_libraries"]

        reloaded = client.get(f"/api/hardware/projects/{pid}").json()
        assert "Adafruit GFX Library" in reloaded["libraries"]


def test_remote_compile_dockerfile_context_includes_all_copied_files():
    from pathlib import Path

    from backend.wireup.firmware.arduino_libraries import _clean_cli_env

    repo_root = Path(__file__).resolve().parents[2]
    dockerfile = repo_root / "deployment" / "remote-compile" / "Dockerfile"
    dockerignore = repo_root / "deployment" / "remote-compile" / "Dockerfile.dockerignore"

    ignore_lines = [
        line.strip()
        for line in dockerignore.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "**" in ignore_lines
    allowed_paths = {line[1:] for line in ignore_lines if line.startswith("!")}

    copied_sources: list[str] = []
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("COPY "):
            parts = stripped[5:].split()
            # Filter out `--chown=...` / `--from=...` flags; last arg is destination
            srcs = [p for p in parts[:-1] if not p.startswith("--")]
            copied_sources.extend(srcs)

    assert copied_sources, "Expected COPY instructions in deployment/remote-compile/Dockerfile"
    for src in copied_sources:
        assert (repo_root / src).is_file(), f"Dockerfile copies missing file: {src}"
        assert src in allowed_paths, (
            f"{src} is copied by deployment/remote-compile/Dockerfile "
            f"but missing '!{src}' in Dockerfile.dockerignore!"
        )

    env = _clean_cli_env()
    assert env["GOGC"] == "40"
    assert env["GOMEMLIMIT"] == "300MiB"


def test_ensure_libraries_for_source_fast_paths_avoid_cli_list(monkeypatch, tmp_path):
    from backend.wireup.firmware.arduino_libraries import ArduinoLibraryManager

    fake_cli = tmp_path / "arduino-cli"
    fake_cli.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    fake_cli.chmod(0o755)

    user_dir = tmp_path / "arduino-user"
    servo_dir = user_dir / "libraries" / "Servo"
    servo_dir.mkdir(parents=True)
    (servo_dir / "library.properties").write_text("name=Servo\nversion=1.2.2\n", encoding="utf-8")

    monkeypatch.setenv("ARDUINO_DIRECTORIES_USER", str(user_dir))
    mgr = ArduinoLibraryManager(cli_path=str(fake_cli))

    async def _forbid_list():
        raise AssertionError("list_installed_libraries() must not run on fast path")

    monkeypatch.setattr(mgr, "list_installed_libraries", _forbid_list)

    # 1. Plain sketch without external includes -> 0 subprocess calls
    assert asyncio.run(mgr.ensure_libraries_for_source("void setup() {} void loop() {}")) == []
    # 2. Pre-baked library present in library.properties on disk -> 0 subprocess calls
    assert asyncio.run(mgr.ensure_libraries_for_source("#include <Servo.h>\nvoid setup() {}\nvoid loop() {}")) == []


def test_remote_compiler_cloudflare_challenge_is_reported_without_html(monkeypatch, tmp_path):
    import httpx
    from fastapi import HTTPException

    monkeypatch.setenv('REMOTE_COMPILE_URL', 'https://wireup-compiler-test.onrender.com')
    monkeypatch.setenv('REMOTE_COMPILE_TOKEN', 'r' * 40)
    svc = HardwareService(tmp_path / 'projects')
    project = svc.create_project(board='arduino-uno')
    original_client = httpx.AsyncClient

    def client_with_challenge(*args, **kwargs):
        def handler(_request):
            return httpx.Response(
                429,
                text='<!doctype html><title>Just a moment...</title><div>cf-chl</div>',
                headers={'server': 'cloudflare', 'cf-ray': 'compile-ray'},
            )
        kwargs['transport'] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', client_with_challenge)
    with pytest.raises(HTTPException) as error:
        asyncio.run(svc.command(project['id'], 'compile_firmware', {}))

    assert error.value.status_code == 503
    assert 'Cloudflare browser challenge' in error.value.detail
    assert 'compile-ray' in error.value.detail
    assert 'Just a moment' not in error.value.detail


def test_compiler_health_challenge_stops_cold_start_polling_with_actionable_error(monkeypatch, tmp_path):
    import httpx
    from fastapi import HTTPException

    monkeypatch.setenv('REMOTE_COMPILE_URL', 'https://wireup-compiler-test.onrender.com')
    monkeypatch.setenv('REMOTE_COMPILE_TOKEN', 'r' * 40)
    monkeypatch.setenv('WIREUP_REMOTE_WAKE_DELAYS', '0,0,0')
    svc = HardwareService(tmp_path / 'projects')
    project = svc.create_project(board='arduino-uno')
    original_client = httpx.AsyncClient
    calls = []

    def client_with_challenge(*args, **kwargs):
        def handler(request):
            calls.append((request.method, request.url.path))
            if request.method == 'POST':
                return httpx.Response(502, text='service waking')
            return httpx.Response(
                429,
                text='<!doctype html><title>Just a moment...</title><div>cf-chl</div>',
                headers={'server': 'cloudflare', 'cf-ray': 'compiler-health-ray'},
            )
        kwargs['transport'] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', client_with_challenge)
    with pytest.raises(HTTPException) as error:
        asyncio.run(svc.command(project['id'], 'compile_firmware', {}))

    assert error.value.status_code == 503
    assert 'Cloudflare browser challenge' in error.value.detail
    assert 'compiler-health-ray' in error.value.detail
    assert calls.count(('GET', '/health')) == 1  # do not hammer a challenged health route


def test_compile_remote_recovers_from_render_cold_start_502_via_health_poll(monkeypatch, tmp_path):
    import httpx
    from fastapi import HTTPException

    token = "r" * 40
    monkeypatch.setenv("REMOTE_COMPILE_URL", "https://wireup-compiler-test.onrender.com")
    monkeypatch.setenv("REMOTE_COMPILE_TOKEN", token)
    monkeypatch.setenv("WIREUP_REMOTE_WAKE_DELAYS", "0.01,0.01")

    svc = HardwareService(tmp_path / "projects")
    project = svc.create_project(board="arduino-uno")

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        compile_calls = sum(1 for m, p in calls if m == "POST" and p == "/compile")
        health_calls = sum(1 for m, p in calls if m == "GET" and p == "/health")
        if request.url.path == "/compile" and compile_calls == 1:
            return httpx.Response(502, text="<html>Bad Gateway</html>", headers={"content-type": "text/html"})
        if request.url.path == "/health":
            if health_calls == 1:
                return httpx.Response(502, text="waking")
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(
            200,
            json={
                "status": "simulation_ready",
                "stdout": "Sketch uses 924 bytes.",
                "stderr": "",
                "errors": [],
                "auto_installed_libraries": [],
                "artifact": {
                    "format": "hex",
                    "board": "arduino-uno",
                    "fqbn": "arduino:avr:uno",
                    "hex": VALID_INTEL_HEX,
                },
            },
        )

    orig_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return orig_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _patched_client)

    res = asyncio.run(svc.command(project["id"], "compile_firmware", {}))
    assert res["status"] == "simulation_ready"
    assert ("GET", "/health") in calls

    # Now verify persistent 502 surfaces `/health HTTP 502` clearly
    def broken_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>Bad Gateway</html>", headers={"content-type": "text/html"})

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: orig_async_client(*args, **{**kwargs, "transport": httpx.MockTransport(broken_handler)}),
    )
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(svc.command(project["id"], "compile_firmware", {}))
    assert exc_info.value.status_code == 503
    assert "/health HTTP 502" in exc_info.value.detail



def test_run_cli_returns_timeout_code_instead_of_raising(tmp_path: Path):
    """A cold index download must degrade to a tool result, never an exception."""
    slow = tmp_path / "slow-arduino-cli"
    slow.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n", encoding="utf-8")
    slow.chmod(slow.stat().st_mode | stat.S_IEXEC)
    mgr = ArduinoLibraryManager(cli_path=str(slow))

    code, _stdout, stderr = asyncio.run(
        mgr._run_cli(["lib", "search", "SSD1306", "--format", "json"], timeout_s=0.2)
    )

    assert code == 124
    assert "timed out" in stderr


def test_search_libraries_falls_back_to_curated_catalog_on_timeout(monkeypatch):
    """Timeout must still return a usable catalog result for the agent."""
    mgr = ArduinoLibraryManager(cli_path="/usr/bin/true")

    async def _timeout(_args, *, timeout_s=60.0):
        return 124, "", "arduino-cli lib search timed out after 60.0s"

    async def _ready(*, force: bool = False):
        return True

    monkeypatch.setattr(mgr, "_run_cli", _timeout)
    monkeypatch.setattr(mgr, "ensure_index", _ready)

    result = asyncio.run(mgr.search_libraries("SSD1306"))

    assert result["success"] is True
    assert result["source"] == "curated-fallback"
    assert any("SSD1306" in str(lib.get("name", "")) for lib in result["libraries"])
