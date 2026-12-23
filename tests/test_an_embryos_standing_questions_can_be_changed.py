"""An embryo's standing questions are changed through one door.

The agent (`watch_for`, `stop_watching`) and the UI (`PUT
/api/embryos/{id}/questions`) both go through
`gently.harness.questions.set_standing`: the guards are in it, it says who
made the change, and it writes the embryo's profile to embryo.yaml. The
session's page is then told, per embryo, each standing question and what it
answered. Real FileStore on a temp dir; no model is called.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gently.organisms.celegans  # noqa: F401  (registers the worm's questions)
from gently.app.tools.perception_tools import stop_watching, watch_for
from gently.core.file_store import FileStore
from gently.harness import questions
from gently.harness.roles import profile_of
from gently.harness.state import ExperimentState
from gently.ui.web import auth
from gently.ui.web.routes import data, roles, sessions

SID = "s1"


@pytest.fixture
def agent(tmp_path):
    store = FileStore(root=tmp_path)
    store.create_session(SID)
    experiment = ExperimentState()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0})
    store.register_embryo(SID, "embryo_1", position_x=0.0, position_y=0.0)
    return SimpleNamespace(store=store, session_id=SID, experiment=experiment, api_enabled=True)


def _client(agent, module):
    server = SimpleNamespace(
        agent_bridge=SimpleNamespace(agent=agent), gently_store=agent.store, context_store=None
    )
    app = FastAPI()
    app.include_router(module.create_router(server))
    app.dependency_overrides[auth.require_control] = lambda: True
    return TestClient(app)


def _names(agent):
    return [q.name for q in profile_of(agent.experiment.embryos["embryo_1"]).questions]


async def test_the_agent_adds_a_question_and_takes_it_off_again(agent):
    context = {"agent": agent}
    said = await watch_for(
        embryo_id="embryo_1",
        question="Is the embryo twitching?",
        answers=["yes", "no", "unclear"],
        every=2,
        context=context,
    )
    assert "stage, is_the_embryo_twitching (every 2) [yes | no | unclear]" in said
    assert "filed as 'is_the_embryo_twitching'" in said
    embryo = agent.experiment.embryos["embryo_1"]
    assert embryo.param_provenance["questions"]["by"] == "agent"
    # kept where the embryo's role is kept
    on_disk = agent.store.get_embryo(SID, "embryo_1")
    assert on_disk["profile"]["questions"] == [
        {
            "name": "is_the_embryo_twitching",
            "every": 2,
            "asked": "Is the embryo twitching?",
            "choices": ["yes", "no", "unclear"],
        }
    ]
    # the agent sees them where it sees the role, and so does the API
    assert "watching stage, is_the_embryo_twitching every 2" in embryo.to_summary()
    assert [q["name"] for q in embryo.to_dict()["questions"]] == _names(agent)

    # by the words it was added with, or by its name; a role's own question too
    said = await stop_watching(
        embryo_id="embryo_1", question="Is the embryo twitching?", context=context
    )
    assert said == "embryo_1 is now watching: stage."
    said = await stop_watching(embryo_id="embryo_1", question="stage", context=context)
    assert said == "embryo_1 is now watching: nothing."
    assert agent.store.get_embryo(SID, "embryo_1")["profile"] == {"dropped": ["stage"]}
    # a built-in goes on by name, and a later save of the embryo keeps the profile
    await watch_for(embryo_id="embryo_1", question="reporter_signal", context=context)
    await watch_for(embryo_id="embryo_1", question="stage", context=context)
    agent.store.register_embryo(SID, "embryo_1", position_x=5.0, position_y=6.0)
    assert _names(agent) == ["stage", "reporter_signal"]
    assert agent.store.get_embryo(SID, "embryo_1")["profile"] == {
        "questions": [{"name": "reporter_signal", "every": 1}, {"name": "stage", "every": 1}]
    }


async def test_the_door_says_what_is_wrong(agent, monkeypatch):
    context = {"agent": agent}

    async def refused(**kw):
        return await watch_for(embryo_id="embryo_1", context=context, **kw)

    assert "unknown embryo embryo_9" in await watch_for(
        embryo_id="embryo_9", question="?", context=context
    )
    assert "two or more different words" in await refused(question="Lit?", answers=["yes"])
    assert "every must be a whole number" in await refused(question="Lit?", every=0)
    assert "its answers are fixed" in await refused(question="stage", answers=["a", "b"])
    assert "no standing question 'twitch'" in await stop_watching(
        embryo_id="embryo_1", question="twitch", context=context
    )
    for n in range(questions.MAX_CUSTOM_PER_EMBRYO):
        assert "Error" not in await refused(question=f"question {n}?")
    assert "at most 4 custom questions" in await refused(question="one more?")
    assert len(_names(agent)) == 5

    # A question read from brightfield has a name and no reader yet.
    monkeypatch.setitem(
        questions.REGISTRY,
        "bf_stage",
        replace(questions.REGISTRY["stage"], name="bf_stage", source="brightfield"),
    )
    assert "brightfield reading is not built yet" in await refused(question="bf_stage")


def test_the_ui_changes_them_through_the_same_door(agent):
    client = _client(agent, data)
    r = client.put(
        "/api/embryos/embryo_1/questions",
        json={"watch": "Has it hatched?", "answers": ["yes", "no"], "every": 3},
    )
    assert r.status_code == 200, r.text
    assert [
        (q["name"], q["custom"], q["every"], q["choices"], q["source"])
        for q in r.json()["questions"]
    ] == [
        ("stage", False, 1, list(questions.REGISTRY["stage"].choices), "volume"),
        ("has_it_hatched", True, 3, ["yes", "no"], "volume"),
    ]
    assert agent.experiment.embryos["embryo_1"].param_provenance["questions"]["by"] == "operator"

    assert (
        client.put("/api/embryos/embryo_1/questions", json={"drop": "stage"}).json()["questions"][
            0
        ]["name"]
        == "has_it_hatched"
    )
    # the whole list at once
    r = client.put(
        "/api/embryos/embryo_1/questions",
        json={"questions": [{"name": "reporter_signal"}, {"asked": "Lit?", "every": 2}]},
    )
    assert [q["name"] for q in r.json()["questions"]] == ["reporter_signal", "lit"]
    assert agent.store.get_embryo(SID, "embryo_1")["profile"]["dropped"] == ["stage"]
    assert client.put("/api/embryos/embryo_1/questions", json={"questions": []}).json() == {
        "embryo_id": "embryo_1",
        "questions": [],
    }

    assert client.put("/api/embryos/embryo_1/questions", json={}).status_code == 400
    assert client.put("/api/embryos/embryo_9/questions", json={"drop": "stage"}).status_code == 404
    assert client.put("/api/embryos/embryo_1/questions", json={"questions": "x"}).status_code == 400


def test_the_list_the_server_returns_can_be_sent_straight_back(agent):
    client = _client(agent, data)
    client.put(
        "/api/embryos/embryo_1/questions",
        json={"watch": "Has it hatched?", "answers": ["yes", "no"], "every": 3},
    )
    listed = client.put(
        "/api/embryos/embryo_1/questions", json={"watch": "reporter_signal"}
    ).json()["questions"]
    before = agent.store.get_embryo(SID, "embryo_1")["profile"]

    r = client.put("/api/embryos/embryo_1/questions", json={"questions": listed})

    assert r.status_code == 200, r.text
    assert r.json()["questions"] == listed
    assert agent.store.get_embryo(SID, "embryo_1")["profile"] == before
    # only the cadence of one it already carries changes; its words stay its words
    r = client.put(
        "/api/embryos/embryo_1/questions",
        json={"questions": [{"name": "has_it_hatched", "every": 5}]},
    )
    (kept,) = profile_of(agent.experiment.embryos["embryo_1"]).questions
    assert (kept.asked, kept.choices, kept.every) == ("Has it hatched?", ("yes", "no"), 5)
    # a name it does not carry is not a question's words
    r = client.put("/api/embryos/embryo_1/questions", json={"questions": [{"name": "is_it_lit"}]})
    assert r.status_code == 400 and "give the words" in r.json()["detail"]


async def test_words_never_stand_in_for_a_built_in_question(agent):
    context = {"agent": agent}
    said = await watch_for(
        embryo_id="embryo_1", question="Reporter signal?", answers=["yes", "no"], context=context
    )
    assert "its answers are fixed" in said
    await watch_for(embryo_id="embryo_1", question="Reporter signal?", context=context)
    await watch_for(embryo_id="embryo_1", question="Stage", context=context)

    asked = profile_of(agent.experiment.embryos["embryo_1"]).questions
    assert [(q.name, q.custom) for q in asked] == [("stage", False), ("reporter_signal", False)]
    # nor does an entry already on disk that was written the old way
    shadow = questions.from_entry({"name": "stage", "asked": "Stage", "choices": ["a", "b"]})
    assert shadow is not None and not shadow.custom
    assert shadow.choices == questions.REGISTRY["stage"].choices


async def test_the_door_refuses_what_it_cannot_take(agent):
    context = {"agent": agent}
    client = _client(agent, data)

    def put(**body):
        r = client.put("/api/embryos/embryo_1/questions", json=body)
        return r.status_code, r.json().get("detail", "")

    assert put(watch="Lit?", answers="yes") == (400, "answers must be a list of words")
    assert put(watch=5)[0] == 400 and put(drop=5)[0] == 400
    assert put(watch="Lit?", answers=[str(n) for n in range(13)])[0] == 400
    assert put(watch="Lit?", answers=["yes", "n" * 61])[0] == 400
    # two questions that would be filed under one name
    long = "is the embryo doing the thing we talked about at length " * 2
    assert put(watch=long + "today?")[0] == 200
    status, why = put(watch=long + "tomorrow?")
    assert status == 400 and "too like a question" in why

    # an answer the embryo is no longer asked for is not kept as its answer
    embryo = agent.experiment.embryos["embryo_1"]
    embryo.answers = {"stage": {"answer": "comma"}, "lit": {"answer": "yes"}}
    await stop_watching(embryo_id="embryo_1", question="stage", context=context)
    assert embryo.answers == {}


async def test_a_run_cannot_be_ended_on_an_answer_that_will_never_come(agent):
    from gently.app.tools.timelapse_tools import add_stop_condition

    embryo = agent.experiment.embryos["embryo_1"]
    agent.timelapse_orchestrator = SimpleNamespace(_embryo_states={"embryo_1": embryo})
    context = {"agent": agent}

    async def end_on(condition):
        return await add_stop_condition(embryo_id="embryo_1", condition=condition, context=context)

    assert "has no standing question 'typo'" in await end_on("answer:typo=yes")
    assert "Invalid stop condition" in await end_on("answer:stage=cmma")


def test_an_old_record_is_filed_by_what_its_embryo_was_asked():
    # "hatched" is a stage and a reporter's answer: the embryo's role says which
    assert questions.legacy_question(["hatched"], "test") == "reporter_signal"
    assert questions.legacy_question(["hatched"], "lineaging") == "stage"
    assert questions.legacy_question(["lit_up"]) == "reporter_signal"


def test_the_registries_say_what_can_be_asked(agent):
    client = _client(agent, roles)
    by_role = {r["name"]: r["questions"] for r in client.get("/api/roles").json()["roles"]}
    assert by_role == {
        "unassigned": ["stage"],
        "test": ["reporter_signal"],
        "calibration": ["stage"],
        "lineaging": ["stage"],
    }
    listed = {q["name"]: q for q in client.get("/api/questions").json()["questions"]}
    # perception's tasks, under the names they go by here
    assert set(listed) == {"stage", "reporter_signal", "blank", "blank_cause"}
    assert set(listed["reporter_signal"]) == {
        "name",
        "label",
        "description",
        "choices",
        "source",
        "cost",
    }
    assert (listed["blank"]["cost"], listed["blank_cause"]["cost"]) == ("low", "high")
    assert listed["reporter_signal"]["choices"][:3] == ["no_signal", "weak_signal", "lit_up"]
    assert listed["stage"]["source"] == "volume" and "comma" in listed["stage"]["choices"]


def test_the_sessions_page_is_told_each_question_and_what_it_answered(agent):
    store = agent.store
    store.register_embryo(SID, "embryo_1", role="test")
    agent.experiment.embryos["embryo_1"].role = "test"
    questions.set_standing(
        agent.experiment,
        "embryo_1",
        by="agent",
        watch="Lit?",
        answers=["yes", "no"],
        every=2,
        store=store,
        session_id=SID,
    )
    run = store.create_perception_run(SID, "test", "scripted")
    store.store_prediction(run, SID, "embryo_1", 1, "comma", confidence=0.9)
    for t, answer in enumerate(["no_signal", "lit_up", "lit_up"], start=1):
        store.append_investigation(
            SID,
            "embryo_1",
            questions.reading(
                "reporter_signal", answer=answer, timepoint=t, by="run", stated_confidence=0.6
            ),
        )
    store.append_investigation(
        SID, "embryo_1", questions.reading("lit", asked="Lit?", answer="yes", timepoint=2, by="run")
    )
    store.append_investigation(
        SID,
        "embryo_1",
        questions.reading("gone", asked="Gone?", answer="no", timepoint=2, by="run"),
    )
    store.append_investigation(
        SID,
        "embryo_1",
        questions.reading("lit", answer=None, timepoint=4, by="run", status="failed"),
    )
    # asked once: by the agent now, and by whoever it was before records said
    store.append_investigation(
        SID,
        "embryo_1",
        questions.reading(
            "ask", asked="Where?", answer="left", timepoint=3, by="agent", stated_confidence=0.9
        ),
    )
    store.append_investigation(
        SID, "embryo_1", {"timepoint": 1, "asked": "old?", "answer": "old", "confidence": 0.8}
    )

    (embryo,) = _client(agent, sessions).get(f"/api/sessions/{SID}").json()["embryos"]

    by_name = {q["name"]: q for q in embryo["questions"]}
    assert list(by_name) == ["reporter_signal", "lit", "stage", "gone"]
    assert by_name["reporter_signal"] == {
        "name": "reporter_signal",
        "label": "Reporter signal",
        "asked": None,  # a custom question's words in full; a built-in has none
        "standing": True,
        "paused": None,
        "cost": "medium",
        "active": True,
        "custom": False,
        "every": 1,
        "source": "volume",
        "choices": list(questions.REGISTRY["reporter_signal"].choices),
        "stable_for": 2,
        "readings": [
            {"timepoint": 1, "answer": "no_signal"},
            {"timepoint": 2, "answer": "lit_up"},
            {"timepoint": 3, "answer": "lit_up"},
        ],
    }
    lit = by_name["lit"]
    assert (lit["custom"], lit["every"], lit["choices"], lit["label"]) == (
        True,
        2,
        ["yes", "no"],
        "Lit?",
    )
    assert lit["readings"] == [{"timepoint": 2, "answer": "yes"}], (
        "a failed reading is not an answer"
    )
    # answered once by a run, no longer carried: its history is still shown
    assert (by_name["stage"]["active"], by_name["stage"]["readings"]) == (
        False,
        [{"timepoint": 1, "answer": "comma"}],
    )
    assert (by_name["gone"]["active"], by_name["gone"]["custom"], by_name["gone"]["label"]) == (
        False,
        True,
        "Gone?",
    )

    # what was asked once, and no model's statement of its own confidence
    assert [(r["asked"], r["by"], r["question"]) for r in embryo["investigations"]] == [
        ("Where?", "agent", "ask"),
        ("old?", "agent", "ask"),
    ]
    assert not any("confidence" in key for r in embryo["investigations"] for key in r)
    # the keys the page already reads are still there
    assert embryo["stage"] == "comma" and embryo["stage_confidence"] == 0.9
    assert embryo["predictions"] == [{"timepoint": 1, "stage": "comma", "confidence": 0.9}]


def test_a_reporter_session_from_before_readings_still_reads(agent):
    """Its answers are in predictions.jsonl as pretend stages. They come back
    as the reporter question's readings."""
    store = agent.store
    store.register_embryo(SID, "embryo_1", role="test")
    run = store.create_perception_run(SID, "test", "scripted")
    for t, word in enumerate(["no_signal", "weak_signal", "lit_up", "lit_up"], start=1):
        store.store_prediction(run, SID, "embryo_1", t, word)

    (embryo,) = _client(agent, sessions).get(f"/api/sessions/{SID}").json()["embryos"]

    (reporter,) = embryo["questions"]
    assert reporter["name"] == "reporter_signal" and reporter["stable_for"] == 2
    assert [r["answer"] for r in reporter["readings"]] == [
        "no_signal",
        "weak_signal",
        "lit_up",
        "lit_up",
    ]
    assert embryo["stage"] == "lit_up" and len(embryo["predictions"]) == 4, "as it always read"
