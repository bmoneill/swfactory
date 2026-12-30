import pytest

from factory.agents.prompts import PromptError, all_roles, load_prompt, render, substitute
from factory.agents.tools import TOOLS, ToolContext, execute
from factory.sandbox.local import LocalSandbox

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


@pytest.fixture
def search(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = ToolContext(fx=None, target="t", role="implement", run_id="r", actor="agent:implement:r", sandbox=LocalSandbox(ws))
    return ws, lambda **a: execute("search", a, ctx, ["search"])


def test_search_skips_dependency_directories(search):
    ws, run = search
    for name in (".venv/lib/dep.py", "node_modules/x/index.js", "src/app.py"):
        (ws / name).parent.mkdir(parents=True)
        (ws / name).write_text("needle\n" * (300 if name != "src/app.py" else 1))
    assert run(pattern="needle") == ("src/app.py:1:needle", False)
    assert run(pattern="needle", path=".venv")[0].startswith(".venv/lib/dep.py:1:")  # unless asked for by name


def test_search_in_one_file(search):
    ws, run = search
    (ws / "src").mkdir()
    (ws / "src" / "app.py").write_text("a\nneedle\n")
    (ws / "src" / "other.py").write_text("needle\n")
    assert run(pattern="needle", path="src/app.py") == ("src/app.py:2:needle", False)
    assert run(pattern="nothing", path="src/app.py") == ("no matches", False)
    out, err = run(pattern="needle", path="src/gone.py")
    assert err and "does not exist" in out


def test_search_does_not_follow_links_out_of_the_workspace(search, tmp_path):
    ws, run = search
    (tmp_path / "secret").mkdir()
    (tmp_path / "secret" / "key.txt").write_text("needle\n")
    (ws / "file").symlink_to(tmp_path / "secret" / "key.txt")
    (ws / "dir").symlink_to(tmp_path / "secret")
    assert run(pattern="needle") == ("no matches", False)
    for path in ("file", "dir", "dir/key.txt"):
        out, err = run(pattern="needle", path=path)
        assert err and "escapes" in out
