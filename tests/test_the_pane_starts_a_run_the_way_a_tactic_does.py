"""What Start on the Acquisition pane does, held still.

The run a start makes is the part of gently tested on the microscope, so
these say everything a start leaves behind: what the orchestrator was asked
for, what each embryo was set to, what the session keeps as
``acquisition.yaml``, what stands on the Operation Plan, what a plan item is
left saying, and the answer. They were written against the route before it
was moved onto the tactic executor (``start_run_as_tactic``, the path a saved
tactic and the agent start a run by); a line here that changed with that move
is a thing the move changed.

The orchestrator, the stores and the experiment are real; the microscope is
a fake, and no round is taken.
"""

from __future__ import annotations

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gently.app.orchestration.timelapse import TimelapseOrchestrator
from gently.core.file_store import FileStore
from gently.harness.memory.file_store import FileContextStore
from gently.harness.state import ExperimentState
from gently.ui.web import auth
from gently.ui.web.routes.data import create_router

FIT = {"galvo_center": 0.0, "slope_um_per_deg": 50.0}
START = "/api/devices/timelapse/start"
BOTH = ["embryo_1", "embryo_2"]


@pytest.fixture(autouse=True, scope="module")
def _organism():
    from gently.organisms import load_organism

    load_organism("celegans")


class Rig:
    def __init__(self, tmp_path, fits=(True, True), power_561=None, skipped=()):
        client = MagicMock()
        for name in ("move_to_position", "acquire_volume", "set_laser_config", "set_led"):
            setattr(client, name, AsyncMock(return_value={"success": True}))

        async def power(wl):
            if wl == 561 and power_561 is not None:
                return {"success": True, "pct": power_561}
            return {"success": False}

        client.get_laser_power = AsyncMock(side_effect=power)
        ex = ExperimentState()
        for i, fitted in enumerate(fits):
            cal = dict(FIT, B=dict(FIT)) if fitted else None
            ex.add_embryo(f"embryo_{i + 1}", position={"x": 100.0 * i, "y": 40.0}, calibration=cal)
        for eid in skipped:
            ex.embryos[eid].should_skip = True
        store = FileStore(root=tmp_path)
        store.create_session("s1")
        self.agent = SimpleNamespace(
            experiment=ex,
            client=client,
            store=store,
            session_id="s1",
            context_store=FileContextStore(tmp_path / "agent"),
        )
        orch = TimelapseOrchestrator(client, ex, store=None, session_id=None)
        orch._run_loop = AsyncMock()  # the door and its bookkeeping are real; no round is taken
        door = orch.start
        self.asked: list[dict] = []

        async def start(**kw):
            self.asked.append(kw)
            return await door(**kw)

        orch.start = start
        orch.enable_monitoring_mode = MagicMock(return_value="Activated monitoring mode")
        self.agent.timelapse_orchestrator = self.orch = orch
        server = MagicMock()
        server.agent_bridge.agent = self.agent
        app = FastAPI()
        app.include_router(create_router(server))
        app.dependency_overrides[auth.require_control] = lambda: True
        self.http = TestClient(app)

    def start(self, **payload):
        return self.http.post(START, json=payload)

    @property
    def kept(self):
        return self.agent.store.get_acquisition_plan("s1")

    @property
    def tactics(self):
        return (self.agent.context_store.get_operation_plan("s1") or {}).get("tactics") or []

    def embryo(self, eid):
        e = self.agent.experiment.embryos[eid]
        return {
            "num_slices": e.num_slices,
            "exposure_ms": e.exposure_ms,
            "488": e.laser_power_488_pct,
            "by": {k: (v["by"], v["reason"]) for k, v in e.param_provenance.items()},
        }

    def lasers(self):
        return [c.args[0] for c in self.agent.client.set_laser_config.await_args_list]


