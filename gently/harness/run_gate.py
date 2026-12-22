"""Is a run going? If it is, the stage, the lasers and the cameras are its.

One predicate, read by the Devices routes and by the tool registry. The
policy differs by who is asking, on purpose: the operator may take the
instrument from a run once the page has asked (operate.js, mayTakeFromRun),
and the routes refuse only what they always did (calibrating, aligning). The
agent may not: its tools had no check at all, so it could move the stage in
the middle of a run's volume. It is refused and told to pause or wait.

A paused run is held on purpose and refuses nothing, as on the page.
"""

from __future__ import annotations

from typing import Any


def run_is_going(agent: Any) -> bool:
    orch = getattr(agent, "timelapse_orchestrator", None)
    return getattr(getattr(orch, "_status", None), "value", None) == "running"


def refusal(tool_name: str) -> str:
    """What the agent is told in place of the tool's result."""
    return (
        f"Refused: a run is going, and it owns the stage, the lasers and the cameras. "
        f"'{tool_name}' was not done: it would move or fire under the volume the run is "
        f"taking. Pause the run first (pause_timelapse), call '{tool_name}' again, then "
        f"resume_timelapse; or wait for the run to end; or change the run itself "
        f"(modify_timelapse_embryo, set_embryo_cadence, queue_burst)."
    )
