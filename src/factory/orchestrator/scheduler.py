"""Orchestrator loop. Work is derived from issue state (idempotent), not from a persisted queue."""
from __future__ import annotations

import fcntl
import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor

from ..agents.roles import retro, review, triage
from ..core.models import ORCHESTRATOR, Status
from ..sandbox.docker import remove_leftovers
from . import artifacts
from .runs import process_issue
from datetime import UTC, datetime

log = logging.getLogger("factory.scheduler")

# Failed triage, review and retro runs are tried again after 1 min, 5 min, 25 min, ~2 h and ~10 h. Then a human has to
# ask (the issue page has a button); retro has no issue to show it on and goes on once a day.
RETRY_SECONDS, RETRY_FACTOR, MAX_RETRIES = 60, 5, 5
DAY_SECONDS = 86_400
# These say nothing about the work itself. Any other failure (step limit, run budget, ...) has cost a whole run and
# tends to repeat, so it is retried only once.
OUTAGES = ("llm_error", "error", "interrupted")
DEFERRED_SECONDS = 300  # a run deferred for budget waits this long, however often it happens
# What retro looks into when it happens often. Outages, restarts and stopped runs are not something it can fix.
WORK_FAILURES = ("tests_failed", "no_changes", "merge_conflict", "budget", "step_limit", "no_finish",
                 "max_tokens", "refusal", "context_window")


def _age(ts: str | None) -> float:
    """Seconds since a database timestamp."""
    if not ts:
        return float("inf")
    return (datetime.now(UTC) - datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)).total_seconds()


