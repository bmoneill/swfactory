"""Merge safety: SHA check, stale branch, and failing tests keep the issue in_review."""
import pytest

from factory.core.models import Status, human
from factory.orchestrator.merge import MergeError, merge_issue
from factory.orchestrator.runs import branch_name, process_issue
from factory.orchestrator.scheduler import Scheduler
from factory.smoke import _register_scripts, _seed
from factory.core.config import from_dict
from factory.runtime import Factory, bootstrap_repos
from factory.vcs.git import git
import sys


@pytest.fixture
def env(tmp_path):
    _register_scripts()
    repos = tmp_path / "repos"
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "models": {r: f"fake:smoke-{r}" for r in ("triage", "implement", "review", "retro")},
                     "targets": {"project": {"code_repo": str(repos / "p.git"), "issues_repo": str(repos / "pi.git"),
                                             "test_cmd": f"{sys.executable} -m unittest discover -q"}}}, base_dir=tmp_path)
    bootstrap_repos(cfg)
    _seed(repos / "p.git", tmp_path)
    fx = Factory(cfg)
    st = fx.stores["project"]
    st.create(title="Add subtract", body="x", actor=human("t"), status=Status.ACCEPTED)
    Scheduler(fx).run_until_idle()
    return fx, st, repos


def test_human_only(env):
    fx, st, _ = env
    i = st.get("0001")
    assert i.status == Status.IN_REVIEW
    with pytest.raises(MergeError):
        merge_issue(fx, "project", "0001", i.head_sha, "orchestrator")


def test_sha_mismatch_blocks_and_records(env):
    fx, st, _ = env
    with pytest.raises(MergeError, match="differs"):
        merge_issue(fx, "project", "0001", "0" * 40, human("t"))
    i = st.get("0001")
    assert i.status == Status.IN_REVIEW and i.comments[-1].kind == "merge_failure"


def test_agent_push_after_review_blocks(env, tmp_path):
    fx, st, repos = env
    i = st.get("0001")
    wd = tmp_path / "evil"
    git("clone", "-q", str(repos / "p.git"), str(wd))
    git("checkout", "-q", i.branch, cwd=wd)
    (wd / "x.txt").write_text("sneaky")
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "late", cwd=wd)
    git("push", "-q", "origin", i.branch, cwd=wd)
    with pytest.raises(MergeError, match="differs"):
        merge_issue(fx, "project", "0001", i.head_sha, human("t"))
    assert st.get("0001").status == Status.IN_REVIEW


def test_failing_tests_after_merge_block(env, tmp_path):
    fx, st, repos = env
    wd = tmp_path / "main"
    git("clone", "-q", str(repos / "p.git"), str(wd))
    (wd / "test_break.py").write_text("import unittest\nclass B(unittest.TestCase):\n    def test_b(self):\n        self.fail('x')\n")
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "break main", cwd=wd)
    git("push", "-q", "origin", "main", cwd=wd)
    i = st.get("0001")
    with pytest.raises(MergeError, match="tests fail"):
        merge_issue(fx, "project", "0001", i.head_sha, human("t"))
    assert st.get("0001").status == Status.IN_REVIEW
    assert "subtract" not in git("show", "main:calc.py", cwd=repos / "p.git")


def test_review_page_and_web_merge(env):
    import re
    from fastapi.testclient import TestClient
    from factory.web.app import create_app
    from factory.web.auth import hash_password
    fx, st, _ = env
    fx.cfg.server.admin_password_hash = hash_password("pw")
    fx.cfg.auth.two_factor = "off"
    c = TestClient(create_app(fx), follow_redirects=False)
    tok = lambda h: re.search(r'name="csrf" value="([^"]+)"', h).group(1)
    c.post("/login", data={"username": "admin", "password": "pw", "csrf": tok(c.get("/login").text)})
    page = c.get("/issues/project/0001/review")
    assert page.status_code == 200 and "def subtract" in page.text and "Advisory review" in page.text
    sha = re.search(r'name="sha" value="([0-9a-f]{40})"', page.text).group(1)
    r = c.post("/issues/project/0001/merge", data={"csrf": tok(page.text), "sha": sha})
    assert r.status_code == 303 and st.get("0001").status == Status.MERGED
    assert "Merged" in c.get(r.headers["location"]).text


def test_stop_after_agent_finishes_pushes_nothing(env, monkeypatch):
    """A stop requested while tests run (after the agent loop has ended) must still be honored."""
    fx, st, _ = env
    issue = st.create(title="Add subtract again", body="x", actor=human("t"), status=Status.ACCEPTED)
    repo = fx.repos["project"]
    commit_all = repo.commit_all

    def commit_then_stop(wt, message):
        commit_all(wt, message)
        assert fx.db.request_stop(message.rsplit("Run: ", 1)[1])

    monkeypatch.setattr(repo, "commit_all", commit_then_stop)
    assert process_issue(fx, "project", issue.id) == Status.BLOCKED.value
    cur = st.get(issue.id)
    assert "stopped by a user" in cur.comments[-1].body
    assert repo.remote_head(branch_name(cur)) is None
