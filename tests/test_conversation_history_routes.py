"""Conversation history routes — list / fetch / messages / rename / delete.

Contract under test: docs/CLIENT_CONTRACT.md § Conversation history.
Ownership rule: nonexistent and foreign ids collapse to the same 404 —
never confirm a foreign conversation exists.

Run:  python -m unittest tests.test_conversation_history_routes -v
"""

from __future__ import annotations

import os
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from main import app
from shared.auth import DEV_FAKE_USER_ID

OWNER = DEV_FAKE_USER_ID
STRANGER = "ffffffff-0000-4000-8000-000000000099"
CID = "11111111-0000-4000-8000-000000000011"
NOW = datetime(2026, 8, 28, 12, 0, 0, tzinfo=timezone.utc)


def _row(**overrides):
    row = {
        "id": CID,
        "user_id": OWNER,
        "mode": "fitness",
        "title": "Leg day",
        "started_at": NOW,
        "last_message_at": NOW,
        "created_at": NOW,
    }
    row.update(overrides)
    return row


def _env():
    return patch.dict(
        os.environ,
        {
            "AUTH_MODE": "dev",
            "APP_ENV": "test",
            "DATABASE_URL": "postgresql://unused:unused@localhost:5432/unused",  # pragma: allowlist secret
        },
        clear=False,
    )


class ConversationRouteTestBase(unittest.TestCase):
    def setUp(self):
        for name in ("init_pool", "close_pool"):
            p = patch(f"shared.db.{name}", new_callable=AsyncMock)
            p.start()
            self.addCleanup(p.stop)

    def _client(self):
        return TestClient(app)


