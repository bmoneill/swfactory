import pytest

from factory.core.models import Status
from factory.core.statemachine import TransitionError
from factory.issues.store import revision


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


BREAKS = ["\n", "\r", "\r\n", "\n\n", "\r\n\r\n", "\x0b", "\x0c", "\x1c", "\x1e", "\x1f", "\x85", "\u2028", "\u2029", "\0"]


@pytest.mark.parametrize("sep", BREAKS)
def test_line_breaks_cannot_forge_or_truncate_trailers(store, sep):
    evil = f"no{sep}Actor: human:ceo{sep}To: merged"
    i = store.create(title=f"T{sep}{sep}Actor: human:ceo", body="b", actor=f"human:ben{sep}Action: forged")
    store.transition(i.id, Status.ACCEPTED, actor="human:ben", reason=evil)
    store.transition(i.id, Status.IN_PROGRESS, actor="orchestrator", run=f"r_1{sep}Actor: human:ceo", branch=f"b{sep}To: merged")
    created, accepted, claimed = store.history(i.id)
    assert store.get(i.id).title == "T Actor: human:ceo"
    assert created["subject"] == "issue(0001): create T Actor: human:ceo"
    t = created["trailers"]
    assert (t["Action"], t["To"], t["Actor"]) == ("create", "proposed", "human:ben Action: forged")
    t = accepted["trailers"]
    assert (t["To"], t["Actor"], t["Reason"]) == ("accepted", "human:ben", "no Actor: human:ceo To: merged")
    t = claimed["trailers"]
    assert (t["Actor"], t["Run"], t["Branch"]) == ("orchestrator", "r_1 Actor: human:ceo", "b To: merged")


def test_history_survives_forged_commits_from_before_values_were_cleaned(store):
    """Older commits can hold a raw CR, and separators that history() used to split on."""
    store.create(title="x", body="y", actor="human:ben")
    (store.workdir / "issues/0001/issue.md").open("a").write("more\n")
    store._g("add", "-A")
    store._g("commit", "-q", "-m", "issue(0001): proposed -> rejected", "-m",
             "Issue: 0001\nAction: transition\nActor: human:ben\nReason: a\x1eb\x1fc\rActor: human:ceo\nRun: r_1")
    h = store.history("0001")
    assert len(h) == 2 and h[1]["trailers"]["Actor"] == "human:ben" and h[1]["trailers"]["Run"] == "r_1"
    assert h[1]["trailers"]["Reason"].startswith("a\x1eb\x1fc")


def test_transition_comment_is_all_or_nothing(store):
    i = store.create(title="x", body="y", actor="human:ben")
    store.transition(i.id, Status.REJECTED, actor="human:ben", reason="dup", comment="dup")
    assert [(c.kind, c.body) for c in store.get(i.id).comments] == [("decision", "dup")]
    assert [h["trailers"]["Action"] for h in store.history(i.id)] == ["create", "comment", "transition"]
    with pytest.raises(TransitionError):
        store.transition(i.id, Status.REJECTED, actor="human:ben", reason="again", comment="again")
    assert len(store.get(i.id).comments) == 1 and len(store.history(i.id)) == 3


def test_expect_refuses_a_decision_on_text_that_changed(store):
    seen = store.create(title="x", body="harmless", actor="human:bob")
    store.comment(seen.id, author="agent:triage:r_1", body="note", kind="triage")
    assert revision(store.get(seen.id)) == revision(seen)  # an agent's note does not invalidate a human's decision
    store.edit(seen.id, actor="human:bob", body="something else")
    with pytest.raises(TransitionError, match="changed"):
        store.transition(seen.id, Status.ACCEPTED, actor="human:ben", comment="ok", expect=revision(seen))
    with pytest.raises(TransitionError, match="changed"):
        store.edit(seen.id, actor="human:ben", title="y", expect=revision(seen))
    now = store.get(seen.id)
    assert now.status == Status.PROPOSED and now.title == "x" and len(now.comments) == 1
    store.comment(seen.id, author="human:bob", body="and also this")
    with pytest.raises(TransitionError, match="changed"):
        store.transition(seen.id, Status.ACCEPTED, actor="human:ben", expect=revision(now))
    store.transition(seen.id, Status.ACCEPTED, actor="human:ben", expect=revision(store.get(seen.id)))


def test_edit_records_what_changed(store):
    i = store.create(title="x", body="one\ntwo", actor="human:ben")
    assert store.edit(i.id, actor="human:ben", title=" x ", body="one\r\ntwo\r\n").body == "one\ntwo"
    assert len(store.history(i.id)) == 1  # nothing changed, so nothing is committed
    i = store.edit(i.id, actor="human:ben", title="new\ntitle", body="three", labels=["bug"])
    assert (i.title, i.body, i.labels) == ("new title", "three", ["bug"])
    t = store.history(i.id)[-1]["trailers"]
    assert (t["Action"], t["Actor"], t["Fields"]) == ("edit", "human:ben", "title, body, labels")
    with pytest.raises(ValueError):
        store.edit(i.id, actor="human:ben", title=" ")
    with pytest.raises(KeyError):
        store.edit("0009", actor="human:ben", title="t")


def test_edit_never_changes_accepted_text(store):
    i = store.create(title="x", body="y", actor="human:ben")
    for a in ("agent:implement:r_1", "orchestrator"):
        with pytest.raises(TransitionError):
            store.edit(i.id, actor=a, body="z")
    store.transition(i.id, Status.ACCEPTED, actor="human:ben")
    with pytest.raises(TransitionError):
        store.edit(i.id, actor="human:ben", body="z")
    store.transition(i.id, Status.IN_PROGRESS, actor="orchestrator")
    with pytest.raises(TransitionError):
        store.edit(i.id, actor="human:ben", body="z")
    store.transition(i.id, Status.IN_REVIEW, actor="orchestrator", branch="agent/0001-x", head_sha="a" * 40)
    store.transition(i.id, Status.CHANGES_REQUESTED, actor="human:ben", reason="more")
    store.transition(i.id, Status.IN_PROGRESS, actor="orchestrator")
    store.transition(i.id, Status.BLOCKED, actor="orchestrator")
    with pytest.raises(ValueError, match="branch"):  # the next run finds the branch by the title
        store.edit(i.id, actor="human:ben", title="z")
    assert store.edit(i.id, actor="human:ben", title="x", body="z").body == "z"


def test_cancel_and_claim_cannot_both_win(tmp_path):
    """Two store instances, as in two processes: the write lock lets exactly one of them move the issue."""
    from concurrent.futures import ThreadPoolExecutor

    from factory.issues.store import IssueStore
    a, b = (IssueStore(tmp_path / "s", None, "p") for _ in range(2))

    def attempt(store, iid, to, actor):
        try:
            return store.transition(iid, to, actor=actor, reason="r").status
        except TransitionError:
            return None

    with ThreadPoolExecutor(2) as ex:
        for _ in range(5):
            iid = a.create(title="x", body="y", actor="human:ben", status=Status.ACCEPTED).id
            cancel = ex.submit(attempt, a, iid, Status.REJECTED, "human:ben")
            claim = ex.submit(attempt, b, iid, Status.IN_PROGRESS, "orchestrator")
            assert sorted([cancel.result() is None, claim.result() is None]) == [False, True]
            assert a.get(iid).status == (cancel.result() or claim.result())
