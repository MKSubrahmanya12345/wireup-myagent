"""Email/password accounts and signed-cookie sessions for the hosted agent.

There are no user-facing bearer tokens. One account (bootstraped from
``AGENT_ADMIN_EMAIL`` / ``AGENT_ADMIN_PASSWORD``) is the administrator; that
account signs in at ``/login`` and creates every other account in ``/admin``.
Passwords are stored as PBKDF2-HMAC-SHA256 hashes and sessions are HMAC-signed
cookies, so a small JSON file on a Render disk is enough.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import HTTPException, Request

SESSION_COOKIE = "wireup_agent_session"
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
PBKDF2_ITERATIONS = 210_000
MAX_EMAIL_LENGTH = 254
MAX_NAME_LENGTH = 120
MAX_PASSWORD_LENGTH = 1024


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def secure_compare(left: str, right: str) -> bool:
    return bool(left) and bool(right) and hmac.compare_digest(left, right)


def normalize_email(value: str) -> str:
    return value.strip().lower()


def valid_email(value: str) -> bool:
    email = normalize_email(value)
    return len(email) <= MAX_EMAIL_LENGTH and bool(EMAIL_RE.fullmatch(email))


def validate_password(value: str) -> str:
    password = str(value or "")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at most {MAX_PASSWORD_LENGTH} characters.")
    return password


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    if not password or not stored:
        return False
    try:
        algorithm, raw_iterations, raw_salt, raw_digest = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        iterations = int(raw_iterations)
        salt = _b64decode(raw_salt)
        expected = _b64decode(raw_digest)
    except (ValueError, TypeError):
        return False
    if iterations <= 0 or iterations > 5_000_000:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def issue_session(secret: str, account: "Account", hours: int) -> str:
    now = int(time.time())
    payload = {
        "sub": account.id,
        "email": account.email,
        "admin": bool(account.admin),
        "iat": now,
        "exp": now + int(hours) * 3600,
    }
    body = _b64encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_session(token: str, secret: str) -> dict[str, Any] | None:
    if not secret or not token or "." not in token:
        return None
    body, signature = token.rsplit(".", 1)
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not secure_compare(signature, expected):
        return None
    try:
        payload = json.loads(_b64decode(body))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    try:
        expires = float(payload.get("exp", 0))
    except (TypeError, ValueError):
        return None
    if expires <= time.time():
        return None
    if not str(payload.get("sub") or "") or not str(payload.get("email") or ""):
        return None
    return payload


@dataclass
class Account:
    id: str
    email: str
    password_hash: str
    name: str = ""
    admin: bool = False
    active: bool = True
    created_at: str = field(default_factory=utc_now)
    last_login_at: str = ""
    source: str = "admin"

    @classmethod
    def from_dict(cls, raw: Any) -> "Account | None":
        if not isinstance(raw, dict):
            return None
        email = normalize_email(str(raw.get("email") or raw.get("identity") or ""))
        account_id = str(raw.get("id") or "").strip()
        if not email or not account_id:
            return None
        return cls(
            id=account_id,
            email=email,
            password_hash=str(raw.get("password_hash") or ""),
            name=str(raw.get("name") or "")[:MAX_NAME_LENGTH],
            admin=bool(raw.get("admin", False)),
            active=bool(raw.get("active", True)),
            created_at=str(raw.get("created_at") or utc_now()),
            last_login_at=str(raw.get("last_login_at") or ""),
            source=str(raw.get("source") or "admin"),
        )

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "admin": self.admin,
            "active": self.active,
            "created_at": self.created_at,
            "last_login_at": self.last_login_at or None,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "password_hash": self.password_hash,
            "admin": self.admin,
            "active": self.active,
            "created_at": self.created_at,
            "last_login_at": self.last_login_at,
            "source": self.source,
        }


class Accounts:
    """Thread-safe, atomically persisted account store."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._accounts: dict[str, Account] = {}
        self.load()

    def load(self) -> None:
        with self._lock:
            raw: Any = None
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                raw = []
            except Exception:
                # A corrupt file must fail closed, not silently open the agent.
                raw = []
            items = raw.get("accounts", []) if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                items = []
            self._accounts = {}
            for item in items:
                account = Account.from_dict(item)
                if account:
                    self._accounts[account.id] = account

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "version": 2,
                        "accounts": [item.to_dict() for item in self._accounts.values()],
                    },
                    handle,
                    indent=2,
                )
                handle.write("\n")
            os.replace(temp_name, self.path)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise

    def bootstrap(self, email: str, password: str) -> tuple[Account, bool]:
        """Ensure one env-configured administrator exists; return (account, created)."""
        normalized = normalize_email(email)
        if not valid_email(normalized):
            raise ValueError("AGENT_ADMIN_EMAIL must be a valid email address.")
        password = validate_password(password)
        with self._lock:
            existing = next(
                (item for item in self._accounts.values() if item.email == normalized), None
            )
            created = existing is None
            if existing is None:
                existing = Account(
                    id=secrets.token_hex(8),
                    email=normalized,
                    password_hash=hash_password(password),
                    name="Administrator",
                    admin=True,
                    source="env",
                )
                self._accounts[existing.id] = existing
            else:
                existing.admin = True
                existing.active = True
                existing.source = "env"
                if not verify_password(password, existing.password_hash):
                    existing.password_hash = hash_password(password)
            for item in self._accounts.values():
                if item.id != existing.id and item.source == "env" and item.admin:
                    item.admin = False
                    item.source = "admin"
            self._save_locked()
            return existing, created

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            accounts = sorted(
                self._accounts.values(), key=lambda item: (not item.admin, item.created_at)
            )
            return [item.public() for item in accounts]

    def find_by_id(self, account_id: str) -> Account | None:
        with self._lock:
            return self._accounts.get(str(account_id or ""))

    def find_by_email(self, email: str) -> Account | None:
        wanted = normalize_email(email)
        if not wanted:
            return None
        with self._lock:
            return next(
                (item for item in self._accounts.values() if item.email == wanted and item.active),
                None,
            )

    def authenticate(self, email: str, password: str) -> Account | None:
        account = self.find_by_email(email)
        if not account or not password:
            return None
        if not verify_password(str(password), account.password_hash):
            return None
        return account

    def touch_login(self, account: Account) -> None:
        with self._lock:
            current = self._accounts.get(account.id)
            if current is None:
                return
            current.last_login_at = utc_now()
            account.last_login_at = current.last_login_at
            self._save_locked()

    def add(self, email: str, password: str, name: str = "") -> dict[str, Any]:
        normalized = normalize_email(email)
        if not valid_email(normalized):
            raise ValueError("Enter a valid email address.")
        password = validate_password(password)
        with self._lock:
            if any(item.email == normalized for item in self._accounts.values()):
                raise ValueError("An account with that email already exists.")
            account = Account(
                id=secrets.token_hex(8),
                email=normalized,
                password_hash=hash_password(password),
                name=name.strip()[:MAX_NAME_LENGTH],
            )
            self._accounts[account.id] = account
            self._save_locked()
            return account.public()

    def update(
        self, account_id: str, *, active: bool | None = None, name: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                return None
            if active is not None:
                account.active = bool(active)
            if name is not None:
                account.name = str(name).strip()[:MAX_NAME_LENGTH]
            self._save_locked()
            return account.public()

    def set_password(self, account_id: str, password: str) -> dict[str, Any] | None:
        password = validate_password(password)
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None:
                return None
            account.password_hash = hash_password(password)
            account.active = True
            self._save_locked()
            return account.public()

    def remove(self, account_id: str) -> bool:
        with self._lock:
            account = self._accounts.get(account_id)
            if account is None or account.admin:
                return False
            del self._accounts[account_id]
            self._save_locked()
            return True


@dataclass(frozen=True)
class Identity:
    id: str
    label: str
    admin: bool = False
    email: str = ""
    source: str = "session"


def build_auth(settings: Any, accounts: Accounts) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Create the FastAPI dependencies used by every protected agent route."""

    async def require_user(request: Request) -> Identity:
        payload = verify_session(request.cookies.get(SESSION_COOKIE, ""), settings.admin_secret)
        if payload is None:
            raise HTTPException(
                status_code=401,
                detail="sign in with your email and password at /login",
            )
        account = accounts.find_by_id(str(payload.get("sub") or ""))
        if (
            account is None
            or not account.active
            or account.email != normalize_email(str(payload.get("email") or ""))
        ):
            raise HTTPException(status_code=401, detail="session is no longer valid")
        return Identity(account.id, account.email, account.admin, account.email, "session")

    async def require_admin(request: Request) -> Identity:
        identity = await require_user(request)
        if not identity.admin:
            raise HTTPException(status_code=403, detail="admin account required")
        return identity

    return require_user, require_admin
