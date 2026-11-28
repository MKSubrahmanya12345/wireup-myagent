"""Compiler-only AVR service with Velxio-compatible Arduino library management.

No database, AI providers, project storage, or QEMU is loaded by this service.
"""

from __future__ import annotations

import asyncio
import hmac
import os
import re
import shutil
import signal
import tempfile
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from backend.wireup.firmware.arduino_libraries import (
    ArduinoLibraryManager,
    extract_missing_headers,
    normalize_manifest_list,
)

BOARD_FQBNS = {
    "arduino-uno": "arduino:avr:uno",
    "arduino-nano": "arduino:avr:nano:cpu=atmega328",
    "arduino-mega": "arduino:avr:mega:cpu=atmega2560",
}
MAX_BODY_BYTES = 650_000  # Allows JSON escaping of the 100 KB source limit.
MAX_OUTPUT_BYTES = 256_000
COMPILE_TIMEOUT_SECONDS = 120
MAX_AUTO_INSTALL_ROUNDS = 3


@asynccontextmanager
async def lifespan(app: FastAPI):
    token = os.getenv("REMOTE_COMPILE_TOKEN", "")
    if not 32 <= len(token) <= 256 or any(not 33 <= ord(char) <= 126 for char in token):
        raise RuntimeError("Set REMOTE_COMPILE_TOKEN to 32-256 printable ASCII characters without spaces.")
    cli = os.getenv("ARDUINO_CLI_PATH") or shutil.which("arduino-cli")
    if not cli or not Path(cli).is_file() or not os.access(cli, os.X_OK):
        raise RuntimeError("Arduino CLI is not installed or executable on the compiler service.")
    app.state.token = token
    app.state.cli = cli
    app.state.compile_lock = asyncio.Lock()
    app.state.lib_lock = asyncio.Lock()
    app.state.libraries = ArduinoLibraryManager(cli_path=cli, lock=app.state.lib_lock)
    yield


app = FastAPI(
    title="WireUp AVR Compiler",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


def require_compiler_token(request: Request) -> None:
    authorization = request.headers.getlist("authorization")
    if len(authorization) != 1 or not hmac.compare_digest(
        authorization[0].encode(), f"Bearer {request.app.state.token}".encode()
    ):
        raise HTTPException(401, "Compiler authentication required.")


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    board: str = Field(min_length=1, max_length=64)
    source: str = Field(min_length=1, max_length=100_000)
    fqbn: str = Field(min_length=1, max_length=128)
    libraries: list[str] = Field(default_factory=list, max_length=64)
    auto_install: bool = True


class InstallLibraryBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    version: str | None = Field(default=None, max_length=32)


class UninstallLibraryBody(BaseModel):
    name: str = Field(min_length=1, max_length=128)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "arduino_cli": True,
        "boards": list(BOARD_FQBNS),
        "library_manager": True,
    }


@app.get("/libraries/search", dependencies=[Depends(require_compiler_token)])
async def libraries_search(request: Request, q: str = Query(..., min_length=1, max_length=120)):
    manager: ArduinoLibraryManager = request.app.state.libraries
    return await manager.search_libraries(q)


@app.get("/libraries/list", dependencies=[Depends(require_compiler_token)])
async def libraries_list(request: Request):
    manager: ArduinoLibraryManager = request.app.state.libraries
    return await manager.list_installed_libraries()


@app.post("/libraries/install", dependencies=[Depends(require_compiler_token)])
async def libraries_install(request: Request, body: InstallLibraryBody):
    manager: ArduinoLibraryManager = request.app.state.libraries
    try:
        return await manager.install_library(body.name, body.version)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.delete("/libraries/uninstall", dependencies=[Depends(require_compiler_token)])
async def libraries_uninstall(request: Request, body: UninstallLibraryBody):
    manager: ArduinoLibraryManager = request.app.state.libraries
    try:
        return await manager.uninstall_library(body.name)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


async def drain(stream):
    data = bytearray()
    while chunk := await stream.read(8192):
        if len(data) + len(chunk) > MAX_OUTPUT_BYTES:
            raise ValueError("Compiler output exceeded the safe limit.")
        data.extend(chunk)
    return data.decode("utf-8", errors="replace")


