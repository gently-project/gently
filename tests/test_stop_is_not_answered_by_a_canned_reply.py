"""'stop' typed to the agent is the agent's to act on.

It used to be answered without the model: "Acquisition paused", having set a
status field nothing reads and stopped nothing. The run went on.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from gently.harness.conversation import ConversationManager
from gently.harness.state import ExperimentState


@pytest.mark.parametrize("word", ["stop", "pause", "halt", "Stop"])
def test_stop_goes_to_the_model(word: str) -> None:
    conversation = ConversationManager(None, "a-model", None)
    experiment = ExperimentState()
    reply = conversation.try_quick_response(word, experiment, "run", lambda: None, lambda: None)
    assert reply is None


def test_the_summary_does_not_call_a_run_idle() -> None:
    """The summary carried a status that was "idle" whatever the run was doing,
    and a duration that began again every 24 hours."""
    experiment = ExperimentState()
    experiment.start_time = datetime.now() - timedelta(hours=26, minutes=5)
    summary = experiment.get_summary()
    assert "idle" not in summary
    assert "Duration: 26h 5m" in summary
