"""SQLite runtime state: runs, steps, usage, feedback, counters, kv. Never the source of truth for issues."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, UTC
from pathlib import Path

from .files import private_file, restrict

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id TEXT PRIMARY KEY, target TEXT, issue_id TEXT, role TEXT, model TEXT,
  status TEXT, outcome TEXT, summary TEXT, branch TEXT, head_sha TEXT,
  prompt_path TEXT, prompt_version TEXT, release_sha TEXT, test_output TEXT,
  started TEXT, finished TEXT);
CREATE TABLE IF NOT EXISTS steps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, idx INTEGER, kind TEXT,
  payload TEXT, created TEXT);
CREATE INDEX IF NOT EXISTS steps_run ON steps(run_id, idx);
CREATE TABLE IF NOT EXISTS usage(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, target TEXT, day TEXT,
  tokens_in INTEGER, tokens_out INTEGER, cost REAL, created TEXT);
CREATE TABLE IF NOT EXISTS feedback(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, role TEXT, target TEXT,
  issue_id TEXT, category TEXT, severity TEXT, text TEXT, step_ref INTEGER,
  status TEXT DEFAULT 'new', retro_run_id TEXT, reason TEXT, issue_ref TEXT,
  created TEXT, day TEXT);
CREATE TABLE IF NOT EXISTS artifacts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, path TEXT, size INTEGER, sha256 TEXT, created TEXT);
CREATE INDEX IF NOT EXISTS artifacts_run ON artifacts(run_id);
CREATE TABLE IF NOT EXISTS counters(day TEXT, name TEXT, n INTEGER, PRIMARY KEY(day, name));
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, email TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL DEFAULT '', perms TEXT NOT NULL DEFAULT '[]', disabled INTEGER NOT NULL DEFAULT 0,
  must_change INTEGER NOT NULL DEFAULT 0, temp_expires REAL, epoch INTEGER NOT NULL DEFAULT 0,
  invite_state TEXT NOT NULL DEFAULT '', last_login TEXT, created TEXT, created_by TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS users_email ON users(lower(email)) WHERE email != '';
CREATE TABLE IF NOT EXISTS login_challenges(
  id TEXT PRIMARY KEY, user_id INTEGER, code_hash TEXT, expires REAL, attempts INTEGER NOT NULL DEFAULT 0,
  consumed INTEGER NOT NULL DEFAULT 0, last_sent REAL, created REAL);
CREATE INDEX IF NOT EXISTS challenges_user ON login_challenges(user_id);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, actor TEXT, action TEXT, subject TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS revoked_sessions(sid TEXT PRIMARY KEY, expires REAL);
CREATE TABLE IF NOT EXISTS hook_deliveries(
  id INTEGER PRIMARY KEY AUTOINCREMENT, hook TEXT, event TEXT, issue TEXT, status TEXT,
  exit_code INTEGER, duration_ms INTEGER, detail TEXT, created TEXT);
"""
HOOK_DELIVERIES_KEEP = 500

# Outcomes that settle a triage or review: it is still running, it completed, or a user stopped it. Any other one
# (a model error, the step limit, ...) is a failed run, which is tried again.
SETTLED = ("", "ok", "stopped")

FEEDBACK_CATEGORIES = ("tool_problem", "prompt_unclear", "missing_context",
                       "slow_or_costly", "process", "suggestion", "other")


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


