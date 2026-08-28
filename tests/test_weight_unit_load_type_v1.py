"""Frozen weight_unit / load_type contract on set logs and PRs.

Contract: docs/CLIENT_CONTRACT.md § Workout set units and load (FROZEN).
Memory store + TestClient, no network.

Run:  python -m unittest tests.test_weight_unit_load_type_v1 -v
"""

from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from shared.fitness import store
from shared.fitness.store import kg_equivalent

PLAN_BODY = {
    "title": "Strength",
    "activate": True,
    "days": [
        {
            "title": "Day A",
            "sort_order": 0,
            "exercises": [
                {
                    "name": "Bench Press",
                    "target_sets": 5,
                    "target_reps": 5,
                    "rest_seconds": 120,
                    "sort_order": 0,
                },
                {
                    "name": "Pull Up",
                    "target_sets": 5,
                    "target_reps": 8,
                    "rest_seconds": 90,
                    "sort_order": 1,
                },
            ],
        }
    ],
}


def _env():
    return patch.dict(
        os.environ,
        {
            "AUTH_MODE": "dev",
            "APP_ENV": "test",
            "DATABASE_URL": "postgresql://unused:unused@localhost:1/unused",  # pragma: allowlist secret
            "ANTHROPIC_API_KEY": "",
            "AUTH_JWT_SECRET": "test-jwt-secret-not-for-production",  # pragma: allowlist secret
        },
        clear=False,
    )


def _headers():
    return {"Authorization": "Bearer test"}


class KgEquivalentTests(unittest.TestCase):
    def test_kg_passthrough_and_lb_conversion(self):
        self.assertEqual(kg_equivalent(100, "kg"), 100.0)
        self.assertAlmostEqual(kg_equivalent(100, "lb"), 45.359237)
        # 100 kg beats 220 lb (99.79 kg) — the classic cross-unit case.
        self.assertGreater(kg_equivalent(100, "kg"), kg_equivalent(220, "lb"))


class SetUnitLoadTypeTests(unittest.TestCase):
    def setUp(self):
        store.use_memory_store()
        for name in ("init_pool", "close_pool"):
            p = patch(f"shared.db.{name}", new_callable=AsyncMock)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(lambda: store.use_memory_store(False))

    def _client(self):
        from main import app

        return TestClient(app)

    def _start_session(self, client):
        plan = client.post(
            "/workouts/plans", headers=_headers(), json=PLAN_BODY
        ).json()
        start = client.post(
            "/workouts/session/start",
            headers=_headers(),
            json={"plan_day_id": plan["days"][0]["id"]},
        ).json()
        exercises = {
            ex["name"]: ex["id"] for d in plan["days"] for ex in d["exercises"]
        }
        return start["session_id"], exercises

    def _log(self, client, session_id, **payload):
        return client.post(
            f"/workouts/session/{session_id}/sets",
            headers=_headers(),
            json=payload,
        )

    def test_defaults_are_lb_external_and_always_present(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            resp = self._log(
                client, session_id, exercise_id=ex["Bench Press"], reps=5, weight=185
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            logged = resp.json()["set"]
            self.assertEqual(logged["weight_unit"], "lb")
            self.assertEqual(logged["load_type"], "external")
            # PR row carries the unit too.
            prs = client.get("/workouts/personal-records", headers=_headers()).json()
            self.assertEqual(prs["personal_records"][0]["weight_unit"], "lb")

    def test_explicit_kg_round_trips(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            resp = self._log(
                client,
                session_id,
                exercise_id=ex["Bench Press"],
                reps=5,
                weight=80,
                weight_unit="kg",
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            logged = resp.json()["set"]
            self.assertEqual(logged["weight"], 80)  # never converted
            self.assertEqual(logged["weight_unit"], "kg")

    def test_pr_comparison_is_unit_aware(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            first = self._log(
                client, session_id, exercise_id=ex["Bench Press"], reps=5, weight=220
            )
            self.assertTrue(first.json()["is_new_pr"])
            # 100 kg ≈ 220.46 lb — beats the 220 lb best.
            second = self._log(
                client,
                session_id,
                exercise_id=ex["Bench Press"],
                reps=5,
                weight=100,
                weight_unit="kg",
            )
            self.assertTrue(second.json()["is_new_pr"], second.text)
            self.assertIn("kilos", second.json()["pr_announcement"])
            # 99 kg ≈ 218.3 lb — does NOT beat the stored 100 kg best.
            third = self._log(
                client,
                session_id,
                exercise_id=ex["Bench Press"],
                reps=5,
                weight=99,
                weight_unit="kg",
            )
            self.assertFalse(third.json()["is_new_pr"])
            prs = client.get("/workouts/personal-records", headers=_headers()).json()
            best = prs["personal_records"][0]
            self.assertEqual(best["weight"], 100)  # stored as entered
            self.assertEqual(best["weight_unit"], "kg")

    def test_bodyweight_excludes_weight(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            ok = self._log(
                client,
                session_id,
                exercise_id=ex["Pull Up"],
                reps=8,
                load_type="bodyweight",
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            self.assertEqual(ok.json()["set"]["load_type"], "bodyweight")
            self.assertIsNone(ok.json()["set"]["weight"])
            bad = self._log(
                client,
                session_id,
                exercise_id=ex["Pull Up"],
                reps=8,
                weight=25,
                load_type="bodyweight",
            )
            self.assertEqual(bad.status_code, 400)
            self.assertIn("weighted_bodyweight", bad.json()["detail"])

    def test_weighted_bodyweight_and_assistance_require_weight(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            for load_type in ("weighted_bodyweight", "assistance"):
                bad = self._log(
                    client,
                    session_id,
                    exercise_id=ex["Pull Up"],
                    reps=8,
                    load_type=load_type,
                )
                self.assertEqual(bad.status_code, 400, load_type)

    def test_assistance_never_counts_as_pr(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            resp = self._log(
                client,
                session_id,
                exercise_id=ex["Pull Up"],
                reps=8,
                weight=50,
                load_type="assistance",
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertFalse(resp.json()["is_new_pr"])
            prs = client.get("/workouts/personal-records", headers=_headers()).json()
            self.assertEqual(prs["personal_records"], [])

    def test_invalid_unit_rejected(self):
        with _env(), self._client() as client:
            session_id, ex = self._start_session(client)
            bad = self._log(
                client,
                session_id,
                exercise_id=ex["Bench Press"],
                reps=5,
                weight=100,
                weight_unit="stone",
            )
            self.assertEqual(bad.status_code, 422)  # closed enum at the route


if __name__ == "__main__":
    unittest.main()
