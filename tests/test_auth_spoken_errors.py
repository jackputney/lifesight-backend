"""spoken_message / code / field on auth error responses.

Additive contract: status codes and `detail` strings are frozen (deployed
clients read them); enriched errors add `code` (stable, machine-readable),
`spoken_message` (one plain sentence for TTS), and `field` (which input, or
null). Errors without a code keep the plain {"detail": ...} body.

Security invariant tested here: no-such-user and wrong-password are
indistinguishable in every field of the response.

Run:  python -m unittest tests.test_auth_spoken_errors -v
"""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from shared.local_auth.rate_limit import LoginRateLimiter
from shared.local_auth.service import AuthError, AuthService
from shared.local_auth.store import use_memory_store


def _env(**overrides: str):
    base = {
        "AUTH_MODE": "self",
        "AUTH_JWT_SECRET": "test-jwt-secret-not-for-production",  # pragma: allowlist secret
        "APP_ENV": "test",
        "DATABASE_URL": "postgresql://unused:unused@localhost:5432/unused",  # pragma: allowlist secret
    }
    base.update(overrides)
    return patch.dict(os.environ, base, clear=False)


class AuthSpokenErrorTests(unittest.TestCase):
    def setUp(self):
        self.store = use_memory_store(True)
        self._pool_init = patch("shared.db.init_pool", new_callable=AsyncMock)
        self._pool_close = patch("shared.db.close_pool", new_callable=AsyncMock)
        self._pool_init.start()
        self._pool_close.start()
        self.addCleanup(self._pool_init.stop)
        self.addCleanup(self._pool_close.stop)
        self.addCleanup(lambda: use_memory_store(False))

    def _client(self):
        from main import app

        return TestClient(app)

    def _register(self, client, username="alice", email="alice@example.com", password="password123"):  # pragma: allowlist secret
        return client.post(
            "/auth/register",
            json={"username": username, "password": password, "email": email},
        )

    def _assert_enriched(self, body, *, detail, code, field):
        self.assertEqual(body["detail"], detail)
        self.assertEqual(body["code"], code)
        self.assertEqual(body["field"], field)
        # One plain sentence, speakable: non-empty, ends with a period, and
        # contains none of the jargon this field exists to avoid.
        spoken = body["spoken_message"]
        self.assertTrue(spoken and spoken.endswith("."))
        for banned in ("payload", "422", "401", "409", "constraint", "regex"):
            self.assertNotIn(banned, spoken.lower())

    def test_username_taken(self):
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                resp = self._register(client, email="other@example.com")
        self.assertEqual(resp.status_code, 409)
        self._assert_enriched(
            resp.json(),
            detail="Username is already taken",
            code="username_taken",
            field="username",
        )

    def test_username_invalid_format(self):
        # Passes the route's 3-32 length check, fails the charset rule.
        with _env():
            with self._client() as client:
                resp = self._register(client, username="bad!name")
        self.assertEqual(resp.status_code, 400)
        self._assert_enriched(
            resp.json(),
            detail="Username must be 3–32 characters: lowercase letters, digits, underscore",
            code="username_invalid_format",
            field="username",
        )

    def test_password_policy_enriched_at_service_level(self):
        # Passwords shorter than 8 are stopped by the route model (422,
        # unchanged — asserted below), so the service rule is exercised
        # directly to pin its enrichment.
        with self.assertRaises(AuthError) as ctx:
            asyncio.run(
                AuthService(store=self.store).register(
                    username="alice", password="short7!"  # pragma: allowlist secret
                )
            )
        exc = ctx.exception
        self.assertEqual(exc.status_code, 400)
        self.assertEqual(exc.code, "password_too_short")
        self.assertEqual(exc.field, "password")
        self.assertTrue(exc.spoken_message.endswith("."))

    def test_short_password_still_422_at_route(self):
        # Frozen status code: the route model's min_length=8 keeps firing
        # first, exactly as deployed clients see today.
        with _env():
            with self._client() as client:
                resp = self._register(client, password="short7!")  # pragma: allowlist secret
        self.assertEqual(resp.status_code, 422)

    def test_email_taken_and_invalid(self):
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                taken = self._register(client, username="bob", email="alice@example.com")
                bad = self._register(client, username="carl", email="not-an-email")
        self.assertEqual(taken.status_code, 409)
        self._assert_enriched(
            taken.json(),
            detail="Email is already taken",
            code="email_taken",
            field="email",
        )
        self.assertEqual(bad.status_code, 400)
        self._assert_enriched(
            bad.json(),
            detail="Email is invalid",
            code="email_invalid",
            field="email",
        )

    def test_invalid_credentials_paths_are_indistinguishable(self):
        """No-such-user and wrong-password: identical status AND identical
        body, field for field. Anything else is a user-enumeration oracle."""
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                wrong_password = client.post(
                    "/auth/login",
                    json={"username": "alice", "password": "wrong-password"},  # pragma: allowlist secret
                )
                no_such_user = client.post(
                    "/auth/login",
                    json={"username": "nobody_here", "password": "wrong-password"},  # pragma: allowlist secret
                )
        self.assertEqual(wrong_password.status_code, 401)
        self.assertEqual(no_such_user.status_code, 401)
        self.assertEqual(wrong_password.json(), no_such_user.json())
        self._assert_enriched(
            wrong_password.json(),
            detail="Invalid credentials",
            code="invalid_credentials",
            field=None,
        )

    def test_rate_limited(self):
        limiter = LoginRateLimiter(max_failures=2, window_seconds=600)
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                with patch("shared.local_auth.service.LOGIN_RATE_LIMITER", limiter):
                    for _ in range(2):
                        client.post(
                            "/auth/login",
                            json={"username": "alice", "password": "nope-nope"},  # pragma: allowlist secret
                        )
                    blocked = client.post(
                        "/auth/login",
                        json={"username": "alice", "password": "password123"},  # pragma: allowlist secret
                    )
        self.assertEqual(blocked.status_code, 429)
        self._assert_enriched(
            blocked.json(),
            detail="Too many login attempts. Try again later.",
            code="rate_limited",
            field=None,
        )

    def test_unenriched_errors_keep_plain_detail_body(self):
        # Refresh failures carry no code: body must be exactly {"detail": ...}
        # — byte-for-byte what deployed clients already parse.
        with _env():
            with self._client() as client:
                resp = client.post(
                    "/auth/refresh", json={"refresh_token": "not-a-real-token"}
                )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json(), {"detail": "Invalid credentials"})


if __name__ == "__main__":
    unittest.main()