PLAIN = {
    "interval_seconds": 120,
    "embryo_ids": BOTH,
    "num_slices": 40,
    "exposure_ms": 5,
    "laser_config": "488 only",
    "laser_powers": {"488": 3},
    "stop_condition": "timepoints:12",
    "scope": "selected",
}
PLAIN_STRUCTURE = {
    "cadence_s": 120.0,
    "interval": 120.0,
    "stop_condition": "timepoints:12",
    "condition_value": None,
    "monitoring_mode": "idle",
    "num_slices": 40,
    "exposure_ms": 5.0,
    "laser_config": "488 only",
    "laser_powers": {"488": 3.0},
    "bf": None,
    "volumes": True,
    "sides": ["A"],
    "stop_conditions": None,
}
PANE = ("operator", "Start on the Acquisition pane")


def test_a_volumes_run(tmp_path):
    rig = Rig(tmp_path)
    r = rig.start(**PLAIN)
    assert r.status_code == 200, r.text
    assert rig.asked == [
        {
            "embryo_ids": BOTH,
            "stop_condition": "timepoints:12",
            "base_interval_seconds": 120.0,
            "condition_value": None,
            "laser_config": "488 only",
            "sides": ["A"],
        }
    ]
    assert rig.lasers() == ["488 only"]
    for eid in BOTH:
        assert rig.embryo(eid) == {
            "num_slices": 40,
            "exposure_ms": 5.0,
            "488": 3.0,
            "by": {"exposure_ms": PANE, "num_slices": PANE, "laser_power_488_pct": PANE},
        }
    (tactic,) = rig.tactics
    assert rig.kept == {
        **PLAIN_STRUCTURE,
        "embryo_ids": BOTH,
        "mode": "adaptive",
        "scope": "selected",
        "tactic_id": tactic["id"],
        "name": "Adaptive timelapse",
        "library_id": None,
    }
    started = tactic["live"].pop("started")
    assert started and tactic.pop("id").startswith("op_")
    tactic.pop("updated_at", None)
    assert tactic == {
        "name": "Adaptive timelapse",
        "kind": "standing_timelapse",
        "state": "active",
        "scope": {"mode": "embryos", "embryo_ids": BOTH},
        # The structure the session keeps, whole: slices, exposure and sides too.
        "structure": PLAIN_STRUCTURE,
        "rationale": "Started from the Operate Run step.",
        "live_bind": ["cadence"],
        "relations": {},
        "live": {},
        "source": "operate",
    }
    body = r.json()
    assert body["started"] is True
    assert body["result"].startswith("Started timelapse for 2 embryos\nStop condition: timepoints")
    assert body["tactics"] == rig.orch._operate_tactic_ids == [rig.tactics[0]["id"]]
    assert body["bf"] is None and body["stop_conditions"] is None
    assert body["monitoring_mode_result"] is None
    assert body["config"] == {
        "interval_seconds": 120.0,
        "stop_condition": "timepoints:12",
        "embryo_ids": BOTH,
        "condition_value": None,
        "monitoring_mode": None,
        "volume_geometry": {
            "num_slices": 40,
            "exposure_ms": 5.0,
            "galvo_amplitude": 0.5,
            "galvo_center": 0.0,
            "piezo_amplitude": 25.0,
            "piezo_center": 50.0,
            "laser_config": "488 only",
        },
    }


def test_a_start_that_names_no_embryos_and_no_settings(tmp_path):
    rig = Rig(tmp_path)
    r = rig.start(interval_seconds=60)
    assert r.status_code == 200, r.text
    # The embryos are named: every one not skipped, which is what the
    # orchestrator makes of embryo_ids=None.
    assert rig.asked == [
        {
            "embryo_ids": BOTH,
            "stop_condition": "manual",
            "base_interval_seconds": 60.0,
            "condition_value": None,
            "sides": ["A"],
        }
    ]
    assert rig.lasers() == []
    # Nothing was sent, so nothing is written: each embryo keeps its own.
    assert rig.embryo("embryo_1")["by"] == {}
    assert rig.kept["embryo_ids"] == BOTH and rig.kept["scope"] == "all"
    assert rig.kept["num_slices"] is None and rig.kept["exposure_ms"] is None
    assert rig.tactics[0]["scope"] == {"mode": "embryos", "embryo_ids": BOTH}
    assert r.json()["config"]["embryo_ids"] is None


