import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.requests import Request

from lgraph_agent.admin import (
    ADMIN_COOKIE,
    Allowlist,
    build_auth,
    hash_token,
    issue_admin_session,
    verify_admin_session,
)


def request(headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None) -> Request:
    raw = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    if cookies:
        raw.append(
            (b"cookie", "; ".join(f"{key}={value}" for key, value in cookies.items()).encode())
        )
    return Request({"type": "http", "method": "GET", "path": "/", "headers": raw, "query_string": b""})


class AllowlistTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "nested" / "allowlist.json"
        self.allowlist = Allowlist(self.path)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_add_persists_hash_not_cleartext(self) -> None:
        entry, token = self.allowlist.add("Ada@Example.com", "Ada")
        self.assertEqual(entry["identity"], "ada@example.com")
        self.assertTrue(token.startswith("wu_"))
        stored = json.loads(self.path.read_text())
        self.assertEqual(stored["users"][0]["token_hash"], hash_token(token))
        self.assertNotIn(token, self.path.read_text())
        self.assertIs(self.allowlist.find_by_token(token), self.allowlist.find_by_identity("ada@example.com"))

    def test_duplicate_rejected_and_revoke_hides_user(self) -> None:
        entry, token = self.allowlist.add("person@example.com")
        with self.assertRaises(ValueError):
            self.allowlist.add("PERSON@example.com")
        self.allowlist.update(entry["id"], active=False)
        self.assertIsNone(self.allowlist.find_by_identity("person@example.com"))
        found = self.allowlist.find_by_token(token)
        self.assertIsNotNone(found)
        self.assertFalse(found.active)

    def test_rotate_replaces_token(self) -> None:
        entry, original = self.allowlist.add("person@example.com")
        _, rotated = self.allowlist.rotate(entry["id"])
        self.assertNotEqual(original, rotated)
        self.assertIsNone(self.allowlist.find_by_token(original))
        self.assertIsNotNone(self.allowlist.find_by_token(rotated))

    def test_signed_admin_session(self) -> None:
        session = issue_admin_session("secret", 12)
        self.assertTrue(verify_admin_session(session, "secret"))
        self.assertFalse(verify_admin_session(session, "other"))
        self.assertFalse(verify_admin_session("garbage", "secret"))


class AuthDependencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.allowlist = Allowlist(Path(self.temp.name) / "allowlist.json")
        _, self.token = self.allowlist.add("ada@example.com")
        self.settings = SimpleNamespace(
            admin_token="admin-secret",
            admin_secret="session-secret",
            admin_password="password",
            api_key="legacy-key",
            allowlist_enabled=True,
            user_header="X-Agent-User",
        )
        self.require_user, self.require_admin = build_auth(self.settings, self.allowlist)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_allowlist_requires_token(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request()))
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request({"Authorization": "Bearer nope"})))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_valid_tokens_and_admin(self) -> None:
        identity = asyncio.run(self.require_user(request({"Authorization": f"Bearer {self.token}"})))
        self.assertEqual(identity.id, self.allowlist.list()[0]["id"])
        self.assertFalse(identity.admin)

        identity = asyncio.run(self.require_user(request({"Authorization": "Bearer admin-secret"})))
        self.assertTrue(identity.admin)

        identity = asyncio.run(self.require_user(request({"X-Api-Key": "legacy-key", "X-Agent-User": "ada@example.com"})))
        self.assertFalse(identity.admin)

    def test_legacy_key_requires_allowlisted_identity(self) -> None:
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(self.require_user(request({"X-Api-Key": "legacy-key", "X-Agent-User": "stranger@example.com"})))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_global_key_still_enforced_when_allowlist_off(self) -> None:
        self.settings.allowlist_enabled = False
        require_user, _ = build_auth(self.settings, self.allowlist)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(require_user(request()))
        self.assertEqual(ctx.exception.status_code, 401)
        identity = asyncio.run(require_user(request({"Authorization": "Bearer legacy-key"})))
        self.assertEqual(identity.id, "service")

    def test_admin_session_cookie(self) -> None:
        session = issue_admin_session("session-secret", 12)
        identity = asyncio.run(self.require_admin(request(cookies={ADMIN_COOKIE: session})))
        self.assertTrue(identity.admin)

    def test_admin_session_bearer_also_works(self) -> None:
        session = issue_admin_session("session-secret", 12)
        identity = asyncio.run(self.require_admin(request({"Authorization": f"Bearer {session}"})))
        self.assertTrue(identity.admin)
        user_identity = asyncio.run(self.require_user(request({"Authorization": f"Bearer {session}"})))
        self.assertTrue(user_identity.admin)


if __name__ == "__main__":
    unittest.main()