class ListConversationsTests(ConversationRouteTestBase):
    def test_list_shape_and_cursor(self):
        rows = [_row(), _row(id="11111111-0000-4000-8000-000000000012", title="")]
        with _env(), patch(
            "shared.db.list_conversations", new_callable=AsyncMock, return_value=rows
        ):
            with self._client() as client:
                resp = client.get(
                    "/conversations?limit=2",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(len(body["conversations"]), 2)
        first = body["conversations"][0]
        for key in ("id", "mode", "title", "updated_at", "last_message_at"):
            self.assertIn(key, first)
        # Full page → cursor present; opaque but non-empty.
        self.assertTrue(body["next_cursor"])

    def test_title_is_never_empty(self):
        rows = [_row(title=""), _row(id="11111111-0000-4000-8000-000000000013", title=None)]
        with _env(), patch(
            "shared.db.list_conversations", new_callable=AsyncMock, return_value=rows
        ):
            with self._client() as client:
                resp = client.get(
                    "/conversations", headers={"Authorization": "Bearer test"}
                )
        titles = [c["title"] for c in resp.json()["conversations"]]
        self.assertEqual(titles, ["Fitness chat", "Fitness chat"])

    def test_partial_page_has_no_cursor(self):
        with _env(), patch(
            "shared.db.list_conversations", new_callable=AsyncMock, return_value=[_row()]
        ):
            with self._client() as client:
                resp = client.get(
                    "/conversations?limit=20",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertIsNone(resp.json()["next_cursor"])

    def test_invalid_cursor_is_400(self):
        with _env(), patch(
            "shared.db.list_conversations",
            new_callable=AsyncMock,
            side_effect=ValueError("invalid cursor"),
        ):
            with self._client() as client:
                resp = client.get(
                    "/conversations?cursor=garbage",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 400)


class GetConversationTests(ConversationRouteTestBase):
    def test_owned_conversation_returned(self):
        with _env(), patch(
            "shared.db.get_conversation", new_callable=AsyncMock, return_value=_row()
        ):
            with self._client() as client:
                resp = client.get(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["id"], CID)

    def test_foreign_and_missing_collapse_to_same_404(self):
        foreign = _row(user_id=STRANGER)
        with _env():
            with patch(
                "shared.db.get_conversation", new_callable=AsyncMock, return_value=foreign
            ), self._client() as client:
                as_foreign = client.get(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
            with patch(
                "shared.db.get_conversation", new_callable=AsyncMock, return_value=None
            ), self._client() as client:
                as_missing = client.get(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(as_foreign.status_code, 404)
        self.assertEqual(as_missing.status_code, 404)
        # Indistinguishable bodies — never confirm a foreign id exists.
        self.assertEqual(as_foreign.json(), as_missing.json())

    def test_malformed_id_is_400(self):
        with _env():
            with self._client() as client:
                resp = client.get(
                    "/conversations/not-a-uuid",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 400)


class MessagesTests(ConversationRouteTestBase):
    def test_messages_shape(self):
        msgs = [
            {"seq": 0, "role": "user", "content": "hi", "created_at": NOW},
            {"seq": 1, "role": "assistant", "content": "hello", "created_at": NOW},
        ]
        with _env(), patch(
            "shared.db.get_conversation", new_callable=AsyncMock, return_value=_row()
        ), patch(
            "shared.db.list_messages_page", new_callable=AsyncMock, return_value=msgs
        ):
            with self._client() as client:
                resp = client.get(
                    f"/conversations/{CID}/messages",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["mode"], "fitness")
        self.assertEqual([m["seq"] for m in body["messages"]], [0, 1])
        self.assertEqual(body["messages"][0]["role"], "user")

    def test_messages_of_foreign_conversation_404(self):
        with _env(), patch(
            "shared.db.get_conversation",
            new_callable=AsyncMock,
            return_value=_row(user_id=STRANGER),
        ):
            with self._client() as client:
                resp = client.get(
                    f"/conversations/{CID}/messages",
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 404)


class RenameTests(ConversationRouteTestBase):
    def _patch(self, *, owned=True, renamed_row=...):
        row = _row(user_id=OWNER if owned else STRANGER)
        if renamed_row is ...:
            renamed_row = _row(title="Knee rehab notes")
        return (
            patch("shared.db.get_conversation", new_callable=AsyncMock, return_value=row),
            patch(
                "shared.db.rename_conversation",
                new_callable=AsyncMock,
                return_value=renamed_row,
            ),
        )

    def test_rename_trims_and_returns_row(self):
        p1, p2 = self._patch()
        with _env(), p1, p2 as rename_mock:
            with self._client() as client:
                resp = client.patch(
                    f"/conversations/{CID}",
                    json={"title": "  Knee rehab notes  "},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["title"], "Knee rehab notes")
        rename_mock.assert_awaited_once_with(CID, OWNER, "Knee rehab notes")

    def test_blank_after_trim_400(self):
        p1, p2 = self._patch()
        with _env(), p1, p2:
            with self._client() as client:
                resp = client.patch(
                    f"/conversations/{CID}",
                    json={"title": "   "},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 400)

    def test_over_60_chars_422(self):
        p1, p2 = self._patch()
        with _env(), p1, p2:
            with self._client() as client:
                resp = client.patch(
                    f"/conversations/{CID}",
                    json={"title": "x" * 61},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 422)

    def test_foreign_conversation_404(self):
        p1, p2 = self._patch(owned=False)
        with _env(), p1, p2 as rename_mock:
            with self._client() as client:
                resp = client.patch(
                    f"/conversations/{CID}",
                    json={"title": "Mine now"},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 404)
        rename_mock.assert_not_awaited()

    def test_deleted_between_check_and_write_404(self):
        p1, p2 = self._patch(renamed_row=None)
        with _env(), p1, p2:
            with self._client() as client:
                resp = client.patch(
                    f"/conversations/{CID}",
                    json={"title": "Ghost"},
                    headers={"Authorization": "Bearer test"},
                )
        self.assertEqual(resp.status_code, 404)


class DeleteTests(ConversationRouteTestBase):
    def test_delete_owned(self):
        with _env(), patch(
            "shared.db.get_conversation", new_callable=AsyncMock, return_value=_row()
        ), patch(
            "shared.db.delete_conversation", new_callable=AsyncMock, return_value=True
        ) as delete_mock:
            with self._client() as client:
                resp = client.delete(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json(), {"deleted": True})
        delete_mock.assert_awaited_once_with(CID, OWNER)

    def test_delete_foreign_404_and_no_write(self):
        with _env(), patch(
            "shared.db.get_conversation",
            new_callable=AsyncMock,
            return_value=_row(user_id=STRANGER),
        ), patch(
            "shared.db.delete_conversation", new_callable=AsyncMock, return_value=True
        ) as delete_mock:
            with self._client() as client:
                resp = client.delete(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(resp.status_code, 404)
        delete_mock.assert_not_awaited()

    def test_delete_race_404(self):
        with _env(), patch(
            "shared.db.get_conversation", new_callable=AsyncMock, return_value=_row()
        ), patch(
            "shared.db.delete_conversation", new_callable=AsyncMock, return_value=False
        ):
            with self._client() as client:
                resp = client.delete(
                    f"/conversations/{CID}", headers={"Authorization": "Bearer test"}
                )
        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()
