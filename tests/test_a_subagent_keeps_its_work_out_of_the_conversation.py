"""A subagent does its looking in a conversation of its own.

The runner is driven here by a scripted client: each ``messages.create`` call
pops the next canned response, so the tests say exactly what the model "did".
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

import gently.app.tools  # noqa: F401  (registers the real tools)
from gently.harness.conversation import ConversationManager
from gently.harness.subagents import LOOK, ROLES, Role, run_subagent
from gently.harness.tools.registry import ToolRegistry, get_tool_registry


def text(s):
    return SimpleNamespace(type="text", text=s)


def tool_use(name, input=None, id="tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=input or {}, id=id)


def response(*blocks, tokens=10):
    stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    usage = SimpleNamespace(
        input_tokens=tokens,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    return SimpleNamespace(content=list(blocks), stop_reason=stop, usage=usage)


class ScriptedClient:
    """``client.messages.create`` answers from a list; the last answer repeats."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kwargs):
        # the caller goes on appending to its list; keep it as it was sent
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def make_registry():
    """A read tool, a stage tool, and a record of which of them ran."""
    registry, ran = ToolRegistry(), []

    @registry.register(name="read_thing", description="reads", mutates=False)
    async def read_thing(context: dict | None = None) -> str:
        ran.append("read_thing")
        return "what the subagent saw"

    @registry.register(name="move_stage", description="moves", requires_microscope=True)
    async def move_stage(context: dict | None = None) -> str:
        ran.append("move_stage")
        return "moved"

    return registry, ran


def role(**over):
    return Role(**{"name": "t", "when": "", "system": "s", "tools": ("read_thing",), **over})


async def run(role_, client, registry, **kw):
    return await run_subagent(
        role_, "the task", client=client, registry=registry, context={"client": object()}, **kw
    )


async def test_a_tool_outside_the_allow_list_is_refused_when_called():
    registry, ran = make_registry()
    client = ScriptedClient(response(tool_use("move_stage")), response(text("done")))

    result = await run(role(), client, registry)

    assert ran == []
    refusal = client.requests[1]["messages"][-1]["content"][0]
    assert refusal["is_error"] and "not available" in refusal["content"]
    assert [t["name"] for t in client.requests[0]["tools"]] == ["read_thing"]
    assert result.trace["tools"][0]["refused"]


async def test_a_role_that_does_not_act_cannot_run_a_tool_that_does_though_it_lists_it():
    registry, ran = make_registry()
    client = ScriptedClient(response(tool_use("move_stage")), response(text("done")))

    await run(role(tools=("read_thing", "move_stage")), client, registry)
    assert ran == []

    await run(
        role(tools=("move_stage",), acts=True),
        client := ScriptedClient(response(tool_use("move_stage")), response(text("done"))),
        registry,
    )
    assert ran == ["move_stage"]
    assert len(client.requests) == 2


def test_the_look_and_watch_roles_can_only_read():
    """Fails when a tool that changes anything joins a read-only role."""
    registry = get_tool_registry()
    for r in ROLES.values():
        assert not r.acts
        for name in r.tools:
            td = registry.get(name)
            assert td is not None, f"{r.name}: {name} is not a registered tool"
            assert not td.mutates, f"{r.name}: {name} is not declared a reader"
            assert not td.requires_microscope, f"{r.name}: {name} needs the microscope"


def test_a_tool_is_taken_to_act_unless_it_says_it_only_reads():
    """The flag fails closed, and the tools known to write under a reader's
    name are not among the readers."""
    registry, _ = make_registry()

    @registry.register(name="new_tool", description="says nothing of itself")
    async def new_tool(context: dict | None = None) -> str:
        return ""

    assert registry.get("new_tool").mutates
    readers = {td.name for td in get_tool_registry().list_all() if not td.mutates}
    assert {"read_projections", "get_timelapse_status", "recall_learnings"} <= readers
    # files a reading under the project; fires the lasers; starts a subagent
    assert not readers & {"read_project", "get_focus_score", "delegate"}
    assert not any(get_tool_registry().get(n).requires_microscope for n in readers)


async def test_the_open_role_is_the_agents_words_and_only_the_readers():
    """The agent writes what the subagent is; what it may touch is not the
    agent's to write."""
    from gently.harness.subagents import open_role

    registry, ran = make_registry()
    made = open_role("You compare two sessions.", registry)
    assert made.system.endswith("You compare two sessions.")
    assert made.tools == ("read_thing",) and not made.acts

    client = ScriptedClient(response(tool_use("move_stage")), response(text("done")))
    await run(made, client, registry)
    assert ran == []


async def test_the_turn_budget_ends_the_loop_with_an_answer():
    registry, ran = make_registry()
    client = ScriptedClient(response(tool_use("read_thing")))  # never stops asking

    result = await run(role(max_turns=3), client, registry)

    assert len(client.requests) == 3
    assert ran == ["read_thing", "read_thing"]
    assert "tool_choice" not in client.requests[1]
    assert client.requests[2]["tool_choice"] == {"type": "none"}
    assert "budget" in client.requests[2]["messages"][-1]["content"][-1]["text"]
    assert result.status == "budget"


async def test_the_token_budget_ends_the_loop():
    registry, ran = make_registry()
    client = ScriptedClient(response(tool_use("read_thing"), tokens=5000))

    result = await run(role(max_turns=50, max_tokens=4000), client, registry)

    assert len(client.requests) == 2
    assert client.requests[1]["tool_choice"] == {"type": "none"}
    assert result.status == "budget"


