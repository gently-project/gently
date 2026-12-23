"""A run answers each embryo's standing questions, and acts on the answers.

Each embryo carries standing questions: its role's, and its own. On every
volume the run gets a reading for each one that is due, records it (a stage in
predictions.jsonl, anything else in investigations.jsonl), emits it, and runs
the rules on it. A reporter's answer is an answer, never a pretend stage.

The store is real and on a temp dir, and so is perception: its task runner,
stage reader, reporter detector and investigator. Only the Anthropic client
behind them is scripted.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from gently_perception import Perceiver

import gently.organisms.celegans  # noqa: F401  (registers the worm's questions)
from gently.app.orchestration.timelapse import TimelapseOrchestrator
from gently.app.orchestration.timelapse_models import (
    IntervalRule,
    PowerRule,
    StopCondition,
    StopConditionType,
)
from gently.core import EventType, get_event_bus
from gently.core.file_store import FileStore
from gently.harness import questions
from gently.harness.roles import profile_of
from gently.harness.session.manager import SessionManager
from gently.harness.session.timeline import TimelineManager
from gently.harness.state import ExperimentState

SID = "s1"
VOLUME = np.random.default_rng(0).normal(100, 3, (8, 64, 96)).clip(0).astype(np.uint16)


class _Stager:
    """What the stage reader's model says, volume by volume."""

    def __init__(self, *stages):
        self.stages = list(stages)


class _Reporter:
    """The levels the reporter detector's classifier gives, volume by volume."""

    def __init__(self, *levels):
        self.levels = list(levels)


