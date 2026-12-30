"""Merge safety: SHA check, stale branch, and failing tests keep the issue in_review."""
import pytest

from factory.agents.loop import AgentResult
from factory.agents.roles import implement
from factory.agents.roles.base import RoleOutcome
from factory.core.models import Status, human
from factory.llm.base import LLMError
from factory.llm.providers import fake
from factory.llm.providers.fake import FakeLLM, call, text
from factory.orchestrator import artifacts
from factory.orchestrator.merge import MergeError, merge_issue
from factory.orchestrator.runs import branch_name, process_issue
from factory.orchestrator.scheduler import Scheduler
from factory.smoke import CALC, CALC_NEW, _register_scripts, _seed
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


# ---------------------------------------------------------------- what may reach review
def script(monkeypatch, *steps, role="implement"):
    """Every following run of `role` replays `steps`; returns how many runs there were."""
    n = []
    monkeypatch.setitem(fake.SCRIPTS, f"smoke-{role}", lambda: n.append(1) or FakeLLM(list(steps)))
    return n


def fail(msg):
    def step(*a):
        raise LLMError(msg)
    return step


def request_changes(fx, st, iid="0001"):
    st.transition(iid, Status.CHANGES_REQUESTED, actor=human("t"), reason="do it differently")
    return process_issue(fx, "project", iid)


def push_main(repos, tmp_path, **files):
    wd = tmp_path / f"main{len(list(tmp_path.iterdir()))}"
    git("clone", "-q", str(repos / "p.git"), str(wd))
    for name, body in files.items():
        (wd / name.replace("_py", ".py")).write_text(body)
    git("add", "-A", cwd=wd)
    git("commit", "-q", "-m", "main moves on", cwd=wd)
    git("push", "-q", "origin", "main", cwd=wd)


WRITE = call("write_file", path="extra.txt", content="half done")


def test_model_error_blocks_at_once_with_the_reason(env, monkeypatch):
    fx, st, _ = env
    issue = st.create(title="Another", body="x", actor=human("t"), status=Status.ACCEPTED)
    runs = script(monkeypatch, WRITE, fail("401: no API key"))
    assert process_issue(fx, "project", issue.id) == Status.BLOCKED.value
    assert len(runs) == 1, "a model error must not use up every attempt"
    assert "401: no API key" in st.get(issue.id).comments[-1].body
    assert "401: no API key" in st.history(issue.id)[-1]["trailers"]["Reason"]
    assert fx.db.latest_run("project", issue.id, "implement")["outcome"] == "llm_error"
    fx.repos["project"].sync()
    assert fx.repos["project"].remote_head(branch_name(issue)) is None


@pytest.mark.parametrize("reason,attempts", [("step_limit", 3), ("no_finish", 3), ("max_tokens", 1), ("refusal", 1),
                                             ("context_window", 1), ("new_reason", 1)])
def test_only_a_finished_run_is_pushed(env, monkeypatch, reason, attempts):
    fx, st, _ = env
    issue = st.create(title="Another", body="x", actor=human("t"), status=Status.ACCEPTED)

    def run(fx, target, iid, wt, *, branch, extra_task=""):
        (wt / "extra.txt").write_text("half done")
        rid = fx.db.create_run(target=target, issue_id=iid, role="implement", model="fake:x", branch=branch)
        return RoleOutcome(rid, AgentResult(reason))
    monkeypatch.setattr(implement, "run", run)
    assert process_issue(fx, "project", issue.id) == Status.BLOCKED.value
    runs = fx.db.list_runs(issue_id=issue.id, role="implement")
    assert [r["outcome"] for r in runs] == [reason] * attempts
    assert reason.replace("_", " ") in st.get(issue.id).comments[-1].body or attempts > 1
    fx.repos["project"].sync()
    assert fx.repos["project"].remote_head(branch_name(issue)) is None


def test_work_of_an_unfinished_attempt_is_kept_for_the_next(env, monkeypatch):
    fx, st, repos = env
    issue = st.create(title="Another", body="x", actor=human("t"), status=Status.ACCEPTED)
    scripts = [[WRITE, text("hm"), text("hm")], [call("finish", summary="now done")]]
    monkeypatch.setitem(fake.SCRIPTS, "smoke-implement", lambda: FakeLLM(scripts.pop(0)))
    assert process_issue(fx, "project", issue.id) == Status.IN_REVIEW.value
    assert git("show", f"{st.get(issue.id).head_sha}:extra.txt", cwd=repos / "p.git") == "half done"


