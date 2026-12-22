"""The agent is told what was done on the instrument since its last turn.

"The agent must know what was clicked." The operator works the routes the
Devices tab calls; the agent's next request to the model has to carry what
they did, attributed, as a state note after the newest user turn (an appended
``system`` message): the system block is cached and must not change with
every click.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import gently.ui.web.auth as auth
from gently.app.agent import MicroscopyAgent
from gently.core import EventType
from gently.core.file_store import FileStore
from gently.core.shared_view import HEADING
from gently.hardware import load_hardware
from gently.organisms import load_organism
from gently.ui.web.routes.data import create_router


class _Model:
    """messages.stream as the conversation uses it: keeps each request, answers "ok"."""

    def __init__(self):
        self.requests: list[dict] = []
        self.messages = self

    def stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        reply = SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text="ok")],
            usage=SimpleNamespace(
                input_tokens=1,
                output_tokens=1,
                cache_creation_input_tokens=0,
                cache_read_input_tokens=0,
            ),
            model="claude-opus-5-6",
        )

        class _Stream:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(())

            def get_final_message(self):
                return reply

        return _Stream()


async def _say(agent, message: str) -> None:
    async for _ in agent.handle_message_stream(message):
        pass


@pytest.fixture
def rig(tmp_path):
    load_organism("celegans")
    load_hardware("dispim")
    agent = MicroscopyAgent(api_key="test", storage_path=tmp_path, store=FileStore(root=tmp_path))
    model = _Model()
    agent.conversation.claude = agent.prompts.claude = model
    for n in (1, 2, 3):
        agent.experiment.add_embryo(f"embryo_{n}", position={"x": 1000.0 * n, "y": 500.0})
    agent.experiment.embryos["embryo_1"].laser_power_488_pct = 2.0
    agent.client = MagicMock()
    agent.client.move_to_position = AsyncMock(return_value={"success": True})
    agent.client.get_stage_position = AsyncMock(return_value=(3000.0, 500.0))
    agent.client.get_stage_envelope = AsyncMock(return_value=None)
    agent._activity.take()  # the setup above is not the operator's doing
    server = MagicMock()
    server.agent_bridge.agent = agent
    app = FastAPI()
    app.include_router(create_router(server))
    app.dependency_overrides[auth.require_control] = lambda: True
    yield SimpleNamespace(agent=agent, model=model, http=TestClient(app))
    agent._activity.close()
    agent.stop_event_capture()


def _digest(request: dict) -> str:
    """The instrument-activity note of the turn this request opens, or ""."""
    messages = request["messages"]
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    for m in messages[last_user:]:
        if m["role"] == "system":
            for block in m["content"]:
                if block["text"].startswith(HEADING):
                    return block["text"]
    return ""


async def test_the_next_turn_says_what_the_operator_did(rig):
    http, agent = rig.http, rig.agent
    assert http.post("/api/devices/stage/move", json={"x": 3000.0, "y": 500.0}).status_code == 200
    r = http.post(
        "/api/embryos/params",
        json={"embryo_ids": ["embryo_1"], "changes": {"laser_power_488_pct": 5}},
    )
    assert r.status_code == 200, r.text
    # The run goes on meanwhile: one round, three embryos.
    for n in (1, 2, 3):
        agent._event_bus.publish(
            EventType.VOLUME_ACQUIRED, {"embryo_id": f"embryo_{n}", "timepoint": 12}
        )

    await _say(agent, "what did I just do?")

    request = rig.model.requests[-1]
    said = _digest(request)
    assert "- operator moved the stage to embryo_3" in said
    assert "- operator set 488 power 2% -> 5% on embryo_1" in said
    assert "- run acquired t0012 on 3 embryos" in said
    # The user's own words are theirs alone.
    assert {"role": "user", "content": "what did I just do?"} in request["messages"]
    # Never in the cached block.
    system = "".join(block["text"] for block in request["system"])
    assert "Instrument activity" not in system
    assert "moved the stage" not in system


async def test_a_turn_with_nothing_done_is_the_users_words_alone(rig):
    rig.http.post("/api/devices/stage/move", json={"x": 1.0, "y": 2.0})
    await _say(rig.agent, "first")
    await _say(rig.agent, "second")
    first, second = rig.model.requests
    assert "operator moved the stage to (1, 2) µm" in _digest(first)
    assert _digest(second) == ""


async def test_ten_nudges_are_one_line_and_the_digest_is_bounded(rig):
    for _ in range(10):
        assert rig.http.post("/api/devices/stage/jog", json={"dx": 5}).status_code == 200
    for n in range(40):
        rig.agent.experiment.set_params("embryo_2", {"num_slices": 10 + n}, by="operator")
        rig.agent.experiment.set_params("embryo_2", {"exposure_ms": 1.0 + n}, by=f"rule_{n}")
    said = rig.agent._activity.take()
    assert said.count("jogged the stage") <= 1
    assert "num_slices 48 -> 49 on embryo_2 (×40, the last is shown)" in said
    assert len(said.splitlines()) <= rig.agent._activity.MAX_LINES + 4
    assert "earlier lines dropped" in said


async def test_the_agents_own_tool_is_on_the_ledger_but_not_in_its_digest(rig):
    seen = []
    unsub = rig.agent._event_bus.subscribe(EventType.INSTRUMENT_ACTION, seen.append)
    try:
        await rig.agent.conversation._execute_single_tool(
            "modify_parameters",
            {"embryo_id": "embryo_2", "changes": {"num_slices": 30}, "reason": "less light"},
        )
    finally:
        unsub()
    assert rig.agent.experiment.embryos["embryo_2"].num_slices == 30
    said = [(e.data["by"], e.data["phase"], e.data["surface"]) for e in seen]
    assert said[0] == ("agent", "start", "params")
    assert said[-1] == ("agent", "done", "params")
    assert any("num_slices 50 -> 30 on embryo_2" in e.data["text"] for e in seen)
    assert rig.agent._activity.take() == ""
    assert rig.http.get("/api/shared-view").json()["surfaces"]["params"]["by"] == "agent"
