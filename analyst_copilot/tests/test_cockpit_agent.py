"""Phase C tests: whitelisted agent tools and the bounded orchestrator agent loop."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from analyst_copilot.cockpit import load_catalog
from analyst_copilot.cockpit.agent_tools import (
    ALLOWED_TOOLS,
    ToolArgumentError,
    run_tool,
)
from analyst_copilot.cockpit.dialogue_orchestrator import (
    AGENT_MAX_STEPS,
    AGENT_PENDING_KIND,
    SLOT_PENDING_KIND,
    DialogueOrchestrator,
)
from analyst_copilot.cockpit.warehouse import CockpitWarehouse

_ENV_KEYS = ("COCKPIT_REPORT_DIR", "COCKPIT_AUDIT_PATH")


class AgentToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()
        cls.latest = cls.warehouse.months[-1]

    def test_whitelist_covers_only_read_only_tools(self) -> None:
        self.assertEqual(
            set(ALLOWED_TOOLS), {"analysis", "attribution", "vintage", "rollrate"}
        )

    def test_unknown_tool_and_bad_args_are_rejected(self) -> None:
        with self.assertRaises(ToolArgumentError):
            run_tool("sql", {}, warehouse=self.warehouse, catalog=self.catalog)
        with self.assertRaises(ToolArgumentError):
            run_tool("vintage", [], warehouse=self.warehouse, catalog=self.catalog)
        with self.assertRaises(ToolArgumentError):
            run_tool(
                "attribution",
                {"metric": "not_a_metric"},
                warehouse=self.warehouse,
                catalog=self.catalog,
            )
        with self.assertRaises(ToolArgumentError):
            run_tool(
                "vintage",
                {"bucket": "fpd30", "as_of": "1999-01"},
                warehouse=self.warehouse,
                catalog=self.catalog,
            )
        with self.assertRaises(ToolArgumentError):
            run_tool(
                "rollrate",
                {"bucket": "mob3_30", "mob_from": 5, "mob_to": 2},
                warehouse=self.warehouse,
                catalog=self.catalog,
            )

    def test_vintage_tool_returns_deterministic_snapshot(self) -> None:
        outcome = run_tool(
            "vintage",
            {"bucket": "fpd30", "max_mob": 6},
            warehouse=self.warehouse,
            catalog=self.catalog,
        )
        self.assertEqual(outcome.tool, "vintage")
        self.assertEqual(outcome.payload["bucket"]["code"], "fpd30")
        self.assertEqual(outcome.payload["as_of"], self.latest)
        self.assertIn("账龄曲线", outcome.markdown)
        self.assertTrue(outcome.observation.startswith("vintage ok"))

    def test_rollrate_and_attribution_tools_succeed(self) -> None:
        roll = run_tool(
            "rollrate",
            {"bucket": "mob3_30", "mob_from": 1, "mob_to": 2},
            warehouse=self.warehouse,
            catalog=self.catalog,
        )
        self.assertEqual(roll.payload["bucket"]["code"], "mob3_30")
        self.assertIn("档位迁移", roll.markdown)

        attribution = run_tool(
            "attribution",
            {"metric": "order_pass_rate", "breakdown": "channel"},
            warehouse=self.warehouse,
            catalog=self.catalog,
        )
        self.assertEqual(attribution.tool, "attribution")
        self.assertIn("横向归因", attribution.markdown)
        self.assertTrue(attribution.observation.startswith("attribution ok"))


def _plan(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


class OrchestratorAgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls._previous = {key: os.environ.get(key) for key in _ENV_KEYS}
        os.environ["COCKPIT_REPORT_DIR"] = os.path.join(cls.tmp.name, "reports")
        os.environ["COCKPIT_AUDIT_PATH"] = os.path.join(cls.tmp.name, "audit.jsonl")
        cls.catalog = load_catalog()
        cls.warehouse = CockpitWarehouse.build()
        cls.latest = cls.warehouse.months[-1]

    @classmethod
    def tearDownClass(cls) -> None:
        for key, value in cls._previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        cls.tmp.cleanup()

    def _orchestrator(self, planner):
        return DialogueOrchestrator(
            catalog=self.catalog,
            warehouse=self.warehouse,
            agent_llm=planner,
        )

    def test_tool_turn_runs_whitelisted_tool(self) -> None:
        def planner(system: str, user: str) -> str:
            self.assertIn("vintage", system)
            return _plan(
                {
                    "action": "tool",
                    "tool": "vintage",
                    "args": {"bucket": "fpd30", "max_mob": 6},
                }
            )

        result = self._orchestrator(planner).handle(
            "看下 FPD30 的账龄曲线", session_id="agent-vintage", persist=False
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.agent["tool"], "vintage")
        self.assertEqual(result.agent["step_count"], 1)
        self.assertEqual(result.payload["bucket"]["code"], "fpd30")
        self.assertIn("受控 Agent 执行回显", result.message)
        self.assertIn("账龄曲线", result.message)

    def test_planner_is_not_called_without_tool_cue(self) -> None:
        def planner(system: str, user: str) -> str:
            raise AssertionError("planner must not be called for topic analysis")

        result = self._orchestrator(planner).handle(
            "近 6 个月 MOB12-90+ 金额率的趋势",
            session_id="agent-no-cue",
            persist=False,
        )
        self.assertEqual(result.status, "completed")
        self.assertIsNone(result.agent)

    def test_invalid_arguments_feed_observation_back_and_retry(self) -> None:
        prompts: list[str] = []

        def planner(system: str, user: str) -> str:
            prompts.append(user)
            if len(prompts) == 1:
                return _plan(
                    {"action": "tool", "tool": "vintage", "args": {"bucket": "nope"}}
                )
            return _plan(
                {
                    "action": "tool",
                    "tool": "vintage",
                    "args": {"bucket": "fpd30", "max_mob": 3},
                }
            )

        result = self._orchestrator(planner).handle(
            "看下账龄曲线", session_id="agent-retry", persist=False
        )
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.agent["step_count"], 2)
        self.assertEqual(result.agent["steps"][0]["status"], "error")
        self.assertEqual(result.agent["steps"][1]["status"], "ok")
        self.assertIn("工具调用失败", prompts[1])


    def test_loop_is_capped_at_max_steps(self) -> None:
        calls = {"count": 0}

        def planner(system: str, user: str) -> str:
            calls["count"] += 1
            return _plan(
                {"action": "tool", "tool": "vintage", "args": {"bucket": "nope"}}
            )

        result = self._orchestrator(planner).handle(
            "看下账龄曲线", session_id="agent-cap", persist=False
        )
        self.assertEqual(result.status, "needs_guidance")
        self.assertEqual(len(result.agent["steps"]), AGENT_MAX_STEPS)
        self.assertLessEqual(calls["count"], AGENT_MAX_STEPS + 1)

    def test_clarify_pauses_then_continuation_runs_tool(self) -> None:
        prompts: list[str] = []

        def planner(system: str, user: str) -> str:
            prompts.append(user)
            if len(prompts) == 1:
                return _plan({"action": "clarify", "question": "想看哪个风险档位？"})
            return _plan(
                {
                    "action": "tool",
                    "tool": "rollrate",
                    "args": {"bucket": "mob3_30", "mob_from": 1, "mob_to": 2},
                }
            )

        orchestrator = self._orchestrator(planner)
        first = orchestrator.handle(
            "看下档位迁移", session_id="agent-clarify", persist=False
        )
        self.assertEqual(first.status, "needs_clarification")
        self.assertEqual(first.pending["kind"], AGENT_PENDING_KIND)
        self.assertIn("哪个风险档位", first.message)

        second = orchestrator.handle(
            "mob3_30 前两期", session_id="agent-clarify", persist=False
        )
        self.assertEqual(second.status, "completed")
        self.assertEqual(second.agent["tool"], "rollrate")
        self.assertIn("看下档位迁移", prompts[1])
        self.assertIn("mob3_30", prompts[1])

    def test_invalid_planner_output_falls_back_to_slot_flow(self) -> None:
        result = self._orchestrator(lambda system, user: "not-json").handle(
            "账龄曲线", session_id="agent-bad-json", persist=False
        )
        self.assertEqual(result.status, "needs_clarification")
        self.assertEqual(result.pending["kind"], SLOT_PENDING_KIND)
        self.assertIsNone(result.agent)

    def test_analysis_tool_intent_uses_deterministic_slots(self) -> None:
        planner_calls = {"count": 0}

        def planner(system: str, user: str) -> str:
            planner_calls["count"] += 1
            return _plan({"action": "tool", "tool": "analysis", "args": {}})

        result = self._orchestrator(planner).handle(
            "看下 MOB12-90+ 金额率趋势贡献",
            session_id="agent-analysis",
            persist=False,
        )
        # The planner was consulted, returned tool="analysis", and the turn fell
        # through to the deterministic slot flow (no agent tool was executed).
        self.assertEqual(planner_calls["count"], 1)
        self.assertIsNone(result.agent)
        self.assertEqual(result.pending["kind"], SLOT_PENDING_KIND)
        self.assertEqual(result.slots["metric_codes"], ["risk_mob12_90_amount_rate"])


if __name__ == "__main__":
    unittest.main()