def test_rework_without_changes_is_not_sent_to_review(env, monkeypatch, tmp_path):
    fx, st, repos = env
    head = st.get("0001").head_sha
    script(monkeypatch, call("finish", summary="nothing to do"))
    assert request_changes(fx, st) == Status.BLOCKED.value
    assert "no changes were produced" in st.get("0001").comments[-1].body
    # merging main moves the branch, but that is not work either
    push_main(repos, tmp_path, other="x")
    st.transition("0001", Status.CHANGES_REQUESTED, actor=human("t"), reason="again")
    assert process_issue(fx, "project", "0001") == Status.BLOCKED.value
    assert fx.db.latest_run("project", "0001", "implement")["outcome"] == "no_changes"
    fx.repos["project"].sync()
    assert fx.repos["project"].remote_head(st.get("0001").branch) == head


def test_commit_of_an_earlier_attempt_counts_as_work(env, monkeypatch, tmp_path):
    fx, st, _ = env
    flag = tmp_path / "flag"  # tests fail once, then pass without another change
    fx.cfg.targets["project"].test_cmd = f"test -e {flag} || {{ touch {flag}; exit 1; }}"
    scripts = [[WRITE, call("finish", summary="one")], [call("finish", summary="two")]]
    monkeypatch.setitem(fake.SCRIPTS, "smoke-implement", lambda: FakeLLM(scripts.pop(0)))
    assert request_changes(fx, st) == Status.IN_REVIEW.value


def test_pushed_work_that_never_reached_review_is_reviewed(env, monkeypatch):
    """The factory died between the push and the move to in_review; the agent finds nothing left to do."""
    fx, st, _ = env
    issue = st.create(title="Another", body="x", actor=human("t"), status=Status.ACCEPTED)
    script(monkeypatch, WRITE, call("finish", summary="done"))
    with monkeypatch.context() as m:
        m.setattr(st, "comment", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("killed")))
        with pytest.raises(RuntimeError):
            process_issue(fx, "project", issue.id)
    Scheduler(fx).recover()
    st.transition(issue.id, Status.ACCEPTED, actor=human("t"), reason="retry")
    script(monkeypatch, call("finish", summary="already done"))
    assert process_issue(fx, "project", issue.id) == Status.IN_REVIEW.value


# ---------------------------------------------------------------- main merged into a rework
MUL = CALC + "\n\ndef multiply(a, b):\n    return a * b\n"
BOTH = CALC_NEW + "\n\ndef multiply(a, b):\n    return a * b\n"


def test_rework_resolves_a_conflict_with_main(env, monkeypatch, tmp_path):
    fx, st, repos = env
    push_main(repos, tmp_path, calc_py=MUL, notes="from main")
    with pytest.raises(MergeError, match="Request changes"):
        merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    tasks = []

    def resolve(system, messages, tools):
        tasks.append(messages[0].text)
        return call("write_file", path="calc.py", content=BOTH)
    scripts = [[call("finish", summary="looks fine")], [resolve, call("finish", summary="merged")]]
    monkeypatch.setitem(fake.SCRIPTS, "smoke-implement", lambda: FakeLLM(scripts.pop(0)))
    assert request_changes(fx, st) == Status.IN_REVIEW.value
    assert [r["outcome"] for r in fx.db.list_runs(issue_id="0001", role="implement")][:2] == ["tests_passed", "merge_conflict"]
    assert "calc.py (changed on both sides)" in tasks[0] and "conflict markers are left in calc.py" in tasks[0]
    issue, repo = st.get("0001"), fx.repos["project"]
    assert "resolved in: calc.py" in issue.comments[-1].body
    # the review shows the branch's own changes only, and the merge lands both sides
    diff = repo.diff(issue.branch)
    assert "+def subtract" in diff and "+def multiply" not in diff and "<<<<" not in diff
    assert "notes" not in repo.changed_files(issue.branch)
    merge_issue(fx, "project", "0001", issue.head_sha, human("t"))
    assert git("show", "main:calc.py", cwd=repos / "p.git") == BOTH


