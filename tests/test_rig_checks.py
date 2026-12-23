"""Every feature says what only the microscope can show, and the rig keeps what it showed.

Features are built against the simulated rig and reach the instrument later.
``rig_checks/<slug>.yaml`` holds, per feature, the few things to check there;
``<storage>/config/rig_checks.jsonl`` holds what each showed, on which build.
The Settings page, the agent's two tools and ``just rig-checks`` are three
clients of ``gently/harness/rig_checks.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gently.app.tools  # noqa: F401  (fills the registry)
from gently.core import settings_history
from gently.harness import rig_checks
from gently.harness.tools.registry import get_tool_registry
from gently.ui.web import auth
from gently.ui.web.routes import rig_checks as routes

FILES = sorted(rig_checks.DEFINITIONS.glob("*.yaml"))
ONE = "agent-told-the-truth-about-the-rig/move-stopped-short"


@pytest.fixture
def root(tmp_path, monkeypatch):
    """The rig's storage for this test: every client reads the live root."""
    monkeypatch.setattr(settings_history, "path", lambda r=None: tmp_path / "config" / "h.jsonl")
    return tmp_path


def _state(check_id, **kw):
    return next(c for f in rig_checks.status(**kw) for c in f["checks"] if c["id"] == check_id)


# ── the definitions ──────────────────────────────────────────────────────


def test_there_are_definitions():
    assert len(FILES) >= 10


@pytest.mark.parametrize("f", FILES, ids=lambda f: f.stem)
def test_a_definition_is_sound(f):
    assert rig_checks.problems(yaml.safe_load(f.read_text(encoding="utf-8")), f.stem) == []


def test_every_definition_is_loaded_and_ids_are_its_file_and_its_own():
    features, wrong = rig_checks.definitions()
    assert wrong == [] and len(features) == len(FILES)
    ids = [c["id"] for f in features for c in f["checks"]]
    assert ONE in ids and len(ids) == len(set(ids))


def test_a_malformed_definition_is_named_and_left_out(tmp_path):
    good = yaml.safe_load(FILES[0].read_text(encoding="utf-8"))
    (tmp_path / "good.yaml").write_text(yaml.safe_dump(good), encoding="utf-8")
    (tmp_path / "empty.yaml").write_text("", encoding="utf-8")
    (tmp_path / "torn.yaml").write_text("feature: [", encoding="utf-8")
    features, wrong = rig_checks.definitions(tmp_path)
    assert [f["slug"] for f in features] == ["good"]
    assert any(w.startswith("empty.yaml") for w in wrong)
    assert any(w.startswith("torn.yaml") for w in wrong)


@pytest.mark.parametrize(
    "change, says",
    [
        (lambda d: d.pop("essence"), "essence is missing"),
        (lambda d: d.update(pr=382), "pr is not a list"),
        (lambda d: d.update(checks=[]), "checks is not a list of 1 to 4"),
        (lambda d: d.update(checks=d["checks"] * 5), "checks is not a list of 1 to 4"),
        (lambda d: d["checks"][0].pop("expect"), "expect is missing"),
        (lambda d: d["checks"][0].update(expects="x"), "unknown key 'expects'"),
        (lambda d: d["checks"][0].update(id="Not A Slug"), "id is not lower-case"),
        (lambda d: d["needs"].pop("risk"), "needs does not have exactly"),
        (lambda d: d.update(notes="x"), "unknown key 'notes'"),
    ],
)
def test_what_is_wrong_with_a_definition_is_said(change, says):
    doc = yaml.safe_load(FILES[0].read_text(encoding="utf-8"))
    change(doc)
    assert any(says in p for p in rig_checks.problems(doc, "a-slug"))


# ── the results ──────────────────────────────────────────────────────────