def test_a_skipped_embryo_is_not_imaged_and_not_set(tmp_path):
    rig = Rig(tmp_path, skipped=["embryo_2"])
    r = rig.start(interval_seconds=60, num_slices=33)
    assert r.json()["result"].startswith("Started timelapse for 1 embryos")
    assert rig.embryo("embryo_1")["num_slices"] == 33
    assert rig.embryo("embryo_2")["by"] == {}
    assert rig.asked[0]["embryo_ids"] == ["embryo_1"]
    assert rig.tactics[0]["scope"] == {"mode": "embryos", "embryo_ids": ["embryo_1"]}


def test_a_volumes_run_with_no_embryo_to_image_is_refused(tmp_path):
    """It was answered 200, started: true, with a tactic on the plan."""
    rig = Rig(tmp_path, fits=())
    r = rig.start(interval_seconds=60)
    assert r.status_code == 409
    assert r.json()["detail"] == "No embryos to image. Add embryos first."
    _nothing_is_left(rig)


def test_both_sides_and_a_monitoring_mode(tmp_path):
    rig = Rig(tmp_path)
    r = rig.start(
        interval_seconds=120,
        embryo_ids=["embryo_1"],
        sides=["A", "B"],
        monitoring_mode="expression_monitoring",
    )
    assert r.status_code == 200, r.text
    assert rig.asked[0]["sides"] == ["A", "B"]
    assert rig.kept["sides"] == ["A", "B"]
    assert rig.kept["monitoring_mode"] == "expression_monitoring"
    # With no embryos named, which is the run's test embryos. A saved tactic
    # names every embryo in its scope; the pane's start is left as it was.
    rig.orch.enable_monitoring_mode.assert_called_once_with("expression_monitoring")
    run, monitor = rig.tactics
    assert run["structure"]["sides"] == ["A", "B"]
    assert run["structure"]["monitoring_mode"] == "expression_monitoring"
    assert monitor["kind"] == "reactive_monitor" and monitor["state"] == "active"
    assert monitor["structure"] == {"monitoring_mode": "expression_monitoring", "status": "armed"}
    assert monitor["relations"] == {"layered_on": [run["id"]]}
    assert monitor["source"] == "operate"
    body = r.json()
    assert body["monitoring_mode_result"] == "Activated monitoring mode"
    assert body["result"].startswith("Started timelapse for 1 embryos")
    assert body["tactics"] == rig.orch._operate_tactic_ids == [run["id"], monitor["id"]]


BF = {"enabled": True, "every_seconds": 30, "light": "led", "exposure_ms": 1}
BF_KEPT = {**BF, "every_seconds": 30.0, "exposure_ms": 1.0, "position": None}


