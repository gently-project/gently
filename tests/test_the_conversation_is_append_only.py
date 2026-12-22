"""A conversation is sent the same system prompt and tool list on every turn.

The prompt cache is keyed on them, and the current models (Opus 5.6, Sonnet
5.6, Haiku 5.5) answer 400 when a thinking block is sent back after either was
edited. The system prompt used to be rebuilt each turn with the experiment's
state inside it, and the tool list cut down by mode. Now both are built once;
the mode and the state are appended to the conversation as ``system`` messages,
and a mode's tools are enforced when a call is run.
"""

from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from anthropic import BadRequestError

from gently.app.agent import MicroscopyAgent
from gently.hardware import load_hardware
from gently.harness import conversation as conv
from gently.harness.conversation import ConversationManager
from gently.harness.prompts.manager import MODE_HEADING, STATE_HEADING, PromptManager
from gently.harness.session.manager import SessionManager
from gently.harness.state import ExperimentState
from gently.harness.tools.registry import get_tool_registry
from gently.organisms import load_organism

load_organism("celegans")
load_hardware("dispim")


def _reply(*content, stop_reason="end_turn"):
    usage = SimpleNamespace(
        input_tokens=1, output_tokens=1, cache_creation_input_tokens=0, cache_read_input_tokens=0
    )
    return SimpleNamespace(
        content=list(content), stop_reason=stop_reason, usage=usage, model="claude-opus-5-6"
    )


def _text(text="ok"):
    return SimpleNamespace(type="text", text=text)


class _Claude:
    """messages.stream as the conversation uses it: records each request as it
    was sent, then plays the next scripted reply (or raises it)."""

    def __init__(self, *script):
        self.script = list(script) or [_reply(_text())]
        self.requests: list[dict] = []
        self.messages = self

    def stream(self, **kwargs):
        self.requests.append(copy.deepcopy(kwargs))
        nxt = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(nxt, Exception):
            raise nxt

        class _Stream:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def __iter__(self):
                return iter(())

            def get_final_message(self):
                return nxt

        return _Stream()


def _agent(claude):
    """The parts of the agent a streamed turn goes through, with the real
    prompt manager and conversation manager."""
    fake = SimpleNamespace(
        experiment=ExperimentState(),
        client=None,
        mode="run",
        api_enabled=True,
        system_prompt="",
        _tools=[],
        timelapse_orchestrator=None,
        timeline_manager=None,
        _auto_save=lambda: None,
        enter_plan_mode=lambda: None,
        exit_plan_mode=lambda: None,
    )
    fake.prompts = PromptManager(claude_client=claude, model="claude-opus-5-6")
    fake.conversation = ConversationManager(claude, "claude-opus-5-6", get_tool_registry())
    fake.conversation.tool_gate = lambda name: fake.prompts.tool_refusal(fake.mode, name)
    for name in (
        "_update_system_prompt",
        "_state_notes",
        "_get_tools",
        "_get_cached_system_prompt",
        "handle_message_stream",
    ):
        setattr(fake, name, getattr(MicroscopyAgent, name).__get__(fake))
    return fake


def _say(agent, message):
    async def run():
        return [chunk async for chunk in agent.handle_message_stream(message)]

    return asyncio.run(run())


def _notes(request):
    return [
        block["text"]
        for m in request["messages"]
        if m["role"] == "system"
        for block in m["content"]
    ]


# ── the request ─────────────────────────────────────────────────────────────


