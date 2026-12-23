"""A question about an embryo's images, put to perception.

The run answers each embryo's standing questions on every volume. This is the
other way in: the agent (or anything else holding it) asks a question in words, and
perception investigates the stored volumes with its image-analysis tools
(contrast, objects of embryo size, tracking across timepoints, the z-profile)
until it can answer with evidence. `gently_perception.AgenticPerceiver` does
the investigating; this file loads what it needs from the session and keeps
the record.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from gently.core.event_bus import EventType, get_event_bus
from gently.harness import questions
from gently.harness.tools.helpers import require_agent
from gently.harness.tools.registry import ToolCategory, ToolExample, tool
from gently.settings import settings

logger = logging.getLogger(__name__)

# Timepoints handed over with the one asked about, so drift and disappearance
# can be told apart. Each is a volume read from disk.
HISTORY = 6


def _investigator(holder: Any) -> Any:
    """The holder's investigating perceiver, made when first asked for. The
    holder is the agent (`.claude`) or the run's orchestrator (`.claude_client`)."""
    held = getattr(holder, "_investigator", None)
    if held is None:
        import anthropic
        from gently_perception import AgenticPerceiver

        claude = getattr(holder, "claude", None) or holder.claude_client
        held = AgenticPerceiver(
            model=settings.models.perception,
            max_looks=6,
            client=anthropic.AsyncAnthropic(api_key=claude.api_key),
            references=getattr(getattr(holder, "perceiver", None), "references", None),
        )
        holder._investigator = held
    return held


async def investigate(
    perception: Any,
    store: Any,
    session_id: str,
    embryo_id: str,
    question: Any,
    timepoint: int | None = None,
    *,
    live: Any = None,
    volume: Any = None,
) -> tuple[Any, int]:
    """Put `question` (words, a `gently_perception.Question`, or None for "why
    is the frame blank") to `perception` about one embryo's stored volumes.
    Returns the `Investigation` and the timepoint it was asked about. Records
    nothing: the caller knows who asked.

    `volume` is the asked-about timepoint's volume when the caller holds it,
    which saves reading it back; `live` is the run's stage perceiver, whose
    stage history the question then stands on.

    Raises ValueError when there is nothing stored to look at.
    """
    held = getattr(perception, "_frames", {}).get(embryo_id, {})
    if volume is not None and timepoint is not None:
        # The run's path, once per question per volume: what perception holds
        # and the volume in hand. Listing the embryo's volumes parses every
        # sidecar on disk, which grows with the run.
        timepoints = sorted({*held, timepoint})
    else:
        listed = await asyncio.to_thread(store.list_volumes, session_id, embryo_id)
        timepoints = sorted({v["timepoint"] for v in listed})
    if not timepoints:
        raise ValueError(f"no volumes are stored for {embryo_id} in this session")
    at = timepoints[-1] if timepoint is None else timepoint
    if at not in timepoints:
        raise ValueError(
            f"{embryo_id} has no volume at t{at}; it has t{timepoints[0]} to t{timepoints[-1]}"
        )

    meta = await asyncio.to_thread(store.get_volume_meta, session_id, embryo_id, at)
    voxel = (meta or {}).get("voxel_size_um")
    if voxel and len(voxel) == 3:
        # An uncalibrated volume has no z step of its own: keep perception's.
        perception.voxel_um = tuple(
            float(v) if v else kept for v, kept in zip(voxel, perception.voxel_um, strict=True)
        )

    def take_in(t: int) -> None:
        got = volume if (t == at and volume is not None) else None
        if got is None:
            got = store.get_volume(session_id, embryo_id, t)
        if got is not None:
            perception.observe(embryo_id, t, volume=got)

    # A standing question comes back every volume: what perception already
    # holds of the earlier timepoints is not read from disk again. The one
    # asked about is taken in last, so it is the volume the tools measure.
    for t in [t for t in timepoints if t <= at][-HISTORY:]:
        if t == at or t not in held:
            await asyncio.to_thread(take_in, t)

    # What the run has already read of this embryo, for the question to stand on.
    read = live.get_session(embryo_id) if live else None
    if read is not None:
        from gently_perception.perceiver import Session

        perception.sessions.setdefault(embryo_id, Session(embryo_id)).observations = list(
            read.observations
        )

    if question is None:
        return await perception.diagnose(embryo_id, at), at
    return await perception.ask(embryo_id, question, at), at


def reading_of(result: Any, timepoint: int, *, question: str, asked: str, by: str) -> dict:
    """The reading an `Investigation` is kept as. One that ended without an
    answer (a refusal, a reply that would not parse) carries the question's
    fallback word, which is not an answer: it is kept as failed."""
    answered = bool(result.trace.get("answered", True))
    return questions.reading(
        question,
        asked=asked,
        answer=result.answer if answered else None,
        status="ok" if answered else "failed",
        stated_confidence=result.confidence if answered else None,
        reasoning=result.reasoning,
        evidence=result.evidence,
        details=result.details,
        looks=result.looks,
        trace=result.trace,
        timepoint=timepoint,
        by=by,
    )


