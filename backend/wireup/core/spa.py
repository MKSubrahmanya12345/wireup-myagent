"""Serve the built studio (frontend/dist) from the backend process.

The packaged desktop app opens `http://127.0.0.1:<port>/index.html` because a
built SPA calls `/api/...` relatively and `file://` has no origin. Nothing in the
backend answered that URL, so the packaged window loaded an error page. The same
applies to any single-process self-hosted deployment without Caddy, nginx or
Vercel in front.

Mounted last and only when a built tree exists, so a Vite dev server keeps
owning the frontend and `pytest` is unaffected. API paths are never shadowed: an
unknown `/api/...` still returns the router's JSON 404.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

API_PREFIXES = ('/api', '/docs', '/redoc', '/openapi.json')
# Vite emits content-hashed assets; index.html must never be cached, or a
# rebuilt app keeps loading the previous bundle from the same local origin.
IMMUTABLE_SUFFIXES = ('.js', '.css', '.woff', '.woff2', '.ttf', '.wasm', '.png', '.webp', '.svg', '.jpg', '.ico')


class _ImmutableStatics(StaticFiles):
    """Long-lived caching is safe for hashed filenames."""

    async def get_response(self, path, scope):  # type: ignore[override]
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response


def resolve_frontend_dist(root: Path) -> Optional[Path]:
    override = os.getenv('WIREUP_FRONTEND_DIST', '').strip()
    candidates = [Path(override).expanduser()] if override else []
    candidates += [root / 'frontend' / 'dist', root / 'dist']
    for candidate in candidates:
        if (candidate / 'index.html').is_file():
            return candidate
    return None


def mount_studio(app: FastAPI, dist: Optional[Path] = None, root: Optional[Path] = None) -> Optional[Path]:
    """Serve `dist` at the origin root, with SPA history fallback."""
    root = root or Path(__file__).resolve().parents[3]
    dist = dist if dist is not None else resolve_frontend_dist(root)
    if dist is None:
        return None

    index = dist / 'index.html'
    assets = dist / 'assets'
    if assets.is_dir():
        app.mount('/assets', _ImmutableStatics(directory=str(assets)), name='studio-assets')

    def file_response(path: Path) -> Response:
        headers = {'Cache-Control': 'no-cache'}
        if path.suffix.lower() in IMMUTABLE_SUFFIXES:
            headers = {'Cache-Control': 'public, max-age=31536000, immutable'}
        return FileResponse(path, headers=headers)

    @app.get('/{full_path:path}', include_in_schema=False)
    async def studio(full_path: str, request: Request):
        if request.url.path.startswith(API_PREFIXES):
            return JSONResponse({'detail': 'Not Found'}, status_code=404)
        # A real file outside /assets (favicon, thumbnails, component svgs,
        # wasm) is served as-is; everything else is a client route.
        candidate = (dist / full_path).resolve()
        if full_path and candidate.is_file() and dist.resolve() in candidate.parents:
            return file_response(candidate)
        return file_response(index)

    return dist
