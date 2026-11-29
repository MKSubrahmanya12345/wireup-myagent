"""Allowlist-backed access control and admin sessions for the hosted agent.

The allowlist is a small JSON file so a Render persistent disk is enough: no
extra database is required just to decide who may use the agent. Each approved
person gets a bearer token. Tokens are stored as SHA-256 hashes; the cleartext
is shown only once, when it is created or rotated.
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

ADMIN_COOKIE = "wireup_agent_admin"
USER_COOKIE = "wireup_agent_user"
IDENTITY_RE = re.compile(r"^[A-Za-z0-9._@+-]{2,160}$")


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def secure_compare(left: str, right: str) -> bool:
    return bool(left) and bool(right) and hmac.compare_digest(left, right)


def normalize_identity(value: str) -> str:
    return value.strip().lower()


def valid_identity(value: str) -> bool:
    return bool(IDENTITY_RE.fullmatch(normalize_identity(value)))


def hash_token(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def extract_token(request: Request, *header_names: str) -> str:
    authorization = request.headers.get("authorization", "").strip()
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    for name in header_names:
        value = request.headers.get(name, "").strip()
        if value:
            return value
    return ""


@dataclass
class Entry:
    id: str
    identity: str
    name: str = ""
    token_hash: str = ""
    active: bool = True
    created_at: str = field(default_factory=utc_now)
    last_used_at: str = ""

    @classmethod
    def from_dict(cls, raw: Any) -> "Entry | None":
        if not isinstance(raw, dict):
            return None
        identity = normalize_identity(str(raw.get("identity") or raw.get("email") or ""))
        entry_id = str(raw.get("id") or "").strip()
        if not identity or not entry_id:
            return None
        return cls(
            id=entry_id,
            identity=identity,
            name=str(raw.get("name") or ""),
            token_hash=str(raw.get("token_hash") or raw.get("token") or ""),
            active=bool(raw.get("active", True)),
            created_at=str(raw.get("created_at") or utc_now()),
            last_used_at=str(raw.get("last_used_at") or ""),
        )

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "identity": self.identity,
            "name": self.name,
            "active": self.active,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at or None,
            "has_token": bool(self.token_hash),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "identity": self.identity,
            "name": self.name,
            "token_hash": self.token_hash,
            "active": self.active,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
        }


class Allowlist:
    """Thread-safe, atomically persisted allowlist."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._entries: dict[str, Entry] = {}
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
            items = raw.get("users", []) if isinstance(raw, dict) else raw
            if not isinstance(items, list):
                items = []
            self._entries = {}
            for item in items:
                entry = Entry.from_dict(item)
                if entry:
                    self._entries[entry.id] = entry

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    {"version": 1, "users": [x.to_dict() for x in self._entries.values()]},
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

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            entries = sorted(self._entries.values(), key=lambda x: x.created_at)
            return [entry.public() for entry in entries]

    def find_by_token(self, token: str) -> Entry | None:
        if not token:
            return None
        digest = hash_token(token)
        with self._lock:
            return next(
                (entry for entry in self._entries.values() if secure_compare(entry.token_hash, digest)),
                None,
            )

    def find_by_identity(self, identity: str) -> Entry | None:
        wanted = normalize_identity(identity)
        if not wanted:
            return None
        with self._lock:
            return next(
                (entry for entry in self._entries.values() if entry.identity == wanted and entry.active),
                None,
            )

    def touch(self, entry: Entry) -> None:
        with self._lock:
            current = self._entries.get(entry.id)
            if current is None:
                return
            current.last_used_at = utc_now()
            entry.last_used_at = current.last_used_at
            self._save_locked()

    def add(self, identity: str, name: str = "", token: str = "") -> tuple[dict[str, Any], str]:
        normalized = normalize_identity(identity)
        if not valid_identity(normalized):
            raise ValueError("Identity must be 2-160 characters: letters, numbers, ., _, @, + or -.")
        cleartext = token.strip() or f"wu_{secrets.token_urlsafe(24)}"
        entry = Entry(
            id=secrets.token_hex(6),
            identity=normalized,
            name=name.strip()[:120],
            token_hash=hash_token(cleartext),
        )
        with self._lock:
            if any(item.identity == normalized for item in self._entries.values()):
                raise ValueError("That identity is already allowlisted.")
            self._entries[entry.id] = entry
            self._save_locked()
            return entry.public(), cleartext

    def update(
        self, entry_id: str, *, active: bool | None = None, name: str | None = None
    ) -> dict[str, Any] | None:
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                return None
            if active is not None:
                entry.active = bool(active)
            if name is not None:
                entry.name = name.strip()[:120]
            self._save_locked()
            return entry.public()

    def remove(self, entry_id: str) -> bool:
        with self._lock:
            if self._entries.pop(entry_id, None) is None:
                return False
            self._save_locked()
            return True

    def rotate(self, entry_id: str, token: str = "") -> tuple[dict[str, Any], str] | None:
        cleartext = token.strip() or f"wu_{secrets.token_urlsafe(24)}"
        with self._lock:
            entry = self._entries.get(entry_id)
            if entry is None:
                return None
            entry.token_hash = hash_token(cleartext)
            entry.active = True
            self._save_locked()
            return entry.public(), cleartext


