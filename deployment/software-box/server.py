"""WireUp Software Box HTTP Server (`wireup-software-box`).

Dedicated computer-interface container modeled on `deployment/agent-box/` that lets
OpenCode execute commands, supervise Python/Node backend servers, and serve live
HTTP routes behind `Authorization: Bearer $SOFTWARE_BOX_TOKEN`.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from backend.wireup.software.software_box import LocalSoftwareRunner, configured_token, verify_box_bearer

WORKSPACE_ROOT = Path(os.getenv('SOFTWARE_BOX_WORKSPACE_ROOT', '/tmp/wireup-software-box'))
runner = LocalSoftwareRunner(WORKSPACE_ROOT)

app = FastAPI(
    title='WireUp Software Box',
    version='1.1.0',
    description='Isolated Python/Node/SQLite execution & server container for OpenCode and WireUp Studio.',
)


def require_box_token(authorization: str | None = Header(default=None)) -> None:
    if os.getenv('SOFTWARE_BOX_REQUIRE_AUTH', '1') == '1' and not configured_token():
        raise HTTPException(
            status_code=503,
            detail='SOFTWARE_BOX_TOKEN is not configured on this Software Box yet. Set it in Render Environment.',
        )
    if not verify_box_bearer(authorization):
        raise HTTPException(status_code=401, detail='Invalid or missing SOFTWARE_BOX_TOKEN bearer header.')


class DeployWorkspaceBody(BaseModel):
    files: dict[str, str] = Field(default_factory=dict)
    start_command: str | None = None
    force_restart: bool = False


class ExecCommandBody(BaseModel):
    command: str = Field(min_length=1, max_length=4000)
    timeout_s: float = Field(default=25.0, ge=1.0, le=60.0)
    files: dict[str, str] | None = None


class ManageServerBody(BaseModel):
    action: str = Field(default='status', max_length=24)
    files: dict[str, str] | None = None
    start_command: str | None = Field(default=None, max_length=1000)


class TelemetryIngestBody(BaseModel):
    points: list[dict[str, Any]] = Field(default_factory=list)


class ProxyCallBody(BaseModel):
    method: str = 'GET'
    path: str = '/'
    params: dict[str, Any] = Field(default_factory=dict)
    json_payload: Any = Field(default=None, alias='json')
    files: dict[str, str] | None = None


@app.get('/health')
def health() -> dict[str, Any]:
    """Unauthenticated Render health endpoint — never crash-loops on missing secrets."""
    state = runner.status()
    return {
        **state,
        'service': 'wireup-software-box',
        'token_configured': bool(configured_token()),
    }


@app.put('/apps/{app_id}/deploy', dependencies=[Depends(require_box_token)])
async def deploy_app(app_id: str, body: DeployWorkspaceBody) -> dict[str, Any]:
    try:
        return await runner.deploy_workspace(
            app_id,
            body.files,
            start_command=body.start_command,
            force_restart=body.force_restart,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/apps/{app_id}/exec', dependencies=[Depends(require_box_token)])
async def exec_in_app(app_id: str, body: ExecCommandBody) -> dict[str, Any]:
    try:
        return await runner.exec_command(
            app_id,
            body.command,
            timeout_s=body.timeout_s,
            files=body.files,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/apps/{app_id}/server', dependencies=[Depends(require_box_token)])
async def manage_app_server(app_id: str, body: ManageServerBody) -> dict[str, Any]:
    try:
        return await runner.manage_server(
            app_id,
            body.action,
            files=body.files,
            start_command=body.start_command,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get('/apps/{app_id}/logs', dependencies=[Depends(require_box_token)])
def app_logs(app_id: str) -> dict[str, Any]:
    try:
        return runner.get_logs(app_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/apps/{app_id}/telemetry', dependencies=[Depends(require_box_token)])
def ingest_app_telemetry(app_id: str, body: TelemetryIngestBody) -> dict[str, Any]:
    try:
        return runner.ingest_telemetry(app_id, body.points)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get('/apps/{app_id}/telemetry', dependencies=[Depends(require_box_token)])
def query_app_telemetry(
    app_id: str,
    metric: str = 'temperature',
    bucket: str = 'minute',
    limit: int = 60,
    autoseed: int = 0,
) -> dict[str, Any]:
    try:
        return runner.query_telemetry(
            app_id,
            metric=metric,
            bucket=bucket,
            limit=limit,
            autoseed=bool(autoseed),
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post('/apps/{app_id}/proxy', dependencies=[Depends(require_box_token)])
async def proxy_app_http(app_id: str, body: ProxyCallBody) -> dict[str, Any]:
    try:
        return await runner.proxy_request(
            app_id,
            body.method,
            body.path,
            query_params=body.params,
            json_body=body.json_payload,
            files=body.files,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
