"""An issue write that fails or is killed half-way, and an issue host that cannot be reached."""
import shutil

import pytest

from factory.core.config import from_dict
from factory.core.models import Status, human
from factory.issues import store as store_module
from factory.issues.store import IssueStore
from factory.orchestrator import scheduler
from factory.orchestrator.scheduler import Scheduler
from factory.runtime import Factory, bootstrap_repos
from factory.vcs.git import GitError, git, init_bare


@pytest.fixture(autouse=True)
def no_waiting_for_locks(monkeypatch):
    monkeypatch.setattr(store_module, "STALE_LOCK_SECONDS", 0.1)


def create(st, title="t"):
    return st.create(title=title, body="b", actor=human("ben"))


def clean(st):
    return git("status", "--porcelain", "--untracked-files=all", cwd=st.workdir) == ""


@pytest.mark.parametrize("bad", [{"body": None}, {"title": None}, {"labels": "bug"}, {"labels": [1]}])
def test_a_create_with_the_wrong_types_leaves_nothing(store, bad):
    with pytest.raises(ValueError):
        store.create(**{"title": "t", "body": "b", "actor": human("ben"), **bad})
    assert store.list() == [] and not list((store.workdir / "issues").iterdir())


@pytest.mark.parametrize("earlier", [0, 1])
def test_a_create_that_fails_half_way_leaves_nothing(store, earlier):
    for _ in range(earlier):
        create(store)
    with pytest.raises(UnicodeError):  # a lone surrogate, as JSON allows, cannot be written
        store.create(title="t", body="\ud800", actor=human("ben"))
    assert len(store.list()) == earlier and clean(store)
    assert create(store).id == f"{earlier + 1:04d}"


def killed(monkeypatch, st, at):
    """Stop a write at git command `at`, without any of the clean-up a live process would do."""
    real = st._g

    def g(*a, **kw):
        if a[0] == at:
            raise KeyboardInterrupt
        return real(*a, **kw)
    monkeypatch.setattr(st, "_g", g)
    monkeypatch.setattr(st, "_recover", lambda: None)


@pytest.mark.parametrize("at", ["add", "commit"])
def test_the_next_start_discards_what_a_killed_write_left(store, monkeypatch, at):
    create(store)
    with monkeypatch.context() as m:
        killed(m, store, at)
        with pytest.raises(KeyboardInterrupt):
            store.transition("0001", Status.ACCEPTED, actor=human("ben"))
        with pytest.raises(KeyboardInterrupt):
            create(store, "half")
    (store.workdir / ".git" / "index.lock").write_text("")
    (store.workdir / ".git" / "refs" / "heads" / "main.lock").write_text("")
    again = IssueStore(store.workdir, None, "project")
    assert clean(again) and [i.status for i in again.list()] == [Status.PROPOSED]
    again.transition("0001", Status.ACCEPTED, actor=human("ben"))
    assert create(again).id == "0002"


def test_a_directory_left_without_its_issue_file_is_removed_at_start(store):
    create(store)
    (store.workdir / "issues" / "0002" / "comments").mkdir(parents=True)
    assert [i.id for i in store.list()] == ["0001"]
    IssueStore(store.workdir, None, "project")
    assert not (store.workdir / "issues" / "0002").exists()


@pytest.fixture
def remote(tmp_path):
    init_bare(tmp_path / "issues.git")
    return tmp_path / "issues.git"


def pushed(remote):
    return git("log", "--format=%s", "main", cwd=remote, check=False).splitlines()


def test_writes_stand_when_the_push_fails_and_are_sent_later(tmp_path, remote):
    st = IssueStore(tmp_path / "work", str(remote), "project")
    create(st)
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    git("config", "core.hooksPath", str(hook.parent), cwd=remote)  # whatever the machine's global setting is
    st.transition("0001", Status.ACCEPTED, actor=human("ben"))
    st.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    assert st.get("0001").status == Status.IN_PROGRESS and len(pushed(remote)) == 1
    hook.unlink()
    st.sync()
    assert len(pushed(remote)) == 3


def test_a_rebase_left_half_done_is_aborted(tmp_path, remote):
    st = IssueStore(tmp_path / "work", str(remote), "project")
    create(st, "one")
    other = IssueStore(tmp_path / "other", str(remote), "project")
    other.edit("0001", actor=human("ben"), title="theirs")
    head = git("rev-parse", "HEAD", cwd=st.workdir)
    (st.workdir / "issues" / "0001" / "issue.md").write_text("ours\n")
    git("commit", "-q", "-am", "ours", cwd=st.workdir)
    git("pull", "-q", "--rebase", "origin", "main", cwd=st.workdir, check=False)
    assert (st.workdir / ".git" / "rebase-merge").exists()
    git("push", "-q", "-f", "origin", f"{head.strip()}:refs/heads/main", cwd=other.workdir, check=False)
    with st.locked():
        assert not (st.workdir / ".git" / "rebase-merge").exists()
    assert git("rev-parse", "--abbrev-ref", "HEAD", cwd=st.workdir).strip() == "main"


@pytest.fixture
def fx(tmp_path):
    cfg = from_dict({"server": {"data_dir": str(tmp_path / "d")}, "sandbox": {"kind": "local"},
                     "targets": {"project": {"code_repo": str(tmp_path / "c.git"),
                                             "issues_repo": str(tmp_path / "i.git")}}}, base_dir=tmp_path)
    bootstrap_repos(cfg)
    return Factory(cfg)


def in_progress(fx):
    st = fx.stores["project"]
    st.create(title="t", body="b", actor=human("ben"), status=Status.ACCEPTED)
    st.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    return st


def test_recovery_waits_for_an_issue_host_that_is_down(fx, tmp_path):
    st = in_progress(fx)
    shutil.move(tmp_path / "i.git", tmp_path / "away.git")
    sch = Scheduler(fx)
    sch.recover()  # must not stop the start
    assert st.get("0001").status == Status.IN_PROGRESS
    shutil.move(tmp_path / "away.git", tmp_path / "i.git")
    sch.tick(wait=True)
    assert st.get("0001").status == Status.BLOCKED
    assert [c.body for c in st.comments("0001")] == ["Orchestrator restarted mid-run."]
    sch.stop()


def test_a_run_that_cannot_record_its_result_is_blocked_on_a_later_tick(fx, monkeypatch):
    st = fx.stores["project"]
    st.create(title="t", body="b", actor=human("ben"), status=Status.ACCEPTED)

    def lost(fx, target, issue_id):
        st.transition(issue_id, Status.IN_PROGRESS, actor="orchestrator")
        raise GitError(("pull",), 1, "issue host is down")
    monkeypatch.setattr(scheduler, "process_issue", lost)
    monkeypatch.setattr(Scheduler, "retro_due", lambda self: None)
    sch = Scheduler(fx)
    sch.tick(wait=True)
    assert st.get("0001").status == Status.IN_PROGRESS
    sch.tick(wait=True)
    assert st.get("0001").status == Status.BLOCKED
    sch.stop()
