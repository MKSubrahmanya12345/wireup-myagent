"""WireUp FastAPI backend entry point.

Powered natively by OpenCode Agent Box + Free-Model Relay + MCP hardware tools,
PostgreSQL multi-tenant auth, Pre-Flight Electrical DRC/BOM analysis, and
Arduino/QEMU/WASM simulation bridges. Zero external paid-provider SDK keys are
stored or routed here.
"""

from contextlib import asynccontextmanager
import logging
import os
import shutil
from pathlib import Path

from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parents[1] / '.env'
load_dotenv(ENV_PATH)

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from backend.wireup.admin.admin_routes import router as admin_router
from backend.wireup.agent.agent_box import router as agent_box_router
from backend.wireup.accounts.auth_routes import router as auth_router
from backend.wireup.admin.beta_telemetry import capture_api_issues, router as beta_telemetry_router
from backend.wireup.admin.beta_desktop import router as beta_desktop_router
from backend.wireup.hardware.hardware import router as hardware_router, service as hw_service
from backend.wireup.firmware.libraries_routes import create_libraries_router
from backend.wireup.agent.mcp_http import router as mcp_http_router
from backend.wireup.agent.mcp_routes import router as mcp_router
from backend.wireup.agent.local_routes import router as local_opencode_router
from backend.wireup.hardware.preflight import create_preflight_router
from backend.wireup.projects.sample_projects import router as sample_router
from backend.wireup.prototype.routes import router as prototype_router
from backend.wireup.core.security import SecurityMiddleware
from backend.wireup.software.software_hosting import create_software_router


def reload_settings() -> None:
    # Never override: the platform (Render) environment is authoritative. With
    # override=True a stale/bundled `.env` was re-applied on every /api/health
    # poll, silently wiping AWS keys that were set in the Render dashboard.
    load_dotenv(ENV_PATH, override=False)