def test_a_check_is_pending_until_recorded_and_its_state_is_its_latest_result(root):
    assert _state(ONE)["state"] == "pending"
    rig_checks.record(ONE, "failed", "said Moved to", by="hari")
    row = rig_checks.record(ONE, "passed", by="hari")
    assert _state(ONE)["state"] == "passed"
    from gently._version import build_commit, build_id

    assert row["build"] == build_id() and row["commit"] == build_commit()
    assert row["by"] == "hari" and row["at"]
    # appended beside the settings history, and never rewritten
    lines = (root / "config" / "rig_checks.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["outcome"] for x in lines] == ["failed", "passed"]
    assert rig_checks.path().parent == settings_history.path().parent


def test_features_with_something_to_check_come_first(root):
    first = rig_checks.status()[0]
    for c in first["checks"]:
        rig_checks.record(c["id"], "passed", by="hari")
    after = rig_checks.status()
    assert after[-1]["slug"] == first["slug"] and after[-1]["open"] == 0
    assert after[0]["open"] > 0


def test_a_pass_of_an_earlier_wording_reads_as_recheck(root, tmp_path):
    defs = tmp_path / "defs"
    defs.mkdir()
    doc = yaml.safe_load(FILES[0].read_text(encoding="utf-8"))
    cid = f"feat/{doc['checks'][0]['id']}"
    (defs / "feat.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    rig_checks.record(cid, "passed", by="hari", directory=defs)
    assert _state(cid, directory=defs)["state"] == "passed"
    doc["checks"][0]["expect"] = "Something else now."
    (defs / "feat.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert _state(cid, directory=defs)["state"] == "recheck"
    # the other checks in the file were not reworded: a pass of one stands
    other = f"feat/{doc['checks'][1]['id']}"
    rig_checks.record(other, "passed", by="hari", directory=defs)
    doc["feature"] = "A reworded title is not a reworded check"
    (defs / "feat.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert _state(other, directory=defs)["state"] == "passed"


@pytest.mark.parametrize(
    "args, says",
    [
        (("no-such/check", "passed", ""), "no rig check"),
        ((ONE, "fine", ""), "outcome is one of"),
        ((ONE, "failed", "  "), "needs a note"),
        ((ONE, "skipped", ""), "needs a note"),
    ],
)
def test_a_result_that_says_nothing_is_refused_and_nothing_is_written(root, args, says):
    with pytest.raises(rig_checks.RigCheckRefused, match=says):
        rig_checks.record(*args, by="hari")
    with pytest.raises(rig_checks.RigCheckRefused, match="who"):
        rig_checks.record(ONE, "passed", by=" ")
    assert not rig_checks.path().exists()


def test_a_line_cut_short_is_passed_over(root):
    rig_checks.record(ONE, "passed", by="hari")
    with open(rig_checks.path(), "a", encoding="utf-8") as f:
        f.write('{"check": "x", "outc')
    assert len(rig_checks.results()) == 1


# ── the agent ────────────────────────────────────────────────────────────


async def test_the_agent_lists_them_and_records_as_the_agent(root):
    reg = get_tool_registry()
    listed = json.loads(await reg.execute("list_rig_checks", {}, {}))
    assert listed["not_yet_passed"] > 0
    assert any(c.get("ask") for f in listed["features"] for c in f["checks"])
    out = await reg.execute(
        "record_rig_check", {"check_id": ONE, "outcome": "failed", "note": "it said Moved to"}, {}
    )
    assert json.loads(out)["by"] == "agent"
    assert _state(ONE)["last"]["note"] == "it said Moved to"
    refused = await reg.execute("record_rig_check", {"check_id": ONE, "outcome": "failed"}, {})
    assert refused.startswith("Error: not recorded") and len(rig_checks.results()) == 1


async def test_recording_cannot_reach_the_instrument_and_works_during_a_run(root):
    """The tools take no instrument and read nothing off the agent, so a run
    going is no reason to refuse one, and one cannot disturb it."""
    reg = get_tool_registry()
    agent = MagicMock()
    agent.timelapse_orchestrator._status = SimpleNamespace(value="running")
    for name in ("list_rig_checks", "record_rig_check"):
        t = reg.get(name)
        assert not t.takes_instrument and not t.requires_microscope
    client = MagicMock()
    out = await reg.execute(
        "record_rig_check",
        {"check_id": ONE, "outcome": "passed"},
        {"agent": agent, "client": client},
    )
    assert json.loads(out)["outcome"] == "passed"
    assert client.mock_calls == []
    assert agent.timelapse_orchestrator.mock_calls == []
    desc = reg.get("record_rig_check").description
    assert "only what you observed" in desc and "record `failed`" in desc


# ── the page's routes ────────────────────────────────────────────────────


def _app(**cookies):
    app = FastAPI()
    app.include_router(routes.create_router(MagicMock()))
    app.dependency_overrides[auth.require_control] = lambda: True
    return TestClient(app, cookies=cookies)


def test_the_page_reads_them_and_records_under_the_persons_name(root, monkeypatch):
    monkeypatch.setattr("gently.ui.web.accounts.get_account_store", lambda: None)
    c = _app(**{auth.OPERATOR_COOKIE: "hari"})
    got = c.get("/api/rig-checks").json()
    assert got["open"] == sum(len(f["checks"]) for f in got["features"]) and got["build"]

    def post(client, **body):
        return client.post("/api/rig-checks/results", json=body)

    r = post(c, check=ONE, outcome="passed", note="saw it")
    assert r.status_code == 200 and r.json()["result"]["by"] == "hari"
    assert r.json()["open"] == got["open"] - 1
    assert post(c, check=ONE, outcome="failed").status_code == 400
    assert post(c, check="no/such", outcome="passed").status_code == 400
    assert post(c).status_code == 400
    # nobody named: where the browser is, as the chat signs
    assert post(_app(), check=ONE, outcome="passed").json()["result"]["by"]


def test_recording_from_the_page_needs_control():
    app = FastAPI()
    app.include_router(routes.create_router(MagicMock()))
    post = next(r for r in app.routes if getattr(r, "methods", None) == {"POST"})
    assert auth.require_control in [d.call for d in post.dependant.dependencies]


# ── the command line ─────────────────────────────────────────────────────


def test_the_command_line_lists_and_records_on_the_root_it_is_given(tmp_path, capsys):
    assert rig_checks._main(["--storage", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert f"[pending] {ONE}" in out and "expect:" in out and str(tmp_path) in out
    args = ["--storage", str(tmp_path), "--by", "hari", "record", ONE]
    assert rig_checks._main([*args, "failed"]) == 2
    assert "needs a note" in capsys.readouterr().out
    assert rig_checks._main([*args, "failed", "it", "said", "Moved", "to"]) == 0
    assert rig_checks.results(tmp_path)[0]["note"] == "it said Moved to"
    rig_checks._main(["--storage", str(tmp_path)])
    assert f"[failed] {ONE}" in capsys.readouterr().out
