"""The agent can put a question about an embryo's images to perception.

The run reads each volume for the stage and nothing else. `ask_perception`
hands the embryo's stored volumes to perception's investigator and returns its
answer with the evidence; what was asked, looked at and spent is kept beside
the embryo. The model here is scripted; the store, the volumes and
perception's own analysis tools are real.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest

from gently.app.tools import perception_tools
from gently.app.tools.perception_tools import ask_perception
from gently.core.file_store import FileStore
from gently.harness.state import ExperimentState


def _volume(cx: float | None, seed: int = 0) -> np.ndarray:
    """Camera noise, with an embryo-sized ellipsoid at cx px unless cx is None."""
    vol = np.random.default_rng(seed).normal(100, 3, (20, 128, 256))
    if cx is not None:
        z, y, x = np.mgrid[:20, :128, :256]
        vol[((x - cx) / 38) ** 2 + ((y - 64) / 23) ** 2 + ((z - 10) / 8) ** 2 < 1] += 60
    return np.clip(vol, 0, 65535).astype(np.uint16)


class _Scripted:
    """Stands in for AsyncAnthropic: replays turns, keeps the requests."""

    def __init__(self, *turns):
        self.turns, self.requests = list(turns), []
        self.messages = SimpleNamespace(create=self._create)

    async def _create(self, **request):
        self.requests.append({**request, "messages": list(request["messages"])})
        blocks, stop = self.turns.pop(0)
        usage = SimpleNamespace(
            input_tokens=1000,
            output_tokens=100,
            cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
        )
        return SimpleNamespace(content=blocks, stop_reason=stop, usage=usage)


def _look(name: str, **args):
    block = SimpleNamespace(type="tool_use", id="tu_1", name=name, input={"why": "to see", **args})
    return [block], "tool_use"


def _answer(text: str, **extra):
    body = {"answer": text, "confidence": 0.8, "reasoning": "r", "evidence": ["e"], **extra}
    return [SimpleNamespace(type="text", text=json.dumps(body))], "end_turn"


@pytest.fixture
def agent(tmp_path):
    store = FileStore(root=tmp_path)
    store.create_session("s1")
    experiment = ExperimentState()
    experiment.add_embryo("embryo_1", {"x": 0.0, "y": 0.0})
    # The embryo walks out of the field: centred, then at the edge, then gone.
    for t, cx in enumerate([128, 128, 200, 250, None], start=1):
        store.put_volume("s1", "embryo_1", t, _volume(cx, seed=t))
    return SimpleNamespace(
        store=store,
        session_id="s1",
        experiment=experiment,
        api_enabled=True,
        perceiver=None,
        claude=SimpleNamespace(api_key="k"),
    )


async def test_a_question_is_answered_from_the_stored_volumes(agent, monkeypatch):
    client = _Scripted(_look("track"), _answer("It drifted out to the right."))
    monkeypatch.setattr("anthropic.AsyncAnthropic", lambda **_: client)

    said = await ask_perception(
        embryo_id="embryo_1", question="Where did it go?", context={"agent": agent}
    )

    assert said.startswith("It drifted out to the right.")
    assert "Looked at: track" in said
    # perception's own tracker ran on the volumes: the model was shown positions
    # across the timepoints, with the newest (empty) one as the frame asked about.
    shown = json.dumps(client.requests[1]["messages"][-1]["content"], default=str)
    assert "T5" in shown and "T2" in shown
    (record,) = [
        json.loads(line)
        for line in (agent.store._embryo_dir("s1", "embryo_1") / "investigations.jsonl")
        .read_text()
        .splitlines()
    ]
    assert record["timepoint"] == 5 and record["asked"] == "Where did it go?"
    assert record["looks"][0]["tool"] == "track" and record["answer"].startswith("It drifted")


async def test_a_blank_frame_gets_a_cause_and_what_follows(agent, monkeypatch):
    client = _Scripted(_answer("drifted_out", direction="right"))
    monkeypatch.setattr("anthropic.AsyncAnthropic", lambda **_: client)

    said = await ask_perception(embryo_id="embryo_1", why_blank=True, context={"agent": agent})

    assert said.splitlines()[0] == "drifted_out"
    assert "What follows:" in said


async def test_it_says_what_is_missing(agent, monkeypatch):
    monkeypatch.setattr(perception_tools, "_investigator", lambda agent: None)
    context = {"agent": agent}
    assert "question" in await ask_perception(embryo_id="embryo_1", context=context)
    said = await ask_perception(embryo_id="embryo_9", question="?", context=context)
    assert "no volumes are stored for embryo_9" in said
    said = await ask_perception(embryo_id="embryo_1", question="?", timepoint=40, context=context)
    assert "t1 to t5" in said
    agent.api_enabled = False
    assert "without it" in await ask_perception(embryo_id="embryo_1", question="?", context=context)
