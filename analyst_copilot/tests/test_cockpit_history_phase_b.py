"""Phase B tests: relative period detection, archived-report lookup, historical caliber."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit import history, reports
from analyst_copilot.cockpit.dialogue import _detect_as_of, _normalize
from analyst_copilot.cockpit.dialogue_orchestrator import DialogueOrchestrator
from analyst_copilot.cockpit.warehouse import CockpitWarehouse

_ENV_KEYS = ("COCKPIT_REPORT_DIR", "COCKPIT_AUDIT_PATH")


class _TempReportDir(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls._previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def setUp(self) -> None:
        for path in reports.report_dir().iterdir():
            path.unlink()

    @staticmethod
    def _set_created(report_id: str, created_at: str) -> None:
        path = reports.report_dir() / f"{report_id}.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        record["created_at"] = created_at
        path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")


class RelativeTimeDetectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.months = CockpitWarehouse.build().months

    def test_relative_months_resolved_against_axis(self) -> None:
        self.assertEqual(
            _detect_as_of(_normalize("三个月前"), self.months), self.months[-4]
        )
        self.assertEqual(
            _detect_as_of(_normalize("3个月前"), self.months), self.months[-4]
        )
        self.assertEqual(
            _detect_as_of(_normalize("上个月"), self.months), self.months[-2]
        )
        self.assertEqual(
            _detect_as_of(_normalize("去年12月"), self.months),
            f"{int(self.months[-1][:4]) - 1:04d}-12",
        )
        self.assertEqual(
            _detect_as_of(_normalize("最新"), self.months), self.months[-1]
        )

    def test_out_of_axis_relative_time_returns_none(self) -> None:
        self.assertIsNone(_detect_as_of(_normalize("24个月前"), self.months))
        self.assertIsNone(_detect_as_of(_normalize("2020年1月"), self.months))
        self.assertIsNone(_detect_as_of(_normalize("上个月"), []))


class ReportLookupTests(_TempReportDir):
    def test_exact_caliber_match_and_newest_first(self) -> None:
        reports.save_report(
            "older",
            "# old",
            scenario="trend",
            as_of="2026-02",
            filters={"dimension": None, "value": None},
            metadata={"metrics": ["risk_fpd30_order_rate"], "origin": "analysis"},
            report_id="hist_old",
        )
        reports.save_report(
            "newer",
            "# new",
            scenario="trend",
            as_of="2026-02",
            filters={},
            metadata={"metrics": ["risk_fpd30_order_rate"], "origin": "analysis"},
            report_id="hist_new",
        )
        self._set_created("hist_old", "2026-02-01T00:00:00+00:00")
        self._set_created("hist_new", "2026-02-02T00:00:00+00:00")
        found = reports.find_report(
            scenario="trend",
            as_of="2026-02",
            metric_code="risk_fpd30_order_rate",
        )
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "hist_new")

    def test_filters_and_metric_membership(self) -> None:
        reports.save_report(
            "channel",
            "# channel",
            scenario="drilldown",
            as_of="2026-02",
            filters={"dimension": "channel", "value": "app"},
            metadata={"metrics": ["order_pass_rate", "risk_fpd30_order_rate"]},
            report_id="hist_channel",
        )
        hit = reports.find_report(
            scenario="drilldown",
            as_of="2026-02",
            metric_code="order_pass_rate",
            filters={"channel": "app"},
        )
        self.assertIsNotNone(hit)
        self.assertEqual(hit["id"], "hist_channel")
        self.assertIsNone(
            reports.find_report(
                scenario="drilldown",
                as_of="2026-02",
                metric_code="order_pass_rate",
                filters={"channel": "web"},
            )
        )
        self.assertIsNone(
            reports.find_report(
                scenario="drilldown",
                as_of="2026-02",
                metric_code="person_pass_rate",
                filters={"channel": "app"},
            )
        )

    def test_metric_fallback_to_single_field(self) -> None:
        reports.save_report(
            "legacy",
            "# legacy",
            scenario="trend",
            as_of="2026-01",
            metadata={"metric": "risk_fpd30_order_rate"},
            report_id="hist_legacy",
        )
        self.assertIsNotNone(
            reports.find_report(
                scenario="trend",
                as_of="2026-01",
                metric_code="risk_fpd30_order_rate",
            )
        )

    def test_qa_recompute_is_never_served_as_history(self) -> None:
        reports.save_report(
            "recompute",
            "# recompute",
            scenario="trend",
            as_of="2026-03",
            metadata={"metrics": ["risk_fpd30_order_rate"], "origin": "qa_recompute"},
            report_id="hist_recompute",
        )
        self.assertIsNone(
            reports.find_report(
                scenario="trend",
                as_of="2026-03",
                metric_code="risk_fpd30_order_rate",
            )
        )
        self.assertIsNone(
            history.lookup_archived_report(
                scenario="trend",
                as_of="2026-03",
                metric_code="risk_fpd30_order_rate",
            )
        )


class HistoryLabelTests(unittest.TestCase):
    def test_is_historical(self) -> None:
        months = ["2026-01", "2026-02"]
        self.assertFalse(history.is_historical("2026-02", months))
        self.assertTrue(history.is_historical("2026-01", months))
        self.assertFalse(history.is_historical(None, months))
        self.assertFalse(history.is_historical("2026-01", []))

    def test_payload_and_notice_labels(self) -> None:
        report = {"id": "cockpit_abc", "created_at": "2026-02-01T00:00:00"}
        archived = history.history_payload("archived", "2026-01", report=report)
        self.assertEqual(archived["label"], history.ARCHIVED_LABEL)
        self.assertEqual(archived["report_id"], "cockpit_abc")
        notice = history.history_notice("archived", as_of="2026-01", report=report)
        self.assertIn(history.ARCHIVED_LABEL, notice)
        self.assertIn("cockpit_abc", notice)

        recomputed = history.history_payload("recomputed", "2026-01")
        self.assertEqual(recomputed["label"], history.RECOMPUTED_LABEL)
        notice = history.history_notice("recomputed", as_of="2026-01")
        self.assertIn(history.RECOMPUTED_LABEL, notice)
        self.assertIn("2026-01", notice)


class OrchestratorHistoryTests(_TempReportDir):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()
        cls.target = cls.warehouse.months[-2]

    def setUp(self) -> None:
        super().setUp()
        self.orchestrator = DialogueOrchestrator(
            catalog=self.catalog, warehouse=self.warehouse
        )

    def _ask(self, session: str):
        return self.orchestrator.handle(
            "上个月 MOB12-90+ 金额率趋势", session_id=session, persist=False
        )

    def test_miss_recomputes_under_current_caliber(self) -> None:
        result = self._ask("history-miss")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.slots["as_of"], self.target)
        self.assertEqual(result.history["mode"], "recomputed")
        self.assertEqual(result.history["label"], history.RECOMPUTED_LABEL)
        self.assertEqual(result.request.get("origin"), "qa_recompute")
        self.assertIn(history.RECOMPUTED_LABEL, result.message)
        self.assertNotIn(history.ARCHIVED_LABEL, result.message)

    def test_hit_serves_archived_report(self) -> None:
        reports.save_report(
            "历史告警结论",
            "# 历史归档报告正文\n\n这是历史口径结论。",
            scenario="trend",
            as_of=self.target,
            filters={"dimension": None, "value": None},
            metadata={
                "metrics": ["risk_mob12_90_amount_rate"],
                "origin": "analysis",
            },
            report_id="hist_archive_hit",
        )
        result = self._ask("history-hit")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.history["mode"], "archived")
        self.assertEqual(result.history["label"], history.ARCHIVED_LABEL)
        self.assertEqual(result.history["report_id"], "hist_archive_hit")
        self.assertIn(history.ARCHIVED_LABEL, result.message)
        self.assertIn("这是历史口径结论", result.message)
        self.assertEqual(result.payload["history_report"]["id"], "hist_archive_hit")

    def test_qa_recompute_archive_is_ignored_and_recomputed(self) -> None:
        reports.save_report(
            "重算结论",
            "# 重算正文",
            scenario="trend",
            as_of=self.target,
            metadata={
                "metrics": ["risk_mob12_90_amount_rate"],
                "origin": "qa_recompute",
            },
            report_id="hist_archive_recompute",
        )
        result = self._ask("history-recompute")
        self.assertEqual(result.history["mode"], "recomputed")
        self.assertEqual(result.request.get("origin"), "qa_recompute")


if __name__ == "__main__":
    unittest.main()


