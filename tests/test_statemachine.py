import itertools

import pytest

from factory.core.models import AGENT, HUMAN, ORCHESTRATOR, Status, actor_class
from factory.core.statemachine import TRANSITIONS, TransitionError, check_create, check_transition

ACTORS = {HUMAN: "human:ben", AGENT: "agent:implement:r_1", ORCHESTRATOR: "orchestrator"}


@pytest.mark.parametrize("frm,to,cls", list(itertools.product(Status, Status, [HUMAN, AGENT, ORCHESTRATOR])))
def test_transition_matrix(frm, to, cls):
    allowed = TRANSITIONS.get((frm, to), frozenset())
    reason = "because"
    if cls in allowed:
        check_transition(frm, to, ACTORS[cls], reason)
    else:
        with pytest.raises(TransitionError):
            check_transition(frm, to, ACTORS[cls], reason)


def test_only_humans_reach_accepted_or_merged():
    for (frm, to), classes in TRANSITIONS.items():
        if to in (Status.ACCEPTED, Status.MERGED):
            assert classes == {HUMAN}, (frm, to)


def test_reason_required():
    with pytest.raises(TransitionError):
        check_transition(Status.PROPOSED, Status.REJECTED, "human:ben", "  ")


def test_create_gates():
    check_create(Status.PROPOSED, "agent:triage:r_1")
    check_create(Status.ACCEPTED, "human:ben")
    for a in ("agent:triage:r_1", "orchestrator"):
        with pytest.raises(TransitionError):
            check_create(Status.ACCEPTED, a)


def test_unknown_actor_rejected():
    with pytest.raises(ValueError):
        actor_class("root")
    with pytest.raises(ValueError):
        actor_class("human:")
