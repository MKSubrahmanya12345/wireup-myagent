import asyncio
import logging
import os
from pathlib import Path
import re
import sys

import uvicorn
from dotenv import load_dotenv


class RuntimeTokenFilter(logging.Filter):
    def filter(self, record):
        record.msg = re.sub(r'([?&]token=)[^&\s"]+', r'\1[REDACTED]', record.getMessage())
        record.args = ()
        return True


def compiler_loop():
    # Windows compiler subprocesses require a Proactor loop.
    if sys.platform == 'win32':
        return asyncio.ProactorEventLoop()
    return asyncio.new_event_loop()


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / '.env')
    # WebSocket connection messages use uvicorn.error, not uvicorn.access.
    logging.getLogger('uvicorn.error').addFilter(RuntimeTokenFilter())
    windows = sys.platform == 'win32'
    production = os.getenv('WIREUP_DEPLOYMENT', '').lower() == 'production'
    # Hosted platforms supply PORT (Render); BACKEND_PORT keeps the local default.
    hosted = bool(os.getenv('PORT'))
    port = int(os.getenv('BACKEND_PORT') or os.getenv('PORT') or '8000')
    # Hosted/production instances must bind publicly (platform PORT or a production
    # deployment); a local WIREUP_HOST in .env must not keep them on loopback.
    if production or hosted:
        host = '0.0.0.0'
    else:
        host = os.getenv('WIREUP_HOST', '127.0.0.1')
    # The reloader must never run on a hosted instance. It watches backend/ (including
    # backend/data/hardware, which every command rewrites), so each save restarted the
    # worker: the runtime WebSocket was dropped and RuntimeBridge.sessions — which only
    # live in memory — were wiped, so a pending run_simulation failed with 503 and the
    # workspace looked like it simply would not run. Keep reload for local development.
    # The desktop app starts its own backend child and kills it on quit; a
    # reloader would fork a second child that outlives that cleanup.
    reload = (
        not windows
        and not production
        and not hosted
        and os.getenv('WIREUP_NO_RELOAD', '').strip().lower() not in {'1', 'true', 'yes'}
    )
    # Watchfiles uses a Selector loop on Windows, so reload must remain disabled there.
    uvicorn.run('backend.app:app', host=host, port=port,
                loop='backend.run:compiler_loop' if windows else 'auto',
                reload=reload,
                reload_dirs=['backend'] if reload else None,
                reload_excludes=['backend/data/*', '*/__pycache__/*', '*.pyc'] if reload else None,
                access_log=False)


if __name__ == '__main__':
    main()
