"""The agent's socket, /ws/agent: what a page is told and what it can ask for.

Nothing covered this. The turn belonged to the connection that started it, so
a reload ended it without a word, Stop from a second tab did nothing, and a
wake turn could not be stopped at all. The panel said "Connected" with no
agent behind it, and a slash command's answer was a tick.

The model is a stand-in for the Anthropic client under the real
ConversationManager; the bridge, the route and the agent's wake-turn methods
are the real ones. The agent itself is a shim around them: building a
MicroscopyAgent needs a microscope client and a session.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gently.app import wake_router
from gently.app.agent import MicroscopyAgent
from gently.core.file_store import FileStore
from gently.harness.bridge import AgentBridge
from gently.harness.conversation import ConversationManager
from gently.harness.memory.file_store import FileContextStore
from gently.ui.web.routes import agent_ws


def _delta(**kw):
    return SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(**kw))


class Model:
    """The Anthropic client's `messages.stream`, saying one fixed thing. With
    `hold` cleared it stops half-way through the reply until it is set."""

    def __init__(self):
        self.messages = self
        self.hold = threading.Event()
        self.hold.set()
        self.asked: list = []

    def stream(self, **kw):
        self.asked.append(kw["messages"][-1]["content"])
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        yield _delta(type="thinking_delta", thinking="Considering the dish.")
        yield _delta(type="text_delta", text="Looking")
        self.hold.wait(20)
        yield _delta(type="text_delta", text=" done")

    def get_final_message(self):
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="Looking done")],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=11, output_tokens=7),
        )


class Agent:
    """As much of MicroscopyAgent as a turn touches."""

    run_wake_turn = MicroscopyAgent.run_wake_turn
    stop_wake_turn = MicroscopyAgent.stop_wake_turn
    _resolve_wake_choice = MicroscopyAgent._resolve_wake_choice

    def __init__(self, model):
        self.conversation = ConversationManager(model, "a-model", None)
        self.mode = "run"
        self.session_id = None
        self.store = None
        self.api_enabled = True
        # Already resolved, so connecting opens no session picker.
        self.experiment = SimpleNamespace(embryos={}, active_plan_item_id="resolved")
        self.memory = None
        self.on_message_callback = None
        self._wake_choice_factory = None
        self._wake_choice_discard = None
        self._wake_task = None
        self._wake_stopped_by = None
        self._turn_lock = asyncio.Lock()
        self.scripted: list | None = None  # chunks to yield instead of asking the model
        self.answers: list = []

    total_input_tokens = property(lambda self: self.conversation.total_input_tokens)
    total_output_tokens = property(lambda self: self.conversation.total_output_tokens)
    api_call_count = property(lambda self: self.conversation.api_call_count)

    async def handle_message_stream(self, message, autonomous=False):
        async with self._turn_lock:
            if self.scripted is not None:
                for chunk in self.scripted:
                    self.answers.append((yield chunk))
                return
            self.conversation.conversation_history.append({"role": "user", "content": message})
            async for chunk in self.conversation.call_claude_stream(
                [], [], lambda *a: "", lambda: None
            ):
                yield chunk


@pytest.fixture
def rig(tmp_path):
    model = Model()
    agent = Agent(model)
    bridge = AgentBridge(agent)
    bridge.init_wizard(FileContextStore(tmp_path / "agent"))
    app = FastAPI()
    app.include_router(agent_ws.create_router(SimpleNamespace(agent_bridge=bridge)))
    wakes: list = []

    @app.post("/wake")
    async def wake():
        wakes.append(
            asyncio.create_task(
                agent.run_wake_turn("note", trigger="embryo_1 hatched", interactive=True)
            )
        )
        return {}

    # One client for every socket: they share the app's event loop, as tabs do.
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield SimpleNamespace(client=client, model=model, agent=agent, bridge=bridge, root=tmp_path)
        model.hold.set()


def _recv(ws, timeout=10.0):
    box: list = []
    t = threading.Thread(target=lambda: box.append(ws.receive_json()), daemon=True)
    t.start()
    t.join(timeout)
    if not box:
        pytest.fail("the socket said nothing")
    return box[0]


def _until(ws, kind):
    """Everything up to and including the next message of this kind."""
    got = []
    while True:
        got.append(_recv(ws))
        if got[-1]["type"] == kind:
            return got


def _connect(rig, **kw):
    return rig.client.websocket_connect("/ws/agent", **kw)


def test_connecting_says_who_you_are_and_where_the_agent_is(rig):
    with _connect(rig) as ws:
        hello = _recv(ws)
        assert hello["type"] == "connected"
        assert hello["agent_enabled"] is True and hello["can_control"] is True
        assert any(c["name"] == "/status" for c in hello["commands"])
        state = _until(ws, "turn_state")
        assert state[0]["type"] == "control_status" and state[0]["you_have_control"]
        assert state[-1] == {"type": "turn_state", "busy": None, "text": "", "tools": []}


def test_a_message_reaches_the_model_and_the_reply_streams_back(rig):
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "chat", "text": "what is in the dish?"})
        turn = _until(ws, "stream_end")
        kinds = [m["type"] for m in turn]
        assert kinds == ["user_message", "stream_start", "thinking", "text", "text", "stream_end"]
        assert turn[2]["text"] == "Considering the dish."
        assert "".join(m["text"] for m in turn if m["type"] == "text") == "Looking done"
        assert turn[-1]["tokens"]["input_tokens"] == 11
        assert turn[-1]["tokens"]["output_tokens"] == 7
    assert rig.model.asked == ["what is in the dish?"]


def test_with_no_api_the_page_is_told_the_agent_is_off(rig):
    rig.agent.api_enabled = False
    with _connect(rig) as ws:
        assert _recv(ws)["agent_enabled"] is False


def test_stop_from_a_second_tab_stops_the_turn(rig):
    rig.model.hold.clear()
    with _connect(rig) as first, _connect(rig) as second:
        _until(first, "turn_state")
        _until(second, "turn_state")
        first.send_json({"type": "chat", "text": "go"})
        _until(first, "text")
        # The second tab does not hold the wheel, and need not take it.
        second.send_json({"type": "cancel"})
        assert _until(first, "stream_end")[-1]["stopped_by"]
        assert _until(second, "stream_end")[-1]["stopped_by"]
        # The turn let go of the conversation: the next one runs.
        rig.model.hold.set()
        first.send_json({"type": "chat", "text": "again"})
        end = _until(first, "stream_end")[-1]
        assert "stopped_by" not in end


def test_a_page_that_may_not_control_cannot_stop(rig):
    rig.model.hold.clear()
    with _connect(rig) as first:
        _until(first, "turn_state")
        first.send_json({"type": "chat", "text": "go"})
        _until(first, "text")
        # Another site's page in the rig's browser: watches, drives nothing.
        with _connect(rig, headers={"origin": "https://example.org"}) as other:
            assert _recv(other)["can_control"] is False
            _until(other, "turn_state")
            other.send_json({"type": "cancel"})
            assert _until(other, "notification")[-1]["title"].startswith("Viewing only")
        rig.model.hold.set()
        assert "stopped_by" not in _until(first, "stream_end")[-1]


def test_a_reload_mid_turn_rejoins_the_turn(rig):
    rig.model.hold.clear()
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "chat", "text": "go"})
        _until(ws, "text")
    # The page is gone. The turn is not: the page that comes back is told so.
    with _connect(rig) as back:
        before = _until(back, "turn_state")
        history = next(m for m in before if m["type"] == "history")
        assert [i["text"] for i in history["items"]] == ["go"]
        assert before[-1]["busy"] == "user" and before[-1]["text"] == "Looking"
        rig.model.hold.set()
        rest = _until(back, "stream_end")
        assert [m["text"] for m in rest if m["type"] == "text"] == [" done"]
    # And the reply was kept whole, not cut in two at the reload.
    with _connect(rig) as later:
        history = next(m for m in _until(later, "turn_state") if m["type"] == "history")
        assert [(i["role"], i["text"]) for i in history["items"]] == [
            ("user", "go"),
            ("agent", "Looking done"),
        ]


def test_a_wake_turn_can_be_stopped(rig):
    rig.model.hold.clear()
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        rig.client.post("/wake")
        woke = _until(ws, "text")
        assert woke[0] == {"type": "autonomous_start", "trigger": "embryo_1 hatched"}
        # A page that loads now is told an autonomous turn is running.
        with _connect(rig) as second:
            assert _until(second, "turn_state")[-1]["busy"] == "wake"
        ws.send_json({"type": "cancel"})
        end = _until(ws, "stream_end")[-1]
        assert end["stopped_by"] and "tokens" in end
        rig.model.hold.set()
        ws.send_json({"type": "chat", "text": "after"})
        assert "stopped_by" not in _until(ws, "stream_end")[-1]


def test_an_unanswered_wake_proposal_says_it_timed_out(rig, monkeypatch):
    monkeypatch.setattr(wake_router, "ASK_TIMEOUT_SEC", 0.2)
    rig.agent.scripted = [
        {
            "type": "choice_request",
            "choice_data": {
                "question": "Raise the 488 power for embryo_2?",
                "options": [{"id": "yes", "label": "Yes"}, {"id": "skip", "label": "Skip"}],
            },
        }
    ]
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        rig.client.post("/wake")
        asked = _until(ws, "choice_request")[-1]
        assert asked["origin"] == "wake"
        timed_out = _until(ws, "choice_timeout")[-1]
        assert timed_out["request_id"] == asked["request_id"]
        assert "Raise the 488 power for embryo_2?" in timed_out["text"]
        _until(ws, "stream_end")
    assert rig.agent.answers == ["skip"]
    # It stays in the transcript for whoever was not looking.
    with _connect(rig) as later:
        history = next(m for m in _until(later, "turn_state") if m["type"] == "history")
        assert history["items"][-1]["role"] == "system"
        assert "skipped" in history["items"][-1]["text"]


def test_a_question_asked_mid_turn_is_still_there_after_a_reload(rig):
    rig.agent.scripted = [
        {"type": "choice_request", "choice_data": {"question": "Which?", "options": []}},
        {"type": "text", "text": "ok"},
    ]
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "chat", "text": "go"})
        rid = _until(ws, "choice_request")[-1]["request_id"]
    with _connect(rig) as back:
        _until(back, "turn_state")
        again = _recv(back)
        assert again["type"] == "choice_request" and again["request_id"] == rid
        back.send_json({"type": "choice_response", "request_id": rid, "selected": "b"})
        _until(back, "stream_end")
    assert rig.agent.answers[0] == "b"


def test_a_slash_command_answers_with_its_content(rig):
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "command", "command": "/help"})
        got = _until(ws, "command_result")[-1]
        assert got["command"] == "/help" and "/status" in got["content"]["text"]
        ws.send_json({"type": "command", "command": "/tokens"})
        assert _until(ws, "command_result")[-1]["content"]["api_calls"] == 0
        ws.send_json({"type": "command", "command": "/nonsense"})
        assert "Unknown command" in _until(ws, "command_result")[-1]["error"]


def test_reset_context_asks_before_it_deletes(rig):
    learning = rig.root / "agent" / "learnings" / "one.yaml"
    learning.parent.mkdir(parents=True, exist_ok=True)
    learning.write_text("id: one\ncontent: embryos hatch at 800 min\n")
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "command", "command": "/reset-context"})
        ask = _until(ws, "choice_request")[-1]
        assert "cannot be undone" in ask["choice_data"]["question"]
        assert learning.exists()
        ws.send_json(
            {"type": "choice_response", "request_id": ask["request_id"], "selected": "keep"}
        )
        assert _until(ws, "command_result")[-1]["content"]["text"] == "Nothing was cleared."
        assert learning.exists()

        ws.send_json({"type": "command", "command": "/reset-context"})
        ask = _until(ws, "choice_request")[-1]
        ws.send_json(
            {"type": "choice_response", "request_id": ask["request_id"], "selected": "reset"}
        )
        assert "Context cleared" in _until(ws, "command_result")[-1]["content"]["text"]
        assert not learning.exists()


def test_make_video_reads_the_sessions_own_volumes(rig):
    pytest.importorskip("cv2")
    store = FileStore(root=rig.root / "data")
    store.create_session("s1", name="A run")
    store.register_embryo("s1", "embryo_1", nickname="A")
    for t in (1, 2, 3):
        vol = np.random.default_rng(t).integers(0, 4000, (4, 32, 32)).astype(np.uint16)
        store.put_volume("s1", "embryo_1", t, vol)
    rig.agent.store, rig.agent.session_id = store, "s1"
    with _connect(rig) as ws:
        _until(ws, "turn_state")
        ws.send_json({"type": "command", "command": "/make-video --fps 5"})
        got = _until(ws, "command_result")[-1]
        assert "embryo_1: 3 frames" in got["content"]["text"], got
    sd = store._session_dir("s1")
    assert sd is not None
    assert list((sd / "embryos" / "embryo_1").glob("timelapse.*"))
