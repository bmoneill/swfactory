import pytest

from factory.core.models import Status
from factory.core.statemachine import TransitionError


def test_create_transition_history(store):
    i = store.create(title="Fix login", body="broken", actor="human:ben", labels=["bug"])
    assert i.id == "0001" and i.status == Status.PROPOSED and i.labels == ["bug"]
    store.transition("0001", Status.ACCEPTED, actor="human:ben", reason="valid")
    store.comment("0001", author="agent:triage:r_1", body="looks real", kind="triage")
    h = store.history("0001")
    assert [x["trailers"]["Action"] for x in h] == ["create", "transition", "comment"]
    t = h[1]["trailers"]
    assert (t["From"], t["To"], t["Actor"], t["Reason"]) == ("proposed", "accepted", "human:ben", "valid")
    assert h[1]["subject"] == "issue(0001): proposed -> accepted"


def test_agent_cannot_accept_or_merge(store):
    store.create(title="x", body="y", actor="agent:retro:r_1")
    with pytest.raises(TransitionError):
        store.transition("0001", Status.ACCEPTED, actor="agent:retro:r_1")
    with pytest.raises(TransitionError):
        store.transition("0001", Status.ACCEPTED, actor="orchestrator")
    assert store.get("0001").status == Status.PROPOSED


def test_agent_cannot_create_accepted(store):
    with pytest.raises(TransitionError):
        store.create(title="x", body="y", actor="agent:retro:r_1", status=Status.ACCEPTED)


def test_human_create_and_accept(store):
    i = store.create(title="x", body="y", actor="human:ben", status=Status.ACCEPTED)
    assert i.status == Status.ACCEPTED
    assert store.history(i.id)[0]["trailers"]["To"] == "accepted"


def test_branch_and_sha_recorded(store):
    store.create(title="x", body="y", actor="human:ben", status=Status.ACCEPTED)
    store.transition("0001", Status.IN_PROGRESS, actor="orchestrator")
    i = store.transition("0001", Status.IN_REVIEW, actor="orchestrator", branch="agent/0001-x", head_sha="a" * 40)
    assert i.branch == "agent/0001-x" and i.head_sha == "a" * 40
    assert store.history("0001")[-1]["trailers"]["Head-SHA"] == "a" * 40


def test_commits_do_not_use_the_operators_signing_key(tmp_path, monkeypatch):
    from factory.issues.store import IssueStore
    from factory.vcs.git import git, init_bare
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[commit]\n\tgpgSign = true\n[tag]\n\tgpgSign = true\n[push]\n\tgpgSign = true\n"
                   "[gpg]\n\tprogram = /nonexistent/gpg\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    init_bare(tmp_path / "r.git")
    s = IssueStore(tmp_path / "s", str(tmp_path / "r.git"), "p")
    s.create(title="one", body="", actor="human:ben")
    git("tag", "-f", "last-good", cwd=s.workdir)
    assert git("log", "--format=%s", "main", cwd=tmp_path / "r.git").strip() == "issue(0001): create one"


def test_the_holder_of_the_lock_can_write_and_others_wait(store):
    import threading
    store.create(title="x", body="y", actor="human:ben")
    other = threading.Thread(target=lambda: store.comment("0001", author="human:eve", body="late"))
    with store.locked():
        other.start()
        other.join(0.3)
        assert other.is_alive()
        store.comment("0001", author="human:ben", body="first")
    other.join(30)
    assert [c.body for c in store.comments("0001")] == ["first", "late"]


def test_commits_are_one_per_change(store):
    store.create(title="x", body="y", actor="human:ben")
    store.comment("0001", author="human:ben", body="hi")
    assert len(store.history("0001")) == 2


def test_remote_roundtrip(tmp_path):
    from factory.issues.store import IssueStore
    from factory.vcs.git import init_bare
    init_bare(tmp_path / "r.git")
    a = IssueStore(tmp_path / "a", str(tmp_path / "r.git"), "p")
    a.create(title="one", body="", actor="human:ben")
    b = IssueStore(tmp_path / "b", str(tmp_path / "r.git"), "p")
    assert [i.title for i in b.list()] == ["one"]
    b.create(title="two", body="", actor="human:ben")
    a.sync()
    assert [i.id for i in a.list()] == ["0001", "0002"]