@dataclass(frozen=True)
class Identity:
    id: str
    label: str
    admin: bool = False
    source: str = ""


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def issue_admin_session(secret: str, hours: int) -> str:
    payload = {"sub": "admin", "exp": int(time.time()) + max(1, hours) * 3600}
    body = _b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signature = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{signature}"


def verify_admin_session(token: str, secret: str) -> bool:
    if not secret or "." not in token:
        return False
    body, signature = token.rsplit(".", 1)
    expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    if not secure_compare(signature, expected):
        return False
    try:
        payload = json.loads(_b64decode(body))
    except Exception:
        return False
    return payload.get("sub") == "admin" and float(payload.get("exp", 0)) > time.time()


def build_auth(settings: Any, allowlist: Allowlist) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """Create the FastAPI dependencies used by every protected agent route."""

    async def require_user(request: Request) -> Identity:
        supplied = extract_token(request, "x-agent-token", "x-api-key") or request.cookies.get(USER_COOKIE, "")

        if settings.admin_token and secure_compare(supplied, settings.admin_token):
            return Identity("admin", "admin", True, "admin-token")
        if settings.admin_secret and verify_admin_session(supplied, settings.admin_secret):
            return Identity("admin", "admin", True, "admin-session")

        if supplied:
            entry = allowlist.find_by_token(supplied)
            if entry and entry.active:
                allowlist.touch(entry)
                return Identity(entry.id, entry.name or entry.identity, False, "user-token")

        # Backward compatibility: the shared AGENT_API_KEY plus an identity
        # header still works, but only for someone already on the allowlist.
        legacy_key = request.headers.get("x-api-key", "").strip() or supplied
        if settings.api_key:
            if secure_compare(legacy_key, settings.api_key):
                if not settings.allowlist_enabled:
                    return Identity("service", "service", False, "service-key")
                claimed = request.headers.get(settings.user_header, "").strip()
                claimed = claimed or request.query_params.get("user", "").strip()
                entry = allowlist.find_by_identity(claimed)
                if entry and entry.active:
                    allowlist.touch(entry)
                    return Identity(entry.id, entry.name or entry.identity, False, "service-key")
                raise HTTPException(status_code=403, detail="user is not allowlisted")
            if not settings.allowlist_enabled:
                raise HTTPException(
                    status_code=401,
                    detail="invalid agent api key",
                    headers={"WWW-Authenticate": "Bearer"},
                )

        if not settings.allowlist_enabled:
            return Identity("anonymous", "anonymous", False, "open")

        if supplied:
            raise HTTPException(status_code=403, detail="agent access token is invalid or inactive")
        raise HTTPException(status_code=401, detail="agent access token required", headers={"WWW-Authenticate": "Bearer"})

    async def require_admin(request: Request) -> Identity:
        supplied = extract_token(request, "x-admin-token")
        if settings.admin_token and secure_compare(supplied, settings.admin_token):
            return Identity("admin", "admin", True, "admin-token")
        if settings.admin_secret and verify_admin_session(supplied, settings.admin_secret):
            return Identity("admin", "admin", True, "session")
        cookie = request.cookies.get(ADMIN_COOKIE, "")
        if cookie and verify_admin_session(cookie, settings.admin_secret):
            return Identity("admin", "admin", True, "session")
        raise HTTPException(status_code=401, detail="admin login required", headers={"WWW-Authenticate": "Bearer"})

    return require_user, require_admin
