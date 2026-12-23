"""The live tiles are told the latest answer to each standing question.

The tracker keeps it from the run's readings as they arrive, and rebuilds it
from the session's files when a session is opened, so a page that connects
mid-run shows what one open throughout shows. A reporter's word is an answer,
never the embryo's stage; a custom question's answer has no row in the
reasoning list, which pairs one reading with one frame.
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

import gently.organisms.celegans  # noqa: F401  (registers the worm's questions)
from gently.core.event_bus import EventType, get_event_bus
from gently.core.file_store import FileStore
from gently.harness import questions
from gently.ui.web.server import VisualizationServer
from gently.ui.web.timelapse_tracker import TimelapseStateTracker

pytest.importorskip("tifffile")

MOVED = "Has it moved?"


def _reading(question, answer, t, stable, **more):
    return {
        "embryo_id": "embryo_1",
        "timepoint": t,
        "question": question,
        "answer": answer,
        "by": "run",
        "stable_for": stable,
        **more,
    }


def test_a_late_reading_and_a_question_with_no_frame_leave_the_tile_as_it_is():
    t = TimelapseStateTracker()
    t.handle_event("ACQUISITION_STARTED", {"embryo_ids": ["embryo_1"], "interval_seconds": 60})
    staged = {"detector_name": "perception"}
    t.handle_event("DETECTOR_EVALUATED", _reading("stage", "comma", 2, 2, stage="comma", **staged))
    t.handle_event("DETECTOR_EVALUATED", _reading("blank", "no", 2, 2, custom=False, **staged))
    # Readings that came back after newer ones: for the record only.
    t.handle_event(
        "DETECTOR_EVALUATED",
        _reading("stage", "bean", 1, 1, stage="bean", late=True, **staged),
    )
    t.handle_event(
        "DETECTOR_EVALUATED", _reading("blank", "yes", 1, 1, custom=False, late=True, **staged)
    )

    embryo = t.to_dict()["embryos"]["embryo_1"]
    assert embryo["answers"] == {
        "stage": {"answer": "comma", "timepoint": 2, "stable_for": 2},
        "blank": {"answer": "no", "timepoint": 2, "stable_for": 2},
    }
    assert embryo["current_stage"] == "comma"
    # A built-in question that is not the stage, whose event carries no
    # detector's word, is a line of the tile and never a cell of its stage bar.
    assert {r["question"] for r in t.detection_reasoning["embryo_1"]} == {"stage"}


def test_each_reading_is_the_questions_latest_answer():
    t = TimelapseStateTracker()
    t.handle_event("ACQUISITION_STARTED", {"embryo_ids": ["embryo_1"], "interval_seconds": 60})
    t.handle_event(
        "DETECTOR_EVALUATED",
        _reading("stage", "comma", 1, 1, stage="comma", detector_name="perception"),
    )
    lit = {"stage": "lit_up", "detector_name": "dopaminergic_signal", "custom": False}
    t.handle_event("DETECTOR_EVALUATED", _reading("reporter_signal", "lit_up", 1, 1, **lit))
    t.handle_event("DETECTOR_EVALUATED", _reading("reporter_signal", "lit_up", 2, 2, **lit))
    t.handle_event(
        "DETECTOR_EVALUATED",
        _reading("has_it_moved", "no", 2, 1, custom=True, detector_name="ask_perception"),
    )
    # The empty-field skip carries no answer, and a question put once is not the run's.
    t.handle_event(
        "DETECTOR_EVALUATED",
        {
            "embryo_id": "embryo_1",
            "timepoint": 3,
            "question": "stage",
            "by": "run",
            "skipped": True,
        },
    )
    t.handle_event("DETECTOR_EVALUATED", {**_reading("ask", "It drifted.", 3, None), "by": "agent"})

    embryo = t.to_dict()["embryos"]["embryo_1"]
    assert embryo["answers"] == {
        "stage": {"answer": "comma", "timepoint": 1, "stable_for": 1},
        "reporter_signal": {"answer": "lit_up", "timepoint": 2, "stable_for": 2},
        "has_it_moved": {"answer": "no", "timepoint": 2, "stable_for": 1},
    }
    # The reporter's word never became the embryo's stage.
    assert embryo["current_stage"] == "comma"
    rows = [(r["question"], r["timepoint"]) for r in t.detection_reasoning["embryo_1"]]
    assert ("has_it_moved", 2) not in rows and ("ask", 3) not in rows
    assert ("reporter_signal", 2) in rows


def test_opening_a_session_rebuilds_the_answers_from_its_files(tmp_path):
    store = FileStore(root=tmp_path)
    store.create_session("aaaa0001")
    store.register_embryo("aaaa0001", "embryo_1", role="test")
    run = store.create_perception_run(session_id="aaaa0001", name="r", method="vlm")
    for tp, (stage, signal, moved) in enumerate(
        [("bean", "no_signal", "no"), ("comma", "lit_up", "no"), ("comma", "lit_up", None)], start=1
    ):
        store.put_volume("aaaa0001", "embryo_1", tp, np.full((2, 4, 4), tp, dtype=np.uint16))
        store.store_prediction(
            run_id=run, session_id="aaaa0001", embryo_id="embryo_1", timepoint=tp,
            predicted_stage=stage, confidence=0.9,
        )  # fmt: skip
        store.append_investigation(
            "aaaa0001",
            "embryo_1",
            questions.reading(
                "reporter_signal", answer=signal, timepoint=tp, by="run",
                trace={"detector": "dopaminergic_signal"},
            ),
        )  # fmt: skip
        store.append_investigation(
            "aaaa0001",
            "embryo_1",
            questions.reading(
                "has_it_moved", asked=MOVED, answer=moved, timepoint=tp, by="run",
                status="ok" if moved else "failed",
            ),
        )  # fmt: skip
    # Asked once by the agent: not the embryo's current state.
    store.append_investigation(
        "aaaa0001", "embryo_1", questions.reading("ask", answer="fine", timepoint=3, by="agent")
    )
    tracker = TimelapseStateTracker()
    fake = SimpleNamespace(gently_store=store, timelapse_tracker=tracker, store=None)

    VisualizationServer.rehydrate_session(fake, "aaaa0001")

    embryo = tracker.embryos["embryo_1"]
    assert embryo["answers"] == {
        "stage": {"answer": "comma", "timepoint": 3, "stable_for": 2},
        "reporter_signal": {"answer": "lit_up", "timepoint": 3, "stable_for": 2},
        # The reading that failed at t3 is nobody's latest answer.
        "has_it_moved": {"answer": "no", "timepoint": 2, "stable_for": 2},
    }
    assert embryo["current_stage"] == "comma"
    asked = {r["question"] for r in tracker.detection_reasoning["embryo_1"]}
    assert asked == {"stage", "reporter_signal"}


def test_a_session_from_before_readings_has_its_reporter_words_as_answers(tmp_path):
    store = FileStore(root=tmp_path)
    store.create_session("bbbb0002")
    store.register_embryo("bbbb0002", "embryo_1", role="test")
    run = store.create_perception_run(session_id="bbbb0002", name="r", method="vlm")
    for tp, word in enumerate(["no_signal", "lit_up"], start=1):
        store.put_volume("bbbb0002", "embryo_1", tp, np.full((2, 4, 4), tp, dtype=np.uint16))
        store.store_prediction(
            run_id=run, session_id="bbbb0002", embryo_id="embryo_1", timepoint=tp,
            predicted_stage=word, confidence=0.9,
        )  # fmt: skip
    tracker = TimelapseStateTracker()
    fake = SimpleNamespace(gently_store=store, timelapse_tracker=tracker, store=None)

    VisualizationServer.rehydrate_session(fake, "bbbb0002")

    embryo = tracker.embryos["embryo_1"]
    assert embryo["answers"] == {
        "reporter_signal": {"answer": "lit_up", "timepoint": 2, "stable_for": 1}
    }
    assert embryo["current_stage"] is None


async def test_a_question_put_once_tells_the_pages_it_was_answered(tmp_path, monkeypatch):
    from gently.app.tools import perception_tools

    store = FileStore(root=tmp_path)
    store.create_session("s1")
    store.register_embryo("s1", "embryo_1")
    agent = SimpleNamespace(store=store, session_id="s1", perceiver=None)
    result = SimpleNamespace(
        answer="It drifted.", confidence=0.5, reasoning="", evidence=[], details={}, looks=[],
        trace={},
    )  # fmt: skip

    async def investigate(*_a, **_k):
        return result, 4

    monkeypatch.setattr(perception_tools, "investigate", investigate)
    monkeypatch.setattr(perception_tools, "_investigator", lambda _holder: None)
    heard: list[dict] = []
    off = get_event_bus().subscribe(EventType.DETECTOR_EVALUATED, lambda e: heard.append(e.data))
    try:
        await perception_tools.investigate_embryo(agent, "embryo_1", "Where did it go?")
    finally:
        off()

    (event,) = heard
    assert event["by"] == "agent" and event["detector_name"] == "ask_perception"
    assert (event["session_id"], event["embryo_id"], event["timepoint"]) == ("s1", "embryo_1", 4)
    assert event["answer"] == "It drifted."
