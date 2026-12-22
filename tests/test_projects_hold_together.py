"""What a project holds stays in agreement with itself.

A session's membership and its plan-item links are two records; unfiling and
delinking each leave both saying the same thing. A paused project is still
listed. The demo seed files its session. Restoring a plan version keeps the
ids the sessions point at.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gently.app.filing import file_session_under, unfile_session
from gently.harness.memory.model import PlanItemStatus
from gently.ui.web.routes.campaigns import create_router


def _project(cs, name="Timing"):
    root = cs.create_campaign(description=name, shorthand=name.lower())
    phase = cs.create_campaign(description=f"{name} pilot", parent_id=root)
    return root, phase


def test_unfiling_a_session_takes_it_off_that_projects_items(file_store, file_context_store):
    cs = file_context_store
    root, phase = _project(cs)
    other, _ = _project(cs, "Lineage")
    item = cs.create_plan_item(campaign_id=phase, type="imaging", title="six embryos")
    elsewhere = cs.create_plan_item(campaign_id=other, type="imaging", title="pilot")
    file_store.create_session("s1")
    file_session_under(file_store, cs, "s1", phase, item)
    file_session_under(file_store, cs, "s1", other, elsewhere)
    assert cs.get_plan_item(item).status is PlanItemStatus.IN_PROGRESS

    assert unfile_session(file_store, cs, "s1", root)

    assert [x["id"] for x in file_store.session_links("s1")] == [other]
    left = cs.get_plan_item(item)
    assert left.session_ids == [] and left.status is PlanItemStatus.PLANNED
    # the other project's link and item are not this unfiling's business
    assert cs.get_plan_item(elsewhere).session_ids == ["s1"]


def test_delinking_the_last_session_puts_the_item_back_to_planned(file_store, file_context_store):
    cs = file_context_store
    root, phase = _project(cs)
    item = cs.create_plan_item(campaign_id=phase, type="imaging", title="six embryos")
    for sid in ("s1", "s2"):
        file_store.create_session(sid)
        file_session_under(file_store, cs, sid, phase, item)

    assert cs.unlink_plan_item_session(item, "s1")
    assert cs.get_plan_item(item).status is PlanItemStatus.IN_PROGRESS  # s2 still ran it
    assert cs.unlink_plan_item_session(item, "s2")
    assert cs.get_plan_item(item).status is PlanItemStatus.PLANNED
    # in the project still: a session can belong to one without serving an item
    assert file_store.get_session("s1")["project_id"] == root


def test_a_finished_item_stays_finished_when_its_session_is_delinked(file_context_store):
    cs = file_context_store
    _, phase = _project(cs)
    item = cs.create_plan_item(campaign_id=phase, type="imaging", title="six embryos")
    cs.link_plan_item_session(item, "s1")
    cs.complete_plan_item(item, "hatched at 13 h")
    cs.unlink_plan_item_session(item, "s1")
    assert cs.get_plan_item(item).status is PlanItemStatus.COMPLETED


def test_paused_and_completed_projects_are_listed_after_the_active_ones(file_context_store):
    cs = file_context_store
    paused, _ = _project(cs, "Paused one")
    done, _ = _project(cs, "Done one")
    active, _ = _project(cs, "Active one")
    cs.update_campaign(paused, status="paused")
    cs.update_campaign(done, status="completed")

    class Server:
        context_store = cs
        agent_bridge = None
        gently_store = None

    app = FastAPI()
    app.include_router(create_router(Server()))
    listed = TestClient(app).get("/api/campaigns").json()["campaigns"]
    assert [t["campaign"]["id"] for t in listed][0] == active
    assert {t["campaign"]["id"]: t["campaign"]["status"] for t in listed} == {
        active: "active",
        paused: "paused",
        done: "completed",
    }


def test_the_demo_seed_files_its_session_under_its_project(tmp_path):
    import importlib.util
    from pathlib import Path

    from gently.core.file_store import FileStore
    from gently.harness.memory.file_store import FileContextStore

    path = Path(__file__).resolve().parents[1] / "tools" / "seed_demo_session.py"
    spec = importlib.util.spec_from_file_location("seed_demo_session", path)
    assert spec and spec.loader
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)

    store = FileStore(tmp_path)
    sid = seed.seed(store, n_embryos=1, n_timepoints=1, seed_val=7)
    seed.seed_context(tmp_path, sid, store)

    (project,) = FileContextStore(tmp_path / "agent").get_root_campaigns()
    assert store.get_session(sid)["project_id"] == project.id
    assert [s["session_id"] for s in store.list_sessions(project_id=project.id)] == [sid]


def test_restoring_a_plan_version_keeps_the_ids_sessions_point_at(file_store, file_context_store):
    cs = file_context_store
    root, phase = _project(cs)
    cs.add_campaign_reference(root, {"source": "text", "key": "N2", "title": "N2"}, as_strain=True)
    first = cs.create_plan_item(campaign_id=root, type="bench", title="mount")
    ran = cs.create_plan_item(
        campaign_id=phase, type="imaging", title="six embryos", depends_on=[first]
    )
    file_store.create_session("s1")
    file_session_under(file_store, cs, "s1", phase, ran)
    version = cs.create_plan_snapshot(root, label="as planned")

    # the plan moves on: a rename, a new item, a new phase
    cs.update_plan_item(ran, title="twelve embryos")
    extra = cs.create_plan_item(campaign_id=phase, type="analysis", title="count")
    late = cs.create_campaign(description="afterthought", parent_id=root)

    assert cs.restore_plan_snapshot(version) == root

    assert cs.get_campaign(root) is not None and cs.get_campaign(phase) is not None
    assert cs.get_campaign(late) is None and cs.get_plan_item(extra) is None
    item = cs.get_plan_item(ran)
    assert item.title == "six embryos" and item.campaign_id == phase
    # what happened to it is not the plan's to undo
    assert item.session_ids == ["s1"] and item.status is PlanItemStatus.IN_PROGRESS
    assert item.depends_on == [first]  # across the phase boundary
    assert file_store.get_session("s1")["project_id"] == root
    assert [x.id for x in cs.get_plan_items_for_session("s1")] == [ran]
    # the project keeps what no version records, and its history
    assert [s["key"] for s in cs.get_campaign(root).strains] == ["N2"]
    labels = [s["label"] for s in cs.list_plan_snapshots(root)]
    assert "as planned" in labels and any(x.startswith("auto: before restore") for x in labels)


def test_a_version_from_before_ids_were_kept_still_restores(file_context_store):
    cs = file_context_store
    root, _ = _project(cs)
    cs.create_plan_item(campaign_id=root, type="bench", title="mount")
    version = cs.create_plan_snapshot(root)
    folder = cs.campaign_dir(root)
    (snap,) = (folder / "plan" / "history").glob("*.yaml")
    data = cs._read_yaml(snap)

    def strip(node):
        node.pop("id", None)
        for it in node["items"]:
            it.pop("id", None)
        for ch in node["children"]:
            strip(ch)

    strip(data["snapshot_json"])
    cs._write_yaml(snap, data)

    assert cs.restore_plan_snapshot(version) == root
    assert [i.title for i in cs.get_plan_items(campaign_id=root)] == ["mount"]
    assert len(cs.get_subcampaigns(root)) == 1


def test_an_unknown_version_is_refused(file_context_store):
    with pytest.raises(ValueError):
        file_context_store.restore_plan_snapshot("nope")
