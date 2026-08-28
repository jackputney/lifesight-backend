"""spoken_message / code / field beyond auth — service, upstream, integrations.

Contract: docs/CLIENT_CONTRACT.md § Speakable errors. detail strings and
status codes are frozen; enrichment is purely additive.

Run:  python -m unittest tests.test_spoken_errors_v1 -v
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from main import app
from shared import db
from shared.google.errors import GoogleFailureState
from shared.spoken_errors import (
    SPOKEN_MESSAGES,
    code_for_google_state,
    spoken_error_body,
)


def _env(**overrides: str):
    base = {
        "AUTH_MODE": "dev",
        "APP_ENV": "test",
        "DATABASE_URL": "postgresql://unused:unused@localhost:5432/unused",  # pragma: allowlist secret
    }
    base.update(overrides)
    return patch.dict(os.environ, base, clear=False)


class SpokenErrorShapeTests(unittest.TestCase):
    def test_all_messages_are_single_spoken_sentences(self):
        for code, spoken in SPOKEN_MESSAGES.items():
            self.assertTrue(spoken.endswith("."), code)
            for banned in ("payload", "http", "503", "502", "config", "env"):
                self.assertNotIn(banned, spoken.lower(), code)

    def test_body_shape(self):
        body = spoken_error_body("Database temporarily unavailable", "service_unavailable")
        self.assertEqual(
            set(body), {"detail", "code", "spoken_message", "field"}
        )
        self.assertIsNone(body["field"])

    def test_google_state_mapping(self):
        self.assertEqual(
            code_for_google_state(GoogleFailureState.not_connected),
            "integration_not_connected",
        )
        self.assertEqual(
            code_for_google_state(GoogleFailureState.insufficient_scope),
            "insufficient_scope",
        )
        # Expired and revoked collapse — the remedy (reconnect) is identical.
        for state in (
            GoogleFailureState.authorization_expired,
            GoogleFailureState.authorization_revoked,
        ):
            self.assertEqual(code_for_google_state(state), "integration_not_connected")
        self.assertEqual(
            code_for_google_state(GoogleFailureState.provider_unavailable),
            "upstream_unavailable",
        )


class HttpSurfaceTests(unittest.TestCase):
    def setUp(self):
        for name in ("init_pool", "close_pool"):
            p = patch(f"shared.db.{name}", new_callable=AsyncMock)
            p.start()
            self.addCleanup(p.stop)

    def _assert_enriched(self, body, *, detail, code):
        self.assertEqual(body["detail"], detail)
        self.assertEqual(body["code"], code)
        self.assertEqual(body["spoken_message"], SPOKEN_MESSAGES[code])
        self.assertIsNone(body["field"])

    def test_database_unavailable_handler_is_enriched(self):
        with _env(), patch(
            "shared.db.list_conversations",
            new_callable=AsyncMock,
            side_effect=db.DatabaseUnavailableError(),
        ):
            with TestClient(app) as client:
                resp = client.get(
                    "/conversations", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(resp.status_code, 503)
        self._assert_enriched(
            resp.json(),
            detail="Database temporarily unavailable",
            code="service_unavailable",
        )

    def test_health_db_503_is_enriched(self):
        with _env(), patch(
            "shared.db.check_db",
            new_callable=AsyncMock,
            side_effect=db.DatabaseUnavailableError(),
        ):
            with TestClient(app) as client:
                resp = client.get("/health/db")
        self.assertEqual(resp.status_code, 503)
        self._assert_enriched(
            resp.json(),
            detail="Database temporarily unavailable",
            code="service_unavailable",
        )

    def test_voice_config_503_is_enriched_upstream_unavailable(self):
        with _env(ELEVENLABS_API_KEY=""):
            os.environ.pop("ELEVENLABS_API_KEY", None)
            with TestClient(app) as client:
                resp = client.post(
                    "/voice/speech",
                    json={"text": "Hello."},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 503)
        self._assert_enriched(
            resp.json(),
            detail="ELEVENLABS_API_KEY is not configured",
            code="upstream_unavailable",
        )

    def test_google_start_config_503_is_enriched(self):
        for var in (
            "GOOGLE_OAUTH_CLIENT_ID",
            "GOOGLE_OAUTH_CLIENT_SECRET",
            "GOOGLE_OAUTH_REDIRECT_URI",
            "GOOGLE_APP_RETURN_URI_ALLOWLIST",
        ):
            os.environ.pop(var, None)
        with _env():
            with TestClient(app) as client:
                resp = client.post(
                    "/integrations/google/start",
                    json={"app_return_uri": "lifesight://google-oauth"},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 503)
        body = resp.json()
        self.assertEqual(body["code"], "upstream_unavailable")
        self.assertEqual(body["spoken_message"], SPOKEN_MESSAGES["upstream_unavailable"])
        self.assertIsNone(body["field"])
        self.assertTrue(body["detail"])  # config detail stays developer-facing


if __name__ == "__main__":
    unittest.main()
