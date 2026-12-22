"""A question about an embryo's images, put to perception.

The run reads every volume for one thing, the stage. This is the other way in:
the agent (or anything else holding it) asks a question in words, and
perception investigates the stored volumes with its image-analysis tools
(contrast, objects of embryo size, tracking across timepoints, the z-profile)
until it can answer with evidence. `gently_perception.AgenticPerceiver` does
the investigating; this file loads what it needs from the session and keeps
the record.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from gently.harness.tools.helpers import require_agent
from gently.harness.tools.registry import ToolCategory, ToolExample, tool
from gently.settings import settings

logger = logging.getLogger(__name__)

# Timepoints handed over with the one asked about, so drift and disappearance
# can be told apart. Each is a volume read from disk.
HISTORY = 6


def _investigator(agent: Any) -> Any:
    """The agent's investigating perceiver, made when first asked for."""
    held = getattr(agent, "_investigator", None)
    if held is None:
        import anthropic
        from gently_perception import AgenticPerceiver

        held = AgenticPerceiver(
            model=settings.models.perception,
            max_looks=6,
            client=anthropic.AsyncAnthropic(api_key=agent.claude.api_key),
            references=getattr(getattr(agent, "perceiver", None), "references", None),
        )
        agent._investigator = held
    return held


async def investigate_embryo(
    agent: Any, embryo_id: str, question: str | None, timepoint: int | None = None
) -> Any:
    """Put `question` to perception about one embryo's stored volumes; with no
    question, ask why the frame is blank. Returns the `Investigation`, and
    appends it to the embryo's investigations.jsonl.

    Raises ValueError when there is nothing stored to look at.
    """
    store, session_id = agent.store, agent.session_id
    timepoints = sorted({v["timepoint"] for v in store.list_volumes(session_id, embryo_id)})
    if not timepoints:
        raise ValueError(f"no volumes are stored for {embryo_id} in this session")
    at = timepoints[-1] if timepoint is None else timepoint
    if at not in timepoints:
        raise ValueError(
            f"{embryo_id} has no volume at t{at}; it has t{timepoints[0]} to t{timepoints[-1]}"
        )
    perception = _investigator(agent)

    voxel = (store.get_volume_meta(session_id, embryo_id, at) or {}).get("voxel_size_um")
    if voxel and len(voxel) == 3:
        # An uncalibrated volume has no z step of its own: keep perception's.
        perception.voxel_um = tuple(
            float(v) if v else kept for v, kept in zip(voxel, perception.voxel_um, strict=True)
        )

    def take_in(t: int) -> None:
        volume = store.get_volume(session_id, embryo_id, t)
        if volume is not None:
            perception.observe(embryo_id, t, volume=volume)

    # shortcut: every question re-reads its volumes from disk; keep the frames
    # between questions if this is asked often enough for that to be felt.
    for t in [t for t in timepoints if t <= at][-HISTORY:]:
        await asyncio.to_thread(take_in, t)

    # What the run has already read of this embryo, for the question to stand on.
    live = getattr(agent, "perceiver", None)
    read = live.get_session(embryo_id) if live else None
    if read is not None:
        from gently_perception.perceiver import Session

        perception.sessions.setdefault(embryo_id, Session(embryo_id)).observations = list(
            read.observations
        )

    if question is None:
        result = await perception.diagnose(embryo_id, at)
    else:
        result = await perception.ask(embryo_id, question, at)

    try:
        store.append_investigation(
            session_id,
            embryo_id,
            {
                "asked_at": datetime.now().isoformat(timespec="seconds"),
                "timepoint": at,
                "asked": question or "why is this frame blank?",
                "answer": result.answer,
                "confidence": result.confidence,
                "reasoning": result.reasoning,
                "evidence": result.evidence,
                "details": result.details,
                "looks": result.looks,
                "trace": result.trace,
            },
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
to thirty seconds, so do not use it for what the stage history already says.""",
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
