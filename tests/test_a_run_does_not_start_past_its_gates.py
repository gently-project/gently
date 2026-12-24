"""A run is refused in the one place every start goes through.

The Operate route checked two things before a volume run: every embryo has a
calibration (without one the scan geometry is invented and the data looks
real), and no laser line the run turns on was left high by hand. The agent's
tools called the orchestrator directly and started runs past both. The checks
are in ``TimelapseOrchestrator.start`` now, so a caller cannot walk past them,
and the agent's start goes by the path a saved tactic runs by: what it starts
is kept as the session's plan and stands on the Operation Plan, where the pane
reads it.

Everything runs against a fake microscope, through the real orchestrator and
the real stores.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gently.app.orchestration.timelapse import RunRefused, TimelapseOrchestrator
from gently.app.tools.timelapse_tools import start_adaptive_timelapse, start_brightfield_timelapse
from gently.core.file_store import FileStore
from gently.harness.memory.file_store import FileContextStore
from gently.harness.state import ExperimentState

FIT = {"galvo_center": 0.0, "slope_um_per_deg": 50.0}


@pytest.fixture(autouse=True, scope="module")
def _organism():
    from gently.organisms import load_organism

    load_organism("celegans")


def _client(power_561=None):
    c = MagicMock()
    for name in ("move_to_position", "acquire_volume", "set_laser_config", "set_led"):
        setattr(c, name, AsyncMock(return_value={"success": True}))

    async def power(wl):
        if wl == 561 and power_561 is not None:
            return {"success": True, "pct": power_561}
        return {"success": False}

    c.get_laser_power = AsyncMock(side_effect=power)
    return c


def _experiment(fits=(True, True)):
    ex = ExperimentState()
    for i, fitted in enumerate(fits):
        ex.add_embryo(
            f"embryo_{i + 1}",
            position={"x": 100.0 * i, "y": 40.0},
            calibration=dict(FIT) if fitted else None,
        )
    return ex


def _agent(tmp_path, experiment, client=None):
    """What a tool is handed: the experiment, a session, both stores, the orchestrator."""
    store = FileStore(root=tmp_path)
    store.create_session("s1")
    agent = SimpleNamespace(
        experiment=experiment,
        client=client or _client(),
        store=store,
        session_id="s1",
        context_store=FileContextStore(tmp_path / "agent"),
    )
    agent.timelapse_orchestrator = TimelapseOrchestrator(
        agent.client, experiment, store=None, session_id=None
    )
    return agent


def _run(coro):
    return asyncio.run(coro)


class TestTheDoorRefuses:
    def test_an_embryo_with_no_fit_and_it_is_named(self):
        orch = TimelapseOrchestrator(
            _client(), _experiment((True, False)), store=None, session_id=None
        )
        with pytest.raises(RunRefused, match="not calibrated: embryo_2"):
            _run(orch.start(base_interval_seconds=60))
        assert orch.get_status().to_dict()["status"] != "running"

    def test_unless_it_is_asked_for(self):
        orch = TimelapseOrchestrator(
            _client(), _experiment((True, False)), store=None, session_id=None
        )

        async def go():
            said = await orch.start(base_interval_seconds=60, allow_uncalibrated=True)
            await orch.stop("test done")
            return said

        assert _run(go()).startswith("Started timelapse for 2 embryos")

    def test_a_line_left_high_by_hand(self):
        orch = TimelapseOrchestrator(
            _client(power_561=50.0), _experiment(), store=None, session_id=None
        )
        with pytest.raises(RunRefused, match="561 nm is at 50 %"):
            _run(orch.start(base_interval_seconds=60))

    def test_only_the_embryos_the_run_images_are_asked_about(self):
        orch = TimelapseOrchestrator(
            _client(), _experiment((True, False)), store=None, session_id=None
        )

        async def go():
            said = await orch.start(embryo_ids=["embryo_1"], base_interval_seconds=60)
            await orch.stop("test done")
            return said

        assert _run(go()).startswith("Started timelapse for 1 embryos")


class TestTheAgentStartsARunTheSameWay:
    def test_refused_like_anyone_and_nothing_is_left_behind(self, tmp_path):
        agent = _agent(tmp_path, _experiment((True, False)))
        said = _run(
            start_adaptive_timelapse(
                interval_seconds=60, context={"agent": agent, "client": agent.client}
            )
        )
        assert said.startswith("Not started: not calibrated: embryo_2"), said
        assert agent.context_store.get_operation_plan("s1") is None
        assert agent.store.get_acquisition_plan("s1") is None

    def test_what_it_starts_is_on_the_pane(self, tmp_path):
        agent = _agent(tmp_path, _experiment())

        async def go():
            said = await start_adaptive_timelapse(
                interval_seconds=90, stop_condition="timepoints", condition_value=4,
                context={"agent": agent, "client": agent.client},
            )  # fmt: skip
            await agent.timelapse_orchestrator.stop("test done")
            return said

        said = _run(go())
        assert said.startswith("Started timelapse for 2 embryos"), said
        # The plan the pane reads back on resume.
        kept = agent.store.get_acquisition_plan("s1")
        assert kept["cadence_s"] == 90 and kept["stop_condition"] == "timepoints"
        assert kept["embryo_ids"] == ["embryo_1", "embryo_2"]
        # The run, as a tactic on the session's plan, and the run knows which.
        (tactic,) = agent.context_store.get_operation_plan("s1")["tactics"]
        assert tactic["kind"] == "standing_timelapse" and tactic["source"] == "agent"
        assert tactic["state"] == "active"
        assert agent.timelapse_orchestrator._operate_tactic_ids == [tactic["id"]]

    @pytest.mark.parametrize("fits", [(True, True), ()])
    def test_a_brightfield_run_is_kept_too_with_embryos_or_none(self, tmp_path, fits):
        """The dose runs were started with this tool, which called the
        orchestrator itself: three nights with no acquisition.yaml and no
        tactic on the pane."""
        agent = _agent(tmp_path, _experiment(fits))

        async def go():
            said = await start_brightfield_timelapse(
                interval_seconds=60, stop_condition="duration", condition_value=16,
                led_intensity_pct=10, context={"agent": agent, "client": agent.client},
            )  # fmt: skip
            await agent.timelapse_orchestrator.stop("test done")
            return said

        said = _run(go())
        assert said.startswith("Started brightfield timelapse"), said
        kept = agent.store.get_acquisition_plan("s1")
        assert kept["volumes"] is False and kept["cadence_s"] == 60
        assert (kept["stop_condition"], kept["condition_value"]) == ("duration", 16)
        assert kept["bf"]["led_intensity_pct"] == 10 and kept["bf"]["every_seconds"] == 60
        (tactic,) = agent.context_store.get_operation_plan("s1")["tactics"]
        assert tactic["name"] == "Brightfield timelapse" and tactic["source"] == "agent"
        assert agent.timelapse_orchestrator._operate_tactic_ids == [tactic["id"]]
        # No laser preset is set for it: the only word to the lasers is the run's own "off".
        assert {c.args[0] for c in agent.client.set_laser_config.await_args_list} <= {"ALL OFF"}

    def test_a_skipped_embryo_is_left_out_as_it_always_was(self, tmp_path):
        experiment = _experiment((True, False))
        experiment.embryos["embryo_2"].should_skip = True
        agent = _agent(tmp_path, experiment)

        async def go():
            said = await start_adaptive_timelapse(
                interval_seconds=60, context={"agent": agent, "client": agent.client}
            )
            await agent.timelapse_orchestrator.stop("test done")
            return said

        assert _run(go()).startswith("Started timelapse for 1 embryos")


class TestAPlanItemRunsAsItIsWritten:
    """`execute_plan_item` called a method ExperimentState does not have, inside
    `except: pass`, and reported the slices and exposure as set."""

    def _item(self, agent):
        cs = agent.context_store
        campaign = cs.create_campaign("a project")
        return cs.create_plan_item(
            campaign,
            "imaging",
            "two hours of the reporter",
            spec={"num_slices": 80, "exposure_ms": 20.0, "interval_s": 120},
        )

    def test_its_slices_and_exposure_reach_the_embryos(self, tmp_path):
        from gently.app.tools.plan_execution_tools import execute_plan_item

        agent = _agent(tmp_path, _experiment())
        item_id = self._item(agent)

        async def go():
            said = await execute_plan_item(
                item_ref=item_id, context={"agent": agent, "client": agent.client}
            )
            await agent.timelapse_orchestrator.stop("test done")
            return said

        said = _run(go())
        assert "timelapse started" in said, said
        for embryo in agent.experiment.embryos.values():
            assert (embryo.num_slices, embryo.exposure_ms) == (80, 20.0)
        assert agent.store.get_acquisition_plan("s1")["num_slices"] == 80

    def test_refused_and_the_session_is_not_filed_under_it(self, tmp_path):
        from gently.app.tools.plan_execution_tools import execute_plan_item

        agent = _agent(tmp_path, _experiment((True, False)))
        item_id = self._item(agent)
        said = _run(
            execute_plan_item(item_ref=item_id, context={"agent": agent, "client": agent.client})
        )
        assert "not started: not calibrated: embryo_2" in said, said
        assert not agent.context_store.get_plan_item(item_id).session_ids
