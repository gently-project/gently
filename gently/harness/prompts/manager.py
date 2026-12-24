"""
PromptManager - System prompt construction and context summarization.

Extracted from agent.py to separate prompt-building logic from
conversation mechanics and session persistence.
"""

import asyncio
import json
import logging
from datetime import datetime
from typing import Any

from gently.settings import settings

from ..plan_mode.prompt import build_plan_prompt
from ..resolution_mode.prompt import build_resolution_prompt
from ..tools.registry import get_tool_registry
from .templates import build_live_state, build_system_prompt

logger = logging.getLogger(__name__)

# A note's heading says who is speaking: Opus 5.6 can pass over a system
# message that does not name its source.
MODE_HEADING = "# Mode (set by Gently, the application; it holds until the next one)"
STATE_HEADING = "# Live state (reported by Gently, the application; the newest report is current)"

# The tools a mode runs. Run mode is not here: it runs them all.
MODE_TOOLS: dict[str, frozenset[str]] = {
    # Resolution mode is paperwork — no microscope, no acquisition,
    # no plan editing. Just memory recall, lifecycle decisions,
    # spec application, and the escape-hatch listing.
    "resolution": frozenset(
        {
            # Lifecycle (transitions out of resolution mode)
            "attach_session_to_plan",
            "mark_session_standalone",
            "detach_session_from_plan",
            "mark_plan_item_status",
            # Plan application
            "apply_plan_acquisition_spec",
            # Context recall
            "recall_campaigns",
            "recall_learnings",
            "recall_observations",
            "recall_context",
            "recall_sibling_sessions",
            "summarize_campaign_history",
            # Escape hatches
            "list_imaging_candidates",
            "ask_user_choice",
        }
    ),
    "plan": frozenset(
        {
            "write_plan",
            "write_imaging_spec",
            "create_campaign",
            "create_plan_item",
            "update_plan_item",
            "link_plan_items",
            "propose_plan",
            "get_plan_status",
            "get_plan_item",
            "move_plan_item",
            "delete_plan_item",
            "reorder_plan_items",
            "update_phase",
            "delete_phase",
            "export_plan",
            "query_lab_history",
            "check_hardware_capability",
            "search_literature",
            "search_strains",
            "validate_plan",
            "batch_update_status",
            "batch_update_spec",
            "snapshot_plan",
            "list_plan_versions",
            "restore_plan_version",
            "save_plan_template",
            "list_templates",
            "apply_template",
            "ask_user_choice",
        }
    ),
}


