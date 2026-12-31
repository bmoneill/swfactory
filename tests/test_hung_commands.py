"""Git remotes, builds and releases that hang, fail to start or are left over from a killed factory."""
import os
import time

import pytest

from factory.core.config import DeployConfig, from_dict
from factory.deploy import release, supervisor
from factory.vcs import git as git_module
from factory.vcs.git import GitError, git, init_bare
from factory.vcs.worktree import CodeRepo
from tests.test_sandbox import _wait_gone  # works without `ps`, which the sandbox image does not have


def fake_ssh(tmp_path, monkeypatch, body):
    script = tmp_path / "ssh"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setenv("GIT_SSH_COMMAND", str(script))
    # git reads the repository it is started in, and in the sandbox this checkout's .git leads out of the container
    monkeypatch.chdir(tmp_path)


def test_a_stalled_remote_is_given_up_on_and_its_helpers_are_killed(tmp_path, monkeypatch):
    pid = tmp_path / "pid"
    fake_ssh(tmp_path, monkeypatch, f"echo $$ > {pid}; exec sleep 60")
    monkeypatch.setitem(git_module.TIMEOUTS, "ls-remote", 2)
    start = time.monotonic()
    with pytest.raises(GitError, match="timed out after 2s") as e:
        git("ls-remote", "ssh://host/repo")
    assert e.value.code == 124 and time.monotonic() - start < 30
    assert _wait_gone(int(pid.read_text()))
    assert "timed out" in git("ls-remote", "ssh://host/repo", check=False)


def test_a_clone_that_runs_out_of_time_leaves_nothing_behind(tmp_path, monkeypatch):
    """What is left of a clone would be taken for a finished one at the next start."""
    fake_ssh(tmp_path, monkeypatch, "exec sleep 60")
    monkeypatch.setitem(git_module.TIMEOUTS, "clone", 2)
    with pytest.raises(GitError, match="timed out"):
        git("clone", "-q", "ssh://host/repo", str(tmp_path / "clone"))
    assert not (tmp_path / "clone").exists()


def test_a_helper_left_behind_does_not_hold_git_up(tmp_path, monkeypatch):
    pid = tmp_path / "pid"
    fake_ssh(tmp_path, monkeypatch, f"sleep 30 >/dev/null & echo $! > {pid}; exit 1")
    start = time.monotonic()
    try:
        with pytest.raises(GitError):
            git("ls-remote", "ssh://host/repo")
        assert time.monotonic() - start < 20
    finally:
        os.kill(int(pid.read_text()), 9)


def test_leftover_worktrees_are_removed_but_not_ones_in_use(tmp_path):
    bare, seed = tmp_path / "code.git", tmp_path / "seed"
    init_bare(bare)
    git("clone", "-q", str(bare), str(seed))
    git("commit", "-q", "--allow-empty", "-m", "x", cwd=seed)
    git("push", "-q", "origin", "HEAD:main", cwd=seed)
    repo = CodeRepo(tmp_path / "clone", str(bare), "main", tmp_path / "work")
    repo.sync()
    left = repo.work_dir / "abc"
    git("worktree", "add", "-q", "--detach", str(left), "origin/main", cwd=repo.path)
    with repo.worktree() as live:
        repo.remove_leftover_worktrees()
        assert live.exists() and not left.exists()
    assert str(left) not in git("worktree", "list", cwd=repo.path)


def releasable(tmp_path):
    repo = tmp_path / "src"
    git("init", "-q", "-b", "main", str(repo))
    git("commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
    return str(repo), git("rev-parse", "HEAD", cwd=repo).strip()


def test_a_hung_build_fails_after_its_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(release, "WAIT_POLL", 0.1)
    repo, sha = releasable(tmp_path)
    cfg = DeployConfig(build_cmd="echo started; sleep 60", smoke_cmd="", build_timeout=1)
    waited = []
    start = time.monotonic()
    with pytest.raises(RuntimeError, match="build did not finish within 1s:\nstarted"):
        release.build_release(cfg, repo, sha, tmp_path / "releases", while_waiting=lambda: waited.append(1))
    assert time.monotonic() - start < 30 and len(waited) > 2


def test_a_process_left_by_the_build_does_not_hold_the_release_up(tmp_path):
    repo, sha = releasable(tmp_path)
    cfg = DeployConfig(build_cmd=f"sleep 30 & echo $! > {tmp_path}/pid", smoke_cmd="")
    start = time.monotonic()
    try:
        assert release.build_release(cfg, repo, sha, tmp_path / "releases").is_dir()
        assert time.monotonic() - start < 20
    finally:
        os.kill(int((tmp_path / "pid").read_text()), 9)


def test_build_timeout_must_be_positive():
    with pytest.raises(ValueError, match="build_timeout"):
        from_dict({"deploy": {"build_timeout": 0}, "targets": {"factory": {"code_repo": "c"}}})


@pytest.fixture
def sup(tmp_path):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "deploy": {"serve_cmd": "./serve"},
                     "targets": {"factory": {"code_repo": "c"}}}, base_dir=tmp_path)
    s = supervisor.Supervisor(cfg, "factory.toml")
    for name in ("old111", "new222"):
        (tmp_path / "releases" / name).mkdir(parents=True)
    (tmp_path / "releases" / "old111" / "serve").write_text("#!/bin/sh\nexec sleep 60\n")
    (tmp_path / "releases" / "old111" / "serve").chmod(0o755)
    s._point_current(tmp_path / "releases" / "old111")
    yield s
    s._stop()


def test_a_release_without_the_serve_command_is_rolled_back(sup, monkeypatch):
    monkeypatch.setattr(supervisor, "build_release", lambda *a, **k: sup.releases / "new222")
    monkeypatch.setattr(sup, "healthy", lambda: True)
    assert not sup.deploy("n" * 40)
    assert sup.current.resolve().name == "old111" and sup.child.poll() is None
    assert release.read_status(sup.cfg.data_dir)["state"] == "rolled_back"


def test_a_server_that_crashes_during_a_build_is_restarted(sup, monkeypatch):
    sup._start()
    first = sup.child

    def build(*a, while_waiting, **k):
        first.kill()
        first.wait()
        while_waiting()
        assert sup.child is not first and sup.child.poll() is None
        raise RuntimeError("build failed")
    monkeypatch.setattr(supervisor, "build_release", build)
    assert not sup.deploy("n" * 40)
    assert sup.child.poll() is None
