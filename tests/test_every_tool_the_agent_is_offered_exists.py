"""The prompts name only tools the registry holds, and a tool reads only what
the agent has.

Four tools were offered to the model for months that could not run: two called
agent methods that had been deleted, two read a list nothing filled. The system
prompt recommended them by name.
"""

import ast
import inspect
import re
import textwrap

import pytest

import gently.app.tools  # noqa: F401  (fills the registry)
import gently.harness.plan_mode.tools  # noqa: F401
from gently.harness.prompts import manager
from gently.harness.tools.registry import get_tool_registry

# Backticked snake_case words in the prompts that are parameters or modes.
NOT_TOOLS = {
    "exposure_ms",
    "galvo_amplitude",
    "num_slices",
    "piezo_amplitude",
    "tactic_id",
    "expression_monitoring",
    "pre_terminal_monitoring",
}


def _registered() -> set[str]:
    return {t.name for t in get_tool_registry().list_all()}


def _prompts() -> dict[str, str]:
    from gently.hardware import load_hardware
    from gently.harness.plan_mode.prompt import build_plan_prompt
    from gently.harness.prompts.templates import build_system_prompt
    from gently.harness.resolution_mode.prompt import build_resolution_prompt
    from gently.harness.state import ExperimentState
    from gently.organisms import load_organism

    load_organism("celegans")
    load_hardware("dispim")
    return {
        "run": build_system_prompt(ExperimentState(), None),
        "plan": build_plan_prompt(),
        "resolution": build_resolution_prompt(),
    }


@pytest.mark.parametrize("mode", ["run", "plan", "resolution"])
def test_a_prompt_names_only_registered_tools(mode):
    named = set(re.findall(r"`([a-z]+(?:_[a-z0-9]+)+)(?:\([^`]*\))?`", _prompts()[mode]))
    assert len(named) > 3, "the prompt stopped naming tools in backticks; this test reads nothing"
    unknown = named - _registered() - NOT_TOOLS
    assert not unknown, (
        f"the {mode} prompt names {sorted(unknown)}, which the registry does not hold "
        "(a parameter or mode name belongs in NOT_TOOLS)"
    )


@pytest.mark.parametrize("allow_list", ["plan_tool_names", "resolution_tool_names"])
def test_a_mode_allows_only_registered_tools(allow_list):
    # get_tools_for_mode filters the registry by these names, so one that is
    # misspelt or deleted drops out of the mode without a sound.
    names = None
    for node in ast.walk(ast.parse(inspect.getsource(manager))):
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", None) == allow_list:
            names = set(ast.literal_eval(node.value))
    assert names, f"{allow_list} is no longer a set literal in prompts/manager.py"
    assert not names - _registered()


def test_a_tool_reads_only_what_the_agent_has():
    from gently.app.agent import MicroscopyAgent

    has = set(dir(MicroscopyAgent))
    for node in ast.walk(ast.parse(inspect.getsource(MicroscopyAgent))):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
            and getattr(node.value, "id", None) == "self"
        ):
            has.add(node.attr)

    missing = []
    for t in get_tool_registry().list_all():
        if t.name == "execute_plan_item":  # reads a detector registry; rewritten in #382
            continue
        tree = ast.parse(textwrap.dedent(inspect.getsource(inspect.unwrap(t.handler))))
        for node in ast.walk(tree):
            attr = None
            if isinstance(node, ast.Attribute) and getattr(node.value, "id", None) == "agent":
                attr = node.attr
            elif (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", None) in ("getattr", "hasattr")
                and len(node.args) >= 2
                and getattr(node.args[0], "id", None) == "agent"
                and isinstance(node.args[1], ast.Constant)
            ):
                attr = node.args[1].value
            if attr is not None and attr not in has:
                missing.append(f"{t.name}: agent.{attr}")
    assert not missing, f"tools read attributes MicroscopyAgent never has: {missing}"
