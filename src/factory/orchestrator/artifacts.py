"""Keep selected files from a run's worktree (screenshots, builds) so a human can inspect them at review.

The worktree is written by sandboxed code, so every match is checked: no symlinks, nothing outside the
worktree, nothing in `.git`, and hard caps on file count and total size. Files are copied out of the worktree
into `<data_dir>/artifacts/<run_id>/` and recorded in the database; the worktree itself is thrown away.
"""
from __future__ import annotations

import hashlib
import logging
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..sandbox.base import SandboxError, confine

log = logging.getLogger("factory.artifacts")

MAX_FILES = 500
# Only these are shown inline in the browser. Everything else is served as an opaque download.
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}


def artifact_dir(data_dir: Path, run_id: str) -> Path:
    return Path(data_dir) / "artifacts" / run_id


def _patterns(globs: list[str]) -> list[str]:
    for g in globs:
        if g.startswith("/") or ".." in Path(g).parts:
            raise ValueError(f"artifact pattern must be relative and stay inside the workspace: {g!r}")
    return globs


def collect(fx, target: str, run_id: str, wt: Path) -> tuple[list[dict], list[str]]:
    """Copy the files matching the target's `artifacts` globs. Returns (kept rows, notes about what was skipped)."""
    t = fx.cfg.targets[target]
    wt = Path(wt).resolve()
    dest = artifact_dir(fx.cfg.data_dir, run_id)
    budget = t.artifact_max_mb * 1_000_000
    kept: list[dict] = []
    notes: list[str] = []
    seen: set[str] = set()
    total = 0
    for pattern in _patterns(t.artifacts):
        for p in sorted(wt.glob(pattern)):
            try:
                rel = p.relative_to(wt).as_posix()
            except ValueError:
                continue
            if rel in seen or p.is_symlink() or not p.is_file():
                continue
            seen.add(rel)
            try:
                src = confine(wt, rel)
            except SandboxError:
                notes.append(f"skipped {rel}: not allowed")
                continue
            size = src.stat().st_size
            if len(kept) >= MAX_FILES or total + size > budget:
                notes.append(f"skipped {rel}: artifact limit reached ({MAX_FILES} files / {t.artifact_max_mb} MB)")
                continue
            out = dest / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, out)
            digest = hashlib.sha256(out.read_bytes()).hexdigest()
            total += size
            fx.db.add_artifact(run_id, rel, size, digest)
            kept.append({"path": rel, "size": size, "sha256": digest})
    if notes:
        log.warning("run %s: %s", run_id, "; ".join(notes[:5]))
    return kept, notes


def prune(fx, target: str, closed: set[str]) -> None:
    """Delete the artifacts of these closed issues' runs once they are older than `artifact_keep_days` (0 = never).
    Open issues keep theirs: a human may still have to look at them."""
    days = fx.cfg.orchestrator.artifact_keep_days
    if days <= 0:
        return
    before = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for run in fx.db.artifact_runs(target, before):
        if run["issue_id"] in closed:
            d = artifact_dir(fx.cfg.data_dir, run["id"])
            if d.exists():
                shutil.rmtree(d)
            fx.db.delete_artifacts(run["id"])  # last: a failure above is tried again


def describe(a: dict) -> dict:
    """Template helper: adds `image` (a browser-safe media type or '') to an artifact row."""
    return {**a, "image": IMAGE_TYPES.get(Path(a["path"]).suffix.lower(), "")}
