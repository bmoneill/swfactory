"""Git-backed IssueStore: the only writer of issue repos.

One commit per change, structured trailers, a file lock for single-writer semantics,
and the state machine enforced on every write. History is never rewritten.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import threading
from contextlib import contextmanager
from datetime import datetime, UTC
from pathlib import Path

import yaml

from ..core.models import Comment, Issue, Status, actor_class
from ..core.statemachine import TransitionError, check_create, check_edit, check_transition
from ..vcs.git import git


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(text: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-") or "issue"


def one_line(text) -> str:
    """Collapse every line break, control character and run of spaces, so text from a user or agent cannot start a
    new trailer or paragraph in a commit message."""
    return re.sub(r"[\s\x00-\x1f\x7f-\x9f]+", " ", str(text)).strip()


CHANGED = "the issue changed after you opened it; read it again, then repeat your action"


def revision(issue: Issue) -> str:
    """Changes when the issue's status, title, body or human comments do. A decision carries the revision it was
    based on, so nobody accepts text they have not seen."""
    said = [c.n for c in issue.comments if c.author.startswith("human:")]
    return hashlib.sha256(json.dumps([issue.status.value, issue.title, issue.body, said]).encode()).hexdigest()[:16]


def _dump(front: dict, body: str) -> str:
    body = body.replace("\r\n", "\n").replace("\r", "\n")  # form posts use CRLF
    return "---\n" + yaml.safe_dump(front, sort_keys=False, allow_unicode=True) + "---\n\n" + body.strip() + "\n"


def _load(text: str) -> tuple[dict, str]:
    m = re.match(r"^---\n(.*?)\n---\n\n?(.*)$", text, re.S)
    if not m:
        raise ValueError("malformed issue file")
    return yaml.safe_load(m.group(1)) or {}, m.group(2).strip()


def parse_trailers(message: str) -> dict[str, str]:
    paras = message.strip().split("\n\n")
    out: dict[str, str] = {}
    for line in paras[-1].split("\n") if len(paras) > 1 else []:  # a commit's only line break; splitlines() has more
        k, sep, v = line.partition(": ")
        if sep and re.fullmatch(r"[A-Za-z][A-Za-z-]*", k):
            out.setdefault(k, v.strip())  # Actor precedes Reason, so an old forged line cannot replace it
    return out


class IssueStore:
    def __init__(self, workdir: Path, remote: str | None, target: str, on_event=None):
        self.workdir, self.remote, self.target = Path(workdir), remote, target
        self.on_event = on_event  # called with a dict after each create / transition / comment is committed
        self._tlock = threading.RLock()
        self._lock_depth = 0  # guarded by _tlock
        self._ensure()

    # ---- repo plumbing
    def _g(self, *a, **kw):
        return git(*a, cwd=self.workdir, **kw)

    def _ensure(self) -> None:
        if not (self.workdir / ".git").exists():
            self.workdir.parent.mkdir(parents=True, exist_ok=True)
            if self.remote:
                git("clone", "-q", self.remote, str(self.workdir))
                self._g("checkout", "-q", "-B", "main")
            else:
                self.workdir.mkdir(parents=True, exist_ok=True)
                git("init", "-q", "-b", "main", str(self.workdir))
        self._g("config", "user.name", "Software Factory")
        self._g("config", "user.email", "factory@localhost")
        (self.workdir / "issues").mkdir(exist_ok=True)

    @contextmanager
    def locked(self):
        """Keep every other thread and process on this machine from writing until the block ends. The holder can
        still write, so a check and the write that depends on it can be one step."""
        with self._tlock:
            if self._lock_depth:  # flock would wait for the lock this thread already holds
                yield
                return
            with open(self.workdir / ".git" / "factory.lock", "w") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                    fcntl.flock(f, fcntl.LOCK_UN)

    _write_lock = locked

    def _remote_has_main(self) -> bool:
        return bool(self.remote) and bool(self._g("ls-remote", "--heads", "origin", "main", check=False).strip())

    def sync(self) -> None:
        """Pull the latest from the remote (fast-forward / rebase local commits)."""
        if not self.remote:
            return
        with self._write_lock():
            if self._remote_has_main():
                self._g("pull", "-q", "--rebase", "origin", "main")

    def _commit(self, subject: str, trailers: dict[str, str], push: bool = True) -> str:
        self._g("add", "-A", "issues")
        lines = {k: one_line(v) for k, v in trailers.items() if v is not None}
        self._g("commit", "-q", "-m", one_line(subject), "-m", "\n".join(f"{k}: {v}" for k, v in lines.items() if v))
        if self.remote and push:
            self._g("push", "-q", "origin", "HEAD:refs/heads/main")
        return self._g("rev-parse", "HEAD").strip()

    def _emit(self, event: str, issue_id: str, title: str, **fields) -> None:
        """Tell listeners a change was committed. A listener failure must never undo or fail the write."""
        if self.on_event is None:
            return
        try:
            self.on_event({"event": event, "target": self.target, "issue": issue_id, "title": title,
                           **{k: v for k, v in fields.items() if v not in ("", None)}})
        except Exception:
            pass

    # ---- paths
    def _dir(self, issue_id: str) -> Path:
        return self.workdir / "issues" / issue_id

    def _next_id(self) -> str:
        ids = [int(p.name) for p in (self.workdir / "issues").iterdir() if p.name.isdigit()]
        return f"{max(ids, default=0) + 1:04d}"

    # ---- reads
    def get(self, issue_id: str) -> Issue:
        p = self._dir(issue_id) / "issue.md"
        if not p.exists():
            raise KeyError(f"no such issue {issue_id} in {self.target}")
        front, body = _load(p.read_text())
        issue = Issue(id=issue_id, target=self.target, title=front["title"], body=body,
                      status=Status(front["status"]), origin=front["origin"],
                      labels=list(front.get("labels") or []), created=str(front.get("created", "")),
                      branch=front.get("branch", "") or "", head_sha=front.get("head_sha", "") or "")
        issue.comments = self.comments(issue_id)
        return issue

    def comments(self, issue_id: str) -> list[Comment]:
        out = []
        for p in sorted((self._dir(issue_id) / "comments").glob("*.md")):
            front, body = _load(p.read_text())
            out.append(Comment(n=int(p.stem), author=front["author"], kind=front.get("kind", "comment"),
                               body=body, created=str(front.get("created", ""))))
        return out

    def list(self, status: Status | None = None) -> list[Issue]:
        ids = sorted(p.name for p in (self.workdir / "issues").iterdir() if p.name.isdigit())
        issues = [self.get(i) for i in ids]
        return [i for i in issues if status is None or i.status == status]

    def history(self, issue_id: str) -> list[dict]:
        """Timeline parsed from git history (oldest first)."""
        if not self._g("rev-parse", "--verify", "-q", "HEAD", check=False).strip():
            return []
        # records end in NUL, the one character a commit message cannot contain
        raw = self._g("log", "-z", "--reverse", "--format=%H%x1f%aI%x1f%B", "--", f"issues/{issue_id}")
        out = []
        for rec in raw.split("\0"):
            if not rec.strip():
                continue
            sha, date, msg = rec.strip("\n").split("\x1f", 2)
            subject = msg.strip().split("\n")[0]
            out.append({"sha": sha, "date": date, "subject": subject, "trailers": parse_trailers(msg)})
        return out

    # ---- writes
    def create(self, *, title: str, body: str, actor: str, labels: list[str] | None = None,
               status: Status = Status.PROPOSED, run: str = "") -> Issue:
        check_create(status, actor)
        title = one_line(title)
        if not title:
            raise ValueError("title required")
        cls = actor_class(actor)
        origin = actor if cls != "orchestrator" else "orchestrator"
        with self._write_lock():
            if self._remote_has_main():
                self._g("pull", "-q", "--rebase", "origin", "main")
            iid = self._next_id()
            d = self._dir(iid)
            (d / "comments").mkdir(parents=True)
            front = {"id": iid, "title": title, "origin": origin, "status": status.value,
                     "labels": labels or [], "created": _now()}
            (d / "issue.md").write_text(_dump(front, body))
            self._commit(f"issue({iid}): create {title[:60]}",
                         {"Issue": iid, "Action": "create", "To": status.value, "Actor": actor, "Run": run})
        self._emit("issue.created", iid, title, to=status.value, actor=actor, run=run)
        return self.get(iid)

    def transition(self, issue_id: str, to: Status, *, actor: str, reason: str = "", run: str = "",
                   branch: str = "", head_sha: str = "", comment: str = "", kind: str = "decision",
                   expect: str = "") -> Issue:
        """`comment` is recorded with the transition, under the same lock, and not at all if it is refused.
        `expect` is the `revision` the caller decided on; the transition is refused if the issue has changed."""
        with self._write_lock():
            if self._remote_has_main():
                self._g("pull", "-q", "--rebase", "origin", "main")
            issue = self.get(issue_id)
            self._check_fresh(issue, expect)
            check_transition(issue.status, to, actor, one_line(reason))
            if comment.strip():
                self._add_comment(issue_id, actor, comment, kind, run, push=False)  # pushed with the transition
            front, body = _load((self._dir(issue_id) / "issue.md").read_text())
            front["status"] = to.value
            if branch:
                front["branch"] = branch
            if head_sha:
                front["head_sha"] = head_sha
            (self._dir(issue_id) / "issue.md").write_text(_dump(front, body))
            self._commit(f"issue({issue_id}): {issue.status.value} -> {to.value}",
                         {"Issue": issue_id, "Action": "transition", "From": issue.status.value,
                          "To": to.value, "Actor": actor, "Reason": reason,
                          "Run": run, "Branch": branch, "Head-SHA": head_sha})
        if comment.strip():
            self._emit("issue.comment", issue_id, issue.title, kind=kind, actor=actor, run=run)
        self._emit("issue.transition", issue_id, issue.title, to=to.value, actor=actor, reason=reason.strip(),
                   run=run, head_sha=head_sha, **{"from": issue.status.value})
        return self.get(issue_id)

    def _check_fresh(self, issue: Issue, expect: str) -> None:
        if expect and revision(issue) != expect:
            raise TransitionError(CHANGED)

    def _add_comment(self, issue_id: str, author: str, body: str, kind: str, run: str, push: bool = True) -> None:
        """Write and commit the next comment. Caller holds the write lock."""
        cdir = self._dir(issue_id) / "comments"
        cdir.mkdir(exist_ok=True)
        n = max([int(p.stem) for p in cdir.glob("*.md")], default=0) + 1
        (cdir / f"{n:04d}.md").write_text(_dump({"author": author, "kind": kind, "created": _now()}, body))
        self._commit(f"issue({issue_id}): {kind} #{n:04d}",
                     {"Issue": issue_id, "Action": "comment", "Actor": author,
                      "Comment": f"{n:04d}", "Kind": kind, "Run": run}, push=push)

    def comment(self, issue_id: str, *, author: str, body: str, kind: str = "comment", run: str = "",
                expect: str = "") -> Comment:
        actor_class(author)
        with self._write_lock():
            if self._remote_has_main():
                self._g("pull", "-q", "--rebase", "origin", "main")
            issue = self.get(issue_id)  # existence
            self._check_fresh(issue, expect)
            self._add_comment(issue_id, author, body, kind, run)
        self._emit("issue.comment", issue_id, issue.title, kind=kind, actor=author, run=run)
        return self.comments(issue_id)[-1]

    def edit(self, issue_id: str, *, actor: str, title: str | None = None, body: str | None = None,
             labels: list[str] | None = None, expect: str = "") -> Issue:
        with self._write_lock():
            if self._remote_has_main():
                self._g("pull", "-q", "--rebase", "origin", "main")
            issue = self.get(issue_id)
            self._check_fresh(issue, expect)
            check_edit(issue.status, actor)
            old = (self._dir(issue_id) / "issue.md").read_text()
            front, old_body = _load(old)
            if title is not None and one_line(title) != one_line(issue.title):
                if not one_line(title):
                    raise ValueError("title required")
                if issue.branch:
                    raise ValueError("the title cannot change once the issue has a branch, which is named after it")
                front["title"] = one_line(title)
            if labels is not None:
                front["labels"] = labels
            new = _dump(front, body if body is not None else old_body)
            if new == old:
                return issue
            (self._dir(issue_id) / "issue.md").write_text(new)
            now = _load(new)
            fields = [n for n, changed in (("title", now[0]["title"] != issue.title), ("body", now[1] != issue.body),
                                           ("labels", list(now[0].get("labels") or []) != issue.labels)) if changed]
            self._commit(f"issue({issue_id}): edit", {"Issue": issue_id, "Action": "edit", "Actor": actor,
                                                      "Fields": ", ".join(fields)})
        return self.get(issue_id)

    def similar(self, text: str, *, statuses=(Status.MERGED,), limit: int = 3, exclude: str = "") -> list[Issue]:
        words = {w for w in re.findall(r"[a-z]{4,}", text.lower())}
        scored = []
        for i in self.list():
            if i.status in statuses and i.id != exclude:
                iw = set(re.findall(r"[a-z]{4,}", (i.title + " " + i.body).lower()))
                if words and iw:
                    scored.append((len(words & iw) / len(words | iw), i))
        return [i for s, i in sorted(scored, key=lambda x: -x[0])[:limit] if s > 0.05]
