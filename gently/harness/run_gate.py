"""Is a run going? If it is, the stage, the lasers and the cameras are its.

One predicate, used by the Devices routes and by the tool registry, so the
answer cannot differ between the surface an operator drives and the tool an
agent calls. The routes had it (calibrating and aligning are refused with a
409); the agent's tools did not, so the agent could move the stage in the
middle of a run's volume.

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