def test_system_and_tools_are_the_same_bytes_after_the_state_and_the_mode_change():
    claude = _Claude()
    agent = _agent(claude)

    _say(agent, "what do we have on the dish?")
    agent.experiment.add_embryo("embryo_1", position={"x": 1.0, "y": 2.0})
    agent.experiment.acquisition_status = "running"
    agent.mode = "plan"
    _say(agent, "and now?")
    agent.mode = "run"
    _say(agent, "back to the dish")

    first, second, third = claude.requests
    for later in (second, third):
        assert json.dumps(later["system"]) == json.dumps(first["system"])
        assert json.dumps(later["tools"]) == json.dumps(first["tools"])
    assert first["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert "embryo_1" not in json.dumps(first["system"]) + json.dumps(second["system"])
    assert len(first["tools"]) > 30, "every tool is sent, whatever the mode"

    # Nothing sent before is rewritten: each request extends the one before.
    assert second["messages"][: len(first["messages"])] == first["messages"]
    assert third["messages"][: len(second["messages"])] == second["messages"]

    # What changed is told in the conversation, after the user's message.
    assert second["messages"][-2] == {"role": "user", "content": "and now?"}
    mode, state = _notes(second)[-2:]
    assert mode.startswith(MODE_HEADING + "\nPlan mode") and "create_campaign" in mode
    assert state.startswith(STATE_HEADING) and "embryo_1" in state
    assert _notes(first)[0].startswith(MODE_HEADING + "\nRun mode")
    assert "No embryos loaded yet" in _notes(first)[1]
    assert _notes(third)[-1].startswith(MODE_HEADING + "\nRun mode")


def test_the_request_is_one_the_current_models_take():
    claude = _Claude()
    _say(_agent(claude), "hello")
    (req,) = claude.requests
    assert req["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert req["output_config"] == {"effort": "medium"}
    assert req["cache_control"] == {"type": "ephemeral"}
    assert req["extra_body"] == {"fallbacks": "default"}
    assert req["extra_headers"] == {"anthropic-beta": "server-side-fallback-2026-07-01"}
    for gone in ("temperature", "top_p", "top_k", "tool_choice"):
        assert gone not in req


def test_a_note_is_sent_again_only_when_it_changed():
    cm = ConversationManager(None, "m", None)
    cm.begin_turn("one", {"# Mode": "run", "# State": "a"})
    cm.conversation_history.append({"role": "assistant", "content": "ok"})
    cm.begin_turn("two", {"# Mode": "run", "# State": "a"})
    assert cm.conversation_history[-1] == {"role": "user", "content": "two"}
    cm.conversation_history.append({"role": "assistant", "content": "ok"})
    cm.begin_turn("three", {"# Mode": "run", "# State": "b"})
    assert cm.conversation_history[-1] == {
        "role": "system",
        "content": [{"type": "text", "text": "# State\nb"}],
    }


def test_a_turn_that_got_no_reply_does_not_leave_the_next_one_malformed():
    """A system message must be last or be followed by the assistant; a user
    message after it is a 400 on every later request."""
    cm = ConversationManager(None, "m", None)
    cm.begin_turn("one", {"# State": "a"})  # ...and the request failed
    cm.begin_turn("two", {"# State": "a"})
    assert [m["role"] for m in cm.conversation_history] == ["user", "user", "system"]


# ── a mode's tools ──────────────────────────────────────────────────────────


def test_a_tool_outside_the_mode_is_refused_when_called_and_never_run():
    agent = _agent(_Claude())
    ran = []

    async def execute(name, tool_input, ctx):
        ran.append(name)
        return "done"

    agent.conversation._tool_registry = SimpleNamespace(execute=execute)
    run = lambda name: asyncio.run(agent.conversation._execute_single_tool(name, {}))  # noqa: E731

    agent.mode = "plan"
    assert "does not run in plan mode" in run("acquire_volume")
    assert run("create_campaign") == "done"
    agent.mode = "run"
    assert run("acquire_volume") == "done"
    assert ran == ["create_campaign", "acquire_volume"]


# ── a 400 ───────────────────────────────────────────────────────────────────


def _bad_request(message):
    response = httpx.Response(400, request=httpx.Request("POST", "https://api.anthropic.com"))
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return BadRequestError(message, response=response, body=body)


EDITED = (
    "messages.5.content.0: Invalid `signature` in `thinking` block. "
    "The block is bound to a different conversation."
)


@pytest.mark.parametrize(
    "message",
    [
        EDITED,
        "tools.3.custom.input_schema: JSON schema is invalid",
        'tool_choice: type "tool" and "any" are not supported for this model.',
        "role 'system' is not supported on this model",
    ],
)
def test_a_400_about_the_request_is_raised_and_no_other_model_is_tried(message):
    """Raised, it is logged and shown in the chat by the bridge that runs the turn."""
    claude = _Claude(_bad_request(message))
    with pytest.raises(BadRequestError) as raised:
        _say(_agent(claude), "hello")
    assert message in str(raised.value)
    assert [r["model"] for r in claude.requests] == ["claude-opus-5-6"]


def test_only_the_data_retention_400_moves_the_request_to_the_fallback_model(caplog):
    claude = _Claude(
        _bad_request(
            "In order to access this model, your organization or workspace must have "
            "data retention enabled."
        ),
        _reply(_text("hello")),
    )
    with caplog.at_level("WARNING"):
        _say(_agent(claude), "hello")
    assert [r["model"] for r in claude.requests] == ["claude-opus-5-6", "claude-opus-5-5"]
    assert "data retention" in caplog.text


def test_no_fallback_model_means_no_fallback_of_either_kind(monkeypatch):
    models = SimpleNamespace(refusal_fallback="")
    monkeypatch.setattr(conv, "settings", SimpleNamespace(models=models))
    claude = _Claude(_bad_request("... must have data retention enabled."))
    with pytest.raises(BadRequestError):
        _say(_agent(claude), "hello")
    (req,) = claude.requests
    assert "extra_body" not in req and "extra_headers" not in req


# ── a declined turn ─────────────────────────────────────────────────────────


def test_a_declined_turn_is_said_and_kept_so_the_next_turn_is_well_formed():
    claude = _Claude(_reply(stop_reason="refusal"), _reply(_text("fine")))
    agent = _agent(claude)
    chunks = _say(agent, "one")
    assert chunks == [{"type": "text", "text": conv.DECLINED}]
    _say(agent, "two")
    roles = [m["role"] for m in claude.requests[-1]["messages"]]
    assert roles == ["user", "system", "assistant", "user"]


def test_after_the_api_switched_models_the_first_models_thinking_and_calls_are_dropped():
    def block(kind):
        return SimpleNamespace(type=kind)

    content = [block(k) for k in ("thinking", "text", "tool_use", "fallback", "thinking", "text")]
    kept = conv.after_a_model_switch(content)
    assert [b.type for b in kept] == ["text", "fallback", "thinking", "text"]
    plain = [block("thinking"), block("tool_use")]
    assert conv.after_a_model_switch(plain) == plain


# ── a conversation loaded from disk ─────────────────────────────────────────


def test_a_loaded_conversation_carries_no_thinking_block():
    """It may be sent under another system prompt than the one it was written
    under (a new version of gently), and then every thinking block in it is a 400."""
    saved: list[dict] = [
        {"role": "user", "content": "hi"},
        {"role": "system", "content": [{"type": "text", "text": "# State\na"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "", "signature": "sig"},
                {"type": "redacted_thinking", "data": "x"},
                {"type": "text", "text": "hello"},
            ],
        },
    ]
    loaded = SessionManager.sanitize_loaded_messages(saved)
    assert loaded[:2] == saved[:2]
    assert loaded[2]["content"] == [{"type": "text", "text": "hello"}]


def test_a_saved_streamed_reply_loads_without_the_sdks_own_field() -> None:
    """Conversations saved before this carried `parsed_output: null` on every
    streamed text block, and resuming one was answered with a 400."""
    from gently.harness.session.manager import SessionManager

    saved: list[dict] = [
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "hi", "citations": None, "parsed_output": None}],
        },
    ]
    loaded = SessionManager.sanitize_loaded_messages(saved)
    assert "parsed_output" not in loaded[1]["content"][0]
    assert loaded[1]["content"][0]["text"] == "hi"
