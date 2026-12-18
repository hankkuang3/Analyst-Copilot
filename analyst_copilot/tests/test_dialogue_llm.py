"""Tests for the LLM-assisted slot extractor: whitelist + fallback + audit."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.dialogue import to_analysis_request
from analyst_copilot.cockpit.dialogue_llm import extract_slots_with_llm

MONTHS = ("2025-09", "2025-10", "2025-11")


def fake_llm(payload: Any):
    """Return a callable mimicking ``(system, user) -> str | None``."""

    def call(system: str, user: str) -> str | None:
        if payload is None:
            return None
        if isinstance(payload, str):
            return payload
        return json.dumps(payload, ensure_ascii=False)

    return call


class LLMSlotExtractionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()

    def test_llm_fills_scenario_regex_cannot_infer(self) -> None:
        slots, meta = extract_slots_with_llm(
            "看看 MOB12-90+ 金额率怎么样",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm(
                {"scenario": "trend", "metric_code": "risk_mob12_90_amount_rate"}
            ),
            audit=False,
        )
        self.assertEqual(meta["source"], "llm")
        self.assertEqual(slots.scenario, "trend")
        self.assertEqual(slots.metric_codes, ("risk_mob12_90_amount_rate",))

    def test_llm_cannot_override_regex_resolved_metric(self) -> None:
        slots, meta = extract_slots_with_llm(
            "近 6 个月放款成功率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"scenario": "trend", "metric_code": "order_pass_rate"}),
            audit=False,
        )
        self.assertEqual(slots.metric_codes, ("order_disburse_rate",))
        self.assertTrue(
            any("conflicts with regex" in item for item in meta["rejected"])
        )

    def test_llm_disambiguates_multiple_regex_candidates(self) -> None:
        slots, meta = extract_slots_with_llm(
            "看一下通过率",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"metric_code": "order_pass_rate"}),
            audit=False,
        )
        self.assertEqual(slots.metric_codes, ("order_pass_rate",))

    def test_unknown_metric_code_is_rejected_and_regex_kept(self) -> None:
        slots, meta = extract_slots_with_llm(
            "看一下通过率",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"scenario": "trend", "metric_code": "made_up_metric"}),
            audit=False,
        )
        self.assertEqual(meta["source"], "llm")
        self.assertIn("metric_code=made_up_metric", meta["rejected"])
        self.assertEqual(
            set(slots.metric_codes), {"order_pass_rate", "person_pass_rate"}
        )
        self.assertEqual(slots.scenario, "trend")

    def test_invalid_json_falls_back_to_regex(self) -> None:
        slots, meta = extract_slots_with_llm(
            "笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm("not json at all"),
            audit=False,
        )
        self.assertEqual(meta["source"], "regex")
        self.assertTrue(meta["reason"].startswith("invalid_payload"))
        self.assertEqual(slots.metric_codes, ("order_pass_rate",))
        self.assertEqual(slots.scenario, "trend")

    def test_unavailable_llm_falls_back_to_regex(self) -> None:
        slots, meta = extract_slots_with_llm(
            "笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm(None),
            audit=False,
        )
        self.assertEqual(meta, {"source": "regex", "reason": "llm_unavailable"})
        self.assertEqual(slots.metric_codes, ("order_pass_rate",))

    def test_enum_outside_whitelist_falls_back_to_regex(self) -> None:
        slots, meta = extract_slots_with_llm(
            "笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"scenario": "forecast"}),
            audit=False,
        )
        self.assertEqual(meta["source"], "regex")
        self.assertIn("invalid_payload", meta["reason"])
        self.assertEqual(slots.scenario, "trend")

    def test_period_outside_months_is_rejected(self) -> None:
        slots, meta = extract_slots_with_llm(
            "笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"as_of": "2024-01"}),
            audit=False,
        )
        self.assertIsNone(slots.as_of)
        self.assertIn("as_of=2024-01", meta["rejected"])

    def test_llm_cannot_override_regex_relative_period(self) -> None:
        slots, meta = extract_slots_with_llm(
            "上个月 笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"as_of": MONTHS[0]}),
            audit=False,
        )
        self.assertEqual(slots.as_of, MONTHS[-2])
        self.assertTrue(
            any(item.startswith(f"as_of={MONTHS[0]}") for item in meta["rejected"])
        )

    def test_code_fence_and_thresholds_are_parsed(self) -> None:
        raw = '```json\n{"scenario": "backtest", "thresholds": [620]}\n```'
        slots, meta = extract_slots_with_llm(
            "回测 笔数通过率",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm(raw),
            audit=False,
        )
        self.assertEqual(meta["source"], "llm")
        self.assertEqual(slots.scenario, "backtest")
        self.assertEqual(slots.thresholds, (620,))
        payload = to_analysis_request(slots, self.catalog)
        self.assertEqual(payload["thresholds"], [620])

    def test_unknown_filter_key_is_rejected(self) -> None:
        slots, meta = extract_slots_with_llm(
            "笔数通过率趋势",
            catalog=self.catalog,
            months=MONTHS,
            llm=fake_llm({"filters": {"branch": "x", "channel": "APP"}}),
            audit=False,
        )
        self.assertEqual(slots.filters, {"channel": "APP"})
        self.assertIn("filters.branch", meta["rejected"])

    def test_audit_writes_only_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "audit.jsonl")
            previous = os.environ.get("COCKPIT_AUDIT_PATH")
            os.environ["COCKPIT_AUDIT_PATH"] = path
            try:
                extract_slots_with_llm(
                    "笔数通过率趋势",
                    catalog=self.catalog,
                    months=MONTHS,
                    llm=fake_llm({"scenario": "trend"}),
                    audit=False,
                )
                self.assertFalse(Path(path).exists())

                extract_slots_with_llm(
                    "笔数通过率趋势",
                    catalog=self.catalog,
                    months=MONTHS,
                    llm=fake_llm({"scenario": "trend"}),
                    audit=True,
                )
                self.assertTrue(Path(path).exists())
                record = json.loads(
                    Path(path).read_text(encoding="utf-8").strip().splitlines()[-1]
                )
                self.assertEqual(record["event"], "dialogue_slot_extraction")
                self.assertEqual(record["source"], "llm")
            finally:
                if previous is None:
                    os.environ.pop("COCKPIT_AUDIT_PATH", None)
                else:
                    os.environ["COCKPIT_AUDIT_PATH"] = previous


if __name__ == "__main__":
    unittest.main()
