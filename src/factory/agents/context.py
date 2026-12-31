"""ContextBuilder: give the agent a map and the task; it fetches details with tools."""
from __future__ import annotations

import ast
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from ..core.config import TargetConfig
from ..core.models import Issue
from ..sandbox.base import SandboxError, confine

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".pytest_cache", "dist", "build"}
CHARS_PER_TOKEN = 4
MAX_FILE_BYTES = 5_000_000  # larger files are not loaded into the server's memory
MAX_PATH_CHARS = 1000       # a longer word in an issue is not a path


@dataclass
class Layer:
    name: str
    text: str
    dest: str = "user"          # "user" message or "system" section
    files: list[str] = field(default_factory=list)


@dataclass
class Context:
    system_sections: dict[str, str]
    user_message: str
    report: dict


def assemble(layers: list[Layer], max_chars: int) -> Context:
    """Layers are in priority order; the lowest-priority text is truncated first (deterministic)."""
    remaining, kept, report = max_chars, [], []
    for l in layers:
        text, truncated = l.text, False
        if len(text) > remaining:
            marker = "\n[...truncated to fit context budget...]"
            text = (text[: max(0, remaining - len(marker))] + marker) if remaining > len(marker) else ""
            truncated = True
        remaining = max(0, remaining - len(text))
        report.append({"layer": l.name, "chars": len(text), "original_chars": len(l.text),
                       "truncated": truncated, "files": l.files})
        if text.strip():
            kept.append(Layer(l.name, text, l.dest, l.files))
    sections = {l.name: l.text for l in kept if l.dest == "system"}
    user = "\n\n".join(f"# {l.name}\n\n{l.text}" for l in kept if l.dest == "user")
    return Context(sections, user, {"max_chars": max_chars, "layers": report})


def read_inside(root: Path, rel: str | Path) -> str | None:
    """Read a workspace file only if it (after following symlinks) is a regular file inside the workspace.
    The workspace was written by sandboxed code, so a symlink there must never reach a host file."""
    try:
        p = confine(root, rel)
    except (SandboxError, OSError):
        return None
    try:
        if not p.is_file() or p.stat().st_size > MAX_FILE_BYTES:
            return None
        return p.read_text()
    except (UnicodeDecodeError, OSError):
        return None


def _walk_files(root: Path) -> list[str]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):  # does not descend into symlinked directories
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        rel = Path(dirpath).relative_to(root)
        files += [str(rel / f) if rel != Path(".") else f for f in filenames if f not in SKIP_DIRS]
    return sorted(files)


