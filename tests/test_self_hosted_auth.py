"""Self-hosted username/password auth — memory store + TestClient.

Run:  python -m unittest tests.test_self_hosted_auth -v
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import jwt
from fastapi.testclient import TestClient

from shared.auth import assert_auth_mode_allowed
from shared.local_auth import passwords
from shared.local_auth.rate_limit import LoginRateLimiter
from shared.local_auth.store import use_memory_store
from shared.local_auth.tokens import ACCESS_AUD
from shared.profile_schema import empty_profile


def _env(**overrides: str):
    base = {
        "AUTH_MODE": "self",
        "AUTH_JWT_SECRET": "test-jwt-secret-not-for-production",  # pragma: allowlist secret
        "APP_ENV": "test",
        "DATABASE_URL": "postgresql://unused:unused@localhost:5432/unused",  # pragma: allowlist secret
    }
    base.update(overrides)
    return patch.dict(os.environ, base, clear=False)


class SelfHostedAuthTests(unittest.TestCase):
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
            json={
                "username": username,
                "password": password,
                "email": email,
                "display_name": "Alice",
            },
        )

    def test_01_registration(self):
        with _env():
            with self._client() as client:
                resp = self._register(client)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertIn("access_token", body)
        self.assertIn("refresh_token", body)
        self.assertEqual(body["user"]["username"], "alice")
        self.assertNotIn("password", body)
        self.assertNotIn("password_hash", body)

    def test_02_duplicate_username(self):
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                resp = self._register(client, email="other@example.com")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Username", resp.json()["detail"])

    def test_03_duplicate_email(self):
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
                resp = self._register(client, username="bob", email="alice@example.com")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("Email", resp.json()["detail"])

    def test_04_password_is_hashed(self):
        with _env():
            with self._client() as client:
                self.assertEqual(self._register(client).status_code, 200)
        user = next(iter(self.store.users.values()))
        self.assertTrue(user["password_hash"].startswith("$argon2id$"))
        self.assertNotEqual(user["password_hash"], "password123")  # pragma: allowlist secret
        self.assertTrue(passwords.verify_password(user["password_hash"], "password123"))  # pragma: allowlist secret

    def test_05_valid_login(self):
        with _env():
            with self._client() as client:
                self._register(client)
                resp = client.post(
                    "/auth/login",
                    json={"username": "alice", "password": "password123"},  # pragma: allowlist secret
                )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["user"]["username"], "alice")
        self.assertTrue(resp.json()["access_token"])

    def test_06_invalid_login_generic(self):
        with _env():
            with self._client() as client:
                self._register(client)
                resp = client.post(
                    "/auth/login",
                    json={"username": "alice", "password": "wrong-password"},  # pragma: allowlist secret
                )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["detail"], "Invalid credentials")

    def test_07_access_token_authenticates_me(self):
        with _env():
            with self._client() as client:
                reg = self._register(client).json()
                resp = client.get(
                    "/auth/me",
                    headers={"Authorization": f"Bearer {reg['access_token']}"},
                )
                prot = client.get(
                    "/auth/protected",
                    headers={"Authorization": f"Bearer {reg['access_token']}"},
                )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["username"], "alice")
        self.assertEqual(prot.status_code, 200)
        self.assertEqual(prot.json()["user_id"], reg["user"]["id"])

    def test_08_expired_access_token_rejected(self):
        with _env():
            with self._client() as client:
                reg = self._register(client).json()
                user_id = reg["user"]["id"]
                # Pull session id from a fresh mint then overwrite with expired JWT.
                sid = next(iter(self.store.sessions))
                past = datetime.now(timezone.utc) - timedelta(hours=1)
                expired = jwt.encode(
                    {
                        "sub": user_id,
                        "sid": sid,
                        "typ": "access",
                        "aud": ACCESS_AUD,
                        "iat": int(past.timestamp()),
                        "exp": int((past + timedelta(minutes=1)).timestamp()),
                    },
                    os.environ["AUTH_JWT_SECRET"],
                    algorithm="HS256",
                )
                resp = client.get(
                    "/auth/me",
                    headers={"Authorization": f"Bearer {expired}"},
                )
        self.assertEqual(resp.status_code, 401)

    def test_09_refresh_token_rotation(self):
        with _env():
            with self._client() as client:
                reg = self._register(client).json()
                old_refresh = reg["refresh_token"]
                resp = client.post(
                    "/auth/refresh", json={"refresh_token": old_refresh}
                )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertNotEqual(body["refresh_token"], old_refresh)
        self.assertTrue(body["access_token"])

    def test_10_old_refresh_rejected_after_rotation(self):
        with _env():
            with self._client() as client:
                reg = self._register(client).json()
                old_refresh = reg["refresh_token"]
                self.assertEqual(
                    client.post(
                        "/auth/refresh", json={"refresh_token": old_refresh}
                    ).status_code,
                    200,
                )
                resp = client.post(
                    "/auth/refresh", json={"refresh_token": old_refresh}
                )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["detail"], "Invalid credentials")

    def test_11_logout_revokes_session(self):
        with _env():
            with self._client() as client:
                reg = self._register(client).json()
                headers = {"Authorization": f"Bearer {reg['access_token']}"}
                out = client.post(
                    "/auth/logout",
                    headers=headers,
                    json={"refresh_token": reg["refresh_token"]},
                )
                self.assertEqual(out.status_code, 200)
                me = client.get("/auth/me", headers=headers)
                refresh = client.post(
                    "/auth/refresh",
                    json={"refresh_token": reg["refresh_token"]},
                )
        self.assertEqual(me.status_code, 401)
        self.assertEqual(refresh.status_code, 401)

    def test_12_logout_all_revokes_all_sessions(self):
        with _env():
            with self._client() as client:
                a = self._register(client).json()
                b = client.post(
                    "/auth/login",
                    json={"username": "alice", "password": "password123"},  # pragma: allowlist secret
                ).json()
                headers = {"Authorization": f"Bearer {a['access_token']}"}
                resp = client.post("/auth/logout-all", headers=headers)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(
                    client.get("/auth/me", headers=headers).status_code, 401
                )
                self.assertEqual(
                    client.get(
                        "/auth/me",
                        headers={"Authorization": f"Bearer {b['access_token']}"},
                    ).status_code,
                    401,
                )
                self.assertEqual(
                    client.post(
                        "/auth/refresh", json={"refresh_token": a["refresh_token"]}
                    ).status_code,
                    401,
                )
                self.assertEqual(
                    client.post(
                        "/auth/refresh", json={"refresh_token": b["refresh_token"]}
                    ).status_code,
                    401,
                )

    def test_13_user_a_cannot_access_user_b_data(self):
        with _env():
            with self._client() as client:
                a = self._register(client, username="alice", email="a@example.com").json()
                b = self._register(client, username="bob", email="b@example.com").json()
                a_me = client.get(
                    "/auth/me",
                    headers={"Authorization": f"Bearer {a['access_token']}"},
                ).json()
                b_me = client.get(
                    "/auth/me",
                    headers={"Authorization": f"Bearer {b['access_token']}"},
                ).json()
                # Identity comes only from the token — A never sees B.
                self.assertEqual(a_me["id"], a["user"]["id"])
                self.assertEqual(b_me["id"], b["user"]["id"])
                self.assertNotEqual(a_me["id"], b_me["id"])
                self.assertEqual(a_me["username"], "alice")
                self.assertEqual(b_me["username"], "bob")
                # Forged token with B's sid but A's sub (or swapped) fails session check.
                forged = jwt.encode(
                    {
                        "sub": a["user"]["id"],
                        "sid": next(
                            sid
                            for sid, s in self.store.sessions.items()
                            if str(s["user_id"]) == b["user"]["id"]
                        ),
                        "typ": "access",
                        "aud": ACCESS_AUD,
                        "iat": int(datetime.now(timezone.utc).timestamp()),
                        "exp": int(
                            (datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()
                        ),
                    },
                    os.environ["AUTH_JWT_SECRET"],
                    algorithm="HS256",
                )
                bad = client.get(
                    "/auth/me", headers={"Authorization": f"Bearer {forged}"}
                )
                self.assertEqual(bad.status_code, 401)

    def test_14_rate_limiting(self):
        limiter = LoginRateLimiter(max_failures=3, window_seconds=600)
        with _env():
            with self._client() as client:
                self._register(client)
                with patch("shared.local_auth.service.LOGIN_RATE_LIMITER", limiter):
                    for _ in range(3):
                        resp = client.post(
                            "/auth/login",
                            json={"username": "alice", "password": "nope"},  # pragma: allowlist secret
                        )
                        self.assertEqual(resp.status_code, 401)
                    blocked = client.post(
                        "/auth/login",
                        json={"username": "alice", "password": "nope"},  # pragma: allowlist secret
                    )
                    self.assertEqual(blocked.status_code, 429)
                    still = client.post(
                        "/auth/login",
                        json={"username": "alice", "password": "password123"},  # pragma: allowlist secret
                    )
                    self.assertEqual(still.status_code, 429)

    def test_15_chat_round_trip_creates_conversation_for_self_hosted_user(self):
        """The post-identity-rewire conversation-write path, end to end:
        register → /chat with the self-hosted access token → conversation
        created and owned by that user → reuse of the returned
        conversation_id resolves to the same conversation."""
        convos: dict[str, dict] = {}

        async def _create(conversation_id, user_id, mode, title=None):
            convos[conversation_id] = {
                "user_id": user_id,
                "mode": mode,
                "summary_text": None,
                "summary_through_seq": None,
            }

        async def _get(conversation_id):
            return convos.get(conversation_id)

        model_turn = AsyncMock(return_value=("Sets and reps explained.", None, None, []))
        with _env(ANTHROPIC_API_KEY="unittest-placeholder"):  # pragma: allowlist secret
            with (
                patch("shared.db.create_conversation", side_effect=_create),
                patch("shared.db.get_conversation", side_effect=_get),
                patch("shared.db.load_messages_with_seq", new_callable=AsyncMock, return_value=[]),
                patch("shared.db.append_message", new_callable=AsyncMock) as append,
                patch("shared.db.set_conversation_title_if_empty", new_callable=AsyncMock),
                patch("main._run_model_turn", model_turn),
                patch(
                    "main.get_profile",
                    new_callable=AsyncMock,
                    return_value=empty_profile("00000000-0000-4000-8000-000000000001"),
                ),
                self._client() as client,
            ):
                reg = self._register(client).json()
                user_id = reg["user"]["id"]
                headers = {"Authorization": f"Bearer {reg['access_token']}"}

                first = client.post(
                    "/chat",
                    json={
                        "transcript": "What does progressive overload mean?",
                        "mode": "fitness",
                        "conversation_id": None,
                    },
                    headers=headers,
                )
                self.assertEqual(first.status_code, 200, first.text)
                body = first.json()
                conversation_id = body["conversation_id"]
                self.assertEqual(body["reply"], "Sets and reps explained.")
                # The conversation row was written with the SELF-HOSTED user's
                # id — the exact path that 500'd before the identity rewire.
                self.assertIn(conversation_id, convos)
                self.assertEqual(convos[conversation_id]["user_id"], user_id)
                # User + assistant messages persisted against that conversation.
                appended_convos = {c.args[0] for c in append.await_args_list}
                self.assertEqual(appended_convos, {conversation_id})

                second = client.post(
                    "/chat",
                    json={
                        "transcript": "And how do I apply it?",
                        "mode": "fitness",
                        "conversation_id": conversation_id,
                    },
                    headers=headers,
                )
                self.assertEqual(second.status_code, 200, second.text)
                self.assertEqual(second.json()["conversation_id"], conversation_id)
                # Reuse resolved the existing row — no second conversation.
                self.assertEqual(len(convos), 1)
                self.assertEqual(model_turn.await_count, 2)

    def test_16_chat_conversation_is_owner_scoped_across_self_hosted_users(self):
        convos: dict[str, dict] = {}

        async def _create(conversation_id, user_id, mode, title=None):
            convos[conversation_id] = {
                "user_id": user_id,
                "mode": mode,
                "summary_text": None,
                "summary_through_seq": None,
            }

        async def _get(conversation_id):
            return convos.get(conversation_id)

        with _env(ANTHROPIC_API_KEY="unittest-placeholder"):  # pragma: allowlist secret
            with (
                patch("shared.db.create_conversation", side_effect=_create),
                patch("shared.db.get_conversation", side_effect=_get),
                patch("shared.db.load_messages_with_seq", new_callable=AsyncMock, return_value=[]),
                patch("shared.db.append_message", new_callable=AsyncMock),
                patch("shared.db.set_conversation_title_if_empty", new_callable=AsyncMock),
                patch(
                    "main._run_model_turn",
                    new_callable=AsyncMock,
                    return_value=("Reply.", None, None, []),
                ),
                patch(
                    "main.get_profile",
                    new_callable=AsyncMock,
                    return_value=empty_profile("00000000-0000-4000-8000-000000000001"),
                ),
                self._client() as client,
            ):
                alice = self._register(client, username="alice", email="a@example.com").json()
                bob = self._register(client, username="bob", email="b@example.com").json()
                first = client.post(
                    "/chat",
                    json={"transcript": "Hello there.", "mode": "fitness", "conversation_id": None},
                    headers={"Authorization": f"Bearer {alice['access_token']}"},
                )
                self.assertEqual(first.status_code, 200, first.text)
                conversation_id = first.json()["conversation_id"]
                stolen = client.post(
                    "/chat",
                    json={
                        "transcript": "Continue.",
                        "mode": "fitness",
                        "conversation_id": conversation_id,
                    },
                    headers={"Authorization": f"Bearer {bob['access_token']}"},
                )
        self.assertEqual(stolen.status_code, 403)

    def test_17_chat_without_token_rejected_in_self_mode(self):
        with _env():
            with self._client() as client:
                resp = client.post(
                    "/chat",
                    json={"transcript": "Hello.", "mode": "fitness", "conversation_id": None},
                )
        self.assertEqual(resp.status_code, 401)

    def test_18_production_refuses_dev_auth_bypass(self):
        with _env(
            AUTH_MODE="dev",
            APP_ENV="production",
            CORS_ALLOW_ORIGINS="https://app.example",
        ):
            with self.assertRaises(RuntimeError) as ctx:
                assert_auth_mode_allowed()
            self.assertIn("AUTH_MODE must be 'self'", str(ctx.exception))
        with _env(
            AUTH_MODE="dev",
            ENVIRONMENT="prod",
            APP_ENV="",
            CORS_ALLOW_ORIGINS="https://app.example",
        ):
            # ENVIRONMENT alone also counts when APP_ENV empty — auth.py ORs both.
            os.environ.pop("APP_ENV", None)
            os.environ["ENVIRONMENT"] = "prod"
            os.environ["AUTH_MODE"] = "dev"
            os.environ["CORS_ALLOW_ORIGINS"] = "https://app.example"
            with self.assertRaises(RuntimeError):
                assert_auth_mode_allowed()
        with _env(AUTH_MODE="dev", APP_ENV="development"):
            assert_auth_mode_allowed()  # allowed


if __name__ == "__main__":
    unittest.main()
