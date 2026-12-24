"""
Session and Interaction Tools

Tools for session statistics, interaction logging, and experiment comparison.
"""

from gently.harness.tools.helpers import (
    require_agent,
    require_interaction_logger,
)
from gently.harness.tools.registry import ToolCategory, ToolExample, tool


@tool(
    name="get_session_stats",
    mutates=False,
    description=(
        "Get statistics for the current agent session including interactions,"
        " corrections, and tool usage"
    ),
    category=ToolCategory.DATA,
)
def get_session_stats(context: dict | None = None) -> str:
    """Get session statistics from interaction logger"""
    agent, err = require_agent(context)
    if err:
        return err

    logger, err = require_interaction_logger(agent)
    if err:
        return err

    stats = logger.get_session_stats()

    lines = [
        "Session Statistics:",
        f"  Total interactions: {stats['total_interactions']}",
        f"  Tool calls: {stats['tool_calls']}",
        f"  Corrections detected: {stats['corrections']}",
        f"  Errors: {stats['errors']}",
        f"  Correction rate: {stats['correction_rate']:.1%}",
    ]

    return "\n".join(lines)


@tool(
    name="compare_embryo_development",
    mutates=False,
    description="Compare developmental progress across multiple embryos in the current experiment",
    category=ToolCategory.ANALYSIS,
)
def compare_embryo_development(
    embryo_ids: list[str] | None = None, context: dict | None = None
) -> str:
    """Compare embryo development"""
    agent, err = require_agent(context)
    if err:
        return err

    if embryo_ids:
        embryos = [agent.experiment.get_embryo_by_any_name(eid) for eid in embryo_ids]
        embryos = [e for e in embryos if e is not None]
    else:
        embryos = list(agent.experiment.embryos.values())

    if not embryos:
        return "No embryos found."

    lines = ["Embryo Development Comparison:", ""]

    lines.append(f"{'Embryo':<15} {'Timepoints':<12} {'Stage':<15} {'Status'}")
    lines.append("-" * 55)

    perceiver = getattr(agent, "perceiver", None)

    for embryo in embryos:
        session = perceiver.get_session(embryo.id) if perceiver else None
        stage = getattr(session, "current_stage", None) or "unknown"

        if embryo.should_skip:
            status = f"skipped ({embryo.skip_reason})"
        elif embryo.hatching_status and embryo.hatching_status.get("detected"):
            status = "HATCHED"
        else:
            status = "active"

        lines.append(f"{embryo.id:<15} {embryo.timepoints_acquired:<12} {stage:<15} {status}")

    active = sum(1 for e in embryos if not e.should_skip)
    hatched = sum(1 for e in embryos if e.hatching_status and e.hatching_status.get("detected"))

    lines.append("")
    lines.append(f"Summary: {active} active, {hatched} hatched, {len(embryos) - active} skipped")

    return "\n".join(lines)


@tool(
    name="analyze_corrections",
    description=(
        "Analyze user corrections from interaction logs to identify patterns in agent mistakes"
    ),
    category=ToolCategory.DATA,
)
def analyze_corrections(limit: int = 50, context: dict | None = None) -> str:
    """Analyze correction patterns"""
    agent, err = require_agent(context)
    if err:
        return err

    logger, err = require_interaction_logger(agent)
    if err:
        return err

    interactions = logger.load_session_interactions()

    if not interactions:
        return "No interactions recorded yet."

    corrections = [i for i in interactions if i.was_corrected]

    if not corrections:
        return f"No corrections detected in {len(interactions)} interactions."

    lines = [
        f"Correction Analysis ({len(corrections)} corrections in"
        f" {len(interactions)} interactions):",
        "",
    ]

    indicator_counts: dict[str, int] = {}
    tool_corrections: dict[str, int] = {}

    for corr in corrections[:limit]:
        for indicator in corr.correction_indicators:
            indicator_counts[indicator] = indicator_counts.get(indicator, 0) + 1

        for tc in corr.tool_calls:
            tool_corrections[tc.tool_name] = tool_corrections.get(tc.tool_name, 0) + 1

    lines.append("Common correction indicators:")
    for indicator, count in sorted(indicator_counts.items(), key=lambda x: -x[1])[:5]:
        lines.append(f"  '{indicator}': {count} times")

    lines.append("")
    lines.append("Tools frequently followed by corrections:")
    for tool_name, count in sorted(tool_corrections.items(), key=lambda x: -x[1])[:5]:
        lines.append(f"  {tool_name}: {count} times")

    lines.append("")
    lines.append("Recent correction examples:")
    for corr in corrections[-3:]:
        lines.append(f"  - '{corr.user_prompt[:50]}...'")
        if corr.correction_prompt:
            lines.append(f"    Correction: '{corr.correction_prompt[:50]}...'")

    return "\n".join(lines)


