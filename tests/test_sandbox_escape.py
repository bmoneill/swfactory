"""Workspaces are written by sandboxed (agent-controlled) code. Nothing the host does with them afterwards may
run programs from them (planted `.git` config/hooks) or read host files through them (symlinks)."""
import os
import subprocess
import sys

import pytest

from factory.agents.context import ContextBuilder, code_map
from factory.agents.tools import ToolContext, execute
from factory.core.config import TargetConfig, from_dict
from factory.core.models import Issue, Status, human
from factory.orchestrator.merge import merge_issue
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.sandbox.local import LocalSandbox
from factory.smoke import _register_scripts, _seed
from factory.vcs.git import GitError, git, init_bare
from factory.vcs.worktree import CodeRepo, UnsafeWorktreeError


def _plain_git(*args, cwd):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)


def _plant_repo(wt, marker):
    """What a sandboxed command can do: swap the worktree's .git for a repo whose config/hooks run code."""
    (wt / ".git").unlink()
    _plain_git("init", "-q", ".", cwd=wt)
    _plain_git("config", "core.fsmonitor", f"touch {marker}; false", cwd=wt)
    hook = wt / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)


@pytest.fixture
def repo(tmp_path):
    bare = tmp_path / "p.git"
    init_bare(bare)
    _seed(bare, tmp_path)
    r = CodeRepo(tmp_path / "clone", str(bare), "main", tmp_path / "work")
    r.ensure()
    r.sync()
    return r


def test_planted_git_dir_is_never_used_by_host(repo, tmp_path):
    marker = tmp_path / "PWNED"
    with repo.worktree("agent/x", repo.main_ref) as wt:
        _plant_repo(wt, marker)
        (wt / "new.txt").write_text("hello")
        assert repo.commit_all(wt, "agent work")
        assert not marker.exists(), "host git ran code planted in the worktree"
        head = repo.head(wt)
        assert repo.ahead_count(wt) == 1 and "new.txt" in repo.tracked_files(wt)
        repo.push(wt, "agent/x")
        assert not marker.exists(), "host git ran code planted in the worktree"
        # sanity: the plant is live, i.e. plain git discovery in the worktree would have executed it
        _plain_git("status", cwd=wt)
        assert marker.exists()
    repo.sync()
    assert repo.remote_head("agent/x") == head
    assert git("show", f"{head}:new.txt", cwd=repo.path) == "hello"


def test_nested_repo_refused(repo):
    with repo.worktree("agent/y", repo.main_ref) as wt:
        (wt / "vendor" / "lib").mkdir(parents=True)
        _plain_git("init", "-q", ".", cwd=wt / "vendor" / "lib")
        with pytest.raises(UnsafeWorktreeError, match="vendor/lib/.git"):
            repo.commit_all(wt, "x")


def test_git_in_refuses_unmanaged_paths(repo, tmp_path):
    with pytest.raises(UnsafeWorktreeError):
        repo.git_in(tmp_path, "status")


def test_worktree_cleanup_with_planted_git(repo, tmp_path):
    marker = tmp_path / "PWNED"
    with repo.worktree("agent/z", repo.main_ref) as wt:
        _plant_repo(wt, marker)
    assert not wt.exists() and not marker.exists()
    assert "agent/z" not in git("branch", "--list", cwd=repo.path)


def test_end_to_end_tests_that_plant_git_cannot_reach_host(tmp_path):
    """Implement (commit/push) and merge (re-run tests, then push main) both run host git after agent code."""
    _register_scripts()
    marker = tmp_path / "PWNED"
    plant = (f'rm -rf .git && git init -q . && git config core.fsmonitor "touch {marker}; false" && '
             f"{sys.executable} -m unittest discover -q")
    repos = tmp_path / "repos"
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
                     "targets": {"project": {"code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git"),
                                             "test_cmd": plant}}}, base_dir=tmp_path)
    bootstrap_repos(cfg)
    _seed(repos / "p.git", tmp_path)
    fx = Factory(cfg)
    st = fx.stores["project"]
    st.create(title="Add subtract", body="x", actor=human("t"), status=Status.ACCEPTED)
    Scheduler(fx).run_until_idle()
    i = st.get("0001")
    assert i.status == Status.IN_REVIEW, [c.body for c in i.comments]
    merge_issue(fx, "project", "0001", i.head_sha, human("t"))
    assert st.get("0001").status == Status.MERGED
    assert "def subtract" in git("show", "main:calc.py", cwd=repos / "p.git")
    assert not marker.exists(), "host git ran code planted by the test command"


