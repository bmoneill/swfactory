"""Outbound event hooks.

The factory raises events when issue state changes or a budget cap is hit. Each `[[hooks]]` entry in factory.toml
names a command to run for the events it subscribes to; the event goes to the command as JSON on stdin. This is the
only integration seam: Slack, email, chat or paging adapters are scripts a deployment writes for itself.

Hooks are outbound only (they cannot change issue state), come from human-owned config (never from agents or the
issue repos), and are best-effort: a slow or failing hook is logged and never blocks the orchestrator or the store.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

log = logging.getLogger("factory.events")

# Event types.
CREATED, TRANSITION, COMMENT = "issue.created", "issue.transition", "issue.comment"
BUDGET_CAP = "budget.cap_hit"
TEST = "test"
EVENT_TYPES = frozenset({CREATED, TRANSITION, COMMENT, BUDGET_CAP})

# Subscriptions beyond the event types: "attention" (a human is the bottleneck) and "to:<status>".
ATTENTION = "attention"
# Issue states that wait on a human (or on a human raising a cap).
ATTENTION_STATES = frozenset({"proposed", "needs_info", "in_review", "blocked"})

QUEUE_MAX = 200
STDERR_KEEP = 500
ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TZ")  # everything else must be named in the hook's own `env`


@dataclass
class HookConfig:
    name: str = ""
    on: list[str] = field(default_factory=list)
    command: list[str] = field(default_factory=list)
    timeout_seconds: float = 10.0
    env: dict[str, str] = field(default_factory=dict)  # values like "$NAME" are read from the server's environment


def valid_subscription(s: str) -> bool:
    from .models import Status
    if s in EVENT_TYPES or s == ATTENTION:
        return True
    return s.startswith("to:") and s[3:] in {x.value for x in Status}


def validate_hook(h: HookConfig, index: int) -> HookConfig:
    where = f"hooks[{index}]"
    if not isinstance(h.name, str) or not h.name.strip() or len(h.name) > 60 or not h.name.isprintable():
        raise ValueError(f"{where}.name: required, one short printable line")
    where = f"hooks[{index}] ({h.name})"
    if not isinstance(h.command, list) or not h.command or not all(isinstance(a, str) and a for a in h.command):
        raise ValueError(f"{where}.command: must be a non-empty list of strings (an argv; no shell is used)")
    if not isinstance(h.on, list) or not h.on:
        raise ValueError(f"{where}.on: must list at least one event")
    bad = [s for s in h.on if not isinstance(s, str) or not valid_subscription(s)]
    if bad:
        raise ValueError(f"{where}.on: unknown {bad}; use {sorted(EVENT_TYPES)}, \"attention\" or \"to:<status>\"")
    t = h.timeout_seconds
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 300:
        raise ValueError(f"{where}.timeout_seconds: must be a number above 0 and at most 300")
    if not isinstance(h.env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in h.env.items()):
        raise ValueError(f"{where}.env: must be a table of strings")
    return h


def is_attention(e: dict) -> bool:
    """A human has something to do (or must raise a cap) because of this event."""
    t = e.get("event")
    if t in (CREATED, TRANSITION):
        return e.get("to") in ATTENTION_STATES
    return t == BUDGET_CAP


def matches(hook: HookConfig, e: dict) -> bool:
    if e.get("event") == TEST:
        return True
    for s in hook.on:
        if s == e.get("event") or (s == ATTENTION and e.get("attention")) \
                or (s.startswith("to:") and e.get("event") in (CREATED, TRANSITION) and e.get("to") == s[3:]):
            return True
    return False


class EventBus:
    """Queues events and delivers them to matching hooks on one background thread."""

    def __init__(self, hooks: list[HookConfig], db=None, public_url: str = ""):
        self.hooks, self.db, self.public_url = list(hooks), db, public_url.rstrip("/")
        self._q: queue.Queue[tuple[HookConfig, dict]] = queue.Queue(QUEUE_MAX)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def emit(self, event: dict) -> None:
        """Never raises and never blocks: events are dropped (and logged) if the queue is full."""
        try:
            if not self.hooks:
                return
            e = dict(event)
            e["time"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            e["attention"] = is_attention(e)
            if self.public_url and e.get("issue"):
                e["url"] = f"{self.public_url}/issues/{e.get('target', '')}/{e['issue']}"
            for h in self.hooks:
                if matches(h, e):
                    self._start()
                    try:
                        self._q.put_nowait((h, e))
                    except queue.Full:
                        log.warning("hook queue full: dropped %s for %s", e.get("event"), h.name)
        except Exception:
            log.exception("emit failed")

    def _start(self) -> None:
        with self._lock:
            if self._thread is None:
                self._thread = threading.Thread(target=self._loop, name="event-hooks", daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        while True:
            h, e = self._q.get()
            try:
                self.deliver(h, e)
            except Exception:
                log.exception("hook %s failed", h.name)
            finally:
                self._q.task_done()

    def drain(self, timeout: float | None = None) -> bool:
        """Wait until everything queued has been delivered (tests, shutdown, short-lived commands: deliveries run on
        a daemon thread and die with the process). With a timeout, gives up after that many seconds."""
        with self._q.all_tasks_done:  # Queue.join has no timeout
            done = self._q.all_tasks_done.wait_for(lambda: not self._q.unfinished_tasks, timeout)
            left = self._q.unfinished_tasks
        if not done:
            log.warning("gave up waiting for %d hook deliveries", left)
        return done

    # ---- delivery
    def _env(self, h: HookConfig) -> dict[str, str]:
        env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
        for k, v in h.env.items():
            if v.startswith("$"):
                env[k] = os.environ.get(v[1:], "")
                if v[1:] not in os.environ:
                    log.warning("hook %s: environment variable %s is not set", h.name, v[1:])
            else:
                env[k] = v
        return env

    def deliver(self, h: HookConfig, e: dict) -> str:
        """Run one hook for one event. Returns ok | failed | timeout | error."""
        payload = json.dumps(e, ensure_ascii=False).encode()
        start, status, code, detail = time.monotonic(), "ok", None, ""
        try:
            # Files, not pipes: a child that the hook detaches would hold a pipe open, and reading it to its end would
            # stop every later delivery.
            with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stderr:
                stdin.write(payload)
                stdin.seek(0)
                p = subprocess.Popen(h.command, stdin=stdin, stdout=subprocess.DEVNULL, stderr=stderr,
                                     env=self._env(h), start_new_session=True)
                try:
                    code = p.wait(h.timeout_seconds)
                    if code != 0:
                        stderr.seek(max(0, stderr.seek(0, os.SEEK_END) - STDERR_KEEP))
                        status, detail = "failed", stderr.read().decode(errors="replace")
                except subprocess.TimeoutExpired:
                    status = "timeout"
                    try:
                        os.killpg(p.pid, signal.SIGKILL)  # the hook and anything it spawned
                    except (ProcessLookupError, PermissionError):
                        pass
                    p.kill()  # in case it left the group
                    p.wait()
                    detail = f"killed after {h.timeout_seconds:g}s"
        except (OSError, ValueError) as ex:
            status, detail = "error", f"{type(ex).__name__}: {ex}"
        if status != "ok":
            log.warning("hook %s: %s %s", h.name, status, detail)
        if self.db is not None:
            try:
                self.db.add_hook_delivery(hook=h.name, event=str(e.get("event", "")), issue=str(e.get("issue", "")),
                                          status=status, exit_code=code,
                                          duration_ms=int((time.monotonic() - start) * 1000), detail=detail)
            except Exception:
                log.exception("could not record hook delivery")
        return status