def create_app(**_ignored):
    logger = logging.getLogger('uvicorn.error')

    @asynccontextmanager
    async def lifespan(application):
        remote_compiler = os.getenv('REMOTE_COMPILE_URL', '').strip()
        local_cli = shutil.which('arduino-cli') or os.getenv('ARDUINO_CLI_PATH')
        if remote_compiler and local_cli:
            logger.info('Compiler mode: remote AVR service (%s) for Uno/Nano/Mega, '
                        'local Arduino CLI (%s) for Pico/ESP32', remote_compiler, local_cli)
        elif remote_compiler:
            logger.info('Compiler mode: remote AVR service at %s (AVR only; install Arduino CLI '
                        'with rp2040/esp32 cores to compile Pico/ESP32)', remote_compiler)
        elif local_cli:
            logger.info('Compiler mode: local Arduino CLI at %s', local_cli)
        else:
            logger.warning(
                'Compiler mode: NONE. compile_firmware will return 503 until '
                'REMOTE_COMPILE_URL is set or arduino-cli is installed.'
            )
        logger.info('Agent box origin: %s', os.getenv('OPENCODE_BASE_URL', '').strip() or 'not configured')
        logger.info('Software box origin: %s', os.getenv('SOFTWARE_BOX_URL', '').strip() or 'in-process local runner')
        logger.info('Remote simulation: %s', os.getenv('REMOTE_SIMULATION_URL', '').strip() or 'not configured')
        logger.info('Allowed frontend origins: %s', os.getenv('WIREUP_ALLOWED_ORIGINS', '').strip() or 'none configured')

        # AWS Bedrock: print exactly what *this process* can see at boot. The
        # chat panel can then be compared against the Render log line instead of
        # guessing whether the variables reached the service.
        try:
            from backend.wireup.agent import bedrock_env

            bedrock_env.log_startup_state()
        except Exception:
            logger.exception('AWS Bedrock startup diagnostics failed')

        # Validate production JWT secret eagerly on startup if configured
        if os.getenv('WIREUP_DEPLOYMENT', '').strip().lower() == 'production':
            from backend.wireup.core.auth import get_jwt_secret
            if not get_jwt_secret(allow_ephemeral_dev=False, required=False):
                logger.warning(
                    'JWT_SECRET_KEY is not set in production! User login and JWT endpoints '
                    'will refuse requests until a 32+ character JWT_SECRET_KEY is configured.'
                )

        from backend.wireup.core.database import init_db
        try:
            await init_db()
        except Exception:
            logger.exception(
                'Database initialization failed; starting in degraded mode. '
                'Login and DB-backed project persistence require a reachable DATABASE_URL.'
            )
        else:
            # A brand-new database has no users, and /login is the only door in.
            # Seed exactly one administrator (never on a populated database).
            from backend.wireup.core.bootstrap import ensure_bootstrap_admin
            try:
                await ensure_bootstrap_admin()
            except Exception:
                logger.exception('First-run administrator bootstrap failed')
        yield
        from backend.wireup.simulation.remote_projects import remote_projects
        await remote_projects.shutdown()
        from backend.wireup.agent import agent_box
        await agent_box.aclose()
        from backend.wireup.agent.local_opencode import local_opencode
        await local_opencode.aclose()
        from backend.wireup.software.software_box import local_runner
        local_runner.shutdown()

    application = FastAPI(title='WireUp Hardware Studio API', lifespan=lifespan)
    application.add_middleware(SecurityMiddleware)

    allowed_origins = [
        value.strip().rstrip('/')
        for value in os.getenv('WIREUP_ALLOWED_ORIGINS', '').split(',')
        if value.strip() and value.strip() != '*'
    ]
    application.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        # The packaged desktop app serves its UI from an OS-chosen loopback port.
        # Browser sessions now use an HttpOnly cookie, so credentialed CORS with
        # explicit origins is required; wildcards cannot be combined with cookies.
        allow_origin_regex=r'^https?://(?:localhost|127\.0\.0\.1)(?::\d+)?$',
        allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
        allow_headers=['authorization', 'content-type', 'x-user-token', 'x-beta-token'],
        allow_credentials=True,
    )

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        logger.exception('Unhandled backend error on %s %s: %s', request.method, request.url.path, exc)
        return JSONResponse(
            status_code=500,
            content={'detail': 'Internal server error.'},
        )

    application.middleware('http')(capture_api_issues)

    application.include_router(auth_router)
    application.include_router(beta_telemetry_router)
    application.include_router(beta_desktop_router)
    application.include_router(admin_router)
    application.include_router(hardware_router)
    application.include_router(create_libraries_router(hw_service))
    application.include_router(create_preflight_router(hw_service))
    application.include_router(create_software_router(hw_service))
    application.include_router(sample_router)
    application.include_router(prototype_router)
    application.include_router(mcp_router)
    application.include_router(mcp_http_router)
    application.include_router(agent_box_router)
    application.include_router(local_opencode_router)

    @application.get('/api/health')
    async def health():
        reload_settings()

        db_connected = False
        try:
            from backend.wireup.core.database import AsyncSessionLocal
            from sqlalchemy import text
            async with AsyncSessionLocal() as db:
                await db.execute(text('SELECT 1'))
                db_connected = True
        except Exception:
            pass

        arduino_cli_available = False
        compiler_mode = 'none'
        try:
            remote_url = os.getenv('REMOTE_COMPILE_URL', '').strip()
            cli_path = hw_service.compiler.executable
            arduino_cli_available = bool(cli_path and Path(cli_path).is_file())
            if remote_url and arduino_cli_available:
                # AVR stays on the hosted compiler; Pico/ESP32 use local cores.
                compiler_mode = 'hybrid'
            elif remote_url:
                compiler_mode = 'remote'
            elif arduino_cli_available:
                compiler_mode = 'local'
        except Exception:
            pass

        agent_box_configured = bool(os.getenv('OPENCODE_BASE_URL', '').strip())

        return {
            'status': 'ok',
            'agent_configured': agent_box_configured,
            'db_connected': db_connected,
            'compiler_mode': compiler_mode,
            'arduino_cli_available': arduino_cli_available,
        }

    # Registered last so it can never shadow an API route. No-op when there is
    # no build, so the Vite dev server stays authoritative.
    from backend.wireup.core.spa import mount_studio
    mount_studio(application)

    return application


app = create_app()
