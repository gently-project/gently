"""Subagents: a fresh, bounded conversation that does one job for the main agent.

The main conversation lasts as long as a session at the microscope, and
everything a turn looks at stays in it. A subagent is a second conversation
with a short system prompt and a few tools. The main agent hands it one task;
the images it views and the records it reads stay in its own messages, and only
its final text goes back.

A role is the whole definition: prompt, allow-list of tool names, model tier,
budgets. ``run_subagent`` runs the loop against the same tool registry and tool
context as the main agent, so a subagent reads the same session. It refuses any
tool outside the allow-list when the model calls it, not only by leaving it out
of the list it sends.

What it leaves behind: ``tool_start`` / ``tool_call`` events in the shape the
main loop emits, with ``parent_id`` set to the delegating tool call, and the
full transcript as one JSON file in the session's ``subagents/`` folder.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..settings import settings

logger = logging.getLogger(__name__)

# The id of the tool call being executed, set by ConversationManager. A tool
# that starts a subagent reads it to say which call its events belong under.
current_tool_use_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_tool_use_id", default=None
)

# The reply that means a watch found nothing: the wake then adds nothing to the
# main conversation.
NOTHING = "NOTHING"


@dataclass(frozen=True)
class Role:
    name: str
    when: str  # one line for the delegating tool's description
    system: str
    tools: tuple[str, ...]
    # A subagent's answer is acted on unread, so it runs on the same model as
    # the agent that asked. The saving is in the context, not in the model.
    tier: str = "main"  # an attribute of settings.models
    effort: str = "medium"
    max_turns: int = 8  # model calls; the last one must answer
    max_tokens: int = 200_000  # input + output over the whole run
    acts: bool = False  # may it call tools that change anything (ToolDefinition.mutates)


_READ_TOOLS = (
    "read_projections",
    "read_predictions",
    "list_volumes",
    "query_embryo_status",
    "get_experiment_summary",
    "get_timelapse_status",
    "get_recent_perceptions",
    "get_stage_history",
    "get_photodose_status",
    "get_current_time",
)

_COMMON = """\
You are a subagent of gently, an agent that runs a light-sheet microscope and \
images embryos over many hours. The main agent holds the conversation with the \
operator and has given you one job. Your tools only read what is already on \
disk or in memory: you cannot move the microscope, change the run, or write \
anything, and if the job needs that, say so instead.

Nothing you look at reaches the main agent. Only your final message does, and \
the main agent will act on it without seeing the images or records behind it, \
so it has to stand on its own.
"""

LOOK = Role(
    name="look",
    when=(
        "look: reads projections (the images) and stored predictions for the "
        "session's embryos. For questions answered by looking across many "
        "timepoints or embryos."
    ),
    system=_COMMON
    + """
Your job is to look at the data and answer the question you were given. \
read_projections returns up to 20 images in one call, so ask for the range you \
need in as few calls as you can.

Your final message is the one part of this job that takes up room in the main \
agent's conversation, so make it short: under 200 words, plain sentences, no \
tables and no walk through every timepoint. In this order:
1. The answer, in two or three sentences.
2. The few timepoints worth showing the operator: embryo, timepoint, and what \
is visible there.
3. What you did not look at, or could not tell.

Keep what you saw in the images apart from what the stored predictions say, \
and say so where they disagree. The predictions are another model's reading, \
not ground truth: describe the images before you read them against it.""",
    tools=_READ_TOOLS,
    # Looking at images is perception, so it runs on the tier the settings give
    # perception. On the fast tier it read the stored predictions into the images.
    tier="perception",
)

WATCH = Role(
    name="watch",
    when="watch: used by the harness when a run event wakes the agent; not for delegation.",
    system=_COMMON
    + f"""
A run is in progress and an event has woken the agent. The message you get \
describes the event and the current state. Decide whether the main agent \
needs to do anything about it. Most events need nothing: a stage transition \
that is on schedule, an embryo behaving as the plan expects.

If nothing needs doing, reply with the single word {NOTHING}. The main agent \
is then not woken at all.

Otherwise reply with a short proposal for the main agent: what happened, the \
evidence (embryo and timepoint), and the one action you would take. The main \
agent decides and acts; you do not.""",
    tools=_READ_TOOLS,
    max_turns=5,
    max_tokens=80_000,
)

OPEN_WHEN = (
    "open: a subagent you define. You write its instructions; it gets every tool that "
    "only reads (records, images, plans, notes, the lab's memory, the literature). For a "
    "job no other role fits."
)


