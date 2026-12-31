"""Main and the issue's status change together, or the reviewer is told what happened."""
import threading

import pytest

from factory.core.models import Status, human
from factory.core.statemachine import TransitionError
from factory.orchestrator.merge import MergeError, merge_issue
from factory.vcs.git import GitError, git
from tests import test_merge

env = test_merge.env  # the same fixture: an issue in review


def test_issue_rejected_while_the_merge_is_tested(env, monkeypatch):
    fx, st, repos = env
    make = fx.sandbox

    def sandbox(*a):
        st.transition("0001", Status.REJECTED, actor=human("eve"), reason="no")
        return make(*a)

    monkeypatch.setattr(fx, "sandbox", sandbox)
    with pytest.raises(MergeError, match="it is rejected.*main was not updated"):
        merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    assert st.get("0001").status == Status.REJECTED
    assert "subtract" not in git("show", "main:calc.py", cwd=repos / "p.git")


def test_issue_cannot_change_between_the_push_and_the_record(env, monkeypatch):
    fx, st, _ = env
    repo, late = fx.repos["project"], []
    git_in = repo.git_in

    def reject():
        try:
            st.transition("0001", Status.REJECTED, actor=human("eve"), reason="no")
        except TransitionError as e:
            late.append(str(e))

    other = threading.Thread(target=reject)

    def push(wt, *a, **kw):
        out = git_in(wt, *a, **kw)
        if a[0] == "push":
            other.start()
            other.join(0.3)
            assert other.is_alive()  # it waits for the merge to be recorded
        return out

    monkeypatch.setattr(repo, "git_in", push)
    merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    other.join(30)
    assert late == ["illegal transition merged -> rejected"] and st.get("0001").status == Status.MERGED


def test_merge_that_cannot_be_recorded_says_so_and_can_be_repeated(env, monkeypatch):
    fx, st, repos = env
    sha = st.get("0001").head_sha

    def refuse(*a, **kw):
        raise TransitionError("refused")

    with monkeypatch.context() as m:
        m.setattr(st, "transition", refuse)
        with pytest.raises(MergeError, match="main now contains this change"):
            merge_issue(fx, "project", "0001", sha, human("t"))
    assert "subtract" in git("show", "main:calc.py", cwd=repos / "p.git")
    assert st.comments("0001")[-1].body.startswith("main now contains this change")
    head = git("rev-parse", "main", cwd=repos / "p.git").strip()
    assert merge_issue(fx, "project", "0001", sha, human("t")) == head
    assert st.get("0001").status == Status.MERGED


def test_merge_counts_when_only_the_issue_repo_push_fails(env, monkeypatch):
    fx, st, _ = env
    g = st._g

    def no_push(*a, **kw):
        if a[0] == "push":
            raise GitError(a, 1, "remote is down")
        return g(*a, **kw)

    monkeypatch.setattr(st, "_g", no_push)
    merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    assert st.get("0001").status == Status.MERGED


def test_a_push_that_times_out_after_main_was_updated_still_counts(env, monkeypatch):
    fx, st, _ = env
    repo = fx.repos["project"]
    real = repo.git_in

    def push_then_time_out(wt, *a, **kw):
        out = real(wt, *a, **kw)
        if a[0] == "push":
            raise GitError(a, 124, "git push timed out after 300s")
        return out

    monkeypatch.setattr(repo, "git_in", push_then_time_out)
    sha = merge_issue(fx, "project", "0001", st.get("0001").head_sha, human("t"))
    assert st.get("0001").status == Status.MERGED
    repo.sync()
    assert repo.remote_head("main") == sha
