"""Orchestrator loop. Work is derived from issue state (idempotent), not from a persisted queue."""
from __future__ import annotations

import fcntl
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor

from ..agents.roles import retro, review, triage
from ..core.models import ORCHESTRATOR, Status
from .runs import process_issue
from datetime import UTC

log = logging.getLogger("factory.scheduler")


class Scheduler:
    def __init__(self, fx):
        self.fx = fx
        self.pool = ThreadPoolExecutor(max_workers=fx.cfg.orchestrator.workers)
        self._lock = threading.Lock()
        self._inflight: set[tuple] = set()
        self._capped: dict[str, str] = {}   # target -> cap message already announced (event fires on the edge only)
        self._failed: set[tuple] = set()   # jobs that raised; not retried until restart (avoids hot loops)
        self._futures: list[Future] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._data_lock = None  # open file, never closed: its lock ends with the process

    # ---- recovery
    def recover(self) -> None:
        """Issues left in_progress by a crashed process cannot still be running."""
        for target, store in self.fx.stores.items():
            for i in store.list(Status.IN_PROGRESS):
                store.comment(i.id, author=ORCHESTRATOR, kind="failure", body="Orchestrator restarted mid-run.")
                store.transition(i.id, Status.BLOCKED, actor=ORCHESTRATOR, reason="orchestrator restarted mid-run")

    # ---- work discovery
    def _submit(self, key: tuple, fn, *args) -> bool:
        with self._lock:
            if key in self._inflight or key in self._failed:
                return False
            self._inflight.add(key)

        def wrapped():
            try:
                fn(*args)
            except Exception:
                log.exception("job %s failed", key)
                with self._lock:
                    self._failed.add(key)
            finally:
                with self._lock:
                    self._inflight.discard(key)
        self._futures.append(self.pool.submit(wrapped))
        return True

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
        if len(db.runs_since(since, outcome="tests_failed")) + len(db.runs_since(since, outcome="budget")) \
                >= o.retro_failure_threshold:
            return "repeated failures"
        if o.retro_interval_hours > 0 and new_fb > 0:
            from datetime import datetime
            if not last:
                return "scheduled"
            age = datetime.now(UTC) - datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
            if age.total_seconds() >= o.retro_interval_hours * 3600:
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

    def tick(self, wait: bool = False) -> int:
        fx = self.fx
        started = 0
        if fx.budget.paused:
            return 0
        for target, store in fx.stores.items():
            try:
                store.sync()
                issues = store.list()
            except Exception:
                log.exception("sync failed for %s", target)
                continue
            why = fx.budget.blocked(target)
            self._announce_cap(target, why)
            if why:  # daily cap for this target or overall: start nothing; work stays queued until budget frees
                log.debug("budget: no new work for %s: %s", target, why)
                continue
            for i in issues:
                if i.status == Status.PROPOSED and not fx.db.has_run(target, i.id, "triage"):
                    started += self._submit(("triage", target, i.id), triage.run, fx, target, i.id)
                elif i.status in (Status.ACCEPTED, Status.CHANGES_REQUESTED):
                    if self._implementing(target) < fx.cfg.targets[target].concurrency:
                        started += self._submit(("implement", target, i.id), process_issue, fx, target, i.id)
                elif i.status == Status.IN_REVIEW and i.head_sha and not fx.db.has_run(target, i.id, "review", i.head_sha):
                    started += self._submit(("review", target, i.id), review.run, fx, target, i.id)
        if self.retro_due() and not fx.budget.blocked(fx.cfg.factory_target):
            started += self._submit(("retro",), retro.run, fx)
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
    def _claim_data_dir(self) -> None:
        """One orchestrator per data directory: a second one would take the first one's running work for left over."""
        f = open(self.fx.cfg.data_dir / "orchestrator.lock", "w")
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            raise SystemExit(f"error: another factory is already running on {self.fx.cfg.data_dir}") from None
        self._data_lock = f

    def start(self) -> None:
        self._claim_data_dir()
        self.recover()

        def loop():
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
