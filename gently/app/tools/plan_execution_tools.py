"""
Plan → Execution Bridge — run-mode tools for executing plan items.

These tools let the agent translate structured plan items into
live microscope actions: configure acquisition, enable detectors,
start timelapses, and track completion.
"""

import logging

from gently.harness.tools.helpers import (
    require_agent,
)
from gently.harness.tools.registry import ToolCategory, ToolExample, tool

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# execute_plan_item
# ---------------------------------------------------------------------------


@tool(
    name="execute_plan_item",
    description=(
        "Execute a planned imaging item — resolve its spec, apply its "
        "acquisition plan, start the timelapse, and link the session. Every "
        "embryo it images must be calibrated; an uncalibrated one refuses "
        "the start. Accepts item references like '1.3', 'task 3', or a UUID."
    ),
    category=ToolCategory.EXPERIMENT,
    requires_microscope=True,
    examples=[
        ToolExample(
            user_query="Start imaging for task 1.1",
            tool_input={"item_ref": "1.1"},
        ),
    ],
)
async def execute_plan_item(
    item_ref: str,
    embryo_ids: list[str] | None = None,
    allow_uncalibrated: bool = False,
    context: dict | None = None,
) -> str:
    """Execute a planned imaging item.

    ``allow_uncalibrated`` images embryos that have no fit, on invented scan
    geometry. Only when the operator has asked for exactly that.
    """
    agent, err = require_agent(context)
    if err:
        return err

    cs = getattr(agent, "context_store", None)
    if not cs:
        return "Error: Context store not available"

    # 1. Resolve plan item
    item = cs.resolve_plan_item(item_ref)
    if not item:
        return f"Plan item '{item_ref}' not found"

    from gently.harness.memory.model import PlanItemStatus, PlanItemType

    # 2. Verify type and status
    if item.type != PlanItemType.IMAGING:
        return (
            f"Plan item '{item.title}' is type '{item.type.value}', not 'imaging'. "
            f"Only imaging items can be executed from run mode."
        )
    if item.status not in (PlanItemStatus.PLANNED, PlanItemStatus.BLOCKED):
        return (
            f"Plan item '{item.title}' has status '{item.status.value}'. "
            f"Expected 'planned'. Cannot re-execute."
        )

    # 3. Resolve imaging spec (follows inheritance)
    spec = cs.resolve_imaging_spec(item)
    if not spec:
        return f"Plan item '{item.title}' has no imaging spec"

    actions: list[str] = []

    # 4. Start the run the item describes, by the path a saved tactic runs by
    #    (gently.app.orchestration.tactic_executor): the whole plan is applied
    #    (slices, exposure, powers, preset, sides), the start refuses what a
    #    start from the pane refuses, and the plan is kept for the pane. This
    #    is what activates the session, so the plan↔session link comes after
    #    it (step 7).
    orchestrator = getattr(agent, "timelapse_orchestrator", None)
    if orchestrator:
        from dataclasses import asdict as _asdict

        from gently.app.orchestration.tactic_executor import start_run_as_tactic
        from gently.harness.memory.acquisition import DEFAULT_CADENCE_S, effective_acquisition

        # The acquisition the item means, in the pane's shape: an explicit
        # one wins, else the older flat fields.
        structure = dict(effective_acquisition(_asdict(spec)) or {})
        stop_cond = structure.setdefault("stop_condition", spec.stop_condition or "manual")
        interval = structure.setdefault("cadence_s", spec.interval_s or DEFAULT_CADENCE_S)
        experiment = getattr(agent, "experiment", None)
        ids = list(embryo_ids or []) or [
            e.id for e in getattr(experiment, "embryos", {}).values() if not e.should_skip
        ]
        ran = await start_run_as_tactic(
            agent,
            {
                "name": item.title,
                "kind": "standing_timelapse",
                "scope": {"mode": "embryos", "embryo_ids": ids},
                "structure": structure,
                "rationale": f"Plan item: {item.title}",
            },
            by="agent",
            allow_uncalibrated=allow_uncalibrated,
        )
        if not ran.get("started"):
            # Nothing is filed or linked for a run that is not going.
            return f"Plan item '{item.title}' not started: {ran.get('message')}"
        for key in ("num_slices", "exposure_ms", "laser_config", "sides"):
            if structure.get(key) is not None:
                actions.append(f"{key}={structure[key]}")
        actions.append(f"timelapse started: {stop_cond}, {interval}s interval")

        try:
            # 9. Set up adaptive interval rules
            if spec.adaptive_intervals:
                for stage_key, new_interval in spec.adaptive_intervals.items():
                    try:
                        orchestrator.add_speedup_on_stage(
                            stage_name=stage_key,
                            new_interval_seconds=new_interval,
                        )
                        actions.append(f"interval rule: {stage_key} → {new_interval}s")
                    except Exception as e:
                        logger.error(
                            "Failed to install adaptive interval rule "
                            "(stage=%s, new_interval=%s): %s",
                            stage_key,
                            new_interval,
                            e,
                        )
                        actions.append(f"interval rule FAILED: {stage_key} → {new_interval}s ({e})")
        except Exception as e:
            actions.append(f"interval rules error: {e}")

    # 7. File this run under the item's project — AFTER start, so the session exists.
    #    One door (gently.app.filing): the session gets its home project if it has
    #    none, and the item records the session (an item may run several sessions).
    session_id = getattr(agent, "session_id", None)
    if session_id:
        try:
            from gently.app.filing import file_session_under

            filed = file_session_under(
                getattr(agent, "store", None), cs, session_id, item.campaign_id, item.id
            )
            where = "filed under project" if filed.get("home_set") else "linked to plan item"
            actions.append(f"{where} {filed.get('project_id', '')[:8]} (session {session_id[:8]})")
        except Exception as e:
            actions.append(f"⚠ filing failed: {e}")
    else:
        actions.append("⚠ no active session — could not link this run to the plan item")

    # Summary
    lines = [f"Executing plan item: {item.title}"]
    if spec.strain:
        lines.append(f"  Strain: {spec.strain}")
    if spec.stop_condition:
        lines.append(f"  Stop condition: {spec.stop_condition}")
    if spec.interval_s:
        lines.append(f"  Interval: {spec.interval_s}s")
    lines.append("")
    lines.append("Actions taken:")
    for a in actions:
        lines.append(f"  • {a}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# complete_current_plan_item
# ---------------------------------------------------------------------------


@tool(
    name="complete_current_plan_item",
    description=(
        "Mark a plan item as completed with an optional outcome description. "
        "Reports any newly unblocked items that can now be started."
    ),
    category=ToolCategory.EXPERIMENT,
    examples=[
        ToolExample(
            user_query="Mark task 1.1 as done",
            tool_input={
                "item_ref": "1.1",
                "outcome": "GFP signal visible in 3/4 embryos, good SNR",
            },
        ),
    ],
)
async def complete_current_plan_item(
    item_ref: str,
    outcome: str | None = None,
    context: dict | None = None,
) -> str:
    """Complete a plan item and report newly unblocked items."""
    agent, err = require_agent(context)
    if err:
        return err

    cs = getattr(agent, "context_store", None)
    if not cs:
        return "Error: Context store not available"

    # 1. Resolve
    item = cs.resolve_plan_item(item_ref)
    if not item:
        return f"Plan item '{item_ref}' not found"

    # 2. Complete it
    outcome_text = outcome or "Completed"
    cs.complete_plan_item(item.id, outcome_text)

    # 3. Find newly unblocked items
    # Walk up to root campaign for full picture
    campaign = cs.get_campaign(item.campaign_id)
    root_id = item.campaign_id
    if campaign and campaign.parent_id:
        root_id = campaign.parent_id

    unblocked = cs.get_unblocked_plan_items(root_id)
    # Filter to only items that were previously blocked by *this* item
    newly_ready = []
    for u in unblocked:
        if u.id != item.id:
            newly_ready.append(u)

    # 4. Build response
    lines = [f"Completed: '{item.title}'"]
    if outcome:
        lines.append(f"  Outcome: {outcome}")
    lines.append("")

    if newly_ready:
        lines.append(f"Newly unblocked ({len(newly_ready)}):")
        for u in newly_ready[:10]:
            lines.append(f"  → [{u.type.value}] {u.title}")
    else:
        lines.append("No new items unblocked.")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Auto-link helper (used by timelapse_tools.py, Feature 3)
# ---------------------------------------------------------------------------


def try_auto_link_plan_item(
    cs,
    session_id: str,
    stop_condition: str,
    interval_seconds: float,
    store=None,
    condition_value=None,
) -> str | None:
    """
    Best-effort auto-link: find a planned imaging item that matches the
    current timelapse parameters and link the session.

    Returns the matched item title, or None.
    """
    from dataclasses import asdict

    from gently.harness.memory.acquisition import effective_acquisition, stop_spec_from_words
    from gently.harness.memory.model import PlanItemStatus

    # Like with like: the run's ending and the item's, both as spec strings.
    # A start may say its count or hours apart from the word.
    if condition_value is not None and stop_condition in ("timepoints", "duration"):
        unit = "h" if stop_condition == "duration" else ""
        stop_condition = f"{stop_condition}:{float(condition_value):g}{unit}"
    ran_stop = (stop_spec_from_words(stop_condition) or stop_condition).lower()

    try:
        campaigns = cs.get_root_campaigns()
    except Exception:
        return None

    matched_item = None

    for campaign in campaigns:
        items = cs.get_plan_items(
            campaign_id=campaign.id,
            status="planned",
            type="imaging",
            include_children=True,
        )

        candidates = []
        for item in items:
            spec = cs.resolve_imaging_spec(item)
            if not spec:
                continue

            # Match on the ending (exact) and the cadence (within 20%), read
            # as the run would read them: the item's acquisition over its
            # flat fields. Words with no spec are compared as written.
            acq = effective_acquisition(asdict(spec)) or {}
            stop = str(acq.get("stop_condition") or spec.stop_condition or "")
            if stop and stop.lower() != ran_stop:
                continue
            if acq.get("cadence_s"):
                ratio = interval_seconds / float(acq["cadence_s"])
                if ratio < 0.8 or ratio > 1.2:
                    continue
            elif not stop:
                # Neither matches — skip
                continue

            candidates.append(item)

        # Conservative: only auto-link if exactly one match
        if len(candidates) == 1:
            matched_item = candidates[0]
            break

    if not matched_item:
        return None

    try:
        cs.update_plan_item(
            item_id=matched_item.id,
            status=PlanItemStatus.IN_PROGRESS,
            session_id=session_id,
        )
        from gently.app.filing import file_session_under

        file_session_under(
            store, cs, session_id, matched_item.campaign_id, matched_item.id, by="agent"
        )
        logger.info(
            f"Auto-linked session {session_id} to plan item "
            f"'{matched_item.title}' ({matched_item.id})"
        )
        return matched_item.title
    except Exception:
        return None
