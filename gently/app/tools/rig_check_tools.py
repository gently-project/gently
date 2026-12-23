"""Rig checks: what this build has yet to show on the instrument, and recording it.

The same door the Settings page and ``just rig-checks`` use
(``gently/harness/rig_checks.py``). Neither tool reaches a device or a run:
performing a check is done with the other tools, under their own guards.
"""

import json

from gently.harness import rig_checks
from gently.harness.tools.registry import ToolCategory, ToolExample, tool


@tool(
    name="list_rig_checks",
    description=(
        "List the rig checks: for each feature built away from the microscope, the few "
        "things only the real instrument can show. Checks not yet passed on this rig come "
        "first, each with its steps (`do`), the sentence that asks you to perform it "
        "(`ask`, when you can), what passing looks like (`expect`) and where a wrong "
        "outcome shows (`where`). `needs` says what must be on the rig and what the check "
        "risks; read it before starting one. A feature with `awaits_pr` is not in this "
        "build until that pull request merges."
    ),
    category=ToolCategory.UTILITY,
    examples=[ToolExample(user_query="What still needs checking on the rig?", tool_input={})],
)
async def list_rig_checks(context: dict | None = None) -> str:
    features = rig_checks.status()
    for f in features:
        for c in f["checks"]:
            c.pop("text")
            if c["state"] == "passed":
                for k in ("do", "ask", "expect", "where"):
                    c.pop(k, None)
    return json.dumps(
        {"not_yet_passed": sum(f["open"] for f in features), "features": features}, default=str
    )


@tool(
    name="record_rig_check",
    description=(
        "Record what a rig check showed on this instrument, on this build. Record only "
        "what you observed in this session: you performed the steps (or watched the "
        "operator perform them) and saw the outcome in a tool result, a log, a file or an "
        "image. Never record `passed` because a check ought to pass, or from reading the "
        "code. If what you saw differs from `expect`, record `failed` and say in `note` "
        "exactly what was seen and where; a failed check is the useful result, not one to "
        "soften or retry until it passes. Use `skipped` with the reason when the check "
        "could not be run (no sample, a run in progress). Recording writes one line to "
        "the rig's record and changes nothing on the instrument."
    ),
    category=ToolCategory.UTILITY,
    examples=[
        ToolExample(
            user_query="That move stopped at the limit and you told me so. Record it.",
            tool_input={
                "check_id": "agent-told-the-truth-about-the-rig/move-stopped-short",
                "outcome": "passed",
                "note": "move_stage to X=9000 returned the error with where the stage stopped",
            },
        )
    ],
)
async def record_rig_check(
    check_id: str, outcome: str, note: str = "", context: dict | None = None
) -> str:
    try:
        row = rig_checks.record(check_id, outcome, note, by="agent")
    except rig_checks.RigCheckRefused as e:
        return f"Error: not recorded: {e}"
    return json.dumps(row)
