import pytest

from factory.agents.prompts import PromptError, all_roles, load_prompt, render, substitute
from factory.agents.tools import TOOLS

VARS = {"target": "t", "test_cmd": "pytest", "max_steps": 10, "protected_paths": "none"}
WRITE_TOOLS = {"write_file", "apply_patch", "run_command"}


def test_all_prompts_load_and_render():
    assert set(all_roles()) >= {"triage", "implement", "review", "retro"}
    for r in all_roles():
        p = render(r, VARS, {"Extra": "x"})
        assert "Trust boundary" in p.system and "{{" not in p.system
        assert p.version >= 1 and p.path.endswith(f"{r}.md")
        assert set(p.tools) <= set(TOOLS), (r, set(p.tools) - set(TOOLS))


def test_missing_variable_fails_loudly():
    with pytest.raises(PromptError):
        substitute("hello {{nope}}", VARS)


def test_role_allowlists_respect_remit():
    for r in ("triage", "review", "retro"):
        assert not (set(load_prompt(r).tools) & WRITE_TOOLS), r
    assert "dismiss_feedback" not in load_prompt("implement").tools
    assert "create_issue" not in load_prompt("review").tools
    for r in all_roles():
        assert "give_feedback" in load_prompt(r).tools and "finish" in load_prompt(r).tools


def test_no_tool_references_gate_states():
    import inspect
    import factory.agents.tools as t
    src = inspect.getsource(t)
    assert "Status.ACCEPTED" not in src and "Status.MERGED" not in src