async def investigate_embryo(
    agent: Any,
    embryo_id: str,
    question: str | None,
    timepoint: int | None = None,
    by: str = "agent",
) -> Any:
    """Put `question` to perception about one embryo's stored volumes, once;
    with no question, ask why the frame is blank. Returns the `Investigation`,
    and appends it to the embryo's investigations.jsonl.

    Raises ValueError when there is nothing stored to look at.
    """
    result, at = await investigate(
        _investigator(agent),
        agent.store,
        agent.session_id,
        embryo_id,
        question,
        timepoint,
        live=getattr(agent, "perceiver", None),
    )
    try:
        agent.store.append_investigation(
            agent.session_id,
            embryo_id,
            reading_of(
                result,
                at,
                question="ask" if question else "blank_frame",
                asked=question or "why is this frame blank?",
                by=by,
            ),
        )
        # A page with this session open reads its cards again. `by` is not
        # "run", so nothing takes it for the embryo's current answer.
        get_event_bus().publish(
            EventType.DETECTOR_EVALUATED,
            {
                "session_id": agent.session_id,
                "embryo_id": embryo_id,
                "timepoint": at,
                "detector_name": "ask_perception",
                "question": "ask" if question else "blank_frame",
                "answer": result.answer,
                "by": by,
            },
            source="ask_perception",
        )
    except Exception:
        logger.warning("investigation of %s not recorded", embryo_id, exc_info=True)
    return result


@tool(
    name="ask_perception",
    description="""Put a question about an embryo's images to perception, and get its evidence.

The run reads each volume only for the developmental stage. Use this when you need
something else answered from the images themselves: why a frame went dark, whether an
embryo drifted out of the field or was never there, whether it is cut off in z, whether
two timepoints differ, what a stage call rests on. Perception looks for itself: it can
stretch contrast, find objects of embryo size, track the embryo across the last few
timepoints, and read the z-profile, on the stored volumes in micrometres.

Ask one specific question in plain words. For a frame that looks empty, set why_blank
instead of writing a question: the answer is then one of a fixed set of causes (dim,
drifted, hatched, never there, failed exposure), with the action that follows from it.

It reads stored volumes only and changes nothing. It costs a few cents and takes ten
to thirty seconds, so do not use it for what the stage history already says. It is asked
once: to have the same question answered on every volume from now on, use watch_for.""",
    category=ToolCategory.ANALYSIS,
    requires_microscope=False,
    examples=[
        ToolExample(
            "Why did embryo 3 go dark?",
            {"embryo_id": "embryo_3", "why_blank": True},
        ),
        ToolExample(
            "Is embryo 1 drifting towards the edge of the field?",
            {
                "embryo_id": "embryo_1",
                "question": "Has the embryo moved across the last timepoints, and how far "
                "is it from the edge of the field now?",
            },
        ),
    ],
)
async def ask_perception(
    embryo_id: str,
    question: str | None = None,
    timepoint: int | None = None,
    why_blank: bool = False,
    context: dict | None = None,
) -> str:
    """Ask perception about one embryo's stored images.

    Parameters
    ----------
    embryo_id : str
        The embryo, by id or name.
    question : str
        The question, in plain words. Leave out when why_blank is set.
    timepoint : int
        The timepoint asked about. Leave out for the newest stored volume.
    why_blank : bool
        Ask for the cause of an empty-looking frame instead of a free question.
    """
    agent, err = require_agent(context)
    if err:
        return err
    if not getattr(agent, "api_enabled", True):
        return "Error: perception needs the model, and this session is running without it."
    if not why_blank and not (question or "").strip():
        return "Error: give a question, or set why_blank."
    embryo = agent.experiment.get_embryo_by_any_name(embryo_id)
    try:
        result = await investigate_embryo(
            agent, embryo.id if embryo else embryo_id, None if why_blank else question, timepoint
        )
    except ValueError as e:
        return f"Error: {e}"

    trace = result.trace
    cost = trace.get("cost_usd")
    if not trace.get("answered", True):
        return (
            f"Perception gave no answer ({trace.get('stop_reason') or 'no reply'}). "
            + (result.reasoning or "")
        ).strip()
    lines = [result.answer]
    if result.details.get("action"):
        lines.append(f"What follows: {result.details['action']}")
    if result.reasoning:
        lines.append(result.reasoning)
    lines += [f"- {e}" for e in result.evidence]
    if result.looks:
        lines.append("Looked at: " + "; ".join(look["tool"] for look in result.looks))
    lines.append(
        f"[perception · {trace.get('looks', 0)} looks"
        + (f" · ${cost:.3f}" if cost is not None else "")
        + f" · {trace.get('latency_s', 0):.0f}s]"
    )
    return "\n".join(lines)


def _standing(found: list) -> str:
    if not found:
        return "nothing"
    return ", ".join(
        q.name
        + (f" (every {q.every})" if q.every > 1 else "")
        + (f" [{' | '.join(q.choices)}]" if q.custom and q.choices else "")
        for q in found
    )


