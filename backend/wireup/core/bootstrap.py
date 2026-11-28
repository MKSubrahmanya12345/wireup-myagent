"""First-run administrator bootstrap.

A fresh database has zero users, and `/login` is the only way into the studio.
Without a seeded account every install (the packaged desktop app included) is a
dead end: the login page says "Contact Admin" and no admin exists yet.

This module creates exactly one account, and only when the users table is
completely empty, so it can never resurrect access on a populated deployment:

    email     admin@wireup.space   (the single designated platform admin)
    password  WIREUP_ADMIN_PASSWORD when set, otherwise a random one written
              to a 0600 file next to the database

The password is never logged and never returned over HTTP. Only the path of the
file is logged, and the desktop console and login page point at that path.
"""

from __future__ import annotations

import logging
import os
import secrets
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlsplit

from sqlalchemy import func, select

from backend.wireup.core.auth import PRIMARY_ADMIN_EMAIL, get_password_hash, validate_password
from backend.wireup.core.database import AsyncSessionLocal, DATABASE_URL
from backend.wireup.core.db_models import User

logger = logging.getLogger('wireup.bootstrap')

PASSWORD_FILE_NAME = 'wireup-admin-password.txt'


def password_file_path() -> Path:
    """Where the generated first-run password lives (next to the database)."""
    override = os.getenv('WIREUP_ADMIN_PASSWORD_FILE', '').strip()
    if override:
        return Path(override).expanduser()
    parsed = urlsplit(DATABASE_URL)
    # sqlite+aiosqlite:////abs/path.db -> parsed.path '//abs/path.db'
    if parsed.scheme.startswith('sqlite'):
        database = os.path.normpath(unquote(parsed.path or ''))
        if database.startswith('//'):
            database = '/' + database.lstrip('/')
        if database and database not in (':memory:', '.'):
            return Path(database).parent / PASSWORD_FILE_NAME
    return Path.cwd() / PASSWORD_FILE_NAME


def _write_secret_file(path: Path, password: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        'WireUp first-run administrator\n'
        f'email: {PRIMARY_ADMIN_EMAIL}\n'
        f'password: {password}\n'
        '\n'
        'Sign in at /login, then change this password or create ordinary users\n'
        'from /admin. Delete this file once you have done so.\n',
        encoding='utf-8',
    )
    try:
        path.chmod(0o600)
    except OSError:  # pragma: no cover - non-POSIX filesystems
        pass


async def ensure_bootstrap_admin() -> Optional[dict]:
    """Create the primary admin when the database has no users at all.

    Returns a short status dict (never containing the password), or None when
    the account already existed or could not be created.
    """
    async with AsyncSessionLocal() as db:
        try:
            existing = (await db.execute(select(func.count()).select_from(User))).scalar() or 0
        except Exception:
            # Schema not ready: app.py already logged the degraded-mode warning.
            return None
        if existing:
            return None

        configured = os.getenv('WIREUP_ADMIN_PASSWORD', '').strip()
        if configured:
            try:
                validate_password(configured)
            except ValueError as error:
                logger.warning('WIREUP_ADMIN_PASSWORD ignored: %s', error)
                configured = ''
        generated = not configured
        password = configured or secrets.token_urlsafe(18)

        db.add(User(
            email=PRIMARY_ADMIN_EMAIL,
            password_hash=get_password_hash(password),
            full_name='WireUp Admin',
            role='admin',
            is_active=True,
        ))
        await db.commit()

    status = {'email': PRIMARY_ADMIN_EMAIL, 'generated_password': generated}
    if generated:
        path = password_file_path()
        try:
            _write_secret_file(path, password)
            status['password_file'] = str(path)
            logger.warning(
                'No users existed, so the first-run administrator %s was created. '
                'Its generated password is in %s (readable only by this account).',
                PRIMARY_ADMIN_EMAIL, path,
            )
        except OSError as error:  # pragma: no cover - unwritable data dir
            logger.error(
                'Created %s but could not write the password file: %s. '
                'Set WIREUP_ADMIN_PASSWORD and reset the account to recover.',
                PRIMARY_ADMIN_EMAIL, error,
            )
    else:
        logger.warning(
            'No users existed, so the first-run administrator %s was created from '
            'WIREUP_ADMIN_PASSWORD.', PRIMARY_ADMIN_EMAIL,
        )
    return status
