"""An embryo the agent removes is set aside and restorable, as one removed by hand.

The roster's x moved the embryo's folder to the session's ``removed`` folder
and refused an embryo the run was imaging. The agent's ``remove_embryo`` tool,
and the removals in ``manual_mark_embryos``, only dropped it from the list:
the folder stayed in the session, so the embryo was back at the next resume.
Both now go through ``gently.harness.embryo_removal``, the door the route uses.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
import yaml

from gently.app.tools import detection_tools
from gently.core.file_store import FileStore
from gently.harness.state import ExperimentState
from gently.harness.tools.registry import get_tool_registry


@pytest.fixture
def store(tmp_path):
    fs = FileStore(root=tmp_path)
    fs.create_session("s1")
    for n in (1, 2):
        fs.register_embryo("s1", f"embryo_{n}", position_coarse={"x": 100.0 * n, "y": -50.0})
    fs.put_volume("s1", "embryo_1", 0, np.ones((2, 4, 4), dtype=np.uint16))
    return fs


def _agent(store, run=None):
    experiment = ExperimentState()
    for row in store.list_embryos("s1"):
        experiment.add_embryo(embryo_id=row["embryo_id"], position=row["position_coarse"])
    orch = None
    if run:
        orch = SimpleNamespace(
            _status=SimpleNamespace(value="running"),
            _embryo_states={k: SimpleNamespace(is_complete=False) for k in run},
        )
    return SimpleNamespace(
        store=store, session_id="s1", experiment=experiment, timelapse_orchestrator=orch
    )


def _remove(agent, embryo_id="embryo_1") -> str:
    """The call the agent makes: the tool, by name, through the registry."""
    import gently.app.tools.experiment_tools  # noqa: F401  (registers the tool)

    return asyncio.run(
        get_tool_registry().execute("remove_embryo", {"embryo_id": embryo_id}, {"agent": agent})
    )


def _removed(store):
    return store._session_dir("s1") / "removed"


def test_the_folder_is_set_aside_and_the_record_says_the_agent(store):
    agent = _agent(store)
    redrawn = []
    agent.experiment.on_embryos_changed = lambda: redrawn.append(list(agent.experiment.embryos))

    said = _remove(agent)

    assert "Removed embryo_1" in said and "restored" in said
    assert list(agent.experiment.embryos) == ["embryo_2"]
    assert redrawn == [["embryo_2"]]  # the hook EMBRYOS_UPDATE is published from
    assert not store._embryo_dir("s1", "embryo_1").exists()
    (kept,) = _removed(store).iterdir()
    assert kept.name.startswith("embryo_1__")
    assert (kept / "volumes" / "t0000.tif").exists()
    assert yaml.safe_load((kept / "removed.yaml").read_text())["removed_by"] == {"by": "agent"}


def test_the_existing_restore_puts_it_back(store):
    agent = _agent(store)
    _remove(agent)
    assert [r["embryo_id"] for r in store.list_removed_embryos("s1")] == ["embryo_1"]

    assert store.restore_embryo("s1", "embryo_1")["embryo_id"] == "embryo_1"

    assert (store._embryo_dir("s1", "embryo_1") / "volumes" / "t0000.tif").exists()
    assert "embryo_1" in {r["embryo_id"] for r in store.list_embryos("s1")}
    assert store.list_removed_embryos("s1") == []


def test_one_the_run_is_imaging_is_refused(store):
    agent = _agent(store, run=["embryo_1"])
    said = _remove(agent)
    assert said.startswith("Not removed.") and "Stop it in the run first" in said
    assert "embryo_1" in agent.experiment.embryos
    assert store._embryo_dir("s1", "embryo_1").exists()
    assert not _removed(store).exists()


def test_a_folder_that_cannot_be_moved_leaves_it_in_the_list(store, monkeypatch):
    import gently.core.file_store as fs_mod

    def refuse(src, dst):
        raise PermissionError(13, "The process cannot access the file")

    monkeypatch.setattr(fs_mod.os, "rename", refuse)
    agent = _agent(store)
    said = _remove(agent)
    assert "was not removed" in said
    assert "embryo_1" in agent.experiment.embryos


def test_a_marker_taken_off_in_marking_is_set_aside_too(store, monkeypatch):
    """embryo_1's marker is deleted on the map; embryo_2's is kept. A skipped
    embryo has no marker to delete, so it is not removed for lacking one."""
    store.register_embryo("s1", "embryo_3", position_coarse={"x": 300.0, "y": -50.0})
    agent = _agent(store)
    agent.experiment.embryos["embryo_3"].should_skip = True

    async def marking(agent, image, initial_markers, stage_position, default_role):
        assert [m["embryo_id"] for m in initial_markers] == ["embryo_1", "embryo_2"]
        return [m for m in initial_markers if m["embryo_id"] == "embryo_2"], None

    monkeypatch.setattr(detection_tools, "_route_to_map_view", marking)
    client = SimpleNamespace(
        capture_for_marking=AsyncMock(
            return_value={
                "success": True,
                "image": np.zeros((8, 8), dtype=np.uint16),
                "stage_position": (0.0, 0.0),
            }
        )
    )

    said = asyncio.run(
        get_tool_registry().execute("manual_mark_embryos", {}, {"agent": agent, "client": client})
    )

    assert "-1 removed: embryo_1" in said
    assert list(agent.experiment.embryos) == ["embryo_2", "embryo_3"]
    assert [r["embryo_id"] for r in store.list_removed_embryos("s1")] == ["embryo_1"]
    assert store._embryo_dir("s1", "embryo_3").exists()