def test_unresolved_conflict_is_never_pushed(env, monkeypatch, tmp_path):
    fx, st, repos = env
    head = st.get("0001").head_sha
    push_main(repos, tmp_path, calc_py=MUL)
    fx.cfg.targets["project"].test_cmd = "true"
    script(monkeypatch, WRITE, call("finish", summary="done"))
    assert request_changes(fx, st) == Status.BLOCKED.value
    assert "calc.py" in st.get("0001").comments[-1].body
    fx.repos["project"].sync()
    assert fx.repos["project"].remote_head(st.get("0001").branch) == head


def test_conflict_resolved_with_the_branch_version_concludes_the_merge(env, tmp_path):
    fx, st, repos = env
    push_main(repos, tmp_path, calc_py=MUL)
    repo, branch = fx.repos["project"], st.get("0001").branch
    repo.sync()
    with repo.worktree(branch, f"origin/{branch}") as wt:
        assert repo.merge_main(wt) == {"calc.py": "changed on both sides"}
        assert repo.unresolved(wt, ["calc.py"]) == ["calc.py"]
        (wt / "calc.py").write_text(CALC_NEW)
        assert repo.unresolved(wt, ["calc.py"]) == []
        assert repo.commit_all(wt, "resolved")
        assert len(repo.git_in(wt, "log", "-1", "--format=%P").split()) == 2
        assert repo.merge_main(wt) == {}


# ---------------------------------------------------------------- clean-up of closed issues
def test_branches_of_closed_issues_are_kept_by_default(env):
    fx, st, repos = env
    issue = st.get("0001")
    st.transition("0001", Status.REJECTED, actor=human("t"), reason="no")
    Scheduler(fx).tick(wait=True)
    assert git("rev-parse", issue.branch, cwd=repos / "p.git").strip() == issue.head_sha


def test_branches_of_closed_issues_are_deleted_when_asked(env, monkeypatch):
    fx, st, repos = env
    script(monkeypatch, WRITE, call("finish", summary="done"))
    ids = [st.create(title=f"More {n}", body="x", actor=human("t"), status=Status.ACCEPTED).id for n in range(3)]
    for iid in ids:
        assert process_issue(fx, "project", iid) == Status.IN_REVIEW.value
    merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    for iid in ids[:2]:
        st.transition(iid, Status.REJECTED, actor=human("t"), reason="no")
    moved = st.get(ids[1]).branch  # someone pushed to this one after it was recorded
    main = git("rev-parse", "main", cwd=repos / "p.git").strip()
    git("update-ref", f"refs/heads/{moved}", main, cwd=repos / "p.git")
    fx.cfg.orchestrator.delete_closed_branches = True
    Scheduler(fx).tick(wait=True)
    left = git("branch", "--format=%(refname:short)", cwd=repos / "p.git").split()
    assert sorted(left) == sorted([moved, st.get(ids[2]).branch, "main"])
    assert git("rev-parse", "main", cwd=repos / "p.git").strip() == main


def test_old_artifacts_of_closed_issues_are_deleted_only_when_asked(env):
    fx, st, _ = env
    still_open = st.create(title="Still open", body="x", actor=human("t"))
    open_run = fx.db.create_run(target="project", issue_id=still_open.id, role="implement", model="m")
    closed_run = fx.db.latest_run("project", "0001", "implement")["id"]
    st.transition("0001", Status.REJECTED, actor=human("t"), reason="no")
    for rid in (open_run, closed_run):
        d = artifacts.artifact_dir(fx.cfg.data_dir, rid)
        d.mkdir(parents=True)
        (d / "a.png").write_text("x")
        fx.db.add_artifact(rid, "a.png", 1, "ff")
        fx.db.finish_run(rid, outcome="tests_passed")
        with fx.db._c() as c:
            c.execute("UPDATE runs SET finished='2020-01-01T00:00:00Z' WHERE id=?", (rid,))
    kept = lambda: [r for r in (open_run, closed_run) if artifacts.artifact_dir(fx.cfg.data_dir, r).exists()]  # noqa: E731
    sch = Scheduler(fx)
    sch.tick(wait=True)
    assert kept() == [open_run, closed_run]
    fx.cfg.orchestrator.artifact_keep_days = 30
    sch.tick(wait=True)
    assert kept() == [open_run] and fx.db.list_artifacts(closed_run) == [] and fx.db.list_artifacts(open_run)