def open_role(instructions: str, registry) -> Role:
    """A role the main agent wrote for one job. What it may do is not the
    agent's to write: every tool that only reads, and nothing else."""
    return Role(
        name="open",
        when=OPEN_WHEN,
        system=_COMMON + "\n" + instructions.strip(),
        tools=tuple(sorted(td.name for td in registry.list_all() if not td.mutates)),
    )


ROLES: dict[str, Role] = {r.name: r for r in (LOOK, WATCH)}

# USD per million tokens (input, output). A model not listed gets no cost.
_PRICES = {
    "claude-fable-5-2": (8.0, 40.0),
    "claude-fable-5": (10.0, 50.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-opus-4": (5.0, 25.0),
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (2.0, 10.0),
    "claude-sonnet-4": (3.0, 15.0),
    "claude-haiku-5-5": (0.1, 0.5),
    "claude-haiku-4-5": (1.0, 5.0),
}


def cost_usd(model: str, usage: dict[str, int]) -> float | None:
    """What a run cost: cache writes at 1.25x input, cache reads at 0.1x."""
    for prefix, (p_in, p_out) in _PRICES.items():
        if model.startswith(prefix):
            tokens_in = (
                usage.get("input_tokens", 0)
                + 1.25 * usage.get("cache_creation_input_tokens", 0)
                + 0.1 * usage.get("cache_read_input_tokens", 0)
            )
            return (tokens_in * p_in + usage.get("output_tokens", 0) * p_out) / 1e6
    return None


@dataclass
class SubagentResult:
    text: str
    status: str  # done | budget | refused | cancelled | error
    trace: dict[str, Any] = field(default_factory=dict)

    @property
    def summary(self) -> str:
        """One line: the role, how it ended, and what it cost."""
        t = self.trace
        cost = t.get("cost_usd")
        parts = [
            f"{t.get('role')} subagent",
            self.status,
            f"{len(t.get('tools', []))} tool calls",
            f"{t.get('total_tokens', 0):,} tokens",
            f"${cost:.3f}" if cost is not None else "cost unknown",
            f"{t.get('duration_s', 0):.0f}s",
        ]
        return " · ".join(parts)


def _plain(obj: Any) -> Any:
    """Messages as JSON, with image bytes left out: the tool input beside each
    one says which projection it was."""
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json")
    if isinstance(obj, dict):
        if obj.get("type") == "base64" and isinstance(obj.get("data"), str):
            return {**obj, "data": f"<{len(obj['data'])} base64 characters left out>"}
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


def result_text(result: Any) -> str:
    """A tool result as text, an image as a placeholder."""
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        return "\n".join(
            b.get("text", "") if b.get("type") == "text" else f"[{b.get('type')}]"
            for b in result
            if isinstance(b, dict)
        )
    return str(result)


async def _emit(emit, chunk: dict) -> None:
    if emit is None:
        return
    try:
        res = emit(chunk)
        if asyncio.iscoroutine(res):
            await res
    except Exception:
        logger.debug("subagent event not delivered", exc_info=True)


async def run_subagent(
    role: Role,
    task: str,
    *,
    client,
    registry,
    context: dict | None,
    emit=None,
    parent_id: str | None = None,
    transcript_dir: Path | None = None,
) -> SubagentResult:
    """Run one subagent to its final message.

    Bounded by the role's turn and token budgets: the call that reaches either
    is made with tools switched off, so the run ends with an answer from what
    was seen, not with nothing. Cancelling the awaiting task (the chat's Stop)
    ends the loop at the next await; the transcript is written either way.
    """
    model = getattr(settings.models, role.tier)
    allowed = set(role.tools)
    tools = [td.to_claude_schema() for n in role.tools if (td := registry.get(n)) is not None]
    messages: list[dict[str, Any]] = [{"role": "user", "content": task}]
    usage = dict.fromkeys(
        ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"),
        0,
    )
    calls: list[dict[str, Any]] = []
    started = time.time()
    text, status, turns = "", "error", 0

    def spent() -> int:
        return sum(usage.values())

    try:
        while True:
            last = turns >= role.max_turns - 1 or spent() >= role.max_tokens
            kwargs: dict[str, Any] = {
                "model": model,
                "system": role.system,
                "messages": messages,
                "tools": tools,
                "max_tokens": 8000,
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": role.effort},
                "cache_control": {"type": "ephemeral"},
            }
            if last:
                kwargs["tool_choice"] = {"type": "none"}
            response = await asyncio.to_thread(client.messages.create, **kwargs)
            turns += 1
            for key in usage:
                usage[key] += getattr(response.usage, key, 0) or 0
            messages.append({"role": "assistant", "content": response.content})
            text = "".join(
                b.text for b in response.content if getattr(b, "type", None) == "text"
            ).strip()

            if response.stop_reason == "refusal":
                text, status = "(The subagent's model declined the task.)", "refused"
                break
            if response.stop_reason != "tool_use" or last:
                status = "budget" if last or response.stop_reason == "max_tokens" else "done"
                break

            results: list[dict[str, Any]] = []
            for block in response.content:
                if getattr(block, "type", None) != "tool_use":
                    continue
                td = registry.get(block.name)
                refused = block.name not in allowed or td is None or (td.mutates and not role.acts)
                t0 = time.time()
                if refused:
                    result: Any = f"'{block.name}' is not available to the {role.name} subagent."
                else:
                    await _emit(
                        emit,
                        {
                            "type": "tool_start",
                            "tool_name": block.name,
                            "tool_input": block.input,
                            "tool_label": "",
                            "tool_id": block.id,
                            "parent_id": parent_id,
                        },
                    )
                    result = await registry.execute(block.name, block.input, context)
                shown = result_text(result)
                is_error = refused or shown.startswith("Error")
                calls.append(
                    {
                        "name": block.name,
                        "input": block.input,
                        "duration_s": round(time.time() - t0, 2),
                        "is_error": is_error,
                        "refused": refused,
                    }
                )
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                        "is_error": is_error,
                    }
                )
                if not refused:
                    await _emit(
                        emit,
                        {
                            "type": "tool_call",
                            "tool_name": block.name,
                            "tool_input": block.input,
                            "duration": time.time() - t0,
                            "result_summary": next(
                                (ln.strip() for ln in shown.splitlines() if ln.strip()), ""
                            )[:140],
                            "result_full": shown[:4000],
                            "is_error": is_error,
                            "tool_id": block.id,
                            "parent_id": parent_id,
                        },
                    )
            if turns >= role.max_turns - 1 or spent() >= role.max_tokens:
                results.append(
                    {
                        "type": "text",
                        "text": "Your budget for this job is used up. Answer now from what "
                        "you have seen, and say what you did not get to.",
                    }
                )
            messages.append({"role": "user", "content": results})
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as e:
        logger.exception("subagent %s failed", role.name)
        text, status = f"(The {role.name} subagent failed: {e})", "error"
    finally:
        trace: dict[str, Any] = {
            "role": role.name,
            "model": model,
            "status": status,
            "turns": turns,
            "tools": calls,
            "usage": usage,
            "total_tokens": spent(),
            "cost_usd": cost_usd(model, usage),
            "duration_s": round(time.time() - started, 1),
            "parent_id": parent_id,
        }
        trace["transcript"] = _write_transcript(transcript_dir, role, task, messages, text, trace)
    return SubagentResult(text=text, status=status, trace=trace)


