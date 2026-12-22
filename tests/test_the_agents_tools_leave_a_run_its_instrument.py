"""While a run is going, the agent's tools leave the instrument to it.

The page asks before a hand takes the stage from a run, and its routes refuse
a calibration outright. The agent's tools reached the same hardware with no
question at all: `move_stage` in the middle of a run's volume moved the stage.

The refusal is on the registry, keyed on what a tool declares
(`takes_instrument`), and it is for the agent: the operator may take the
instrument after the page's question, so a route calling a tool for them says
by="operator" and goes through. Tools that only read, and the run's own
(pause, status), go on working; a paused run refuses nothing.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import gently.app.tools  # noqa: F401  (registers the tools)
from gently.app.orchestration.timelapse import TimelapseOrchestrator
from gently.core.file_store import FileStore
from gently.harness.state import ExperimentState
from gently.harness.tools.registry import get_tool_registry

# Every tool that moves the stage, fires a laser or the LED, or takes a camera.
TAKES = {
    "acquire_volume",
    "batch_lightsheet",
    "capture_lightsheet",
    "calibrate_embryo",
    "calibrate_all_embryos",
    "apply_calibration_to_embryos",
    "detect_embryos",
    "manual_mark_embryos",
    "show_detected_embryos",
    "view_image",
    "fine_focus",
    "get_focus_score",
    "set_led",
    "set_led_intensity",
    "set_laser_power",
    "move_stage",
    "move_to_embryo",
}


def _rig():
    c = MagicMock()
    c.move_to_position = AsyncMock(return_value={"success": True})
    c.acquire_volume = AsyncMock(return_value={"success": True, "volume": None})
    c.get_stage_position = AsyncMock(return_value=(10.0, 20.0))
    return c


@pytest.fixture
def rig_and_agent(tmp_path):
    store = FileStore(root=tmp_path / "data")
    store.create_session("s1")
    ex = ExperimentState()
    ex.add_embryo(
        "embryo_1",
        position={"x": -800.0, "y": -600.0},
        calibration={"galvo_center": 0, "slope_um_per_deg": 50.0},
    )
    rig = _rig()
    orch = TimelapseOrchestrator(rig, ex, store=store, session_id="s1")
    agent = SimpleNamespace(timelapse_orchestrator=orch, experiment=ex, client=rig)
    return rig, agent


async def _call(agent, rig, name, args=None):
    return await get_tool_registry().execute(name, args or {}, {"agent": agent, "client": rig})


def _moves_to(rig, x, y):
    return [c for c in rig.move_to_position.await_args_list if c.kwargs == {"x": x, "y": y}]


def test_the_tools_that_take_the_instrument_say_so():
    declared = {t.name for t in get_tool_registry().list_all() if t.takes_instrument}
    assert declared == TAKES


def test_a_tool_that_moves_the_stage_is_refused_while_a_run_is_going(rig_and_agent):
    rig, agent = rig_and_agent

    async def scenario():
        orch = agent.timelapse_orchestrator
        msg = await orch.start(base_interval_seconds=0.1, stop_condition="manual")
        assert msg.startswith("Started"), msg
        await asyncio.sleep(0.2)
        try:
            refused = await _call(agent, rig, "move_stage", {"x": 1234.0, "y": 5678.0})
            # It says why, and what to do instead.
            assert refused.startswith("Refused: a run is going"), refused
            assert "pause_timelapse" in refused and "move_stage" in refused
            assert not _moves_to(rig, 1234.0, 5678.0)

            # The operator, who has said yes to the page's question, is not
            # refused: a route that runs a tool for them says who is asking.
            ctx = {"agent": agent, "client": rig, "by": "operator"}
            by_hand = await get_tool_registry().execute("move_stage", {"x": 7.0, "y": 8.0}, ctx)
            assert by_hand.startswith("Moved to"), by_hand
            assert _moves_to(rig, 7.0, 8.0)

            # Reading, and the run's own tools, go on working.
            assert "X=10.0" in await _call(agent, rig, "get_stage_position")
            assert "Refused" not in await _call(agent, rig, "get_timelapse_status")

            # Paused, as the refusal says to: the same call goes through.
            assert "paused" in (await _call(agent, rig, "pause_timelapse")).lower()
            moved = await _call(agent, rig, "move_stage", {"x": 1234.0, "y": 5678.0})
            assert moved.startswith("Moved to"), moved
            assert _moves_to(rig, 1234.0, 5678.0)
        finally:
            await orch.stop("test")

    asyncio.run(scenario())


def test_the_same_tool_works_when_no_run_is_going(rig_and_agent):
    rig, agent = rig_and_agent
    moved = asyncio.run(_call(agent, rig, "move_stage", {"x": 1.0, "y": 2.0}))
    assert moved.startswith("Moved to"), moved
    assert _moves_to(rig, 1.0, 2.0)
