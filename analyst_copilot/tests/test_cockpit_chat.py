"""Tests for ``POST /api/chat``: the conversational topic-analysis entry."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from analyst_copilot.cockpit.api import app

_ENV_KEYS = ("COCKPIT_REPORT_DIR", "COCKPIT_AUDIT_PATH")


class ChatEndpointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls._previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def test_multi_turn_fills_missing_scenario(self) -> None:
        first = self.client.post(
            "/api/chat",
            json={"message": "MOB12-90+ 金额率", "session_id": "api-turns"},
        )
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(body["status"], "needs_clarification")
        self.assertIn("scenario", body["pending"]["detail"]["missing"])
        self.assertIsNone(body["request"])

        second = self.client.post(
            "/api/chat", json={"message": "趋势", "session_id": "api-turns"}
        )
        self.assertEqual(second.status_code, 200)
        data = second.json()
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["request"]["scenario"], "trend")
        self.assertEqual(data["request"]["metrics"], ["risk_mob12_90_amount_rate"])
        self.assertTrue(data["run_id"])
        self.assertTrue(data["sql"])
        self.assertIsNotNone(data["report"])
        self.assertTrue(data["markdown"])
        self.assertIsNotNone(data["knowledge"])

    def test_unknown_metric_never_reaches_engine(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={"message": "近 6 个月 客户满意度 趋势", "session_id": "api-unknown"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "needs_clarification")
        self.assertIsNone(body["request"])
        self.assertIsNone(body["run_id"])
        self.assertIn("metric", body["pending"]["detail"]["missing"])

    def test_ambiguous_metric_returns_clickable_candidates(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={"message": "近 6 个月 通过率 趋势", "session_id": "api-ambiguous"},
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "needs_clarification")
        self.assertIn("metric_choice", body["pending"]["detail"]["missing"])
        candidates = body["pending"]["detail"]["candidates"]
        self.assertGreaterEqual(len(candidates), 2)
        for candidate in candidates:
            self.assertTrue(candidate["code"])
            self.assertTrue(candidate["name"])

    def test_blank_message_is_rejected(self) -> None:
        response = self.client.post("/api/chat", json={"message": "   "})
        self.assertEqual(response.status_code, 400)

    def test_unknown_field_is_rejected(self) -> None:
        response = self.client.post(
            "/api/chat", json={"message": "趋势", "sql": "select 1"}
        )
        self.assertEqual(response.status_code, 422)

    def test_chat_streams_sse_events_with_done_payload(self) -> None:
        response = self.client.post(
            "/api/chat",
            json={"message": "近 6 个月放款成功率趋势", "session_id": "api-sse"},
            headers={"Accept": "text/event-stream"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/event-stream", response.headers["content-type"])
        body = response.text
        events = {}
        for block in body.split("\n\n"):
            if not block.strip():
                continue
            lines = block.splitlines()
            name = next(
                (line[7:] for line in lines if line.startswith("event: ")), None
            )
            data = next(
                (line[6:] for line in lines if line.startswith("data: ")), "{}"
            )
            self.assertIsNotNone(name)
            events.setdefault(name, []).append(json.loads(data))
        self.assertIn("start", events)
        self.assertIn("done", events)
        stages = {item.get("stage") for item in events.get("step", [])}
        self.assertIn("intent", stages)
        self.assertIn("analysis", stages)
        done = events["done"][0]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["session_id"], "api-sse")
        self.assertTrue(done["run_id"])


if __name__ == "__main__":
    unittest.main()
