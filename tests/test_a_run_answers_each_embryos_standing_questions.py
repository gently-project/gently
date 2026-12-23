"""A run answers each embryo's standing questions, and acts on the answers.

Each embryo carries standing questions: its role's, and its own. On every
volume the run gets a reading for each one that is due, records it (a stage in
predictions.jsonl, anything else in investigations.jsonl), emits it, and runs
the rules on it. A reporter's answer is an answer, never a pretend stage.

The store is real and on a temp dir. The models are scripted: the stage
classifier and the reporter detector as objects that return what a test tells
them to, a custom question through perception's real investigator with a
scripted Anthropic client.
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest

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
    """Stands in for the stage classifier: says the stages it was given."""

    def __init__(self, *stages):
        self.stages = list(stages)

    async def __call__(self, **_):
        stage = self.stages.pop(0)
        if stage == "raise":
            raise RuntimeError("the model did not answer")
        return SimpleNamespace(stage=stage, reasoning="seen", raw_response="{}")

    def get_session(self, _embryo_id):
        return None


class _Reporter:
    """Stands in for the reporter detector: says the levels it was given."""

    def __init__(self, *levels):
        self.levels = list(levels)

    async def run(self, _volume, _context):
        level = self.levels.pop(0)
        return SimpleNamespace(
            findings={"intensity_level": level, "structure_quality": "GOOD", "has_hatched": False},
            reasoning=f"puncta are {level}",
            raw_response={"description": "prose"},
            timestamp=datetime.now(),
            elapsed_ms=12.0,
            error=None,
            confidence=0.7,
        )


class _Scripted:
    """Stands in for AsyncAnthropic: answers each request with the next word."""

    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **request):
        self.requests.append(request)
        body = {
            "answer": self.answers.pop(0),
            "confidence": 0.8,
            "reasoning": "r",
            "evidence": ["e"],
        }
        usage = SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=json.dumps(body))],
            stop_reason="end_turn",
            usage=usage,
        )


@pytest.fixture
def store(tmp_path):
    fs = FileStore(root=tmp_path)
    fs.create_session(SID)
    return fs


def _run(store, *, role="lineaging", stager=None, reporter=None, model=None, monkeypatch=None):
    """An orchestrator holding one embryo, as it is mid-run, with scripted models."""
    experiment = ExperimentState()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0}, role=role)
    store.register_embryo(SID, "embryo_1", role=role)
    orch = TimelapseOrchestrator(
        MagicMock(),
        experiment,
        perceiver=stager or _Stager(),
        store=store,
        session_id=SID,
        claude_client=SimpleNamespace(api_key="k"),
    )
    orch._perception_run_id = store.create_perception_run(SID, "test", "scripted")
    embryo = experiment.embryos["embryo_1"]
    embryo.interval_seconds = 300.0
    embryo.stop_condition = StopCondition.manual()
    orch._embryo_states["embryo_1"] = embryo
    if reporter is not None:
        monkeypatch.setattr("gently_perception.detectors.get_detector", lambda *_a, **_k: reporter)
    if model is not None:
        monkeypatch.setattr("anthropic.AsyncAnthropic", lambda **_: model)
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
    orch, embryo = _run(store, role="unassigned", model=model, monkeypatch=monkeypatch)
    _watch(orch.experiment, store, "Is it twitching?", answers=["yes", "no"], every=3)

    await _volumes(orch, embryo, store, 7)

    assert [r["timepoint"] for r in store.get_investigations(SID, "embryo_1")] == [3, 6]
    assert len(model.requests) == 2


async def test_a_question_that_could_not_be_answered_is_recorded_as_failed(store, monkeypatch):
    orch, embryo = _run(store, role="unassigned", model=_Scripted(), monkeypatch=monkeypatch)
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
    assert "test_onset_speedup" in orch._applied_rules["embryo_1"]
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
    assert profile_of({"role": "gone"}).questions == ()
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
    orch, embryo = _run(store, role="test", model=_Scripted("yes"), monkeypatch=monkeypatch)
    monkeypatch.setattr(
        "gently_perception.detectors.get_detector", lambda *_a, **_k: _Reporter("STRONG")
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