async def terminate(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    await process.wait()


async def _run_single_compile(cli: str, fqbn: str, source: str) -> tuple[int, str, str, str | None]:
    """Run one isolated `arduino-cli compile` invocation and return `(code, stdout, stderr, hex_text)`."""
    with tempfile.TemporaryDirectory(prefix="wireup-compile-") as directory:
        root = Path(directory)
        sketch = root / "sketch"
        sketch.mkdir()
        (sketch / "sketch.ino").write_text(source, encoding="utf-8")
        output = root / "output"
        cli_env = {
            key: value
            for key, value in os.environ.items()
            if key in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "GOGC", "GOMEMLIMIT") or key.startswith("ARDUINO_")
        }
        cli_env.setdefault("GOGC", "40")
        cli_env.setdefault("GOMEMLIMIT", "300MiB")
        try:
            process = await asyncio.create_subprocess_exec(
                cli,
                "compile",
                "--fqbn",
                fqbn,
                "--jobs",
                "1",
                "--output-dir",
                str(output),
                "--build-path",
                str(root / "build"),
                str(sketch),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env=cli_env,
            )
        except OSError:
            raise HTTPException(503, "Arduino CLI could not be started.") from None

        tasks = [
            asyncio.create_task(drain(process.stdout)),
            asyncio.create_task(drain(process.stderr)),
            asyncio.create_task(process.wait()),
        ]
        try:
            stdout, stderr, code = await asyncio.wait_for(asyncio.gather(*tasks), COMPILE_TIMEOUT_SECONDS)
        except (TimeoutError, ValueError, asyncio.CancelledError) as error:
            try:
                await asyncio.shield(terminate(process))
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if isinstance(error, asyncio.CancelledError):
                raise
            if isinstance(error, TimeoutError):
                raise HTTPException(504, "Arduino compilation timed out.") from None
            raise HTTPException(502, "Compiler output exceeded the safe limit.") from None

        if code != 0:
            return code, stdout, stderr, None

        artifact_path = output / "sketch.ino.hex"
        if not artifact_path.is_file() or not 0 < artifact_path.stat().st_size <= 2_000_000:
            raise HTTPException(502, "Compiler produced no valid HEX artifact.")
        try:
            hex_text = artifact_path.read_text(encoding="ascii")
        except UnicodeError:
            raise HTTPException(502, "Compiler produced an invalid HEX artifact.") from None
        if not hex_text.startswith(":") or not hex_text.rstrip().endswith(":00000001FF"):
            raise HTTPException(502, "Compiler produced an invalid HEX artifact.")
        return 0, stdout, stderr, hex_text


@app.post("/compile", dependencies=[Depends(require_compiler_token)])
async def compile_endpoint(request: Request):
    lock = request.app.state.compile_lock
    if lock.locked():
        raise HTTPException(429, "Compiler is busy. Retry shortly.", headers={"Retry-After": "5"})
    async with lock:
        body = bytearray()
        try:
            async with asyncio.timeout(15):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > MAX_BODY_BYTES:
                        raise HTTPException(413, "Firmware request is too large.")
                    body.extend(chunk)
            req = CompileRequest.model_validate_json(bytes(body))
            declared_libs = normalize_manifest_list(req.libraries)
        except TimeoutError:
            raise HTTPException(408, "Firmware upload timed out.") from None
        except ValueError:
            raise HTTPException(422, "Invalid compiler request.") from None

        if BOARD_FQBNS.get(req.board) != req.fqbn:
            raise HTTPException(422, "This compiler supports Arduino Uno, Nano and Mega only.")
        if not req.source.strip() or "\x00" in req.source or len(req.source.encode("utf-8")) > 100_000:
            raise HTTPException(422, "Firmware must contain 1 to 100000 bytes of source without NULs.")
        for match in re.finditer(r'^\s*#\s*include\s*[<"]([^>"\n]+)[>"]', req.source, re.MULTILINE):
            header = match.group(1)
            if ".." in header or "\\" in header or header.startswith("/") or ":" in header:
                raise HTTPException(422, "Unsafe firmware include path.")

        manager: ArduinoLibraryManager = request.app.state.libraries
        auto_installed: list[str] = []

        if req.auto_install or declared_libs:
            newly = await manager.ensure_libraries_for_source(
                req.source,
                declared_libraries=declared_libs,
            )
            for lib in newly:
                if lib not in auto_installed:
                    auto_installed.append(lib)

        code, stdout, stderr, hex_text = await _run_single_compile(
            request.app.state.cli, req.fqbn, req.source
        )

        # Automatic missing-header resolution & retry (Velxio style): if a header
        # was still missing (e.g. an uncommon library or transitive dependency),
        # resolve it from the Arduino Library Index, install it, and recompile.
        attempted_headers: set[str] = set()
        rounds = 0
        while code != 0 and req.auto_install and rounds < MAX_AUTO_INSTALL_ROUNDS and extract_missing_headers(stderr):
            rounds += 1
            newly = await manager.auto_install_from_stderr(stderr, attempted_headers)
            if not newly:
                break
            for lib in newly:
                if lib not in auto_installed:
                    auto_installed.append(lib)
            code, stdout, stderr, hex_text = await _run_single_compile(
                request.app.state.cli, req.fqbn, req.source
            )

        if code != 0 or hex_text is None:
            return {
                "status": "error",
                "stdout": stdout,
                "stderr": stderr,
                "errors": stderr.splitlines() or ["Arduino compilation failed."],
                "artifact": None,
                "auto_installed_libraries": auto_installed,
            }

        return {
            "status": "simulation_ready",
            "stdout": stdout,
            "stderr": stderr,
            "errors": [],
            "auto_installed_libraries": auto_installed,
            "artifact": {
                "format": "hex",
                "board": req.board,
                "fqbn": req.fqbn,
                "hex": hex_text,
            },
        }
