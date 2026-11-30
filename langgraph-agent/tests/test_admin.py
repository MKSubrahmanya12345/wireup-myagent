import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.requests import Request

from lgraph_agent.admin import (
    SESSION_COOKIE,
    Accounts,
    build_auth,
    hash_password,
    issue_session,
    verify_password,
    verify_session,
)


def request(headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None) -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    if cookies:
        raw.append(
            (b"cookie", "; ".join(f"{key}={value}" for key, value in cookies.items()).encode())
        )
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


class PasswordTests(unittest.TestCase):
    def test_hash_does_not_store_cleartext_and_verifies(self) -> None:
        stored = hash_password("correct horse battery staple")
        self.assertNotIn("correct horse battery staple", stored)
        self.assertTrue(stored.startswith("pbkdf2_sha256$"))
        self.assertTrue(verify_password("correct horse battery staple", stored))
        self.assertFalse(verify_password("wrong password", stored))


class AccountTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "nested" / "accounts.json"
        self.accounts = Accounts(self.path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_add_persists_hash_not_cleartext(self) -> None:
        user = self.accounts.add("Ada@Example.com", "a-good-password", "Ada")
        self.assertEqual(user["email"], "ada@example.com")
        stored = json.loads(self.path.read_text())
        raw = json.dumps(stored)
        self.assertTrue(verify_password("a-good-password", stored["accounts"][0]["password_hash"]))
        self.assertNotIn("a-good-password", raw)

    def test_duplicate_rejected_and_disabling_hides_user(self) -> None:
        user = self.accounts.add("person@example.com", "a-good-password")
        with self.assertRaises(ValueError):
            self.accounts.add("PERSON@example.com", "another-password")
        self.assertIsNotNone(self.accounts.authenticate("person@example.com", "a-good-password"))
        self.accounts.update(user["id"], active=False)
        self.assertIsNone(self.accounts.authenticate("person@example.com", "a-good-password"))

    def test_reset_password_replaces_old_password(self) -> None:
        user = self.accounts.add("person@example.com", "a-good-password")
        self.accounts.set_password(user["id"], "new-good-password")
        self.assertIsNone(self.accounts.authenticate("person@example.com", "a-good-password"))
        self.assertIsNotNone(self.accounts.authenticate("person@example.com", "new-good-password"))

    def test_bootstrap_creates_and_updates_admin(self) -> None:
        admin, created = self.accounts.bootstrap("admin@example.com", "first-password")
        self.assertTrue(created)
        self.assertTrue(admin.admin)
        self.assertIsNotNone(self.accounts.authenticate("admin@example.com", "first-password"))
        again, created = self.accounts.bootstrap("ADMIN@example.com", "second-password")
        self.assertFalse(created)
        self.assertEqual(again.id, admin.id)
        self.assertIsNone(self.accounts.authenticate("admin@example.com", "first-password"))
        self.assertIsNotNone(self.accounts.authenticate("admin@example.com", "second-password"))

    def test_short_password_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.accounts.add("person@example.com", "short")


class SessionTests(unittest.TestCase):
    def test_signed_session(self) -> None:
        account = SimpleNamespace(id="id-1", email="ada@example.com", admin=False)
        session = issue_session("secret", account, 12)  # type: ignore[arg-type]
        payload = verify_session(session, "secret")
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "id-1")
        self.assertFalse(payload["admin"])
        self.assertIsNone(verify_session(session, "other-secret"))
        self.assertIsNone(verify_session("garbage", "secret"))

    def test_expired_session_rejected(self) -> None:
        account = SimpleNamespace(id="id-1", email="ada@example.com", admin=False)
        self.assertIsNone(verify_session(issue_session("secret", account, -1), "secret"))  # type: ignore[arg-type]


class AuthDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.accounts = Accounts(Path(self.temp.name) / "accounts.json")
        admin, _ = self.accounts.bootstrap("admin@example.com", "admin-password")
        self.user = self.accounts.add("ada@example.com", "user-password")
        self.settings = SimpleNamespace(admin_secret="session-secret", session_hours=12)
        self.require_user, self.require_admin = build_auth(self.settings, self.accounts)
        self.admin_cookie = issue_session("session-secret", admin, 12)  # type: ignore[arg-type]
        self.user_cookie = issue_session("session-secret", self.accounts.find_by_id(self.user["id"]), 12)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_cookie_required_and_bearer_ignored(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request()))
        self.assertEqual(ctx.exception.status_code, 401)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request({"Authorization": f"Bearer {self.user_cookie}"})))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_valid_session_returns_identity(self) -> None:
        identity = asyncio.run(self.require_user(request(cookies={SESSION_COOKIE: self.user_cookie})))
        self.assertEqual(identity.email, "ada@example.com")
        self.assertFalse(identity.admin)

    def test_disabled_account_invalidates_session(self) -> None:
        self.accounts.update(self.user["id"], active=False)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request(cookies={SESSION_COOKIE: self.user_cookie})))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_admin_requires_admin_session(self) -> None:
        identity = asyncio.run(self.require_admin(request(cookies={SESSION_COOKIE: self.admin_cookie})))
        self.assertTrue(identity.admin)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_admin(request(cookies={SESSION_COOKIE: self.user_cookie})))
        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
