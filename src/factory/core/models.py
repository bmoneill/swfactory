"""Plain data types shared across the factory."""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class Status(str, Enum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    NEEDS_INFO = "needs_info"
    IN_REVIEW = "in_review"
    CHANGES_REQUESTED = "changes_requested"
    BLOCKED = "blocked"
    MERGED = "merged"
    REJECTED = "rejected"


# Actor classes
HUMAN = "human"
AGENT = "agent"
ORCHESTRATOR = "orchestrator"


def human(user: str) -> str:
    return f"human:{user}"


def agent(role: str, run_id: str) -> str:
    return f"agent:{role}:{run_id}"


def actor_class(actor: str) -> str:
    """Classify an actor string. Unknown strings raise, so typos can't gain privileges."""
    if actor == ORCHESTRATOR:
        return ORCHESTRATOR
    head, _, rest = actor.partition(":")
    if head in (HUMAN, AGENT) and rest:
        return head
    raise ValueError(f"unrecognised actor {actor!r}")


@dataclass
class Comment:
    n: int
    author: str
    kind: str
    body: str
    created: str = ""


@dataclass
class Issue:
    id: str
    target: str
    title: str
    body: str
    status: Status
    origin: str
    labels: list[str] = field(default_factory=list)
    created: str = ""
    branch: str = ""
    head_sha: str = ""
    comments: list[Comment] = field(default_factory=list)

    @property
    def is_agent_origin(self) -> bool:
        return self.origin.startswith("agent:")