async def test_cancelling_the_turn_stops_the_subagent_and_keeps_its_transcript(tmp_path):
    registry = ToolRegistry()
    reached = asyncio.Event()

    @registry.register(name="read_thing", description="reads", mutates=False)
    async def read_thing(context: dict | None = None) -> str:
        reached.set()
        await asyncio.Event().wait()  # until cancelled
        return ""

    client = ScriptedClient(response(tool_use("read_thing")))
    task = asyncio.create_task(run(role(), client, registry, transcript_dir=tmp_path))
    await reached.wait()
    task.cancel()  # what the chat's Stop does to the turn that is awaiting this
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(client.requests) == 1
    (saved,) = tmp_path.glob("*.json")
    assert json.loads(saved.read_text())["trace"]["status"] == "cancelled"


async def test_the_transcript_holds_the_whole_run_without_the_image_bytes(tmp_path):
    registry = ToolRegistry()

    @registry.register(name="read_thing", description="reads", mutates=False)
    def read_thing(context: dict | None = None):
        return [
            {"type": "text", "text": "e01 t3"},
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": "A" * 9000},
            },
        ]

    events = []
    client = ScriptedClient(response(tool_use("read_thing", id="tu_sub")), response(text("fine")))

    result = await run(
        role(), client, registry, transcript_dir=tmp_path, emit=events.append, parent_id="tu_main"
    )

    saved = json.loads(open(result.trace["transcript"]).read())
    assert saved["task"] == "the task" and saved["final_text"] == "fine"
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant", "user", "assistant"]
    assert "A" * 100 not in json.dumps(saved)
    assert "9000 base64 characters" in json.dumps(saved)
    # the model was sent the image itself
    assert (
        client.requests[1]["messages"][2]["content"][0]["content"][1]["source"]["data"]
        == "A" * 9000
    )
    assert [(e["type"], e["tool_id"], e["parent_id"]) for e in events] == [
        ("tool_start", "tu_sub", "tu_main"),
        ("tool_call", "tu_sub", "tu_main"),
    ]
    assert result.trace["usage"]["input_tokens"] == 20


async def test_only_the_final_text_enters_the_main_conversation(tmp_path):
    """The main agent delegates; the subagent reads; the main history holds the
    delegate call and its answer, and nothing the subagent did."""
    client = ScriptedClient(
        response(tool_use("get_current_time", id="tu_sub")),  # the subagent's turn
        response(text("e01 is developing normally.")),  # the subagent's answer
    )
    events = []
    agent = SimpleNamespace(
        claude=client,
        session_id="s1",
        store=SimpleNamespace(_session_dir=lambda sid: tmp_path),
        on_message_callback=events.append,
    )
    conversation = ConversationManager(client, "main-model", get_tool_registry())
    conversation._tool_context = {"agent": agent}

    # What the main conversation gets back as the delegate call's result.
    answer = await conversation._execute_single_tool(
        "delegate", {"role": "look", "task": "look at e01"}, tool_use_id="tu_main"
    )

    first_line, rest = answer.split("\n", 1)
    assert first_line.startswith("[look subagent · done · 1 tool calls")
    assert rest == "e01 is developing normally."
    assert "get_current_time" not in answer
    # the subagent ran on its own prompt and tools, and its events name their parent
    assert client.requests[0]["system"] == LOOK.system
    assert [e["parent_id"] for e in events] == ["tu_main", "tu_main"]
    assert len(list((tmp_path / "subagents").glob("*_look_*.json"))) == 1


def wake_router(client, triage=True):
    from gently.app.wake_router import WakeRouter

    woken = []

    async def run_wake_turn(note, trigger=None, interactive=False):
        woken.append(note)

    agent = SimpleNamespace(
        claude=client,
        conversation=SimpleNamespace(_tool_context={}),
        run_wake_turn=run_wake_turn,
        experiment=None,
        perceiver=None,
    )
    router = WakeRouter(agent, SimpleNamespace(subscribe=lambda et, fn: lambda: None))
    router.mode, router.triage = "auto", triage
    router._last_wake = -1e9  # outside the throttle window
    return router, woken


async def test_a_wake_the_watch_finds_nothing_in_never_reaches_the_main_agent():
    from gently.core.event_bus import EventType

    client = ScriptedClient(response(text("NOTHING")))
    router, woken = wake_router(client)
    router._pending = [(EventType.DETECTOR_EVALUATED, {"embryo_id": "e01", "stage": "comma"})]

    await router._flush()

    assert woken == []
    assert "e01: stage -> comma" in client.requests[0]["messages"][0]["content"]
    assert "do it now" not in client.requests[0]["messages"][0]["content"]


async def test_a_wake_the_watch_has_a_proposal_for_reaches_the_main_agent_with_it():
    from gently.core.event_bus import EventType

    client = ScriptedClient(response(text("e01 reached comma early; shorten its interval.")))
    router, woken = wake_router(client)
    router._pending = [(EventType.DETECTOR_EVALUATED, {"embryo_id": "e01", "stage": "comma"})]

    await router._flush()

    (note,) = woken
    assert "shorten its interval" in note and "do it now" in note


async def test_a_critical_wake_is_not_put_to_the_watch():
    from gently.core.event_bus import EventType

    client = ScriptedClient(response(text("NOTHING")))
    router, woken = wake_router(client)
    router._pending = [(EventType.HATCHING_DETECTED, {"embryo_id": "e01"})]

    await router._flush()

    assert len(woken) == 1 and client.requests == []


def test_no_role_runs_on_the_fast_tier() -> None:
    """A subagent's answer is acted on without being re-read against the
    material, so it is not the place to save on the model."""
    from gently.harness.subagents import ROLES

    assert all(role.tier != "fast" for role in ROLES.values()), {
        name: role.tier for name, role in ROLES.items()
    }