def _write_transcript(
    folder: Path | None, role: Role, task: str, messages: list, text: str, trace: dict
) -> str | None:
    """The whole run as one JSON file, so a postmortem can read what the main
    conversation never saw."""
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = folder / f"{stamp}_{role.name}_{uuid.uuid4().hex[:8]}.json"
        record = {
            "task": task,
            "system": role.system,
            "allowed_tools": list(role.tools),
            "final_text": text,
            "trace": trace,
            "messages": _plain(messages),
        }
        path.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
        return str(path)
    except Exception:
        logger.exception("subagent transcript not written")
        return None


def session_transcript_dir(agent) -> Path | None:
    """``subagents/`` in the live session's folder, beside the interaction log."""
    try:
        store, sid = getattr(agent, "store", None), getattr(agent, "session_id", None)
        session_dir = store._session_dir(sid) if store is not None and sid else None
        return session_dir / "subagents" if session_dir is not None else None
    except Exception:
        return None


async def delegate_to(role: Role, task: str, context: dict | None) -> SubagentResult:
    """Run a role for the agent in ``context``: its client, its registry, its
    session folder, and its chat channel for the nested events."""
    from .tools.registry import get_tool_registry

    agent: Any = (context or {}).get("agent")
    return await run_subagent(
        role,
        task,
        client=agent.claude,
        registry=get_tool_registry(),
        context=context,
        emit=getattr(agent, "on_message_callback", None),
        parent_id=current_tool_use_id.get(),
        transcript_dir=session_transcript_dir(agent),
    )