class Db:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            private_file(Path(self.path))  # it holds password hashes; sqlite gives -wal and -shm the same mode
            for suffix in ("-wal", "-shm"):
                restrict(Path(self.path + suffix))
        self._lock = threading.RLock()
        self._mem = sqlite3.connect(":memory:", check_same_thread=False) if self.path == ":memory:" else None
        with self._c() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(runs)")}
            if "stop_requested" not in cols:  # migration for databases created before run stopping existed
                c.execute("ALTER TABLE runs ADD COLUMN stop_requested INTEGER DEFAULT 0")
            if "rerun_requested" not in cols:  # likewise, before failed runs could be started again
                c.execute("ALTER TABLE runs ADD COLUMN rerun_requested INTEGER DEFAULT 0")

    @contextmanager
    def _c(self):
        with self._lock:
            conn = self._mem or sqlite3.connect(self.path, timeout=30)
            conn.row_factory = sqlite3.Row
            try:
                if not self._mem:
                    conn.execute("PRAGMA journal_mode=WAL")
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                if not self._mem:
                    conn.close()

    # ---- hook deliveries
    def add_hook_delivery(self, *, hook: str, event: str, issue: str, status: str, exit_code: int | None,
                          duration_ms: int, detail: str) -> None:
        with self._c() as c:
            c.execute("INSERT INTO hook_deliveries(hook,event,issue,status,exit_code,duration_ms,detail,created) "
                      "VALUES(?,?,?,?,?,?,?,?)", (hook, event, issue, status, exit_code, duration_ms, detail, now()))
            c.execute("DELETE FROM hook_deliveries WHERE id <= (SELECT MAX(id) FROM hook_deliveries) - ?",
                      (HOOK_DELIVERIES_KEEP,))

    def list_hook_deliveries(self, limit: int = 20) -> list[dict]:
        with self._c() as c:
            return [dict(r) for r in c.execute("SELECT * FROM hook_deliveries ORDER BY id DESC LIMIT ?", (limit,))]

    # ---- kv / counters
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        with self._c() as c:
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def kv_set(self, key: str, value: str) -> None:
        with self._c() as c:
            c.execute("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      (key, str(value)))

    def counter(self, name: str) -> int:
        with self._c() as c:
            r = c.execute("SELECT n FROM counters WHERE day=? AND name=?", (today(), name)).fetchone()
        return r["n"] if r else 0

    def incr_if_below(self, name: str, limit: int) -> bool:
        """Atomically take one unit of today's counter `name` if it is below `limit`."""
        with self._c() as c:
            c.execute("INSERT OR IGNORE INTO counters(day,name,n) VALUES(?,?,0)", (today(), name))
            cur = c.execute("UPDATE counters SET n=n+1 WHERE day=? AND name=? AND n<?", (today(), name, limit))
            return cur.rowcount == 1

    def incr(self, name: str, by: int = 1) -> int:
        with self._c() as c:
            c.execute("INSERT INTO counters(day,name,n) VALUES(?,?,?) "
                      "ON CONFLICT(day,name) DO UPDATE SET n=n+excluded.n", (today(), name, by))
        return self.counter(name)

    # ---- runs
    def create_run(self, *, target, issue_id, role, model, prompt_path="", prompt_version="",
                   release_sha="", branch="") -> str:
        day = datetime.now(UTC).strftime("%Y%m%d")
        with self._c() as c:
            n = c.execute("SELECT COUNT(*) FROM runs WHERE id LIKE ?", (f"r_{day}_%",)).fetchone()[0] + 1
            rid = f"r_{day}_{n:04d}"
            c.execute("INSERT INTO runs(id,target,issue_id,role,model,status,branch,prompt_path,prompt_version,"
                      "release_sha,started) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (rid, target, issue_id, role, model, "running", branch, prompt_path,
                       str(prompt_version), release_sha, now()))
        return rid

    def finish_run(self, run_id: str, *, outcome: str, summary: str = "", head_sha: str = "",
                   test_output: str = "") -> None:
        with self._c() as c:
            c.execute("UPDATE runs SET status='done', outcome=?, summary=?, head_sha=?, test_output=?, finished=? "
                      "WHERE id=?", (outcome, summary, head_sha, test_output, now(), run_id))

    def close_running(self, outcome: str, summary: str, *, target: str | None = None, issue_id: str = "",
                      role: str = "") -> int:
        """Finish runs still marked running that nothing works on any more: all of them, or with `target` one job's.
        Returns how many there were."""
        q, args = ("UPDATE runs SET status='done', outcome=?, summary=?, finished=? WHERE status='running'",
                   [outcome, summary, now()])
        if target is not None:
            q += " AND target=? AND issue_id=? AND role=?"
            args += [target, issue_id, role]
        with self._c() as c:
            return c.execute(q, args).rowcount

    def request_stop(self, run_id: str) -> bool:
        """Ask a running run to stop at its next step boundary. False if it is not running."""
        with self._c() as c:
            cur = c.execute("UPDATE runs SET stop_requested=1 WHERE id=? AND status='running'", (run_id,))
            return cur.rowcount == 1

    def stop_requested(self, run_id: str) -> bool:
        with self._c() as c:
            r = c.execute("SELECT stop_requested FROM runs WHERE id=?", (run_id,)).fetchone()
        return bool(r and r["stop_requested"])

    def request_rerun(self, run_id: str) -> bool:
        """Ask for a triage or review that did not complete to run again now. False if this run is not one."""
        with self._c() as c:
            cur = c.execute("UPDATE runs SET rerun_requested=1 WHERE id=? AND status='done' "
                            "AND role IN ('triage','review') AND outcome!='ok'", (run_id,))
            return cur.rowcount == 1

    def get_run(self, run_id: str) -> dict | None:
        with self._c() as c:
            r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d.update(self.run_totals(run_id))
        return d

    def list_runs(self, *, target=None, issue_id=None, role=None, limit=100) -> list[dict]:
        q, args = "SELECT * FROM runs WHERE 1=1", []
        for col, v in (("target", target), ("issue_id", issue_id), ("role", role)):
            if v:
                q += f" AND {col}=?"
                args.append(v)
        q += " ORDER BY started DESC, id DESC LIMIT ?"
        args.append(limit)
        with self._c() as c:
            rows = [dict(r) for r in c.execute(q, args).fetchall()]
        for r in rows:
            r.update(self.run_totals(r["id"]))
        return rows

    def run_issue(self, run_id: str) -> tuple[str, str] | None:
        with self._c() as c:
            r = c.execute("SELECT target, issue_id FROM runs WHERE id=?", (run_id,)).fetchone()
        return (r["target"], r["issue_id"] or "") if r else None

    def has_run(self, target: str, issue_id: str, role: str, head_sha: str | None = None) -> bool:
        """True if such a run is going or settled the matter. Failed runs, and runs deferred for budget, do not
        count: they are retried later (see failed_runs)."""
        return any(self._settled(r) for r in self._role_runs(target, issue_id, role, head_sha))

    def failed_runs(self, target: str, issue_id: str, role: str, head_sha: str | None = None) -> list[dict]:
        """The role's latest runs that did not complete, newest first, back to the last one that did or to the last
        one a human asked to run again."""
        out = []
        for r in self._role_runs(target, issue_id, role, head_sha):
            if r["rerun_requested"] or self._settled(r):
                break
            out.append(r)
        return out

    @staticmethod
    def _settled(r: dict) -> bool:
        return (r["outcome"] or "") in SETTLED and not r["rerun_requested"]

    def _role_runs(self, target: str, issue_id: str, role: str, head_sha: str | None) -> list[dict]:
        q, args = ("SELECT id, outcome, finished, rerun_requested FROM runs WHERE target=? AND issue_id=? AND role=?",
                   [target, issue_id, role])
        if head_sha is not None:
            q += " AND branch=?"  # review runs record the reviewed head sha in `branch`
            args.append(head_sha)
        with self._c() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY rowid DESC", args).fetchall()]

    def latest_run(self, target: str, issue_id: str, role: str) -> dict | None:
        runs = self.list_runs(target=target, issue_id=issue_id, role=role, limit=1)
        return runs[0] if runs else None

    def runs_since(self, ts: str, outcome: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM runs WHERE started>?", [ts]
        if outcome:
            q += " AND outcome=?"
            args.append(outcome)
        with self._c() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY started", args).fetchall()]

    def add_artifact(self, run_id: str, path: str, size: int, sha256: str) -> None:
        with self._c() as c:
            c.execute("INSERT INTO artifacts(run_id,path,size,sha256,created) VALUES(?,?,?,?,?)",
                      (run_id, path, size, sha256, now()))

    def list_artifacts(self, run_id: str) -> list[dict]:
        with self._c() as c:
            return [dict(r) for r in c.execute(
                "SELECT path,size,sha256 FROM artifacts WHERE run_id=? ORDER BY path", (run_id,)).fetchall()]

    def get_artifact(self, run_id: str, path: str) -> dict | None:
        with self._c() as c:
            r = c.execute("SELECT path,size,sha256 FROM artifacts WHERE run_id=? AND path=?", (run_id, path)).fetchone()
        return dict(r) if r else None

    def artifact_runs(self, target: str, before: str) -> list[dict]:
        """Runs of `target` finished before the timestamp that still have artifacts."""
        with self._c() as c:
            return [dict(r) for r in c.execute(
                "SELECT id, issue_id FROM runs WHERE target=? AND finished<? "
                "AND id IN (SELECT run_id FROM artifacts)", (target, before)).fetchall()]

    def delete_artifacts(self, run_id: str) -> None:
        with self._c() as c:
            c.execute("DELETE FROM artifacts WHERE run_id=?", (run_id,))

    def add_step(self, run_id: str, idx: int, kind: str, payload) -> int:
        with self._c() as c:
            cur = c.execute("INSERT INTO steps(run_id,idx,kind,payload,created) VALUES(?,?,?,?,?)",
                            (run_id, idx, kind, json.dumps(payload, default=str), now()))
            return cur.lastrowid

    def steps(self, run_id: str) -> list[dict]:
        with self._c() as c:
            rows = c.execute("SELECT * FROM steps WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        return [{**dict(r), "payload": json.loads(r["payload"])} for r in rows]

    # ---- usage
    def add_usage(self, run_id: str, target: str, tin: int, tout: int, cost: float) -> None:
        with self._c() as c:
            c.execute("INSERT INTO usage(run_id,target,day,tokens_in,tokens_out,cost,created) VALUES(?,?,?,?,?,?,?)",
                      (run_id, target, today(), tin, tout, cost, now()))

    def run_totals(self, run_id: str) -> dict:
        with self._c() as c:
            r = c.execute("SELECT COALESCE(SUM(tokens_in),0) ti, COALESCE(SUM(tokens_out),0) to_, "
                          "COALESCE(SUM(cost),0) cost FROM usage WHERE run_id=?", (run_id,)).fetchone()
        return {"tokens_in": r["ti"], "tokens_out": r["to_"], "cost": r["cost"]}

    def cost_today(self, target: str | None = None) -> float:
        q, args = "SELECT COALESCE(SUM(cost),0) FROM usage WHERE day=?", [today()]
        if target:
            q += " AND target=?"
            args.append(target)
        with self._c() as c:
            return c.execute(q, args).fetchone()[0]

    def issue_cost(self, target: str, issue_id: str) -> float:
        with self._c() as c:
            return c.execute("SELECT COALESCE(SUM(u.cost),0) FROM usage u JOIN runs r ON r.id=u.run_id "
                             "WHERE r.target=? AND r.issue_id=?", (target, issue_id)).fetchone()[0]

    # ---- feedback
    def add_feedback(self, *, run_id, role, target, issue_id, category, text, severity="", step_ref=None) -> int | None:
        """Returns the new id, or None if it was an exact duplicate."""
        if category not in FEEDBACK_CATEGORIES:
            category = "other"
        text = text.strip()
        with self._c() as c:
            dup = c.execute("SELECT id FROM feedback WHERE text=? AND category=? AND target=? "
                            "AND status IN ('new','clustered')", (text, category, target)).fetchone()
            if dup:
                return None
            cur = c.execute("INSERT INTO feedback(run_id,role,target,issue_id,category,severity,text,step_ref,"
                            "status,created,day) VALUES(?,?,?,?,?,?,?,?, 'new',?,?)",
                            (run_id, role, target, issue_id, category, severity, text, step_ref, now(), today()))
            return cur.lastrowid

    def feedback_count(self, *, run_id=None, today_only=False) -> int:
        q, args = "SELECT COUNT(*) FROM feedback WHERE 1=1", []
        if run_id:
            q += " AND run_id=?"
            args.append(run_id)
        if today_only:
            q += " AND day=?"
            args.append(today())
        with self._c() as c:
            return c.execute(q, args).fetchone()[0]

    def list_feedback(self, status: str | None = None, category: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM feedback WHERE 1=1", []
        if status:
            q += " AND status=?"
            args.append(status)
        if category:
            q += " AND category=?"
            args.append(category)
        with self._c() as c:
            return [dict(r) for r in c.execute(q + " ORDER BY id DESC", args).fetchall()]

    def set_feedback_status(self, ids: list[int], status: str, *, retro_run_id: str = "",
                            reason: str = "", issue_ref: str = "") -> None:
        with self._c() as c:
            for i in ids:
                c.execute("UPDATE feedback SET status=?, retro_run_id=?, reason=?, issue_ref=? WHERE id=?",
                          (status, retro_run_id, reason, issue_ref, i))
