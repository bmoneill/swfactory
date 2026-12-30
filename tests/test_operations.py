"""What an operator starts from the command line: one server per data directory, and releases."""
import pytest

from factory import cli
from factory.core.config import load_config
from factory.core.models import Status, human
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.smoke import _seed
from factory.vcs.git import GitError, git, init_bare, resolve_commit


def test_a_second_server_does_not_touch_the_first_ones_work(tmp_path):
    toml = tmp_path / "factory.toml"
    toml.write_text(f"""
[server]
data_dir = "{tmp_path / 'd'}"
[orchestrator]
poll_seconds = 3600
[sandbox]
kind = "local"
[targets.project]
code_repo = "{tmp_path / 'p.git'}"
issues_repo = "{tmp_path / 'pi.git'}"
""")
    cfg = load_config(str(toml))
    bootstrap_repos(cfg)
    _seed(tmp_path / "p.git", tmp_path)
    fx = Factory(cfg)
    first = Scheduler(fx)
    first.start()
    try:
        st = fx.stores["project"]
        st.create(title="x", body="y", actor=human("t"), status=Status.ACCEPTED)
        st.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
        with pytest.raises(SystemExit, match="another factory is already running"):
            cli.main(["--config", str(toml), "serve"])
        assert st.get("0001").status == Status.IN_PROGRESS and st.comments("0001") == []
    finally:
        first.stop()


def test_release_builds_what_a_branch_points_at_now(tmp_path):
    repo, wd = tmp_path / "code.git", tmp_path / "wd"
    init_bare(repo)
    git("clone", "-q", str(repo), str(wd))

    def commit(name):
        git("checkout", "-q", "-B", "main", cwd=wd)
        git("commit", "-q", "--allow-empty", "-m", name, cwd=wd)
        git("push", "-q", "origin", "main", cwd=wd)
        return git("rev-parse", "HEAD", cwd=wd).strip()

    toml = tmp_path / "factory.toml"
    toml.write_text(f'[deploy]\nbuild_cmd = ""\nsmoke_cmd = ""\n[targets.factory]\ncode_repo = "{repo}"\n')
    current = tmp_path / "releases" / "current"
    for name in ("one", "two"):
        sha = commit(name)
        assert cli.main(["--config", str(toml), "release", "main"]) == 0
        assert git("rev-parse", "HEAD", cwd=current).strip() == sha and current.resolve().name == sha[:12]

    git("tag", "v1", cwd=wd)
    git("push", "-q", "origin", "v1", cwd=wd)
    assert {resolve_commit(str(repo), rev) for rev in ("v1", sha[:8], sha)} == {sha}
    with pytest.raises(GitError, match="no commit, branch or tag 'nope'"):
        resolve_commit(str(repo), "nope")
