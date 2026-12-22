"""
Tests for PromptManager: tool selection, caching, and context data gathering.
"""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from gently.harness.prompts.manager import PromptManager

# ===========================================================================
# Tool Selection
# ===========================================================================


class TestToolSelection:
    """One tool list in every mode; a mode narrows what may run, not what is sent."""

    @pytest.fixture
    def mgr(self):
        return PromptManager(claude_client=MagicMock(), model="test-model")

    def test_the_tool_list_is_a_list(self, mgr):
        assert isinstance(mgr.get_tools(), list)

    def test_run_mode_refuses_nothing(self, mgr):
        assert mgr.tool_refusal("run", "acquire_volume") is None

    def test_a_mode_runs_only_its_own_tools(self, mgr):
        assert mgr.tool_refusal("plan", "create_campaign") is None
        assert mgr.tool_refusal("resolution", "mark_session_standalone") is None
        for mode in ("plan", "resolution"):
            refused = mgr.tool_refusal(mode, "acquire_volume")
            assert refused and mode in refused and "ask_user_choice" in refused

    def test_every_tool_a_mode_names_is_one_the_model_is_sent(self, mgr):
        # The registry fills as tool modules are imported. Alone, this test
        # saw whatever had been imported so far and passed on a subset; in the
        # suite it saw everything (#143). Import them all, so it checks the
        # same thing in any order.
        import importlib
        import pkgutil

        import gently.app.tools as tools_pkg
        from gently.harness.prompts.manager import MODE_TOOLS

        for mod in pkgutil.iter_modules(tools_pkg.__path__):
            importlib.import_module(f"gently.app.tools.{mod.name}")

        sent = {t["name"] for t in mgr.get_tools()}
        assert "create_campaign" in sent, "the tool list offered nothing to check"
        for mode, names in MODE_TOOLS.items():
            assert names <= sent, f"{mode} mode names tools nobody registered: {names - sent}"


# ===========================================================================
# Memory Awareness Caching
# ===========================================================================


class TestMemoryCaching:
    """PromptManager caches memory awareness with TTL."""

    def test_no_memory_returns_empty(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        assert mgr.get_cached_memory_awareness() == ""

    def test_caches_result(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        memory = MagicMock()
        memory.get_awareness_summary.return_value = "I know things"
        mgr.memory = memory

        result1 = mgr.get_cached_memory_awareness()
        mgr.get_cached_memory_awareness()
        assert result1 == "I know things"
        # Should only call once (cached)
        assert memory.get_awareness_summary.call_count == 1

    def test_invalidate_cache(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        memory = MagicMock()
        memory.get_awareness_summary.return_value = "cached"
        mgr.memory = memory

        mgr.get_cached_memory_awareness()
        mgr.invalidate_context_cache()
        mgr.get_cached_memory_awareness()
        assert memory.get_awareness_summary.call_count == 2


# ===========================================================================
# Context Data Gathering
# ===========================================================================


class TestContextDataGathering:
    """PromptManager gathers raw context for summarization."""

    def test_empty_context(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        from gently.harness.state import ExperimentState

        exp = ExperimentState()
        data = mgr.gather_context_data(exp, None, None)
        assert data["timelapse_status"] is None
        assert data["recent_events"] == []
        assert data["recent_detections"] == []

    def test_with_detections(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        from gently.harness.state import ExperimentState

        exp = ExperimentState()
        exp.add_embryo("e1")
        exp.embryos["e1"].add_detection_result(
            "comma",
            {
                "timepoint": 50,
                "detected": True,
                "confidence": "HIGH",
                "reasoning": "Clear comma shape",
            },
        )
        data = mgr.gather_context_data(exp, None, None)
        assert len(data["recent_detections"]) == 1
        assert data["recent_detections"][0]["detector"] == "comma"

    def test_with_timelapse(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        from gently.harness.state import ExperimentState

        exp = ExperimentState()

        # Mock timelapse orchestrator
        mock_orch = MagicMock()
        status = MagicMock()
        status.status.value = "running"
        status.total_timepoints = 50
        status.started_at = datetime.now()
        status.embryos = ["e1"]
        mock_orch.get_status.return_value = status

        data = mgr.gather_context_data(exp, mock_orch, None)
        assert data["timelapse_status"] is not None
        assert data["timelapse_status"]["state"] == "running"


# ===========================================================================
# Prompt Caching Format
# ===========================================================================


class TestPromptCaching:
    """get_cached_system_prompt formats for Anthropic prompt caching."""

    def test_returns_list_with_cache_control(self):
        mgr = PromptManager(claude_client=MagicMock(), model="test")
        result = mgr.get_cached_system_prompt("You are a microscopy agent.")
        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["type"] == "text"
        assert "cache_control" in result[0]
        assert result[0]["text"] == "You are a microscopy agent."