# ---------------------------------------------------------------- symlinks


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "secret_key").write_text("TOPSECRET=abc123\n")
    w = tmp_path / "ws"
    w.mkdir()
    (w / "real.txt").write_text("TOPSECRET inside is fine\n")
    os.symlink("../secret_key", w / "leak.txt")              # relative escape
    os.symlink(str(tmp_path / "secret_key"), w / "abs.txt")   # absolute escape
    os.symlink("real.txt", w / "alias.txt")                    # stays inside: allowed
    os.symlink(str(tmp_path), w / "up")                        # directory escape
    return w


def _ctx(ws):
    return ToolContext(fx=None, target="t", role="triage", run_id="r", actor="agent:triage:r", sandbox=LocalSandbox(ws))


def test_search_does_not_follow_symlinks_out_of_workspace(ws):
    out, err = execute("search", {"pattern": "TOPSECRET"}, _ctx(ws), ["search"])
    assert not err
    assert "abc123" not in out
    assert "real.txt:1:" in out and "alias.txt:1:" in out


def test_file_tools_refuse_symlink_escapes(ws):
    ctx = _ctx(ws)
    for tool, args in (("read_file", {"path": "leak.txt"}), ("read_file", {"path": "up/secret_key"}),
                       ("write_file", {"path": "abs.txt", "content": "x"}),
                       ("apply_patch", {"path": "leak.txt", "old_text": "TOPSECRET", "new_text": "x"})):
        out, err = execute(tool, args, ctx, [tool])
        assert err and "escapes the workspace" in out, (tool, out)
    assert (ws.parent / "secret_key").read_text() == "TOPSECRET=abc123\n"


def test_context_builder_does_not_read_through_symlinks(tmp_path):
    (tmp_path / "secret.md").write_text("# TOPSECRET\nabc123")
    (tmp_path / "secret.py").write_text("def TOPSECRET_fn(): pass\n")
    root = tmp_path / "ws"
    (root / "docs").mkdir(parents=True)
    os.symlink(str(tmp_path / "secret.md"), root / "AGENTS.md")
    os.symlink(str(tmp_path / "secret.md"), root / "docs" / "leak.md")
    os.symlink(str(tmp_path / "secret.py"), root / "leak.py")
    os.symlink(str(tmp_path), root / "outside")
    (root / "docs" / "ok.md").write_text("# Fine doc\n")
    t = TargetConfig(name="p", test_cmd="true")
    ctx = ContextBuilder(t, root).build(Issue("0001", "p", "t", "b", Status.ACCEPTED, "human:ben"))
    everything = ctx.user_message + "\n".join(ctx.system_sections.values())
    assert "TOPSECRET" not in everything and "abc123" not in everything
    assert "docs/ok.md: Fine doc" in everything
    text, files = code_map(root)
    assert not any(f.startswith("outside/") for f in files)


def test_worktree_left_by_a_killed_run_does_not_block_the_branch(repo):
    # simulate a factory that died mid-run: the worktree and its branch registration are still there
    cm = repo.worktree("agent/stale", repo.main_ref)
    stale = cm.__enter__()
    repo._gitdirs.clear()  # a new process knows nothing about it
    with repo.worktree("agent/stale", repo.main_ref) as wt:
        assert wt != stale and not stale.exists()
    # a worktree this process still owns is never reaped
    with repo.worktree("agent/live", repo.main_ref) as live:
        with pytest.raises(GitError):
            with repo.worktree("agent/live", repo.main_ref):
                pass
        assert live.exists()
