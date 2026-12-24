"""Reading the session's images and predictions from disk, and handing that
reading to a subagent."""

from gently.harness.subagents import OPEN_WHEN, ROLES, delegate_to, open_role
from gently.harness.tools.helpers import require_agent
from gently.harness.tools.registry import ToolCategory, ToolParameter, get_tool_registry, tool

MAX_IMAGES = 20


def _span(available: list[int], first: int, last: int, default_last_n: int) -> list[int]:
    """The available timepoints in [first, last]; with neither given, the newest few."""
    if first < 0 and last < 0:
        return available[-default_last_n:]
    lo = first if first >= 0 else 0
    hi = last if last >= 0 else (available[-1] if available else 0)
    return [t for t in available if lo <= t <= hi]


@tool(
    name="read_projections",
    mutates=False,
    description=f"""Look at an embryo's stored projections (one image per timepoint) from the
current session. Returns the images themselves, each labelled with its timepoint, up to
{MAX_IMAGES} per call. With no range given, returns the newest 8.
The images stay in the conversation after you have looked at them. For one or two
timepoints that is fine; to look across many timepoints or several embryos, use delegate.""",
    category=ToolCategory.ANALYSIS,
)
def read_projections(
    embryo_id: str,
    first_timepoint: int = -1,
    last_timepoint: int = -1,
    every: int = 1,
    context: dict | None = None,
):
    """Read projections.

    Parameters
    ----------
    embryo_id : str
        The embryo, as listed in the experiment (e.g. "e03").
    first_timepoint : int
        First timepoint to return. Leave out to end at last_timepoint or the newest.
    last_timepoint : int
        Last timepoint to return, inclusive. Leave out for the newest.
    every : int
        Return every Nth timepoint of the range (2 = every other one).
    """
    agent, err = require_agent(context)
    if err:
        return err
    sid = agent.session_id
    available = agent.store.list_projection_timepoints(sid, embryo_id)
    if not available:
        return f"No projections for {embryo_id} in session {sid}."
    wanted = _span(available, first_timepoint, last_timepoint, 8)[:: max(every, 1)]
    if not wanted:
        return f"No projections in that range. {embryo_id} has t{available[0]}–t{available[-1]}."
    shown, rest = wanted[:MAX_IMAGES], wanted[MAX_IMAGES:]
    head = (
        f"{embryo_id}: {len(shown)} projection(s), t{shown[0]}–t{shown[-1]} "
        f"(available t{available[0]}–t{available[-1]})."
    )
    if rest:
        head += f" Not shown, over the per-call limit: t{rest[0]}–t{rest[-1]}."
    blocks: list[dict] = [{"type": "text", "text": head}]
    for tp in shown:
        data = agent.store.get_projection_b64(sid, embryo_id, tp)
        if data is None:
            continue
        blocks.append({"type": "text", "text": f"{embryo_id} t{tp}"})
        blocks.append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/jpeg", "data": data},
            }
        )
    return blocks


@tool(
    name="read_predictions",
    mutates=False,
    description="""Read the stored stage predictions for an embryo in the current session:
per timepoint, the predicted stage, confidence, whether it was called transitional, and the
start of the reasoning. These are what perception wrote to disk when each volume was
acquired; reading them triggers no new analysis. With no range given, returns all of them.""",
    category=ToolCategory.ANALYSIS,
)
def read_predictions(
    embryo_id: str,
    first_timepoint: int = -1,
    last_timepoint: int = -1,
    context: dict | None = None,
) -> str:
    """Read predictions.

    Parameters
    ----------
    embryo_id : str
        The embryo, as listed in the experiment (e.g. "e03").
    first_timepoint : int
        First timepoint to return. Leave out for the earliest.
    last_timepoint : int
        Last timepoint to return, inclusive. Leave out for the newest.
    """
    agent, err = require_agent(context)
    if err:
        return err
    preds = agent.store.get_predictions(agent.session_id, embryo_id)
    if not preds:
        return f"No stored predictions for {embryo_id} in session {agent.session_id}."
    keep = set(
        _span(
            sorted({p.get("timepoint", 0) for p in preds}), first_timepoint, last_timepoint, 10**9
        )
    )
    lines = [f"Stored predictions for {embryo_id}:"]
    for p in preds:
        if p.get("timepoint", 0) not in keep:
            continue
        conf = p.get("confidence")
        lines.append(
            f"t{p.get('timepoint')}: {p.get('predicted_stage')}"
            + (f" ({conf:.2f})" if isinstance(conf, (int, float)) else "")
            + (" transitional" if p.get("is_transitional") else "")
            + (f" — {str(p.get('reasoning'))[:160]}" if p.get("reasoning") else "")
        )
    return "\n".join(lines)


_ROLE_LINES = "\n".join(
    [f"- {r.when}" for r in ROLES.values() if r.name != "watch"] + [f"- {OPEN_WHEN}"]
)


@get_tool_registry().register(
    name="delegate",
    description=f"""Hand one self-contained job to a subagent and get back its conclusion.

A subagent is a separate, short conversation with a few read-only tools. What it looks at
(images, records, its own tool calls) stays there; only its final message comes back to you,
with one line saying what it cost. Your conversation runs for the whole session at the
microscope, so use this when answering means looking at many images or records and you
need the conclusion, not the material: "is embryo 3 still developing normally over the last
20 timepoints?", "which embryos have drifted out of focus since the run started?".

Do the work yourself when it is one lookup, when you need to see the image to discuss it
with the operator, or when it involves the microscope: a subagent cannot move anything,
acquire anything, or change the run.

The subagent knows nothing of this conversation. Put in the task everything it needs: the
embryo ids, the timepoint range, what "normal" means here, what you will decide from the
answer. It replies with the answer, the timepoints worth showing, and what it did not check.
Treat that as a colleague's report: act on it, and look yourself only at the timepoints it flags.

Roles:
{_ROLE_LINES}""",
    category=ToolCategory.ANALYSIS,
    parameters=[
        ToolParameter(
            "role", "string", "Which subagent.", enum=[n for n in ROLES if n != "watch"] + ["open"]
        ),
        ToolParameter(
            "task", "string", "The job, complete enough to act on without this conversation."
        ),
        ToolParameter(
            "instructions",
            "string",
            "For the open role only: who the subagent is for this job, how to go about it, "
            "and the form of the answer you want back. A few sentences.",
            required=False,
        ),
    ],
)
async def delegate(
    role: str, task: str, instructions: str | None = None, context: dict | None = None
) -> str:
    """Run a subagent and return its final message under a one-line trace."""
    _, err = require_agent(context)
    if err:
        return err
    if role == "open":
        if not (instructions or "").strip():
            return "Error: the open role needs `instructions`: you are defining the subagent."
        chosen = open_role(instructions or "", get_tool_registry())
    elif role in ROLES and role != "watch":
        chosen = ROLES[role]
    else:
        return f"Error: no such role '{role}'."
    result = await delegate_to(chosen, task, context)
    return f"[{result.summary}]\n{result.text}"