class _Scripted:
    """What the model answers a question in words, ask by ask. None is a reply
    that is no answer."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []


class _Client:
    """Stands in for AsyncAnthropic under perception's task runner. The tasks
    on one volume run at once, so a request is answered by what it is."""

    def __init__(self, stager, reporter, model):
        self.stager, self.reporter, self.model = stager, reporter, model
        self.messages = SimpleNamespace(create=self._create)
        self.requests: list[str] = []

    async def _create(self, **request):
        said = json.dumps([request.get("system", ""), request["messages"][0]["content"]])
        if "Description to classify" in said:
            self.requests.append("classify")
            text = json.dumps(
                {
                    "intensity_level": self.reporter.levels.pop(0),
                    "structure_quality": "GOOD",
                    "has_hatched": False,
                    "reasoning": "puncta",
                }
            )
        elif "488 nm light-sheet" in said:
            self.requests.append("describe")
            text = "prose"
        elif "format" in request.get("output_config", {}):
            self.requests.append("ask")
            self.model.requests.append(request)
            answer = self.model.answers.pop(0)
            body = {"answer": answer, "confidence": 0.8, "reasoning": "r", "evidence": ["e"]}
            text = "I would rather not." if answer is None else json.dumps(body)
        else:
            self.requests.append("stage")
            stage = self.stager.stages.pop(0)
            if stage == "raise":
                raise RuntimeError("the model did not answer")
            text = json.dumps({"stage": stage, "reasoning": "seen", "confidence": 0.9})
        usage = SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)], stop_reason="end_turn", usage=usage
        )


@pytest.fixture(autouse=True)
def patch(monkeypatch):
    """Every run in this file is given its scripted client by `_run`."""
    global _PATCH
    _PATCH = monkeypatch


@pytest.fixture
def store(tmp_path):
    fs = FileStore(root=tmp_path)
    fs.create_session(SID)
    return fs


def _run(store, *, role="lineaging", stager=None, reporter=None, model=None, monkeypatch=None):
    """An orchestrator holding one embryo, as it is mid-run. Perception is the
    real one, task runner and all; only the model behind it is scripted."""
    experiment = ExperimentState()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0}, role=role)
    store.register_embryo(SID, "embryo_1", role=role)
    orch = TimelapseOrchestrator(
        MagicMock(),
        experiment,
        perceiver=Perceiver(references={}),
        store=store,
        session_id=SID,
        claude_client=SimpleNamespace(api_key="k"),
    )
    orch._perception_run_id = store.create_perception_run(SID, "test", "scripted")
    embryo = experiment.embryos["embryo_1"]
    embryo.interval_seconds = 300.0
    embryo.stop_condition = StopCondition.manual()
    orch._embryo_states["embryo_1"] = embryo
    client = _Client(stager or _Stager(), reporter or _Reporter(), model or _Scripted())
    _PATCH.setattr("anthropic.AsyncAnthropic", lambda **_: client)
    orch.client = client
    return orch, embryo


async def _volumes(orch, embryo, store, n, start=1):
    for t in range(start, start + n):
        store.put_volume(SID, embryo.id, t, VOLUME)
        await orch._run_perception(embryo.id, t, VOLUME, embryo)


def _events(event_type):
    """Collect the events of one type from here on; call the result to stop."""
    seen: list[dict] = []
    unsubscribe = get_event_bus().subscribe(event_type, lambda e: seen.append(dict(e.data)))
    return seen, unsubscribe


def _watch(experiment, store, words, **kw):
    return questions.set_standing(
        experiment, "embryo_1", by="agent", watch=words, store=store, session_id=SID, **kw
    )


def _drop(orch, store, name):
    return questions.set_standing(
        orch.experiment, "embryo_1", by="agent", drop=name, store=store, session_id=SID
    )


# --- one reading shape, one storage rule ---------------------------------------------


async def test_a_reporters_answers_are_readings_and_never_stages(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter("NONE", "MEDIUM"), monkeypatch=monkeypatch
    )
    seen, stop = _events(EventType.DETECTOR_EVALUATED)

    await _volumes(orch, embryo, store, 2)
    stop()

    assert store.get_predictions(SID, "embryo_1") == []
    first, second = store.get_investigations(SID, "embryo_1")
    assert (first["question"], first["by"], first["answer"]) == (
        "reporter_signal",
        "run",
        "no_signal",
    )
    assert second["answer"] == "lit_up" and second["timepoint"] == 2
    # the detector's findings are the reading's details; what it stated of its
    # own confidence is kept under that name and no other
    assert second["details"]["intensity_level"] == "MEDIUM"
    assert second["status"] == "ok" and "confidence" not in second
    assert set(first) == set(questions.reading("q", answer="a", timepoint=1, by="run")), (
        "every reading has the one shape"
    )

    event = seen[-1]
    assert (event["question"], event["answer"], event["by"]) == ("reporter_signal", "lit_up", "run")
    assert event["stable_for"] == 1 and "confidence" not in event
    # kept for the live tiles until they read `answer`
    assert event["stage"] == "lit_up" and event["detector_name"] == "dopaminergic_signal"
    assert embryo.cv_analyses["dopaminergic_signal"][-1]["intensity_level"] == "MEDIUM"
    assert embryo.answers["reporter_signal"]["answer"] == "lit_up"
    # the reporter's trace is where chat about a timepoint looks for it
    assert (store._embryo_dir(SID, "embryo_1") / "traces" / "t0002.json").exists()


async def test_a_dark_reporter_does_not_use_up_the_embryos_patience(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter(*["NONE"] * 6), monkeypatch=monkeypatch
    )

    await _volumes(orch, embryo, store, 6)
    await orch._check_stop_condition(embryo)

    assert embryo.consecutive_no_object == 0 and not embryo.is_complete
    assert embryo.answers["reporter_signal"]["stable_for"] == 6


async def test_a_stage_is_a_prediction_and_counts_empty_fields(store):
    orch, embryo = _run(store, stager=_Stager("comma", "no_object"))
    seen, stop = _events(EventType.DETECTOR_EVALUATED)

    await _volumes(orch, embryo, store, 2)
    stop()

    assert [p["predicted_stage"] for p in store.get_predictions(SID, "embryo_1")] == [
        "comma",
        "no_object",
    ]
    assert store.get_investigations(SID, "embryo_1") == []
    assert embryo.consecutive_no_object == 1 and embryo.no_object_since_timepoint == 2
    assert [(e["question"], e["answer"], e["stage"]) for e in seen] == [
        ("stage", "comma", "comma"),
        ("stage", "no_object", "no_object"),
    ]


async def test_an_embryo_with_two_standing_questions_gets_both_answered(store, monkeypatch):
    model = _Scripted("yes", "no")
    orch, embryo = _run(
        store, stager=_Stager("comma", "comma"), model=model, monkeypatch=monkeypatch
    )
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])

    await _volumes(orch, embryo, store, 2)

    assert [p["predicted_stage"] for p in store.get_predictions(SID, "embryo_1")] == ["comma"] * 2
    asked = store.get_investigations(SID, "embryo_1")
    assert [(r["question"], r["answer"], r["by"]) for r in asked] == [
        ("is_it_twitching", "yes", "run"),
        ("is_it_twitching", "no", "run"),
    ]
    assert asked[0]["asked"] == "Is it twitching?" and asked[0]["stated_confidence"] == 0.8
    # what it cost is in the record
    assert asked[0]["trace"]["cost_usd"] > 0
    # the model was held to the fixed set of answers
    schema = json.dumps(model.requests[0], default=str)
    assert '"enum": ["yes", "no"]' in schema
    assert embryo.answers["stage"]["stable_for"] == 2
    assert embryo.answers["is_it_twitching"] == {"answer": "no", "timepoint": 2, "stable_for": 1}


async def test_every_three_answers_on_every_third_timepoint(store, monkeypatch):
    model = _Scripted("yes", "yes")
    orch, embryo = _run(store, model=model, monkeypatch=monkeypatch)
    _drop(orch, store, "stage")
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"], every=3)

    await _volumes(orch, embryo, store, 7)

    assert [r["timepoint"] for r in store.get_investigations(SID, "embryo_1")] == [3, 6]
    assert len(model.requests) == 2


async def test_a_question_that_could_not_be_answered_is_recorded_as_failed(store, monkeypatch):
    orch, embryo = _run(store, model=_Scripted(), monkeypatch=monkeypatch)
    _drop(orch, store, "stage")
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    orch.add_interval_rule(
        IntervalRule(name="r", trigger_answer="yes", trigger_question="is_it_twitching")
    )
    seen, stop = _events(EventType.DETECTOR_EVALUATED)

    await _volumes(orch, embryo, store, 1)  # the scripted model has nothing to say: it raises
    stop()

    (record,) = store.get_investigations(SID, "embryo_1")
    assert record["status"] == "failed" and record["answer"] is None
    assert seen == [] and embryo.answers == {} and embryo.interval_seconds == 300.0


# --- rules react to answers ----------------------------------------------------------


async def test_a_lit_up_rule_written_as_a_stage_still_fires_on_a_reporter(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter("WEAK", "STRONG"), monkeypatch=monkeypatch
    )
    orch.add_interval_rule(
        IntervalRule(name="onset", trigger_stage="lit_up", new_interval_seconds=60)
    )

    await _volumes(orch, embryo, store, 1)
    assert embryo.interval_seconds == 300.0
    await _volumes(orch, embryo, store, 1, start=2)
    assert embryo.interval_seconds == 60


async def test_a_rule_fires_on_a_custom_questions_answer_given_twice_running(store, monkeypatch):
    model = _Scripted("yes", "no", "yes", "yes")
    orch, embryo = _run(store, stager=_Stager(*["comma"] * 4), model=model, monkeypatch=monkeypatch)
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    orch.add_interval_rule(
        IntervalRule(
            name="twitch",
            trigger_question="is_it_twitching",
            trigger_answer="yes",
            new_interval_seconds=30,
            confirm_timepoints=1,
        )
    )
    # A rule that names no question is about the built-in ones: "yes" is not its to hear.
    orch.add_interval_rule(IntervalRule(name="stagey", trigger_stage="yes", new_interval_seconds=5))

    await _volumes(orch, embryo, store, 3)
    # yes, no, yes: never twice running, though the stage was read in between each
    assert embryo.interval_seconds == 300.0
    await _volumes(orch, embryo, store, 1, start=4)
    assert embryo.interval_seconds == 30


def test_trigger_stage_and_trigger_answer_are_one_word():
    old = IntervalRule(name="a", trigger_stage="comma")
    new = PowerRule(name="b", trigger_answer="lit_up", trigger_question="reporter_signal")
    assert old.trigger_answer == "comma" and new.trigger_stage == "lit_up"
    assert old.matches("e", stage="comma") and new.matches("e", stage="lit_up")
    assert new.hears("reporter_signal") and not new.hears("stage")
    assert (
        old.hears("stage") and old.hears("reporter_signal") and not old.hears("mine", custom=True)
    )


async def test_a_watch_only_rule_changes_nothing_and_says_what_it_would_have_done(
    store, monkeypatch, tmp_path
):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter("STRONG", "SATURATING"), monkeypatch=monkeypatch
    )
    embryo.laser_power_488_pct = 4.0
    orch.add_test_onset_speedup(fast_interval=60, confirm_timepoints=0, watch_only=True)
    orch.add_test_saturation_rampdown(watch_only=True)
    timeline = TimelineManager(storage_path=tmp_path / "tl", session_id=SID)
    timeline.start()
    fired, stop = _events(EventType.TRIGGER_FIRED)
    stepped, stop_steps = _events(EventType.POWER_RAMP_STEP)
    try:
        await _volumes(orch, embryo, store, 2)
    finally:
        timeline.stop(), stop(), stop_steps()

    assert embryo.interval_seconds == 300.0 and embryo.cadence_phase == "normal"
    assert embryo.laser_power_488_pct == 4.0 and stepped == []
    onset, ramp = fired
    assert onset["watch_only"] is True and onset["rule_name"] == "test_onset_speedup"
    assert onset["would_have"] == "changed the interval from 300.0 s to 60 s"
    assert ramp["would_have"] == "stepped 488 nm from 4% to 3%"
    # one-time bookkeeping is as for a rule that acts
    assert "test_onset_speedup (watch only)" in orch._applied_rules["embryo_1"]
    lines = (tmp_path / "tl" / "timeline.jsonl").read_text()
    assert "changed the interval from 300.0 s to 60 s" in lines and '"watch_only": true' in lines

    # and it is still watch-only after a checkpoint and a restore
    orch.save_state()
    again = TimelapseOrchestrator(MagicMock(), orch.experiment, store=store, session_id=SID)
    assert again.load_state().startswith("Restored")
    assert [r.watch_only for r in again._interval_rules + again._power_rules] == [True, True]
    assert again._interval_rules[0].trigger_question == "reporter_signal"


async def test_a_run_can_end_on_an_answer(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter("STRONG", "STRONG"), monkeypatch=monkeypatch
    )
    embryo.stop_condition = StopCondition.parse("answer:reporter_signal=lit_up+1")
    assert embryo.stop_condition.condition_type is StopConditionType.ANSWER
    assert StopCondition.parse(embryo.stop_condition.describe()).target_stages == {"lit_up"}

    await _volumes(orch, embryo, store, 1)
    await orch._check_stop_condition(embryo)
    assert not embryo.is_complete, "once is not twice running"
    await _volumes(orch, embryo, store, 1, start=2)
    await orch._check_stop_condition(embryo)
    assert embryo.is_complete and "reporter_signal answered 'lit_up'" in embryo.completion_reason


# --- the embryo's profile ------------------------------------------------------------


def test_a_profile_is_the_roles_preset_then_the_embryos_own():
    experiment = ExperimentState()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0}, role="test")
    embryo = experiment.embryos["embryo_1"]

    preset = profile_of(embryo)
    assert [q.name for q in preset.questions] == ["reporter_signal"]
    assert (preset.photodose_budget_multiplier, preset.no_object_consecutive_terminal) == (1.0, 5)

    embryo.profile = {
        "questions": [{"name": "stage", "every": 2}],
        "photodose_budget_multiplier": 3,
        "no_object_consecutive_terminal": None,
    }
    own = profile_of(embryo)
    assert [(q.name, q.every) for q in own.questions] == [("reporter_signal", 1), ("stage", 2)]
    assert (own.photodose_budget_multiplier, own.no_object_consecutive_terminal) == (3.0, None)

    # a role is a preset: changing it changes the preset and keeps what is the embryo's own
    embryo.role = "calibration"
    assert [(q.name, q.every) for q in profile_of(embryo).questions] == [("stage", 2)]
    # a row from embryo.yaml resolves the same way, and an unknown role asks nothing
    assert [q.name for q in profile_of({"role": "lineaging", "profile": None}).questions] == [
        "stage"
    ]
    assert [q.name for q in profile_of({"role": "gone"}).questions] == ["stage"]
    assert [
        q.name
        for q in profile_of({"role": "lineaging", "profile": {"dropped": ["stage"]}}).questions
    ] == []


async def test_the_embryos_own_budget_and_patience_are_what_the_run_uses(store):
    orch, embryo = _run(store, stager=_Stager("no_object"))
    embryo.profile = {"no_object_consecutive_terminal": 1, "photodose_budget_multiplier": 0.5}

    await _volumes(orch, embryo, store, 1)
    await orch._check_stop_condition(embryo)
    assert embryo.is_complete and "threshold=1" in embryo.completion_reason

    embryo.is_complete, embryo.total_exposure_ms = False, 600.0
    orch._dose_budget_base_ms = 1000.0
    assert not orch._is_eligible(embryo), "over half the base budget, which is its own"


async def test_an_embryos_own_questions_survive_a_checkpoint_and_a_resume(store, monkeypatch):
    orch, embryo = _run(
        store,
        role="test",
        reporter=_Reporter("STRONG", "STRONG"),
        model=_Scripted("yes"),
        monkeypatch=monkeypatch,
    )
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"], every=2)
    questions.set_standing(
        orch.experiment,
        "embryo_1",
        by="operator",
        drop="reporter_signal",
        store=store,
        session_id=SID,
    )
    _watch(orch.experiment, store, "reporter_signal")
    await _volumes(orch, embryo, store, 2)
    orch.save_state()
    SessionManager(store, store.root)._session_id = SID

    # The next process: embryos from the session's folder, then the checkpoint.
    experiment = ExperimentState()
    ok, _ = SessionManager(store, store.root)._resume_session(SID, experiment)
    assert ok
    resumed = experiment.embryos["embryo_1"]
    assert resumed.role == "test", "the role comes back with it"
    again = TimelapseOrchestrator(MagicMock(), experiment, store=store, session_id=SID)
    assert again.load_state().startswith("Restored")

    assert [(q.name, q.every, q.choices) for q in profile_of(resumed).questions] == [
        ("reporter_signal", 1, questions.REGISTRY["reporter_signal"].choices),
        ("is_it_twitching", 2, ("yes", "no")),
    ]
    assert resumed.answers["is_it_twitching"] == {"answer": "yes", "timepoint": 2, "stable_for": 1}
    assert resumed.answers["reporter_signal"]["stable_for"] == 2
    assert (
        "watching reporter_signal=lit_up x2, is_it_twitching every 2=yes x1" in resumed.to_summary()
    )
    # and perception is handed back what it remembered: the signal's run of
    # readings over its threshold, and the embryo's question in words
    again.claude_client = SimpleNamespace(api_key="k")
    again.perceiver = Perceiver(references={})
    runner = again._task_runner()
    assert runner.state()["signals"]["embryo_1"]["dopaminergic"]["streak"] == 2
    assert [t.name for t in runner.available() if t.custom] == ["is_it_twitching@embryo_1"]


# --- what the review of this found ---------------------------------------------------


@pytest.mark.parametrize("role", ["unassigned", "a_role_nobody_registered"])
async def test_an_embryo_with_no_role_of_its_own_is_still_staged(store, role):
    orch, embryo = _run(store, stager=_Stager("comma"))
    embryo.role = role  # as a session resumed from an embryo.yaml of another build has it

    await _volumes(orch, embryo, store, 1)

    (prediction,) = store.get_predictions(SID, "embryo_1")
    assert prediction["predicted_stage"] == "comma"
    assert embryo.answers["stage"]["answer"] == "comma"


async def test_a_watch_only_rule_does_not_stand_in_for_the_rule_it_shadows(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter(*["STRONG"] * 3), monkeypatch=monkeypatch
    )
    orch.add_test_onset_speedup(fast_interval=60, confirm_timepoints=0, watch_only=True)
    orch.add_test_onset_speedup(fast_interval=60, confirm_timepoints=1)
    fired, stop = _events(EventType.TRIGGER_FIRED)

    await _volumes(orch, embryo, store, 1)
    # the dry run has fired; the real one is still counting, on a count of its own
    assert [f.get("watch_only", False) for f in fired] == [True]
    assert embryo.interval_seconds == 300.0
    await _volumes(orch, embryo, store, 1, start=2)
    stop()

    assert [f.get("watch_only", False) for f in fired] == [True, False]
    assert embryo.interval_seconds == 60
    assert orch._applied_rules["embryo_1"] == {
        "test_onset_speedup",
        "test_onset_speedup (watch only)",
    }
    # and both are remembered apart across a stop and a resume
    orch.save_state()
    again, _ = _run(store, role="test", monkeypatch=monkeypatch)
    again.load_state()
    assert again._applied_rules["embryo_1"] == orch._applied_rules["embryo_1"]
    assert orch._rule_key(IntervalRule(name="x")) == "x", "a rule that acts keeps its old key"


async def test_a_second_question_does_not_reset_the_rules_of_the_first(store, monkeypatch):
    reporter = _Reporter("MEDIUM", "MEDIUM", "MEDIUM", "SATURATING", "SATURATING")
    orch, embryo = _run(
        store,
        role="test",
        stager=_Stager(*["comma"] * 5),
        reporter=reporter,
        monkeypatch=monkeypatch,
    )
    _watch(orch.experiment, store, "stage")
    bursts: list[str] = []
    monkeypatch.setattr(orch, "queue_burst", lambda eid, **_: bursts.append(eid) or "queued")
    orch.add_test_burst_on_good_structure(confirm_timepoints=2)
    orch.add_test_saturation_rampdown(confirm_timepoints=1)
    embryo.laser_power_488_pct = 4.0

    await _volumes(orch, embryo, store, 3)
    assert bursts == ["embryo_1"], "three good readings running, a stage between each"
    await _volumes(orch, embryo, store, 2, start=4)
    assert embryo.laser_power_488_pct == 3.0


async def test_a_custom_question_does_not_list_the_embryos_volumes(store, monkeypatch):
    model = _Scripted("yes", "yes")
    orch, embryo = _run(store, model=model, monkeypatch=monkeypatch)
    _drop(orch, store, "stage")
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])

    def listed(*_a, **_k):
        raise AssertionError("a volume's reading read the whole volumes folder")

    monkeypatch.setattr(type(store), "list_volumes", listed)
    await _volumes(orch, embryo, store, 2)

    assert [r["status"] for r in store.get_investigations(SID, "embryo_1")] == ["ok", "ok"]


async def test_a_reply_that_is_no_answer_is_a_failed_reading(store, monkeypatch):
    orch, embryo = _run(store, model=_Scripted(None), monkeypatch=monkeypatch)
    _drop(orch, store, "stage")
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    orch.add_interval_rule(
        IntervalRule(name="r", trigger_answer="unknown", trigger_question="is_it_twitching")
    )

    await _volumes(orch, embryo, store, 1)

    (record,) = store.get_investigations(SID, "embryo_1")
    assert (record["status"], record["answer"]) == ("failed", None)
    assert embryo.answers == {} and embryo.interval_seconds == 300.0


async def test_a_run_with_the_api_off_asks_nothing(store, monkeypatch):
    model = _Scripted()
    orch, embryo = _run(store, stager=_Stager(), model=model, monkeypatch=monkeypatch)
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    orch.api_enabled = False

    await _volumes(orch, embryo, store, 2)

    assert model.requests == [] and embryo.answers == {}
    assert store.get_predictions(SID, "embryo_1") == []
    assert store.get_investigations(SID, "embryo_1") == []


def test_the_agent_tells_the_run_whether_the_api_is_on():
    import inspect

    from gently.app import agent

    assert "api_enabled=self.api_enabled" in inspect.getsource(agent)


async def test_custom_questions_stop_when_the_runs_budget_is_spent(store, monkeypatch):
    model = _Scripted("yes", "yes", "yes")
    orch, embryo = _run(store, stager=_Stager(*["comma"] * 4), model=model, monkeypatch=monkeypatch)
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    orch.experiment.add_embryo("embryo_2", {"x": 1.0, "y": 0.0})
    orch.set_question_budget(0.001)
    said, stop = _events(EventType.QUESTION_BUDGET_SPENT)

    await _volumes(orch, embryo, store, 3)
    stop()

    # one reading was paid for; then the question is paused, and said to be, once
    assert len(model.requests) == 1 and len(said) == 1
    assert said[0]["budget_usd"] == 0.001 and "paused" in said[0]["message"]
    asked = {q["name"]: q["paused"] for q in embryo.to_dict()["questions"]}
    assert asked == {"stage": None, "is_it_twitching": "budget"}
    # the budget is the run's: an embryo whose volume has not come round says so too
    assert orch.experiment.embryos["embryo_2"].questions_paused == "budget"
    # the stage is not paid for from it
    assert len(store.get_predictions(SID, "embryo_1")) == 3

    # the budget and what is spent of it outlive a stop
    orch.save_state()
    again, _ = _run(store, monkeypatch=monkeypatch)
    again.load_state()
    assert again._question_budget_usd == 0.001 and again._question_budget_spent()
    # and the session's page says the question is paused, not just quiet
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from gently.ui.web.routes import sessions

    agent = SimpleNamespace(store=store, session_id=SID, experiment=orch.experiment)
    app = FastAPI()
    app.include_router(
        sessions.create_router(
            SimpleNamespace(
                agent_bridge=SimpleNamespace(agent=agent), gently_store=store, context_store=None
            )
        )
    )
    (shown,) = TestClient(app).get(f"/api/sessions/{SID}").json()["embryos"]
    assert {q["name"]: q["paused"] for q in shown["questions"]} == asked

    # raising it starts the question again
    orch.set_question_budget(5)
    assert embryo.questions_paused is None
    await _volumes(orch, embryo, store, 1, start=4)
    assert len(model.requests) == 2


async def test_a_reading_that_arrives_late_does_not_overwrite_a_newer_one(store):
    orch, embryo = _run(store, stager=_Stager("comma", "bean"))
    orch.add_interval_rule(IntervalRule(name="r", trigger_stage="bean", new_interval_seconds=60))

    await _volumes(orch, embryo, store, 1, start=5)
    await _volumes(orch, embryo, store, 1, start=3)

    assert embryo.answers["stage"] == {"answer": "comma", "timepoint": 5, "stable_for": 1}
    assert embryo.interval_seconds == 300.0
    # it is still on the record
    assert sorted(p["timepoint"] for p in store.get_predictions(SID, "embryo_1")) == [3, 5]


# --- answered by perception's task runner --------------------------------------------


async def test_the_questions_due_on_a_volume_are_read_at_once_and_one_may_fail(store, monkeypatch):
    orch, embryo = _run(
        store,
        role="test",
        stager=_Stager("raise", "comma"),
        reporter=_Reporter("MEDIUM", "MEDIUM"),
        monkeypatch=monkeypatch,
    )
    _watch(orch.experiment, store, "stage")
    runner = orch._task_runner()
    asked: list[list[str]] = []
    read_all = runner.read_all

    async def counted(names, *a, **k):
        asked.append(list(names))
        assert k["context"] == {"calibration": {"dark": 1}}, "calibration reaches the detector"
        return await read_all(names, *a, **k)

    monkeypatch.setattr(runner, "read_all", counted)
    orch._calibration_data = {"dark": 1}
    seen, stop = _events(EventType.DETECTOR_EVALUATED)

    await _volumes(orch, embryo, store, 2)
    stop()

    # one read for both, under perception's names for them
    assert asked == [["dopaminergic", "stage"], ["dopaminergic", "stage"]]
    # the stage reader failed on the first volume; the reporter's reading stands
    assert [(e["timepoint"], e["question"], e["answer"]) for e in seen] == [
        (1, "reporter_signal", "lit_up"),
        (2, "reporter_signal", "lit_up"),
        (2, "stage", "comma"),
    ]
    assert [p["timepoint"] for p in store.get_predictions(SID, "embryo_1")] == [2]
    assert embryo.answers["reporter_signal"]["stable_for"] == 2
    assert orch._task_runner() is runner, "one runner for the run"
    assert runner.perceiver is orch.perceiver


async def test_a_reporters_reading_carries_what_perceptions_task_made_of_it(store, monkeypatch):
    orch, embryo = _run(
        store, role="test", reporter=_Reporter("WEAK", "MEDIUM"), monkeypatch=monkeypatch
    )

    await _volumes(orch, embryo, store, 2)

    first, second = store.get_investigations(SID, "embryo_1")
    # the answer is in the run's words; the task's own level is beside the findings
    assert (first["answer"], first["details"]["task_answer"]) == ("weak_signal", "weak")
    assert (second["answer"], second["details"]["task_answer"]) == ("lit_up", "medium")
    assert second["details"]["description"] == "prose"
    # the task's own debounce fired on the second reading over its threshold.
    # It is on the record, and the run did nothing about it: no rule was set.
    assert (first["details"]["fired"], second["details"]["fired"]) == (False, True)
    assert second["details"]["action"]["kind"] == "set_cadence"
    assert "armed" in second["details"]
    assert embryo.interval_seconds == 300.0
    assert second["trace"]["calls"] == 2 and second["trace"]["detector"] == "dopaminergic_signal"
    # the detector's second call is made on the main model, as it always was
    from gently.settings import settings

    assert orch._task_runner().models == {
        "dopaminergic.classifier": settings.models.main,
        "blank": settings.models.fast,
    }


async def test_a_question_changed_mid_run_is_the_question_asked(store, monkeypatch):
    model = _Scripted("yes", "no")
    orch, embryo = _run(store, model=model, monkeypatch=monkeypatch)
    _drop(orch, store, "stage")
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"])
    await _volumes(orch, embryo, store, 1)
    _drop(orch, store, "is_it_twitching")
    _watch(orch.experiment, store, "Is it still?", answers=["yes", "no"])

    await _volumes(orch, embryo, store, 1, start=2)

    assert "Is it still?" in json.dumps(model.requests[1]["messages"], default=str)
    assert [t.name for t in orch._task_runner().available() if t.custom] == ["is_it_still@embryo_1"]


def test_what_can_be_asked_is_what_perception_can_be_asked():
    from gently_perception import tasks

    assert set(questions.REGISTRY) == {
        {"dopaminergic": "reporter_signal"}.get(t.name, t.name) for t in tasks.available()
    }
    blank = questions.REGISTRY["blank"]
    assert blank.choices == ("valid", "blank") and not blank.custom and not blank.metered
    # an investigation on every volume is paid for from the run's budget
    assert questions.REGISTRY["blank_cause"].metered
    assert questions.task_of(questions.REGISTRY["reporter_signal"], "embryo_1") == "dopaminergic"