class PromptManager:
    """
    Builds the system prompt, the notes that carry the mode and the live
    state, the tool list, and context summaries for session awareness.

    Does not hold back-references to agent — receives data as parameters.
    """

    def __init__(self, claude_client, model):
        self.claude = claude_client
        self.model = model

        # Context summary caching
        self._context_summary_cache: str | None = None
        self._context_summary_time: datetime | None = None
        self._context_summary_ttl: int = 300  # 5 minutes

        # Memory awareness caching
        self._memory_awareness_cache: str | None = None
        self._memory_awareness_time: datetime | None = None
        self._memory_awareness_ttl: int = 600  # 10 minutes

        # Set by agent after construction
        self.context_store = None
        self.memory = None  # AgentMemory instance

    def update_system_prompt(self, client) -> str:
        """The system prompt: what stays true for a whole conversation, in
        every mode. The mode and the experiment's state are ``state_notes``."""
        return build_system_prompt(microscope=client)

    def state_notes(
        self, experiment, client, mode: str, context_summary: str | None = None, perceiver=None
    ) -> dict[str, str]:
        """What the model is told at the start of a turn, as heading -> text:
        the mode it is in, and the experiment's live state. The conversation
        sends a note when it differs from the last one under its heading
        (``ConversationManager.begin_turn``).

        Parameters
        ----------
        experiment : ExperimentState
            Current experiment state
        client : MicroscopeClient or None
            Microscope client for connection status
        mode : str
            Current mode ("run", "plan" or "resolution")
        context_summary : str, optional
            AI-generated context summary
        """
        if mode in MODE_TOOLS:
            build = build_plan_prompt if mode == "plan" else build_resolution_prompt
            mode_text = (
                f"{mode.capitalize()} mode. Until the mode changes, the instructions below "
                "take the place of the role the system prompt gives you.\n"
                "Only these tools run in this mode, and a call to any other is refused: "
                f"{', '.join(sorted(MODE_TOOLS[mode]))}.\n\n{build()}"
            )
        else:
            mode_text = (
                "Run mode. The system prompt applies as written, and every tool is "
                "available. Instructions an earlier mode gave no longer apply."
            )

        connection_status = (
            {"device_layer": client.is_connected, "sam_detection": client.has_sam}
            if client
            else None
        )
        return {
            MODE_HEADING: mode_text,
            STATE_HEADING: build_live_state(
                experiment,
                connection_status,
                context_summary,
                memory_awareness=self.get_cached_memory_awareness(),
                perceiver=perceiver,
                active_plan_summary=self.get_active_plan_summary() if mode == "plan" else None,
            ),
        }

    def get_tools(self) -> list:
        """The Claude tool schemas: every tool, in every mode, connected or
        not. The list is part of what the cache and the thinking blocks are
        bound to, so a mode narrows it by refusing the call (``tool_refusal``)
        and a tool with no microscope answers that it has none."""
        return get_tool_registry().get_claude_schemas(has_microscope=True)

    @staticmethod
    def tool_refusal(mode: str, tool_name: str) -> str | None:
        """Why the model may not run this tool in this mode, or None."""
        allowed = MODE_TOOLS.get(mode)
        if allowed is None or tool_name in allowed:
            return None
        return (
            f"'{tool_name}' does not run in {mode} mode. "
            f"The tools of this mode are: {', '.join(sorted(allowed))}."
        )

    def get_cached_memory_awareness(self) -> str:
        """Get memory awareness summary with caching (10-minute TTL)."""
        if not self.memory:
            return ""
        now = datetime.now()
        if (
            self._memory_awareness_cache is None
            or self._memory_awareness_time is None
            or (now - self._memory_awareness_time).total_seconds() > self._memory_awareness_ttl
        ):
            self._memory_awareness_cache = self.memory.get_awareness_summary()
            self._memory_awareness_time = now
        return self._memory_awareness_cache

    def get_active_plan_summary(self) -> str | None:
        """Get a summary of the active experimental plan, if any."""
        if not self.context_store:
            return None
        try:
            campaigns = self.context_store.get_root_campaigns()
            if not campaigns:
                return None
            lines = []
            for campaign in campaigns:
                status = self.context_store.get_plan_status(campaign.id)
                if status["total"] == 0:
                    continue
                lines.append(
                    f"Campaign: {campaign.description}"
                    f" ({status['completed']}/{status['total']} items done)"
                )
                if status["next_actions"]:
                    lines.append(
                        "  Next: " + ", ".join(a.title for a in status["next_actions"][:3])
                    )
                if status["pending_decisions"]:
                    lines.append(
                        "  Decisions pending: "
                        + ", ".join(d.title for d in status["pending_decisions"])
                    )
            return "\n".join(lines) if lines else None
        except Exception:
            return None

    def gather_context_data(self, experiment, timelapse_orch, timeline_mgr) -> dict:
        """
        Gather raw context data for summarization.

        Parameters
        ----------
        experiment : ExperimentState
            Current experiment state
        timelapse_orch : TimelapseOrchestrator or None
            Timelapse orchestrator for status
        timeline_mgr : TimelineManager or None
            Timeline manager for recent events

        Returns
        -------
        dict
            Context data including timelapse status, events, and detections
        """
        data: dict[str, Any] = {
            "current_time": datetime.now().isoformat(),
            "timelapse_status": None,
            "recent_events": [],
            "recent_detections": [],
            "detection_reasoning": [],
        }

        if timelapse_orch:
            try:
                status = timelapse_orch.get_status()
                data["timelapse_status"] = {
                    "state": status.status.value if status.status else "unknown",
                    "total_timepoints": status.total_timepoints or 0,
                    "started_at": status.started_at.isoformat() if status.started_at else None,
                    "embryo_count": len(status.embryos) if status.embryos else 0,
                }
            except Exception as e:
                logger.debug(f"Could not get timelapse status: {e}")

        if timeline_mgr:
            try:
                events = timeline_mgr.get_events(limit=20, session_id="current")
                data["recent_events"] = [
                    {
                        "type": e.event_subtype,
                        "time": e.timestamp.isoformat(),
                        "embryo": e.embryo_id,
                        "detector": e.detector_name,
                        "timepoint": e.timepoint,
                        "confidence": e.confidence,
                    }
                    for e in events
                ]
            except Exception as e:
                logger.debug(f"Could not get timeline events: {e}")

        try:
            for embryo_id, embryo_state in experiment.embryos.items():
                if not hasattr(embryo_state, "detection_results"):
                    continue
                for detector_name, results in embryo_state.detection_results.items():
                    recent_results = results[-3:] if len(results) > 3 else results
                    for r in recent_results:
                        if r.get("detected"):
                            data["recent_detections"].append(
                                {
                                    "detector": detector_name,
                                    "embryo": embryo_id,
                                    "timepoint": r.get("timepoint"),
                                    "confidence": r.get("confidence"),
                                }
                            )
                            if r.get("reasoning"):
                                data["detection_reasoning"].append(
                                    {
                                        "detector": detector_name,
                                        "embryo": embryo_id,
                                        "timepoint": r.get("timepoint"),
                                        "reasoning": r.get("reasoning")[:500],
                                    }
                                )
        except Exception as e:
            logger.debug(f"Could not get detection results: {e}")

        return data

    async def generate_context_summary(self, experiment, timelapse_orch, timeline_mgr) -> str:
        """
        Generate concise context summary using Haiku.

        Parameters
        ----------
        experiment : ExperimentState
        timelapse_orch : TimelapseOrchestrator or None
        timeline_mgr : TimelineManager or None

        Returns
        -------
        str
            Brief context summary (2-3 sentences)
        """
        raw_data = self.gather_context_data(experiment, timelapse_orch, timeline_mgr)

        has_timelapse = raw_data["timelapse_status"] is not None
        has_events = len(raw_data["recent_events"]) > 0
        has_detections = len(raw_data["recent_detections"]) > 0

        if not (has_timelapse or has_events or has_detections):
            return ""

        prompt = f"""Summarize the current microscopy session state in 2-3 sentences for
another AI assistant. Focus on: timelapse status (is it running, completed, or idle?),
time since last activity, and notable detections. Be factual and concise.

Raw session data:
{json.dumps(raw_data, indent=2, default=str)}

Write a brief status summary. Examples:
- "Timelapse completed 10h ago with 233 timepoints. Hatching was detected at timepoints
  175-193 with HIGH confidence."
- "Timelapse is currently running for embryo_1 at timepoint 45. No detections yet."
- "No active timelapse. Last session had 50 timepoints, with comma stage detected at t=30."
"""

        try:
            response = await asyncio.to_thread(
                self.claude.messages.create,
                model=settings.models.fast,
                max_tokens=2000,
                output_config={"effort": "low"},
                messages=[{"role": "user", "content": prompt}],
            )
            return "".join(getattr(b, "text", "") for b in response.content).strip()
        except Exception as e:
            logger.warning(f"Failed to generate context summary: {e}")
            return ""

    async def get_cached_context_summary(self, experiment, timelapse_orch, timeline_mgr) -> str:
        """
        Get context summary with caching (5-minute TTL).

        Parameters
        ----------
        experiment : ExperimentState
        timelapse_orch : TimelapseOrchestrator or None
        timeline_mgr : TimelineManager or None

        Returns
        -------
        str
            Cached or newly generated context summary
        """
        now = datetime.now()
        if (
            self._context_summary_cache is None
            or self._context_summary_time is None
            or (now - self._context_summary_time).total_seconds() > self._context_summary_ttl
        ):
            self._context_summary_cache = await self.generate_context_summary(
                experiment, timelapse_orch, timeline_mgr
            )
            self._context_summary_time = now
        return self._context_summary_cache

    def invalidate_context_cache(self):
        """Invalidate the context summary and memory awareness caches."""
        self._context_summary_cache = None
        self._context_summary_time = None
        self._memory_awareness_cache = None
        self._memory_awareness_time = None

    def get_cached_system_prompt(self, system_prompt: str) -> list:
        """Get system prompt formatted for Anthropic prompt caching.

        Parameters
        ----------
        system_prompt : str
            The system prompt text

        Returns
        -------
        list
            Prompt formatted with cache_control for prompt caching
        """
        return [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral", "ttl": "1h"},
            }
        ]
