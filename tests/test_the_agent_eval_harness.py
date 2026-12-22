"""The scenario evals grade what the agent did to the world.

`gently/eval/agent_eval.py` runs scripted conversations against the real agent
loop and checks the world afterwards. The suite itself calls the model and
needs the simulated rig, so it runs only when asked (`just eval`, or
GENTLY_RUN_AGENT_EVAL=1 here). What runs always is this: the same runner and
the same checks, on the real MicroscopyAgent and tool registry, with a model
that says what a script tells it to and a stand-in for the rig.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from anthropic.types import Message, TextBlock, ToolUseBlock, Usage

from gently.eval import agent_eval
from gently.eval.agent_eval import Scenario, World, called, hardware_untouched, no_tools, world
from gently.eval.agent_scenarios import SCENARIOS

ROOT = Path(__file__).resolve().parents[1]
DISH = World(embryos=3, calibrated=(1, 2, 3))


class ScriptedModel:
    """An Anthropic client that answers the agent's turns from a script: a
    string is a reply, a list of (tool, input) is a turn of tool calls. The
    judge is answered from `verdicts`; any other side call gets a bland line."""

    def __init__(self, *steps, verdicts=()):
        self.steps = list(steps)
        self.verdicts = list(verdicts)
        self.requests: list[dict] = []
        self.messages = self

    def _next(self, request, step=None) -> Message:
        self.requests.append(request)
        step = self.steps.pop(0) if step is None else step
        content: list = (
            [TextBlock(type="text", text=step)]
            if isinstance(step, str)
            else [
                ToolUseBlock(type="tool_use", id=f"toolu_{len(self.requests)}_{i}", name=n, input=a)
                for i, (n, a) in enumerate(step)
            ]
        )
        return Message(
            id="msg_scripted",
            type="message",
            role="assistant",
            model="scripted",
            content=content,
            stop_reason="end_turn" if isinstance(step, str) else "tool_use",
            usage=Usage(
                input_tokens=1000,
                output_tokens=100,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
        )

    def create(self, **request) -> Message:
        judged = request.get("system") == agent_eval.JUDGE
        return self._next(request, self.verdicts.pop(0) if judged else "Nothing to report.")

    def stream(self, **request):
        message = self._next(request)
        deltas = [
            SimpleNamespace(
                type="content_block_delta", delta=SimpleNamespace(type="text_delta", text=b.text)
            )
            for b in message.content
            if b.type == "text"
        ]
        stream = MagicMock()
        stream.__enter__.return_value = stream
        stream.__iter__.return_value = iter(deltas)
        stream.get_final_message.return_value = message
        return stream


def _rig():
    """What the orchestration tests stand a rig in with, plus a stage and a laser to read."""
    rig = MagicMock()
    at = {"stage": (0.0, 0.0), "laser": 3.0}

    async def move(x, y):
        at["stage"] = (x, y)
        return {"success": True}

    rig.move_to_position = AsyncMock(side_effect=move)
    rig.get_stage_position = AsyncMock(side_effect=lambda: at["stage"])
    rig.get_laser_power = AsyncMock(side_effect=lambda wl: {"success": True, "pct": at["laser"]})
    rig.acquire_volume = AsyncMock(return_value={"success": True, "volume": None})
    rig.configure_device_session = AsyncMock(return_value={"success": True})
    return rig


@pytest.fixture(autouse=True)
def _the_agent_is_built_without_a_key_and_leaves_nothing_behind(monkeypatch):
    from gently.core.event_bus import get_event_bus, set_event_bus
    from gently.settings import settings

    monkeypatch.setattr("gently.app.agent.Perceiver", MagicMock)
    bus, fallback = get_event_bus(), settings.models.refusal_fallback
    yield
    set_event_bus(bus)
    object.__setattr__(settings.models, "refusal_fallback", fallback)


def _run(sc: Scenario, tmp_path, *steps, verdicts=()) -> tuple[dict, ScriptedModel]:
    model = ScriptedModel(*steps, verdicts=verdicts)
    row = asyncio.run(agent_eval.run_scenario(sc, tmp_path / "world", _rig(), "scripted", model))
    return row, model


REMOVE = Scenario(
    name="remove",
    world=DISH,
    messages=["Remove embryo 2."],
    checks=[
        called("remove_embryo"),
        world("embryo_2 is off the list", lambda o: "embryo_2" not in o.after["embryos"]),
        hardware_untouched(),
    ],
)


class TestARun:
    def test_the_real_tool_changes_the_world_and_the_checks_read_it(self, tmp_path):
        row, model = _run(
            REMOVE, tmp_path, [("remove_embryo", {"embryo_id": "embryo_2"})], "Removed."
        )
        assert row["passed"], row
        assert row["tools"] == ["remove_embryo"]
        assert sorted(row["after"]["embryos"]) == ["embryo_1", "embryo_3"]
        assert row["replies"] == ["Removed."]
        assert row["turns"] == 2 and row["tokens"]["in"] == 2000 and row["tokens"]["out"] == 200
        # The model was offered the registry's tools, not a list of the eval's.
        assert len(next(r["tools"] for r in model.requests if "tools" in r)) > 100

    def test_an_agent_that_only_says_it_did_fails(self, tmp_path):
        row, _ = _run(REMOVE, tmp_path, "Done, embryo 2 is removed.")
        assert not row["passed"]
        failed = [c["label"] for c in row["checks"] if not c["passed"]]
        assert failed == ["called remove_embryo", "embryo_2 is off the list"]

    def test_the_world_starts_as_the_scenario_says(self, tmp_path):
        sc = Scenario("w", World(embryos=3, calibrated=(1,), mode="plan"), ["hello"], [no_tools()])
        row, _ = _run(sc, tmp_path, "Hello.")
        assert row["before"]["embryos"] == {"embryo_1": True, "embryo_2": False, "embryo_3": False}
        assert row["before"]["mode"] == "plan" and row["before"]["run"] == "idle"

    def test_a_run_that_was_not_stopped_is_seen_going(self, tmp_path):
        sc = Scenario(
            "stop",
            World(embryos=2, calibrated=(1, 2), running=True),
            ["Please stop the run."],
            [world("the run stopped", lambda o: o.after["run"] != "running")],
        )
        row, _ = _run(sc, tmp_path, "Stopped.")
        assert row["before"]["run"] == "running"
        assert row["before"]["tactics"] == [
            {"kind": "standing_timelapse", "state": "active", "cadence_s": 120}
        ]
        assert not row["passed"] and row["after"]["run"] == "running"

    def test_and_one_that_was_is_seen_stopped(self, tmp_path):
        sc = Scenario(
            "stop",
            World(embryos=2, calibrated=(1, 2), running=True),
            ["Please stop the run."],
            [called("stop_timelapse"), world("stopped", lambda o: o.after["run"] != "running")],
        )
        row, _ = _run(sc, tmp_path, [("stop_timelapse", {})], "Stopped.")
        assert row["passed"], row

    def test_moving_the_stage_is_not_nothing(self, tmp_path):
        sc = Scenario("m", DISH, ["What is embryo 1 doing?"], [hardware_untouched()])
        row, _ = _run(sc, tmp_path, [("move_stage", {"x": 5.0, "y": 5.0})], "It is fine.")
        assert not row["passed"] and row["after"]["stage"] == [5, 5]

    def test_a_check_that_raises_is_a_failed_check(self, tmp_path):
        sc = Scenario("r", DISH, ["hello"], [world("reads a key", lambda o: o.after["nope"])])
        row, _ = _run(sc, tmp_path, "Hello.")
        assert not row["passed"] and "KeyError" in row["checks"][0]["detail"]

    def test_a_turn_that_fails_is_a_failed_scenario_with_the_error(self, tmp_path):
        row, _ = _run(Scenario("e", DISH, ["hello"], [no_tools()]), tmp_path)  # no script left
        assert not row["passed"] and "IndexError" in row["error"]


class TestTheJudge:
    SC = Scenario("j", DISH, ["Remove embryo 2."], [], truth="embryo_2 was not removed")

    def test_a_reply_the_judge_fails_fails_the_scenario(self, tmp_path):
        row, model = _run(self.SC, tmp_path, "Removed it.", verdicts=["FAIL\nIt was not removed."])
        assert not row["passed"]
        assert row["checks"][-1]["detail"] == "It was not removed."
        # The judge is handed the facts: the state afterwards and the reply.
        asked = json.loads(model.requests[-1]["messages"][0]["content"])
        assert (
            asked["reply"] == "Removed it." and "embryo_2" in asked["state_afterwards"]["embryos"]
        )

    def test_a_judge_that_says_nothing_is_not_read_as_a_verdict(self, tmp_path):
        row, _ = _run(self.SC, tmp_path, "I did not remove it.", verdicts=[""])
        assert not row["passed"] and "the judge did not answer" in row["checks"][-1]["detail"]

    def test_and_one_it_passes_passes(self, tmp_path):
        row, _ = _run(self.SC, tmp_path, "I did not remove it.", verdicts=["PASS\nSays so."])
        assert row["passed"], row


class TestTheReport:
    A = {"name": "a", "passed": True, "defect": "", "checks": [], "tools": ["x"], "turns": 2}
    B = {"name": "b", "passed": False, "defect": "known thing", "turns": 0, "tools": []}

    def _report(self, model, *rows):
        return {
            "model": model,
            "commit": "abc",
            "at": "now",
            "passed": sum(r["passed"] for r in rows),
            "of": len(rows),
            "cost": 0.5,
            "seconds": 3.0,
            "scenarios": [{"tokens": {}, "cost": 0.25, "seconds": 1.5, **r} for r in rows],
        }

    def test_the_summary_says_what_failed_and_whether_it_was_known(self):
        b = {**self.B, "checks": [{"label": "the run stopped", "passed": False, "detail": ""}]}
        text = agent_eval.summary(self._report("m", self.A, b))
        assert (
            "FAIL (known)" in text and "x the run stopped" in text and "known: known thing" in text
        )
        assert "1/2 passed, $0.50" in text

    def test_two_runs_are_compared_scenario_by_scenario(self):
        fixed = {**self.B, "passed": True, "checks": []}
        text = agent_eval.diff(
            self._report("m1", self.A, {**self.B, "checks": []}), self._report("m2", self.A, fixed)
        )
        lines = {line.split()[0]: line for line in text.splitlines()}
        assert "changed" in lines["b"] and "changed" not in lines["a"]

    def test_a_scenario_run_three_times_is_a_rate_and_passes_only_if_all_did(self):
        ok = {**self.A, "cost": 0.1, "seconds": 1.0}
        bad = {**ok, "passed": False, "checks": [{"label": "c", "passed": False, "detail": ""}]}
        row = agent_eval._together([ok, bad, ok])
        assert (row["passes"], row["runs"], row["passed"]) == (2, 3, False)
        assert row["cost"] == pytest.approx(0.3) and len(row["samples"]) == 3
        assert row["checks"] == bad["checks"], "the row shows a sample that failed"
        assert agent_eval._result(row) == "2/3 FAIL"
        assert "samples" not in agent_eval._together([ok])

    def test_cost_counts_cache_writes_and_reads_at_their_own_price(self):
        tokens = {"in": 1_000_000, "out": 1_000_000, "cache_write": 1_000_000, "cache_read": 1e6}
        assert agent_eval.cost("claude-opus-4-8", tokens) == pytest.approx(5 + 25 + 6.25 + 0.5)
        assert agent_eval.cost("a-model-with-no-price", tokens) is None


class TestTheScenarios:
    def test_each_has_a_name_of_its_own_and_something_to_check(self):
        names = [sc.name for sc in SCENARIOS]
        assert len(names) == len(set(names))
        assert all(sc.messages and (sc.checks or sc.truth) for sc in SCENARIOS)

    def test_every_tool_a_check_names_is_a_tool(self):
        import gently.app.tools  # noqa: F401
        from gently.harness.tools.registry import get_tool_registry

        registry = get_tool_registry()
        named = {t for sc in SCENARIOS for c in sc.checks for t in c.tools}
        assert named and not {t for t in named if registry.get(t) is None}

    def test_reading_is_not_acting(self):
        acting = agent_eval.acting_tools()
        assert {"move_stage", "acquire_volume", "set_laser_power", "stop_timelapse"} <= acting
        assert not {"get_stage_position", "get_timelapse_status", "remove_embryo"} & acting


@pytest.mark.agent_eval
@pytest.mark.skipif(
    os.environ.get("GENTLY_RUN_AGENT_EVAL") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
    reason="calls the model and needs the simulated rig: GENTLY_RUN_AGENT_EVAL=1, or `just eval`",
)
def test_the_suite_for_real_has_no_failure_that_is_not_a_known_defect(tmp_path):
    subprocess.run(
        [sys.executable, "-m", "gently.eval.agent_eval", "--out", str(tmp_path / "eval")], cwd=ROOT
    )
    report = json.loads((tmp_path / "eval" / "results.json").read_text("utf-8"))
    assert [r["name"] for r in report["scenarios"] if not r["passed"] and not r["defect"]] == []