def test_a_brightfield_only_run(tmp_path):
    rig = Rig(tmp_path)
    r = rig.start(
        interval_seconds=30,
        volumes=False,
        stop_condition="timepoints:8",
        embryo_ids=BOTH,
        num_slices=50,
        laser_config="488 only",
        monitoring_mode="expression_monitoring",
        bf=BF,
    )
    assert r.status_code == 200, r.text
    assert rig.asked == [
        {
            "embryo_ids": BOTH,
            "stop_condition": "timepoints:8",
            "base_interval_seconds": 30.0,
            "condition_value": None,
            "bf": BF_KEPT,
            "volumes": False,
        }
    ]
    # No preset but the run's own ALL OFF, nothing written onto an embryo, no monitoring.
    assert rig.lasers() == ["ALL OFF"]
    assert rig.embryo("embryo_1")["by"] == {}
    rig.orch.enable_monitoring_mode.assert_not_called()
    assert rig.kept == {
        "cadence_s": 30.0,
        "interval": 30.0,
        "stop_condition": "timepoints:8",
        "condition_value": None,
        "monitoring_mode": "idle",
        "num_slices": None,
        "exposure_ms": None,
        "laser_config": None,
        "laser_powers": None,
        "bf": BF_KEPT,
        "volumes": False,
        "sides": ["A"],
        "stop_conditions": None,
        "embryo_ids": BOTH,
        "mode": "adaptive",
        "scope": "all",
        "tactic_id": rig.tactics[0]["id"],
        "name": "Brightfield timelapse",
        "library_id": None,
    }
    (tactic,) = rig.tactics
    assert tactic["name"] == "Brightfield timelapse" and tactic["state"] == "active"
    assert tactic["structure"] == {k: rig.kept[k] for k in tactic["structure"]}
    assert tactic["structure"]["volumes"] is False and tactic["structure"]["bf"] == BF_KEPT
    assert r.json()["result"].startswith("Started brightfield timelapse")
    assert r.json()["bf"] == BF_KEPT


def test_a_brightfield_only_run_needs_no_embryos(tmp_path):
    rig = Rig(tmp_path, fits=())
    r = rig.start(interval_seconds=30, volumes=False, bf=BF)
    assert r.status_code == 200, r.text
    assert r.json()["result"].startswith("Started brightfield timelapse")
    assert rig.kept["volumes"] is False and len(rig.tactics) == 1


def test_an_embryo_with_its_own_ending_and_an_overview_beside_the_volumes(tmp_path):
    rig = Rig(tmp_path)
    r = rig.start(
        interval_seconds=120,
        embryo_ids=BOTH,
        stop_condition="hatching",
        stop_conditions={"embryo_2": "timepoints:5"},
        bf={"enabled": True, "every_seconds": 240, "light": "room"},
    )
    assert r.status_code == 200, r.text
    bf = {
        "enabled": True,
        "light": "room",
        "every_seconds": 240.0,
        "position": None,
        "exposure_ms": None,
    }
    assert rig.asked == [
        {
            "embryo_ids": BOTH,
            "stop_condition": "hatching",
            "base_interval_seconds": 120.0,
            "condition_value": None,
            "bf": bf,
            "stop_conditions": {"embryo_2": "timepoints:5"},
            "sides": ["A"],
        }
    ]
    assert rig.kept["stop_conditions"] == {"embryo_2": "timepoints:5"} and rig.kept["bf"] == bf
    assert rig.tactics[0]["structure"]["stop_conditions"] == {"embryo_2": "timepoints:5"}
    assert r.json()["stop_conditions"] == {"embryo_2": "timepoints:5"} and r.json()["bf"] == bf


def _nothing_is_left(rig):
    assert rig.orch.get_status().to_dict()["status"] != "running"
    assert rig.kept is None and rig.tactics == []
    assert not getattr(rig.orch, "_operate_tactic_ids", None)


def test_an_uncalibrated_embryo_is_refused_before_anything_is_touched(tmp_path):
    rig = Rig(tmp_path, fits=(True, False))
    r = rig.start(interval_seconds=60, num_slices=33, laser_config="488 only")
    assert r.status_code == 409
    assert r.json()["detail"].startswith("not calibrated: embryo_2.")
    assert rig.asked == [] and rig.lasers() == []
    assert rig.embryo("embryo_1")["by"] == {}
    _nothing_is_left(rig)


def test_side_b_needs_its_own_fit(tmp_path):
    rig = Rig(tmp_path)
    del rig.agent.experiment.embryos["embryo_2"].calibration["B"]
    r = rig.start(interval_seconds=60, sides=["A", "B"])
    assert r.status_code == 409 and "embryo_2" in r.json()["detail"]
    _nothing_is_left(rig)


