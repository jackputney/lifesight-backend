"""client_capabilities negotiation on /chat — filtering + intent fallbacks.

Run:  python -m unittest tests.test_client_capabilities -v
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from main import app
from shared.client_actions import refresh_profile_action
from shared.client_capabilities import (
    DEFAULT_ACTION_TYPES,
    LEGACY_CLIENT,
    parse_client_capabilities,
)

_CONVO = {
    "user_id": "00000000-0000-4000-8000-000000000001",
    "mode": "fitness",
    "summary_text": None,
    "summary_through_seq": None,
}


def _env(**overrides: str):
    base = {
        "AUTH_MODE": "dev",
        "APP_ENV": "test",
        "AUTH_JWT_SECRET": "test-jwt-secret-not-for-production",  # pragma: allowlist secret
        "DATABASE_URL": "postgresql://unused:unused@localhost:5432/unused",  # pragma: allowlist secret
        "ANTHROPIC_API_KEY": "unittest-placeholder",  # pragma: allowlist secret
    }
    base.update(overrides)
    return patch.dict(os.environ, base, clear=False)


class ParseClientCapabilitiesTests(unittest.TestCase):
    def test_absent_field_defaults_to_navigate_only(self):
        caps = parse_client_capabilities(None)
        self.assertIs(caps, LEGACY_CLIENT)
        self.assertFalse(caps.declared)
        self.assertEqual(caps.action_types, DEFAULT_ACTION_TYPES)
        self.assertTrue(caps.supports_action("navigate"))
        self.assertFalse(caps.supports_action("open_conversation"))
        self.assertFalse(caps.supports_action("refresh_profile"))

    def test_present_field_is_complete_declaration(self):
        caps = parse_client_capabilities(
            ["action:navigate", "action:open_conversation"]
        )
        self.assertTrue(caps.declared)
        self.assertTrue(caps.supports_action("open_conversation"))
        self.assertFalse(caps.supports_action("refresh_profile"))

    def test_empty_list_means_no_actions(self):
        caps = parse_client_capabilities([])
        self.assertTrue(caps.declared)
        self.assertEqual(caps.action_types, frozenset())
        self.assertFalse(caps.supports_action("navigate"))

    def test_unknown_tokens_are_ignored_not_errors(self):
        caps = parse_client_capabilities(
            [
                "action:navigate",
                "action:teleport",          # unknown action name
                "widget:whatever",          # unknown family
                "panel:NOT VALID!",         # malformed panel name
                "",                         # junk
            ]
        )
        self.assertEqual(caps.action_types, frozenset({"navigate"}))
        self.assertEqual(caps.panel_types, frozenset())

    def test_panel_names_are_an_open_set(self):
        # The gate controls emission, not the type space: any well-formed
        # panel name is a valid declaration, including ones the backend
        # doesn't emit yet.
        caps = parse_client_capabilities(
            ["panel:workout_sets", "panel:hologram_map"]
        )
        self.assertEqual(
            caps.panel_types, frozenset({"workout_sets", "hologram_map"})
        )

    def test_tokens_are_case_and_whitespace_insensitive(self):
        caps = parse_client_capabilities(["  Action:Navigate  ", "PANEL:EXERCISE"])
        self.assertTrue(caps.supports_action("navigate"))
        self.assertIn("exercise", caps.panel_types)

    def test_filter_actions_drops_undeclared_types(self):
        caps = parse_client_capabilities(["action:navigate"])
        kept = caps.filter_actions([refresh_profile_action()])
        self.assertEqual(kept, [])


class ChatCapabilityGatingTests(unittest.TestCase):
    """Route-level behavior with mocked persistence (same pattern as
    tests.test_client_actions)."""

    def setUp(self):
        patches = {
            "_pool_init": patch("shared.db.init_pool", new_callable=AsyncMock),
            "_pool_close": patch("shared.db.close_pool", new_callable=AsyncMock),
            "_create": patch("shared.db.create_conversation", new_callable=AsyncMock),
            "_get": patch(
                "shared.db.get_conversation", new_callable=AsyncMock, return_value=None
            ),
            "_load_seq": patch(
                "shared.db.load_messages_with_seq",
                new_callable=AsyncMock,
                return_value=[],
            ),
            "_append": patch("shared.db.append_message", new_callable=AsyncMock),
            "_title": patch(
                "shared.db.set_conversation_title_if_empty", new_callable=AsyncMock
            ),
            "_find_open": patch(
                "shared.db.find_conversations_for_open",
                new_callable=AsyncMock,
                return_value=[],
            ),
            "_profile": patch(
                "main.get_profile",
                new_callable=AsyncMock,
                return_value=__import__(
                    "shared.profile_schema", fromlist=["empty_profile"]
                ).empty_profile("00000000-0000-4000-8000-000000000001"),
            ),
        }
        self.mocks = {}
        for name, p in patches.items():
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)

    def _post(self, transcript: str, *, capabilities=..., mode: str = "fitness"):
        payload = {"transcript": transcript, "mode": mode, "conversation_id": None}
        if capabilities is not ...:
            payload["client_capabilities"] = capabilities
        with _env():
            with TestClient(app) as client:
                return client.post(
                    "/chat", json=payload, headers={"Authorization": "Bearer test"}
                )

    # -- absent field: today's iOS keeps exactly today's behavior --

    def test_absent_field_still_navigates(self):
        resp = self._post("Open fitness.")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json()["client_actions"],
            [{"type": "navigate", "target": "fitness"}],
        )

    def test_absent_field_gates_open_conversation_with_spoken_fallback(self):
        with patch("main._run_model_turn", new_callable=AsyncMock) as turn:
            resp = self._post("Open my last fitness conversation.")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["client_actions"], [])
        # The reply must NOT be an acknowledgement of something that won't
        # happen — it explains the limitation instead.
        self.assertIn("isn't available", body["reply"])
        turn.assert_not_called()
        # The conversation search never ran — short-circuited before lookup.
        self.mocks["_find_open"].assert_not_called()

    # -- declared field: complete declaration semantics --

    def test_declared_open_conversation_gets_the_action(self):
        self.mocks["_find_open"].return_value = [
            {
                "id": "00000000-0000-4000-8000-0000000000aa",
                "mode": "fitness",
                "started_at": None,
            }
        ]
        resp = self._post(
            "Open my last fitness conversation.",
            capabilities=["action:navigate", "action:open_conversation"],
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        actions = resp.json()["client_actions"]
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["type"], "open_conversation")
        self.assertEqual(
            actions[0]["conversation_id"], "00000000-0000-4000-8000-0000000000aa"
        )

    def test_declared_without_navigate_gets_spoken_fallback(self):
        resp = self._post("Open fitness.", capabilities=["action:open_conversation"])
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["client_actions"], [])
        self.assertIn("isn't available", body["reply"])

    def test_empty_declaration_disables_navigate(self):
        resp = self._post("Open fitness.", capabilities=[])
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["client_actions"], [])

    def test_blocked_alias_reply_unchanged_regardless_of_capabilities(self):
        resp = self._post("Open health.", capabilities=[])
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["client_actions"], [])
        self.assertIn("Health", body["reply"])

    # -- model-turn actions are filtered, reply untouched --

    def test_refresh_profile_filtered_for_legacy_client(self):
        with patch(
            "main._run_model_turn",
            new_callable=AsyncMock,
            return_value=("Noted.", None, None, [refresh_profile_action()]),
        ):
            resp = self._post("Remember that I prefer morning workouts.")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["reply"], "Noted.")
        self.assertEqual(body["client_actions"], [])

    # -- panel:* gating on /chat --

    def _panel_turn(self):
        from shared.visual_panels import VisualPanel

        panel = VisualPanel(type="exercise", data={"exercise_name": "Bench Press"})
        return patch(
            "main._run_model_turn",
            new_callable=AsyncMock,
            return_value=("Bench press, set two.", None, panel, []),
        )

    def test_absent_declaration_suppresses_panels(self):
        with self._panel_turn():
            resp = self._post("How is my workout going?")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertIsNone(body["visual_panel"])
        self.assertEqual(body["reply"], "Bench press, set two.")

    def test_declared_panel_type_is_emitted(self):
        with self._panel_turn():
            resp = self._post(
                "How is my workout going?",
                capabilities=["action:navigate", "panel:exercise"],
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["visual_panel"]["type"], "exercise")

    def test_undeclared_panel_type_is_suppressed(self):
        with self._panel_turn():
            resp = self._post(
                "How is my workout going?",
                capabilities=["action:navigate", "panel:workout_sets"],
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNone(resp.json()["visual_panel"])

    def test_refresh_profile_kept_when_declared(self):
        with patch(
            "main._run_model_turn",
            new_callable=AsyncMock,
            return_value=("Noted.", None, None, [refresh_profile_action()]),
        ):
            resp = self._post(
                "Remember that I prefer morning workouts.",
                capabilities=["action:navigate", "action:refresh_profile"],
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(
            resp.json()["client_actions"], [{"type": "refresh_profile"}]
        )


if __name__ == "__main__":
    unittest.main()