def code_map(root: Path, mode: str = "ast", limit: int = 400) -> tuple[str, list[str]]:
    files = _walk_files(root)
    lines = ["Files:"] + [f"  {f}" for f in files[:limit]]
    if len(files) > limit:
        lines.append(f"  ... and {len(files) - limit} more")
    if mode == "ast":
        outline = []
        for f in files[:limit]:
            if not f.endswith(".py"):
                continue
            src = read_inside(root, f)
            if src is None:
                continue
            try:
                tree = ast.parse(src)
            except (SyntaxError, ValueError, RecursionError, MemoryError):  # the last two: very deep expressions
                continue
            syms = []
            for n in tree.body:
                if isinstance(n, ast.ClassDef):
                    methods = [m.name for m in n.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
                    syms.append(f"class {n.name}({', '.join(methods)})")
                elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    syms.append(f"def {n.name}")
            if syms:
                outline.append(f"  {f}: " + "; ".join(syms))
        if outline:
            lines += ["", "Symbols:"] + outline
    return "\n".join(lines), files


def format_issue(issue: Issue, max_chars: int | None = None) -> str:
    """The issue and its comments, oldest first. When that is longer than `max_chars`, older comments are left out,
    agents' before humans', so that what a human said last is what survives."""
    head = [f"Issue {issue.id}: {issue.title}", f"Origin: {issue.origin}  Status: {issue.status.value}", ""]
    said = [f"\n--- comment {c.n} [{c.kind}] by {c.author}\n{c.body}" for c in issue.comments]
    full = "\n".join([*head, issue.body, *said])
    if max_chars is None or len(full) <= max_chars:
        return full
    room = max(0, max_chars - len("\n".join(head)) - 100)  # 100: the note about what was left out
    # the description gets what the comments do not need, and at least half
    body = _cut(issue.body, max(room // 2, room - sum(len(t) + 1 for t in said)))
    room -= len(body)
    newest_first = range(len(said) - 1, -1, -1)
    order = sorted(newest_first, key=lambda i: not issue.comments[i].author.startswith("human:"))
    kept: dict[int, str] = {}
    for i in order:
        if len(said[i]) + 1 <= room:
            kept[i] = said[i]
        elif not kept and room > 200:  # even the first choice is too long: show its beginning
            kept[i] = _cut(said[i], room - 1)
        else:
            continue
        room -= len(kept[i]) + 1
    left = len(said) - len(kept)
    note = [f"\n[{left} older comments left out to fit the context budget]"] if left else []
    return "\n".join([*head, body, *note, *(kept[i] for i in sorted(kept))])


def _cut(text: str, n: int) -> str:
    marker = "\n[...cut to fit the context budget...]"
    return text if len(text) <= n else text[: max(0, n - len(marker))] + marker


def _path_like(text: str):
    """Words that could name a file or directory. Taken word by word: a single pattern for "something.ext" would
    backtrack over every long word, such as a pasted token."""
    for word in re.findall(r"[\w./-]+", text):
        word = word.rstrip(".").lstrip("/")
        if len(word) <= MAX_PATH_CHARS and ("/" in word.rstrip("/") or re.search(r"\.\w", word)):
            yield word


class ContextBuilder:
    def __init__(self, target: TargetConfig, root: Path, store=None, repo=None):
        """`repo` is the CodeRepo that created the worktree `root`; git history is read only through it."""
        self.t, self.root, self.store, self.repo = target, Path(root), store, repo

    def build(self, issue: Issue | None, *, extra_task: str = "", max_steps: int = 0) -> Context:
        cfg = self.t.context
        layers: list[Layer] = []
        max_chars = cfg.max_tokens * CHARS_PER_TOKEN
        # the extra task (a diff, the last failure) follows the issue, and keeps up to half of the budget
        task = format_issue(issue, max_chars - min(len(extra_task), max_chars // 2)) if issue else ""
        if extra_task:
            task += "\n\n" + extra_task
        layers.append(Layer("Task", task))
        know, kfiles = [], []
        for name in cfg.knowledge_files:
            text = read_inside(self.root, name)
            if text is not None:
                know.append(f"### {name}\n{text}")
                kfiles.append(name)
        docs = self.root / "docs"
        if docs.is_dir() and not docs.is_symlink():
            idx = []
            for d in sorted(docs.glob("*.md")):
                text = read_inside(self.root, f"docs/{d.name}")
                if text is None:
                    continue
                first = next((l.lstrip("# ").strip() for l in text.splitlines() if l.strip()), "")
                idx.append(f"- docs/{d.name}: {first}")
            if idx:
                know.append("### docs index (read on demand)\n" + "\n".join(idx))
        layers.append(Layer("Project knowledge", "\n\n".join(know), "system", kfiles))
        if cfg.code_map != "none":
            text, files = code_map(self.root, cfg.code_map)
            layers.append(Layer("Code map", text, "user", files))
        layers.append(Layer("History", self._history(issue), "user"))
        params = [f"test command: {self.t.test_cmd}"]
        if self.t.build_cmd:
            params.append(f"build command: {self.t.build_cmd}")
        params.append("protected paths: " + (", ".join(self.t.protected_paths) or "none"))
        if max_steps:
            params.append(f"step limit: {max_steps}")
        layers.append(Layer("Run parameters", "\n".join(params), "system"))
        return assemble(layers, max_chars)

    def _has(self, path: str) -> bool:
        try:
            return confine(self.root, path).exists()
        except (SandboxError, OSError, ValueError, RuntimeError):  # outside, too long a name, a symlink loop
            return False

    def _history(self, issue: Issue | None) -> str:
        out = []
        if issue:
            text = issue.title + "\n" + issue.body + "\n".join(c.body for c in issue.comments)
            paths = sorted({m for m in _path_like(text) if self._has(m)})[:5]
            for p in paths if self.repo else ():
                log = self.repo.git_in(self.root, "log", "-n", "5", "--oneline", "--", p, check=False).strip()
                if log:
                    out.append(f"git log for {p}:\n{log}")
            if self.store and self.t.context.include_similar_issues:
                for s in self.store.similar(issue.title + " " + issue.body, exclude=issue.id):
                    out.append(f"Similar merged issue {s.id}: {s.title}\n{s.body[:400]}")
        return "\n\n".join(out)
