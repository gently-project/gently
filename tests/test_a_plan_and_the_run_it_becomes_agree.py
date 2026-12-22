"""A plan and the run that comes from it say the same thing.

``gently/harness/memory/acquisition.py`` is the one shape for what to image
and how. These are the places a plan and its run disagreed:

1. a stop the orchestrator cannot read ("pretzel") ran until stopped by hand,
   under a sentence that said "at pretzel";
2. the sides of a two-sided run were not written back to its plan item;
3. a child item's acquisition replaced its parent's whole;
4. the validator called a complete pane-shaped acquisition incomplete;
5. the cadence nobody stated was 30 s by one path and 120 s by another;
6. a run was matched to a plan item by comparing a stop word to a spec string;
7. loading a plan item's settings read the flat fields alone, wrote them past
   ``set_params``, and reported a laser it never set.

Everything runs against a fake microscope, through the real orchestrator and
the real stores.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from gently.app.orchestration.timelapse import RunRefused, TimelapseOrchestrator
from gently.core.file_store import FileStore
from gently.harness.memory.acquisition import effective_acquisition, structure_from_payload
from gently.harness.memory.file_store import FileContextStore
from gently.harness.state import ExperimentState

FIT = {"galvo_center": 0.0, "slope_um_per_deg": 50.0}
PANE = {
    "cadence_s": 30,
    "interval": 30,
    "num_slices": 50,
    "exposure_ms": 10.0,
    "laser_config": "488",
    "laser_powers": {"488": 4.0},
    "sides": ["A", "B"],
    "stop_condition": "hatching",
}


@pytest.fixture(autouse=True, scope="module")
def _organism():
    from gently.organisms import load_organism

    load_organism("celegans")


def _agent(tmp_path):
    client = MagicMock()
    for name in ("move_to_position", "acquire_volume", "set_laser_config", "set_led"):
        setattr(client, name, AsyncMock(return_value={"success": True}))
    client.get_laser_power = AsyncMock(return_value={"success": False})
    experiment = ExperimentState()
    for i in (1, 2):
        experiment.add_embryo(
            f"embryo_{i}", position={"x": 100.0 * i, "y": 40.0}, calibration=dict(FIT)
        )
    store = FileStore(root=tmp_path)
    store.create_session("s1")
    agent = SimpleNamespace(
        experiment=experiment,
        client=client,
        store=store,
        session_id="s1",
        context_store=FileContextStore(tmp_path / "agent"),
    )
    agent.timelapse_orchestrator = TimelapseOrchestrator(
        client, experiment, store=None, session_id=None
    )
    return agent


def _item(agent, spec, title="the reporter through elongation", **kw):
    cs = agent.context_store
    campaign = cs.create_campaign("a project")
    return cs.create_plan_item(campaign, "imaging", title, spec=spec, **kw)


def _run(coro):
    return asyncio.run(coro)


class TestAStopTheRunCannotReadRefusesIt:
    def test_at_the_door_naming_it_and_the_ones_there_are(self, tmp_path):
        orch = _agent(tmp_path).timelapse_orchestrator
        with pytest.raises(RunRefused, match=r"stages\(pretzel\).*hatching, comma"):
            _run(orch.start(base_interval_seconds=60, stop_condition="stages(pretzel)"))
        assert orch.get_status().to_dict()["status"] != "running"

    def test_one_embryo_s_ending_too_before_anything_of_the_run_is_set(self, tmp_path):
        orch = _agent(tmp_path).timelapse_orchestrator
        with pytest.raises(RunRefused, match="pretzel"):
            _run(orch.start(base_interval_seconds=60, stop_conditions={"embryo_2": "pretzel"}))
        assert orch.get_status().to_dict()["status"] != "running"
        assert orch._embryo_states == {}

    def test_a_plan_item_that_stops_at_pretzel_is_not_started(self, tmp_path):
        from gently.app.tools.plan_execution_tools import execute_plan_item

        agent = _agent(tmp_path)
        item_id = _item(agent, {"num_slices": 50, "interval_s": 60, "stop_condition": "pretzel"})
        said = _run(
            execute_plan_item(item_ref=item_id, context={"agent": agent, "client": agent.client})
        )
        assert "not started" in said and "pretzel" in said, said
        assert agent.timelapse_orchestrator.get_status().to_dict()["status"] != "running"

    def test_a_running_embryo_keeps_its_ending_when_handed_one_that_is_not(self, tmp_path):
        orch = _agent(tmp_path).timelapse_orchestrator

        async def go():
            await orch.start(base_interval_seconds=60, stop_condition="hatching")
            said = await orch.modify_embryo("embryo_1", stop_condition="pretzel")
            kept = orch._embryo_states["embryo_1"].stop_condition.describe()
            await orch.stop("test done")
            return said, kept

        said, kept = _run(go())
        assert "pretzel" in said and "hatching, comma" in said, said
        assert kept == "stages(hatched,hatching)"

    def test_the_validator_says_so_while_it_is_still_a_plan(self, tmp_path):
        from gently.harness.plan_mode.tools.validation import validate_plan

        agent = _agent(tmp_path)
        item = agent.context_store.get_plan_item(
            _item(agent, {"strain": "N2", "interval_s": 60, "stop_condition": "pretzel"})
        )
        said = _run(validate_plan(campaign_id=item.campaign_id, context={"agent": agent}))
        assert "stop_condition 'pretzel'" in said and "hatching, comma" in said, said

    def test_plan_mode_s_own_examples_end_on_stops_there_are(self):
        from gently.app.orchestration.timelapse_models import StopCondition
        from gently.harness.plan_mode.tools import planning  # noqa: F401  registers the tool
        from gently.harness.tools.registry import get_tool_registry

        examples = get_tool_registry().get("create_plan_item").examples
        stops = [
            effective_acquisition(ex.tool_input["spec"])["stop_condition"]
            for ex in examples
            if (ex.tool_input.get("spec") or {}).get("stop_condition")
        ]
        assert stops
        for stop in stops:
            StopCondition.parse(stop)


def test_a_two_sided_run_is_written_back_two_sided():
    kept = structure_from_payload({"interval_seconds": 60, "sides": ["A", "B"]})
    assert kept["sides"] == ["A", "B"]
    assert structure_from_payload({"volumes": False, "sides": ["A", "B"]})["sides"] is None


def test_a_child_item_changes_only_what_it_says(tmp_path):
    agent = _agent(tmp_path)
    cs = agent.context_store
    parent = _item(agent, {"strain": "N2", "acquisition": dict(PANE)})
    campaign = cs.get_plan_item(parent).campaign_id
    child = cs.create_plan_item(
        campaign,
        "imaging",
        "the same, every minute",
        spec={"acquisition": {"cadence_s": 60}},
        inherit_from=parent,
    )
    acq = cs.resolve_imaging_spec(cs.get_plan_item(child)).acquisition
    assert acq == {**PANE, "cadence_s": 60, "interval": 60}
    # The parent is as it was.
    assert cs.get_plan_item(parent).imaging_spec.acquisition == PANE


def test_the_validator_reads_a_pane_shaped_acquisition(tmp_path):
    from gently.harness.plan_mode.tools.validation import validate_plan

    agent = _agent(tmp_path)
    item = agent.context_store.get_plan_item(
        _item(agent, {"strain": "N2", "acquisition": dict(PANE)})
    )
    said = _run(validate_plan(campaign_id=item.campaign_id, context={"agent": agent}))
    assert "missing imaging spec fields" not in said, said


def test_the_cadence_nobody_stated_is_the_pane_s_by_every_path(tmp_path):
    import yaml

    from gently.app.orchestration.resume import plan_from_session
    from gently.app.orchestration.tactic_executor import start_run_as_tactic
    from gently.app.tools.plan_execution_tools import execute_plan_item
    from gently.harness.memory.acquisition import DEFAULT_CADENCE_S

    # The Operate pane's interval box opens on 30 (index.html, acquisition-plan.js).
    assert DEFAULT_CADENCE_S == 30
    assert structure_from_payload({})["cadence_s"] == DEFAULT_CADENCE_S

    agent = _agent(tmp_path)
    orch = agent.timelapse_orchestrator
    tactic = {
        "kind": "standing_timelapse",
        "scope": {"mode": "embryos", "embryo_ids": ["embryo_1"]},
        "structure": {},
    }

    async def as_a_tactic():
        ran = await start_run_as_tactic(agent, tactic, by="agent")
        await orch.stop("test done")
        return ran

    assert _run(as_a_tactic())["started"]
    assert orch._base_interval_seconds == DEFAULT_CADENCE_S

    item_id = _item(agent, {"num_slices": 50})

    async def as_a_plan_item():
        said = await execute_plan_item(
            item_ref=item_id, context={"agent": agent, "client": agent.client}
        )
        await orch.stop("test done")
        return said

    assert f"{DEFAULT_CADENCE_S}s interval" in _run(as_a_plan_item())

    # A checkpoint that never said its cadence, read back as a plan.
    agent.store.create_session("s2")
    (agent.store._session_dir("s2") / "timelapse.yaml").write_text(yaml.safe_dump({"embryos": {}}))
    plan, source = plan_from_session(agent.store, "s2")
    assert source == "run" and plan["cadence_s"] == DEFAULT_CADENCE_S


class TestARunFindsThePlanItemItIs:
    def _link(self, agent, stop, interval):
        from gently.app.tools.plan_execution_tools import try_auto_link_plan_item

        return try_auto_link_plan_item(agent.context_store, "s1", stop, interval, store=agent.store)

    def test_by_the_stop_the_item_says_in_words(self, tmp_path):
        agent = _agent(tmp_path)
        _item(agent, {"interval_s": 60, "stop_condition": "12 timepoints"}, title="twelve")
        assert self._link(agent, "hatching", 60) is None
        assert self._link(agent, "timepoints:12", 60) == "twelve"

    def test_by_an_acquisition_in_the_pane_s_shape(self, tmp_path):
        agent = _agent(tmp_path)
        _item(agent, {"acquisition": dict(PANE)}, title="to hatching")
        assert self._link(agent, "comma", 30) is None
        assert self._link(agent, "hatching", 300) is None
        assert self._link(agent, "hatching", 30) == "to hatching"


class TestLoadingAPlanItemsSettings:
    def _load(self, agent, item_id, **kw):
        from gently.app.tools.resolution_tools import apply_plan_acquisition_spec

        return _run(
            apply_plan_acquisition_spec(plan_item_id=item_id, context={"agent": agent}, **kw)
        )

    def test_reads_the_acquisition_and_goes_through_set_params(self, tmp_path):
        agent = _agent(tmp_path)
        said = self._load(
            agent, _item(agent, {"acquisition": {**PANE, "num_slices": 40, "cadence_s": 90}})
        )
        for embryo in agent.experiment.embryos.values():
            assert embryo.num_slices == 40 and embryo.exposure_ms == 10.0
            assert embryo.interval_seconds == 90 and embryo.laser_power_488_pct == 4.0
            assert embryo.param_provenance["num_slices"]["by"] == "agent"
        assert "40 slices" in said and "488 at 4" in said and "every 90" in said, said

    def test_says_nothing_of_a_laser_it_did_not_set(self, tmp_path):
        agent = _agent(tmp_path)
        # A line with no power is nothing to set.
        said = self._load(agent, _item(agent, {"num_slices": 40, "laser_wavelength_nm": 561}))
        assert "561" not in said, said
        assert agent.experiment.embryos["embryo_1"].laser_power_561_pct is None

    def test_leaves_alone_what_it_is_told_to_skip(self, tmp_path):
        agent = _agent(tmp_path)
        before = agent.experiment.embryos["embryo_1"].interval_seconds
        said = self._load(
            agent,
            _item(agent, {"acquisition": {**PANE, "cadence_s": 90}}),
            overrides={"interval_s": None, "num_slices": 20},
        )
        assert agent.experiment.embryos["embryo_1"].interval_seconds == before
        assert agent.experiment.embryos["embryo_1"].num_slices == 20
        assert "every" not in said and "20 slices" in said, said
