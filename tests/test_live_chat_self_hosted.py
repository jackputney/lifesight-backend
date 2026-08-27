"""Live-Postgres /chat round-trip for a self-hosted auth user.

tests.test_self_hosted_auth covers the /chat route against a stateful fake,
which proves the route logic but CANNOT reproduce the original failure: the
pre-identity-rewire 500 was a foreign-key violation (conversations.user_id →
auth.users, which self-hosted users never had rows in), and a fake has no FK
constraints. This suite runs the exact path against real Postgres: register
through /auth/register (real public.users row), then /chat writing real
conversations / messages rows. Only the Anthropic model turn is mocked.

Opt-in and destructive: creates and drops its own scratch database on the
server named by DATABASE_URL (same pattern as tests.test_live_db_invariants).

Run:  RUN_LIVE_DB_INVARIANTS=1 DATABASE_URL=... python -m unittest \
          tests.test_live_chat_self_hosted -v
"""

from __future__ import annotations

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit, urlunsplit

REPO = Path(__file__).resolve().parents[1]
MIGRATIONS = REPO / "migrations"
SCRATCH_DB = "lifesight_live_chat_self_hosted"


def _enabled() -> bool:
    return os.environ.get("RUN_LIVE_DB_INVARIANTS") == "1" and bool(
        os.environ.get("DATABASE_URL")
    )


def _swap_database(dsn: str, database: str) -> str:
    parts = urlsplit(dsn)
    return urlunsplit(
        (parts.scheme, parts.netloc, f"/{database}", parts.query, parts.fragment)
    )


@unittest.skipUnless(
    _enabled(), "set RUN_LIVE_DB_INVARIANTS=1 and DATABASE_URL to run"
)
class LiveChatSelfHostedTests(unittest.TestCase):
    """POST /chat as a freshly registered self-hosted user, real FKs enforced."""

    @classmethod
    def setUpClass(cls):
        import asyncpg

        cls.asyncpg = asyncpg
        cls._admin_dsn = os.environ["DATABASE_URL"]
        cls._scratch_dsn = _swap_database(cls._admin_dsn, SCRATCH_DB)

        async def build():
            admin = await asyncpg.connect(
                cls._admin_dsn, statement_cache_size=0, timeout=60
            )
            try:
                await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
                await admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')
            finally:
                await admin.close()
            conn = await asyncpg.connect(
                cls._scratch_dsn, statement_cache_size=0, timeout=60
            )
            try:
                # Migrations 001-006 reference auth.users; stub it like CI does.
                await conn.execute("CREATE SCHEMA IF NOT EXISTS auth")
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS auth.users (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid()
                    )
                    """
                )
                for sql_file in sorted(MIGRATIONS.glob("*.sql")):
                    await conn.execute(sql_file.read_text(encoding="utf-8"))
            finally:
                await conn.close()

        asyncio.run(build())

    @classmethod
    def tearDownClass(cls):
        async def teardown():
            admin = await cls.asyncpg.connect(
                cls._admin_dsn, statement_cache_size=0, timeout=60
            )
            try:
                await admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}"')
            finally:
                await admin.close()

        asyncio.run(teardown())

    def _fetch(self, query: str, *args):
        async def go():
            conn = await self.asyncpg.connect(
                self._scratch_dsn, statement_cache_size=0, timeout=60
            )
            try:
                return await conn.fetch(query, *args)
            finally:
                await conn.close()

        return asyncio.run(go())

    def test_chat_round_trip_writes_real_rows_for_self_hosted_user(self):
        from fastapi.testclient import TestClient

        env = {
            "DATABASE_URL": self._scratch_dsn,
            "AUTH_MODE": "self",
            "AUTH_JWT_SECRET": "live-test-secret-not-for-production",  # pragma: allowlist secret
            "APP_ENV": "test",
            "ANTHROPIC_API_KEY": "live-test-placeholder",  # pragma: allowlist secret
        }
        with patch.dict(os.environ, env, clear=False):
            from main import app

            with (
                patch(
                    "main._run_model_turn",
                    new_callable=AsyncMock,
                    return_value=("Sets and reps explained.", None, None, []),
                ),
                TestClient(app) as client,
            ):
                reg = client.post(
                    "/auth/register",
                    json={
                        "username": "live_chat_probe",
                        "password": "live-probe-password-1",  # pragma: allowlist secret
                        "email": "live_chat_probe@example.com",
                    },
                )
                self.assertEqual(reg.status_code, 200, reg.text)
                body = reg.json()
                user_id = body["user"]["id"]
                headers = {"Authorization": f"Bearer {body['access_token']}"}

                first = client.post(
                    "/chat",
                    json={
                        "transcript": "What does progressive overload mean?",
                        "mode": "fitness",
                        "conversation_id": None,
                    },
                    headers=headers,
                )
                # This exact request 500'd on an FK violation before the
                # identity rewire — a fake store cannot regress-test it.
                self.assertEqual(first.status_code, 200, first.text)
                conversation_id = first.json()["conversation_id"]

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

                other = client.post(
                    "/auth/register",
                    json={
                        "username": "live_chat_probe_b",
                        "password": "live-probe-password-2",  # pragma: allowlist secret
                    },
                )
                self.assertEqual(other.status_code, 200, other.text)
                stolen = client.post(
                    "/chat",
                    json={
                        "transcript": "Continue.",
                        "mode": "fitness",
                        "conversation_id": conversation_id,
                    },
                    headers={
                        "Authorization": f"Bearer {other.json()['access_token']}"
                    },
                )
                self.assertEqual(stolen.status_code, 403, stolen.text)

        # Verify against Postgres directly — real rows, real ownership.
        users = self._fetch(
            "SELECT id FROM users WHERE username = 'live_chat_probe'"
        )
        self.assertEqual(len(users), 1)
        self.assertEqual(str(users[0]["id"]), user_id)

        convos = self._fetch(
            "SELECT id, user_id, mode FROM conversations WHERE user_id = $1::uuid",
            user_id,
        )
        self.assertEqual(len(convos), 1)
        self.assertEqual(str(convos[0]["id"]), conversation_id)
        self.assertEqual(convos[0]["mode"], "fitness")

        messages = self._fetch(
            """
            SELECT role FROM messages
            WHERE conversation_id = $1::uuid ORDER BY seq
            """,
            conversation_id,
        )
        self.assertEqual(
            [m["role"] for m in messages],
            ["user", "assistant", "user", "assistant"],
        )


if __name__ == "__main__":
    unittest.main()