def test_unless_the_start_says_to_image_it_anyway(tmp_path):
    rig = Rig(tmp_path, fits=(True, False))
    r = rig.start(interval_seconds=60, allow_uncalibrated=True)
    assert r.status_code == 200, r.text
    assert rig.asked[0]["allow_uncalibrated"] is True
    assert r.json()["result"].startswith("Started timelapse for 2 embryos")
    assert len(rig.tactics) == 1


def test_a_line_left_high_by_hand_is_refused_after_the_plan_is_on_the_embryos(tmp_path):
    """The refusal reads each embryo's power, so the plan's settings are written first."""
    rig = Rig(tmp_path, power_561=50.0)
    r = rig.start(interval_seconds=60, num_slices=33, laser_config="488 and 561")
    assert r.status_code == 409
    assert r.json()["detail"].startswith("561 nm is at 50 %, set by hand and not by this plan.")
    assert rig.lasers() == ["488 and 561"]
    assert rig.embryo("embryo_1")["num_slices"] == 33
    _nothing_is_left(rig)
    # A power the plan states for the line is the operator's choice.
    r = rig.start(interval_seconds=60, laser_config="488 and 561", laser_powers={"561": 20})
    assert r.status_code == 200, r.text


def test_a_preset_the_controller_refuses_stops_the_start(tmp_path):
    rig = Rig(tmp_path)
    rig.agent.client.set_laser_config = AsyncMock(side_effect=RuntimeError("no such preset"))
    r = rig.start(interval_seconds=60, num_slices=33, laser_config="nonsense")
    assert r.status_code == 502
    assert "laser preset 'nonsense' failed: no such preset" in r.json()["detail"]
    assert rig.embryo("embryo_1")["by"] == {}
    _nothing_is_left(rig)


def test_a_second_start_while_one_is_going_changes_nothing(tmp_path):
    rig = Rig(tmp_path)
    rig.start(**PLAIN)
    kept, tactics = rig.kept, rig.tactics
    r = rig.start(interval_seconds=999, embryo_ids=["embryo_1"])
    assert r.status_code == 200
    assert r.json()["result"].startswith("Timelapse already running")
    assert r.json()["tactics"] == []
    assert rig.kept == kept and rig.tactics == tactics


def test_an_operate_tactic_left_active_is_retired_by_the_next_start(tmp_path):
    rig = Rig(tmp_path)
    rig.agent.context_store.set_operation_plan(
        "s1",
        {
            "session_id": "s1",
            "title": "Operate session",
            "goal": "",
            "tactics": [
                {
                    "id": "op_old",
                    "name": "Adaptive timelapse",
                    "kind": "standing_timelapse",
                    "state": "active",
                    "source": "operate",
                }
            ],
        },
    )
    rig.start(interval_seconds=60)
    old, new = rig.tactics
    assert old["id"] == "op_old" and old["state"] == "done"
    assert new["state"] == "active"


PLANNED = {"cadence_s": 300, "interval": 300, "num_slices": 80, "stop_condition": "hatching"}


def test_a_start_set_up_from_a_plan_item(tmp_path):
    rig = Rig(tmp_path)
    cs = rig.agent.context_store
    project = cs.create_campaign("Light dose")
    item_id = cs.create_plan_item(project, "imaging", "Overnight", spec={"acquisition": PLANNED})
    ran = {"interval_seconds": 120, "embryo_ids": ["embryo_1"], "num_slices": 40}
    r = rig.start(**ran, plan_item_id=item_id)
    assert r.status_code == 200, r.text
    # The session is filed under the item's project, and the item says it ran.
    assert rig.agent.store.get_session("s1")["project_id"] == project
    item = cs.get_plan_item(item_id)
    assert item.session_ids == ["s1"] and item.status.value == "in_progress"
    spec = asdict(item.imaging_spec)
    # The item keeps what was planned; what ran is the session's acquisition.yaml.
    assert spec["acquisition"] == PLANNED and spec["provenance"] == {}
    assert rig.kept["num_slices"] == 40 and rig.kept["cadence_s"] == 120.0
