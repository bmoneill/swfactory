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
    if not p.is_file():
        return None
    try:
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
            except (SyntaxError, ValueError):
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


def format_issue(issue: Issue) -> str:
    out = [f"Issue {issue.id}: {issue.title}", f"Origin: {issue.origin}  Status: {issue.status.value}",
           "", issue.body]
    for c in issue.comments:
        out += ["", f"--- comment {c.n} [{c.kind}] by {c.author}", c.body]
    return "\n".join(out)


class ContextBuilder:
    def __init__(self, target: TargetConfig, root: Path, store=None, repo=None):
        """`repo` is the CodeRepo that created the worktree `root`; git history is read only through it."""
        self.t, self.root, self.store, self.repo = target, Path(root), store, repo

    def build(self, issue: Issue | None, *, extra_task: str = "", max_steps: int = 0) -> Context:
        cfg = self.t.context
        layers: list[Layer] = []
        task = format_issue(issue) if issue else ""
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
        return assemble(layers, cfg.max_tokens * CHARS_PER_TOKEN)

    def _history(self, issue: Issue | None) -> str:
        out = []
        if issue:
            text = issue.title + "\n" + issue.body + "\n".join(c.body for c in issue.comments)
            paths = sorted({m for m in re.findall(r"[\w./-]+\.\w+|[\w-]+/[\w./-]+", text)
                            if (self.root / m).exists()})[:5]
            for p in paths if self.repo else ():
                log = self.repo.git_in(self.root, "log", "-n", "5", "--oneline", "--", p, check=False).strip()
                if log:
                    out.append(f"git log for {p}:\n{log}")
            if self.store and self.t.context.include_similar_issues:
                for s in self.store.similar(issue.title + " " + issue.body, exclude=issue.id):
                    out.append(f"Similar merged issue {s.id}: {s.title}\n{s.body[:400]}")
        return "\n\n".join(out)