class Scheduler:
    def __init__(self, fx):
        self.fx = fx
        self.pool = ThreadPoolExecutor(max_workers=fx.cfg.orchestrator.workers)
        self._lock = threading.Lock()
        self._inflight: set[tuple] = set()
        self._capped: dict[str, str] = {}   # target -> cap message already announced (event fires on the edge only)
        self._failed: dict[tuple, tuple[int, float]] = {}  # jobs that raised -> (times in a row, when to try again)
        self._kept: set[tuple] = set()     # branches the remote refused to delete; not tried again until restart
        # (target, issue) that may be in_progress with nothing working on it -> what to say when blocking it
        self._orphans: dict[tuple[str, str], str] = {}
        self._futures: list[Future] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._data_lock = None  # open file, never closed: its lock ends with the process

    # ---- recovery
    def recover(self, *, block: bool = True) -> None:
        """Runs and issues left in progress by a crashed or restarted process cannot still be running. With `block`
        false the issues are only noted, and blocked by the orchestrator thread: writing them needs the issue host,
        which the start of the server must not wait for."""
        self.fx.db.close_running("interrupted", "The factory restarted while this run was in progress.")
        for target, store in self.fx.stores.items():
            for i in store.list(Status.IN_PROGRESS):
                self._orphans[(target, i.id)] = "Orchestrator restarted mid-run."
        if block:
            self._block_orphans()

    def _block_orphans(self) -> None:
        """Move issues that are in_progress with nothing working on them to blocked. One that cannot be written, for
        example because the issue host is down, is tried again on the next tick."""
        for (target, issue_id), why in list(self._orphans.items()):
            with self._lock:
                if ("implement", target, issue_id) in self._inflight:
                    continue
            try:
                store = self.fx.stores[target]
                with store.locked():
                    if store.get(issue_id).status == Status.IN_PROGRESS:
                        self.fx.db.close_running("error", why, target=target, issue_id=issue_id, role="implement")
                        store.transition(issue_id, Status.BLOCKED, actor=ORCHESTRATOR, comment=why, kind="failure",
                                         reason=why.rstrip(".").lower())
            except Exception as e:
                log.warning("cannot block %s/%s yet: %s", target, issue_id, e)
                continue
            self._orphans.pop((target, issue_id), None)

    # ---- work discovery
    def _submit(self, key: tuple, fn, *args) -> bool:
        with self._lock:
            if key in self._inflight or time.monotonic() < self._failed.get(key, (0, 0.0))[1]:
                return False
            self._inflight.add(key)

        def wrapped():
            try:
                fn(*args)
            except Exception:
                log.exception("job %s failed", key)
                with self._lock:
                    n = self._failed.get(key, (0, 0.0))[0] + 1
                    wait = min(RETRY_SECONDS * RETRY_FACTOR ** (n - 1), DAY_SECONDS)
                    self._failed[key] = (n, time.monotonic() + wait)
                    if key[0] == "implement":  # it may have claimed the issue and then been unable to record the end
                        self._orphans[key[1:]] = "The run ended without recording its result."
            else:
                with self._lock:
                    self._failed.pop(key, None)
            finally:
                with self._lock:
                    self._inflight.discard(key)
        self._futures.append(self.pool.submit(wrapped))
        return True

    def _advise(self, role: str, target: str, issue_id: str = "", head_sha: str = "") -> None:
        """Run an advisory role. A crash is recorded as a failed run, so it is shown and retried like any other."""
        db = self.fx.db
        try:
            if role == "retro":
                retro.run(self.fx)
            else:
                {"triage": triage, "review": review}[role].run(self.fx, target, issue_id)
        except Exception as e:
            log.exception("%s failed for %s/%s", role, target, issue_id or "-")
            why = f"{type(e).__name__}: {e}"[:500]
            if not db.close_running("error", why, target=target, issue_id=issue_id, role=role):  # it had no run yet
                rid = db.create_run(target=target, issue_id=issue_id, role=role, model=self.fx.cfg.model_for(role),
                                    release_sha=self.fx.release, branch=head_sha)
                db.finish_run(rid, outcome="error", summary=why)

    def _may_run(self, role: str, target: str, issue_id: str = "", head_sha: str | None = None) -> bool:
        """False while a role whose last runs failed has to wait, or is out of retries. Read from the runs table, so
        a restart neither forgets the failures nor starts them all over."""
        runs = self.fx.db.failed_runs(target, issue_id, role, head_sha)
        if not runs:
            return True
        last, age = runs[0], _age(runs[0]["finished"])
        if last["outcome"] == "deferred":
            return age >= DEFERRED_SECONDS
        n = sum(r["outcome"] != "deferred" for r in runs)
        if n > (MAX_RETRIES if last["outcome"] in OUTAGES else 1):
            return role == "retro" and age >= DAY_SECONDS
        return age >= RETRY_SECONDS * RETRY_FACTOR ** (n - 1)

    def _implementing(self, target: str) -> int:
        with self._lock:
            return sum(1 for k in self._inflight if k[0] == "implement" and k[1] == target)

    def retro_due(self) -> str | None:
        fx, o = self.fx, self.fx.cfg.orchestrator
        db = fx.db
        last = db.kv_get("retro.last")
        new_fb = len(db.list_feedback("new"))
        if new_fb >= o.retro_feedback_threshold:
            return "feedback backlog"
        since = last or "1970-01-01T00:00:00Z"
        failed = sum(r["outcome"] in WORK_FAILURES and r["finished"] > since for r in db.runs_finished_since(since))
        if failed >= o.retro_failure_threshold:
            return "repeated failures"
        if o.retro_interval_hours > 0 and new_fb > 0:
            if _age(last) >= o.retro_interval_hours * 3600:
                return "scheduled"
        return None

    def _announce_cap(self, target: str, why) -> None:
        """Raise `budget.cap_hit` once when a daily cap starts blocking a target, again only after it clears."""
        if why is None or why.scope == "paused":  # a human pausing the factory is not news
            self._capped.pop(target, None)
            return
        if self._capped.get(target) != str(why):
            self._capped[target] = str(why)
            self.fx.events.emit({"event": "budget.cap_hit", "target": target, "title": f"Budget cap reached: {why}",
                                 "reason": str(why)})

    def _clean_up(self, target: str, issues: list) -> None:
        """Delete what merged and rejected issues no longer need, as far as the config asks for it: their branch on the
        remote and old artifacts. A branch goes only if its head is the one recorded on the issue; anything else on it
        was not reviewed here."""
        with self._lock:
            busy = {k[1:3] for k in self._inflight}
        closed = [i for i in issues if i.status in (Status.MERGED, Status.REJECTED) and (target, i.id) not in busy]
        repo = self.fx.repos[target]
        heads = repo.agent_heads() if closed and self.fx.cfg.orchestrator.delete_closed_branches else {}
        for i in closed:
            if not i.head_sha or heads.get(i.branch) != i.head_sha or (target, i.branch) in self._kept:
                continue
            try:
                repo.delete_branch(i.branch, i.head_sha)
                log.info("deleted branch %s of %s issue %s/%s", i.branch, i.status.value, target, i.id)
            except Exception as e:
                log.warning("could not delete branch %s: %s", i.branch, e)
                self._kept.add((target, i.branch))
        artifacts.prune(self.fx, target, {i.id for i in closed})

    def tick(self, wait: bool = False) -> int:
        fx = self.fx
        started = 0
        self._block_orphans()
        if fx.budget.paused:
            return 0
        for target, store in fx.stores.items():
            try:
                store.sync()
                issues = store.list()
            except Exception:
                log.exception("sync failed for %s", target)
                continue
            try:
                self._clean_up(target, issues)
            except Exception:
                log.exception("clean-up failed for %s", target)
            why = fx.budget.blocked(target)
            self._announce_cap(target, why)
            if why:  # daily cap for this target or overall: start nothing; work stays queued until budget frees
                log.debug("budget: no new work for %s: %s", target, why)
                continue
            for i in issues:
                if i.status == Status.PROPOSED:
                    if not fx.db.has_run(target, i.id, "triage") and self._may_run("triage", target, i.id):
                        started += self._submit(("triage", target, i.id), self._advise, "triage", target, i.id)
                elif i.status in (Status.ACCEPTED, Status.CHANGES_REQUESTED):
                    if self._implementing(target) < fx.cfg.targets[target].concurrency:
                        started += self._submit(("implement", target, i.id), process_issue, fx, target, i.id)
                elif i.status == Status.IN_REVIEW and i.head_sha:
                    if not fx.db.has_run(target, i.id, "review", i.head_sha) \
                            and self._may_run("review", target, i.id, i.head_sha):
                        started += self._submit(("review", target, i.id), self._advise, "review", target, i.id, i.head_sha)
        home = fx.cfg.factory_target
        if self.retro_due() and self._may_run("retro", home) and not fx.budget.blocked(home):
            started += self._submit(("retro",), self._advise, "retro", home)
        if wait:
            self.wait()
        return started

    def wait(self) -> None:
        while True:
            fs, self._futures = self._futures, []
            if not fs:
                return
            for f in fs:
                f.result()

    def run_until_idle(self, max_ticks: int = 20) -> None:
        for _ in range(max_ticks):
            if self.tick(wait=True) == 0:
                return

    # ---- background thread
    def _remove_leftovers(self) -> None:
        """Containers and worktrees that an earlier process of this factory was still using when it ended. Containers
        first: they write to the worktrees."""
        fx = self.fx
        if any(fx.cfg.sandbox_for(name).kind == "docker" for name in fx.cfg.targets):
            remove_leftovers(fx.cfg.data_dir / "work")
        for name, repo in fx.repos.items():
            try:
                repo.remove_leftover_worktrees()
            except OSError as e:
                log.warning("cannot remove leftover worktrees of %s: %s", name, e)

    def _claim_data_dir(self) -> None:
        """One orchestrator per data directory: a second one would take the first one's running work for left over."""
        f = open(self.fx.cfg.data_dir / "orchestrator.lock", "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            raise SystemExit(f"error: another factory is already running on {self.fx.cfg.data_dir}") from None
        self._data_lock = f
        self._remove_leftovers()  # safe only now that no other factory can be using them

    def start(self) -> None:
        self._claim_data_dir()
        self.recover(block=False)

        def loop():
            try:
                self._block_orphans()
            except Exception:
                log.exception("recovery failed")
            while not self._stop.wait(self.fx.cfg.orchestrator.poll_seconds):
                try:
                    self.tick()
                except Exception:
                    log.exception("tick failed")
        self._thread = threading.Thread(target=loop, name="orchestrator", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