@tool(
    name="export_interaction_log",
    description="Export interaction logs for external analysis",
    category=ToolCategory.DATA,
)
def export_interaction_log(format: str = "summary", context: dict | None = None) -> str:
    """Export interaction log"""
    agent, err = require_agent(context)
    if err:
        return err

    logger, err = require_interaction_logger(agent)
    if err:
        return err

    if format == "jsonl_path":
        return f"Interaction log file: {logger.log_file}"

    interactions = logger.load_session_interactions()

    if not interactions:
        return "No interactions recorded."

    if format == "summary":
        stats = logger.get_session_stats()
        lines = [
            f"Session: {logger.session_id}",
            f"Log file: {logger.log_file}",
            f"Total interactions: {stats['total_interactions']}",
            f"Tool calls: {stats['tool_calls']}",
            f"Corrections: {stats['corrections']} ({stats['correction_rate']:.1%})",
            f"Errors: {stats['errors']}",
        ]
        return "\n".join(lines)

    elif format == "detailed":
        lines = [f"Detailed Log ({len(interactions)} interactions):", ""]

        for i, inter in enumerate(interactions[-20:], 1):
            lines.append(f"{i}. [{inter.timestamp.strftime('%H:%M:%S')}]")
            lines.append(f"   User: {inter.user_prompt[:60]}...")
            lines.append(f"   Tools: {[tc.tool_name for tc in inter.tool_calls]}")
            if inter.was_corrected:
                lines.append(f"   CORRECTED: {inter.correction_indicators}")
            lines.append("")

        return "\n".join(lines)

    return f"Unknown format: {format}. Use 'summary', 'detailed', or 'jsonl_path'"


@tool(
    name="import_embryos_from_session",
    description="""Import embryos (positions, calibration, settings) from another session into
the current experiment.
Use when user wants to start a fresh session but keep embryo positions from a previous
session (e.g., "import embryos from last session", "load embryos from session X").
This imports positions and calibration data but NOT conversation history or detection
results - it's a fresh start with known embryos.
Use list_sessions or /sessions first to find the session_id to import from.""",
    category=ToolCategory.DATA,
    examples=[
        ToolExample("Import embryos from session abc123", {"session_id": "abc123"}),
        ToolExample(
            "Load embryos from previous session, replacing current ones",
            {"session_id": "abc123", "clear_existing": True},
        ),
    ],
)
def import_embryos_from_session(
    session_id: str, clear_existing: bool = False, context: dict | None = None
) -> str:
    """
    Import embryos from another session.

    Parameters
    ----------
    session_id : str
        Session ID to import embryos from (use list_sessions to find IDs)
    clear_existing : bool
        If True, replace all current embryos. If False, add to existing (skip duplicates).
    context : dict
        Execution context
    """
    agent, err = require_agent(context)
    if err:
        return err

    result = agent.import_embryos_from_session(session_id=session_id, clear_existing=clear_existing)

    if not result.get("success"):
        return f"Import failed: {result.get('error', 'Unknown error')}"

    lines = [
        f"✓ Imported embryos from session {session_id}",
        f"  Imported: {len(result['imported'])} embryo(s)",
    ]

    if result["imported"]:
        lines.append(f"    {', '.join(result['imported'])}")

    if result["skipped"]:
        lines.append(f"  Skipped (already exist): {len(result['skipped'])}")
        lines.append(f"    {', '.join(result['skipped'])}")

    if result.get("errors"):
        lines.append(f"  Errors: {len(result['errors'])}")
        for err in result["errors"]:
            lines.append(f"    - {err}")

    return "\n".join(lines)


@tool(
    name="list_sessions",
    mutates=False,
    description="""List available sessions with their IDs, embryo counts, message counts,
and last active times.
Use when user asks "show sessions", "what sessions exist", or needs to pick a session to
resume or import from. Returns ALL sessions — do NOT filter by embryo count. Sessions are
valuable for conversation history too.""",
    category=ToolCategory.DATA,
    examples=[
        ToolExample("Show available sessions", {}),
        ToolExample("List recent sessions", {"limit": 5}),
    ],
)
def list_sessions(limit: int = 20, context: dict | None = None) -> str:
    """
    List available sessions.

    Parameters
    ----------
    limit : int
        Maximum number of sessions to show (default: 20)
    context : dict
        Execution context
    """
    agent, err = require_agent(context)
    if err:
        return err

    all_sessions = agent.list_sessions()

    if not all_sessions:
        return "No sessions found."

    sessions = all_sessions[:limit]
    total = len(all_sessions)

    lines = [f"Available Sessions ({total} total):", ""]
    lines.append(f"{'ID':<40} {'Embryos':<8} {'Messages':<10} {'Last Active'}")
    lines.append("-" * 80)

    for s in sessions:
        session_id = s.get("session_id", "unknown")[:38]
        embryo_count = s.get("embryo_count", 0)
        msg_count = s.get("message_count", 0)
        last_active = s.get("last_active", "")
        if last_active:
            # Format datetime string
            try:
                from datetime import datetime

                dt = datetime.fromisoformat(last_active.replace("Z", "+00:00"))
                last_active = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                last_active = last_active[:16]

        lines.append(f"{session_id:<40} {embryo_count:<8} {msg_count:<10} {last_active}")

    if total > limit:
        lines.append(f"  ... and {total - limit} more (use limit= to see more)")

    lines.append("")
    lines.append("To resume a session (full history + state): /resume <session_id>")
    lines.append(
        "To import only embryo positions into current session:"
        " import_embryos_from_session(session_id)"
    )

    return "\n".join(lines)
