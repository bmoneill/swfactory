"""Issue state machine. PROTECTED PATH: the human gates are enforced here.

Every transition declares which actor classes may perform it. Only `human`
may reach ACCEPTED or MERGED; IssueStore refuses anything else.
"""
from __future__ import annotations

from .models import AGENT, HUMAN, ORCHESTRATOR, Status, actor_class

S = Status

TRANSITIONS: dict[tuple[Status, Status], frozenset[str]] = {
    (S.PROPOSED, S.ACCEPTED): frozenset({HUMAN}),
    (S.PROPOSED, S.REJECTED): frozenset({HUMAN}),
    (S.ACCEPTED, S.IN_PROGRESS): frozenset({ORCHESTRATOR}),
    (S.CHANGES_REQUESTED, S.IN_PROGRESS): frozenset({ORCHESTRATOR}),
    (S.ACCEPTED, S.REJECTED): frozenset({HUMAN}),            # cancel queued work before an agent claims it
    (S.CHANGES_REQUESTED, S.REJECTED): frozenset({HUMAN}),
    (S.IN_PROGRESS, S.IN_REVIEW): frozenset({ORCHESTRATOR}),
    (S.IN_PROGRESS, S.BLOCKED): frozenset({ORCHESTRATOR}),
    (S.IN_PROGRESS, S.NEEDS_INFO): frozenset({AGENT, ORCHESTRATOR}),
    (S.NEEDS_INFO, S.ACCEPTED): frozenset({HUMAN}),
    (S.NEEDS_INFO, S.REJECTED): frozenset({HUMAN}),
    (S.IN_REVIEW, S.MERGED): frozenset({HUMAN}),
    (S.IN_REVIEW, S.REJECTED): frozenset({HUMAN}),
    (S.IN_REVIEW, S.CHANGES_REQUESTED): frozenset({HUMAN}),
    (S.BLOCKED, S.ACCEPTED): frozenset({HUMAN}),
    (S.BLOCKED, S.CHANGES_REQUESTED): frozenset({HUMAN}),
    (S.BLOCKED, S.REJECTED): frozenset({HUMAN}),
}

HUMAN_ONLY_TARGETS = frozenset({S.ACCEPTED, S.MERGED})
REASON_REQUIRED = frozenset({S.REJECTED, S.CHANGES_REQUESTED})
OPEN_STATES = frozenset({S.PROPOSED, S.ACCEPTED, S.IN_PROGRESS, S.NEEDS_INFO,
                         S.IN_REVIEW, S.CHANGES_REQUESTED, S.BLOCKED})
# only where a human must decide again before an agent acts on the text, so accepted text never changes
EDITABLE_STATES = frozenset({S.PROPOSED, S.NEEDS_INFO, S.BLOCKED})


class TransitionError(Exception):
    pass


def check_transition(frm: Status, to: Status, actor: str, reason: str = "") -> None:
    allowed = TRANSITIONS.get((frm, to))
    if allowed is None:
        raise TransitionError(f"illegal transition {frm.value} -> {to.value}")
    cls = actor_class(actor)
    if cls not in allowed:
        raise TransitionError(f"{cls} may not perform {frm.value} -> {to.value}")
    if to in HUMAN_ONLY_TARGETS and cls != HUMAN:  # belt and braces
        raise TransitionError(f"only a human may move an issue to {to.value}")
    if to in REASON_REQUIRED and not reason.strip():
        raise TransitionError(f"a reason is required for {to.value}")


def check_edit(status: Status, actor: str) -> None:
    """Agents act on the text a human accepted, so only a human may change it, and only before the next decision."""
    cls = actor_class(actor)
    if cls != HUMAN:
        raise TransitionError(f"{cls} may not edit an issue")
    if status not in EDITABLE_STATES:
        raise TransitionError(f"an issue that is {status.value} cannot be edited")


def check_create(status: Status, actor: str) -> None:
    cls = actor_class(actor)
    if status == S.PROPOSED:
        return
    if status == S.ACCEPTED and cls == HUMAN:
        return
    raise TransitionError(f"{cls} may not create an issue in state {status.value}")