@tool(
    name="watch_for",
    description="""Have perception answer a question about an embryo on every volume from now on.

Each embryo carries standing questions, answered as each of its volumes is acquired; its
role sets the first ones (stage for lineaging and calibration, reporter_signal for test),
and the session state lists them as "watching ...". This adds one to an embryo, before
a run or during it.

`question` is either the name of a built-in (stage, reporter_signal), which costs what
the role's own reading costs, or your own words. A question in your own words is a model
call on every volume it is due on: about $0.05 and several seconds each, for as long as
the embryo is imaged. So give `every` (answer on every Nth timepoint) when the thing
changes slowly, and stop_watching when you have what you needed. An embryo carries at
most four of these.

Give `answers`, a short fixed set of words (for example ["yes", "no", "unclear"]),
whenever you mean to act on the answer: a rule or a stop condition can only fire on an
answer from a fixed set (trigger_question / trigger_answer, with confirm_timepoints to
require the same answer several volumes running). Without `answers` the reply is free
text, for reading only. The answers are filed under a short name made from the question,
which this tool returns; each one says what it rests on and what it cost.

A run has one budget for these questions across all its embryos ($25 unless changed).
When it is spent they stop being asked, the run says so once, and the session state
shows them as paused; the stage and the built-in questions carry on. Set
`run_budget_usd` to change the budget for the current run (a higher one starts paused
questions again).

For something you want to know once, about volumes already stored, use ask_perception
instead: it costs one call, not one per volume.""",
    category=ToolCategory.ANALYSIS,
    requires_microscope=False,
    examples=[
        ToolExample(
            "Tell me when embryo 2 starts twitching",
            {
                "embryo_id": "embryo_2",
                "question": "Has the embryo moved inside the eggshell since the last timepoint?",
                "answers": ["yes", "no", "unclear"],
            },
        ),
        ToolExample(
            "Also read the reporter on embryo 1",
            {"embryo_id": "embryo_1", "question": "reporter_signal"},
        ),
    ],
)
async def watch_for(
    embryo_id: str,
    question: str,
    answers: list[str] | None = None,
    every: int = 1,
    run_budget_usd: float | None = None,
    context: dict | None = None,
) -> str:
    """Add a standing question to an embryo.

    Parameters
    ----------
    embryo_id : str
        The embryo, by id or name.
    question : str
        A built-in question's name, or the question in plain words.
    answers : list of str
        The fixed set of answers perception must choose from. Leave out for free text.
    every : int
        Answer on every Nth timepoint. 1 is every volume.
    run_budget_usd : float
        What the current run may spend on custom questions in all, in US dollars.
        Leave out to keep the budget as it is.
    """
    said = _change_standing(context, embryo_id, watch=question, answers=answers, every=every)
    if run_budget_usd is None or said.startswith("Error"):
        return said
    orchestrator = getattr((context or {}).get("agent"), "timelapse_orchestrator", None)
    if orchestrator is None:
        return said + " The budget was not changed: there is no run to set it on."
    try:
        return said + " " + orchestrator.set_question_budget(run_budget_usd)
    except ValueError as e:
        return said + f" The budget was not changed: {e}."


@tool(
    name="stop_watching",
    description="""Stop answering one of an embryo's standing questions.

Takes the question's name as the session state shows it after "watching" (or the words
it was given to watch_for). Works on a question the role put there too: dropping stage
from an embryo means its volumes are no longer staged, and rules and stop conditions
that wait on a stage will not fire for it. The answers already recorded are kept.""",
    category=ToolCategory.ANALYSIS,
    requires_microscope=False,
    examples=[
        ToolExample(
            "Stop asking whether embryo 2 is twitching",
            {
                "embryo_id": "embryo_2",
                "question": "has_the_embryo_moved_inside_the_eggshell_since_the",
            },
        ),
    ],
)
async def stop_watching(embryo_id: str, question: str, context: dict | None = None) -> str:
    """Drop a standing question from an embryo.

    Parameters
    ----------
    embryo_id : str
        The embryo, by id or name.
    question : str
        The standing question's name, or the words it was added with.
    """
    return _change_standing(context, embryo_id, drop=question)


def _change_standing(context: dict | None, embryo_id: str, **change: Any) -> str:
    agent, err = require_agent(context)
    if err:
        return err
    embryo = agent.experiment.get_embryo_by_any_name(embryo_id)
    eid = embryo.id if embryo else embryo_id
    try:
        now = questions.set_standing(
            agent.experiment,
            eid,
            by=(context or {}).get("by") or "agent",
            store=getattr(agent, "store", None),
            session_id=getattr(agent, "session_id", None),
            **change,
        )
    except ValueError as e:
        return f"Error: {e}"
    said = f"{eid} is now watching: {_standing(now)}."
    words = change.get("watch")
    if words and words not in questions.REGISTRY:
        said += f" The new question is filed as '{questions.slug(words)}'." + (
            ""
            if getattr(agent, "api_enabled", True)
            else " It needs the model, and this "
            "session is running without it: it will not be answered until it has one."
        )
    return said
