"""Manage and talk to a real local OpenCode server.

WireUp does not reimplement OpenCode. This module only starts/health-checks a
local ``opencode serve`` process and provides a small async HTTP client used by
the thin proxy routes.

The Electron shell already starts an OpenCode server on 127.0.0.1 and passes
its password to the backend as ``OPENCODE_SERVER_PASSWORD``. Reuse that server
when ``OPENCODE_BASE_URL`` is loopback; otherwise use the standalone local
credentials (``OPENCODE_LOCAL_*``) so the hosted Agent Box password is never
sent to a different process.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.getenv("OPENCODE_LOCAL_PORT", "4096"))


def _binary() -> str | None:
    explicit = os.getenv("OPENCODE_BINARY", "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("opencode")
    if found:
        return found
    fallback = Path.home() / ".opencode" / "bin" / "opencode"
    if fallback.is_file():
        return str(fallback)
    return None


def _is_loopback(url: str) -> bool:
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1", "0.0.0.0"}


def _local_url_override() -> str:
    return (os.getenv("OPENCODE_LOCAL_URL") or "").strip().rstrip("/")


def _box_url() -> str:
    return (os.getenv("OPENCODE_BASE_URL") or "").strip().rstrip("/")


def _base_url() -> str:
    explicit = _local_url_override()
    if explicit:
        return explicit
    box = _box_url()
    if box and _is_loopback(box):
        return box
    return f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"


def _uses_box_credentials() -> bool:
    """True when the loopback server was started by the Electron shell."""
    return not _local_url_override() and _is_loopback(_box_url())


def _auth() -> tuple[str, str]:
    box = _uses_box_credentials()
    username = (
        (os.getenv("OPENCODE_LOCAL_USERNAME") or "").strip()
        or ((os.getenv("OPENCODE_SERVER_USERNAME") or "").strip() if box else "")
        or "opencode"
    )
    password = (
        (os.getenv("OPENCODE_LOCAL_PASSWORD") or "").strip()
        or ((os.getenv("OPENCODE_SERVER_PASSWORD") or "").strip() if box else "")
        or "wireup-dev"
    )
    return username, password


def _workspace() -> Path:
    raw = os.getenv("WIREUP_LOCAL_OPENCODE_WORKSPACE", "").strip()
    if raw:
        path = Path(raw).expanduser()
    else:
        path = Path(__file__).resolve().parents[3]
    path.mkdir(parents=True, exist_ok=True)
    return path


class LocalOpenCodeService:
    def __init__(self) -> None:
        self._process: subprocess.Popen | None = None
        self._lock = asyncio.Lock()

    @property
    def base_url(self) -> str:
        return _base_url()

    def auth(self) -> tuple[str, str]:
        return _auth()

    async def health(self) -> dict[str, Any]:
        binary = _binary()
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/api/info", auth=self.auth())
            if response.status_code == 200:
                return {"ok": True, "state": "up", "info": response.json(), "binary": binary}
            if response.status_code in (401, 403):
                return {
                    "ok": False,
                    "state": "auth-error",
                    "status": response.status_code,
                    "binary": binary,
                    "hint": (
                        "The local OpenCode server rejected the bridge credentials. "
                        "Set OPENCODE_LOCAL_PASSWORD to match the running server, or stop it "
                        "so WireUp can start its own."
                    ),
                }
        except Exception:  # noqa: BLE001
            pass
        if binary is None:
            return {
                "ok": False,
                "state": "not-installed",
                "binary": None,
                "hint": "Install OpenCode or set OPENCODE_BINARY.",
            }
        return {"ok": False, "state": "down", "binary": binary}

    async def ensure_running(self) -> dict[str, Any]:
        async with self._lock:
            status = await self.health()
            if status["ok"]:
                return status
            if status["state"] in ("not-installed", "auth-error"):
                # Never race a server that is already listening with a different
                # password: starting a second process only produces a bind error.
                return status
            binary = _binary()
            if binary is None:
                return status
            if self._process is not None and self._process.poll() is not None:
                self._process = None
            if self._process is None:
                parsed = urlparse(self.base_url)
                host = parsed.hostname or DEFAULT_HOST
                port = parsed.port or DEFAULT_PORT
                if not _is_loopback(self.base_url):
                    return status
                workspace = _workspace()
                username, password = self.auth()
                env = dict(os.environ)
                env["OPENCODE_SERVER_USERNAME"] = username
                env["OPENCODE_SERVER_PASSWORD"] = password
                log_path = Path("/tmp/opencode") / "wireup-local-opencode.log"
                log_path.parent.mkdir(parents=True, exist_ok=True)
                with log_path.open("ab") as log:
                    self._process = subprocess.Popen(
                        [binary, "serve", "--hostname", host, "--port", str(port)],
                        cwd=str(workspace),
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
            # Wait briefly for readiness.
            for _ in range(40):
                await asyncio.sleep(0.25)
                status = await self.health()
                if status["ok"] or status["state"] == "not-installed":
                    return status
            return await self.health()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> httpx.Response:
        await self.ensure_running()
        async with httpx.AsyncClient(timeout=timeout, auth=self.auth()) as client:
            return await client.request(
                method,
                f"{self.base_url}{path}",
                params=params,
                json=json,
                headers=headers or {},
            )

    async def aclose(self) -> None:
        if self._process is not None:
            try:
                self._process.terminate()
                await asyncio.to_thread(self._process.wait, 5)
            except Exception:  # noqa: BLE001
                try:
                    self._process.kill()
                except Exception:  # noqa: BLE001
                    pass
            self._process = None


local_opencode = LocalOpenCodeService()
"""Singleton used by routes and app lifespan."""
