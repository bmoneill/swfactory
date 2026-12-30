"""Agent tools. No tool here can reach `accepted` or `merged`; create_issue only makes `proposed` issues."""
from __future__ import annotations

import base64
import os
import re
import struct
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from ..core.db import FEEDBACK_CATEGORIES
from ..core.models import Status
from ..llm.types import ImageBlock, ToolSpec
from ..orchestrator.budget import BudgetExceeded
from ..sandbox.base import SandboxError
from .context import SKIP_DIRS

MAX_OUTPUT = 20_000


@dataclass
class ToolContext:
    fx: object                      # Factory
    target: str
    role: str
    run_id: str
    actor: str                      # agent:<role>:<run_id>
    issue_id: str | None = None
    sandbox: object | None = None
    test_cmd: str = ""
    step: int = 0
    done: str | None = None         # None | "finish" | "asked"
    summary: str = ""
    question: str = ""
    allowed_targets: tuple[str, ...] = ()
    notes: dict = field(default_factory=dict)
    images: list[ImageBlock] = field(default_factory=list)   # attached to the next tool result by the loop

    def take_images(self) -> list[ImageBlock]:
        out, self.images = self.images, []
        return out


@dataclass
class Tool:
    spec: ToolSpec
    fn: Callable[[ToolContext, dict], str]


TOOLS: dict[str, Tool] = {}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


def tool(name: str, description: str, props: dict, required: list[str] | None = None):
    def deco(fn):
        TOOLS[name] = Tool(ToolSpec(name, description, _schema(props, required)), fn)
        return fn
    return deco


def _trim(s: str, n: int = MAX_OUTPUT) -> str:
    return s if len(s) <= n else s[: n // 2] + f"\n...[{len(s) - n} chars truncated]...\n" + s[-n // 2:]


S = {"type": "string"}


def _sb(ctx: ToolContext):
    if ctx.sandbox is None:
        raise SandboxError("this role has no workspace")
    return ctx.sandbox


@tool("read_file", "Read a text file in the workspace (optionally a 1-based line range).",
      {"path": S, "start": {"type": "integer"}, "end": {"type": "integer"}}, ["path"])
def read_file(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    if not p.is_file():
        return f"error: {a['path']} is not a file"
    lines = p.read_text(errors="replace").splitlines()
    s, e = int(a.get("start") or 1), int(a.get("end") or len(lines))
    return _trim("\n".join(f"{i}\t{l}" for i, l in enumerate(lines[s - 1:e], s)))


MAX_IMAGE_BYTES = 3_000_000
MAX_IMAGES_PER_RUN = 40   # screenshots cost tokens on every later step of the run


def sniff_image(head: bytes) -> str | None:
    """Media type from the file's own bytes: the extension is chosen by whoever wrote the file."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


@tool("view_image", "Look at an image file in the workspace (png, jpeg, gif or webp; max 3 MB), e.g. a "
      "screenshot your tests or the game wrote. Keep screenshots modest in size (about 1280x720 or less).",
      {"path": S}, ["path"])
def view_image(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    if not p.is_file():
        return f"error: {a['path']} is not a file"
    if p.stat().st_size > MAX_IMAGE_BYTES:
        return f"error: {a['path']} is {p.stat().st_size} bytes; the limit is {MAX_IMAGE_BYTES}. Render a smaller image."
    if ctx.notes.get("images", 0) >= MAX_IMAGES_PER_RUN:
        return f"error: image limit reached ({MAX_IMAGES_PER_RUN} per run); describe what you need from the next one"
    data = p.read_bytes()
    media = sniff_image(data[:16])
    if not media:
        return f"error: {a['path']} is not a png, jpeg, gif or webp image"
    ctx.notes["images"] = ctx.notes.get("images", 0) + 1
    ctx.images.append(ImageBlock(media, base64.b64encode(data).decode()))
    size = ""
    if media == "image/png" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        size = f", {w}x{h}"
    return f"showing {a['path']} ({media}{size}, {len(data)} bytes)"


@tool("list_dir", "List a directory in the workspace.", {"path": S})
def list_dir(ctx, a):
    p = _sb(ctx).resolve(a.get("path") or ".")
    if not p.is_dir():
        return f"error: {a.get('path')} is not a directory"
    return "\n".join(sorted(c.name + ("/" if c.is_dir() else "") for c in p.iterdir() if c.name != ".git"))


@tool("search", "Regex search over files in the workspace, or in one file or directory (path). Returns "
      "file:line:text. Skips dependency and build directories such as .venv and node_modules unless path names one.",
      {"pattern": S, "path": S}, ["pattern"])
def search(ctx, a):
    sb = _sb(ctx)
    root = sb.root.resolve()
    base = sb.resolve(a.get("path") or ".")
    if not base.exists():
        return f"error: {a['path']} does not exist"
    rx, out = re.compile(a["pattern"]), []
    # os.walk yields nothing for a file, and does not descend into symlinked directories
    for dirpath, dirnames, filenames in [(base.parent, [], [base.name])] if base.is_file() else os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d.lower() != ".git" and d not in SKIP_DIRS)
        for name in sorted(filenames):
            rel = (Path(dirpath) / name).relative_to(root)
            try:
                f = sb.resolve(str(rel))  # a symlink may point anywhere on the host: confine it
            except SandboxError:
                continue
            if not f.is_file():
                continue
            try:
                for i, line in enumerate(f.read_text().splitlines(), 1):
                    if rx.search(line):
                        out.append(f"{rel}:{i}:{line[:200]}")
            except (UnicodeDecodeError, OSError):
                continue
            if len(out) >= 200:
                return "\n".join(out[:200])
    return "\n".join(out) or "no matches"


@tool("write_file", "Create or overwrite a file in the workspace.", {"path": S, "content": S}, ["path", "content"])
def write_file(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(a["content"])
    return f"wrote {a['path']} ({len(a['content'])} chars)"


@tool("apply_patch", "Replace one exact occurrence of old_text with new_text in an existing file.",
      {"path": S, "old_text": S, "new_text": S}, ["path", "old_text", "new_text"])
def apply_patch(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    if not p.is_file():
        return f"error: {a['path']} does not exist"
    text = p.read_text()
    n = text.count(a["old_text"])
    if n != 1:
        return f"error: old_text must match exactly once, found {n} matches"
    p.write_text(text.replace(a["old_text"], a["new_text"], 1))
    return f"patched {a['path']}"


@tool("run_command", "Run a shell command in the sandbox (no network, no credentials).", {"command": S}, ["command"])
def run_command(ctx, a):
    r = _sb(ctx).run(a["command"])
    return _trim(f"exit code {r.exit_code}\n{r.output}")


@tool("run_tests", "Run the target's test command in the sandbox.", {})
def run_tests(ctx, a):
    r = _sb(ctx).run(ctx.test_cmd)
    return _trim(f"exit code {r.exit_code} ({'PASS' if r.exit_code == 0 else 'FAIL'})\n{r.output}")


@tool("post_plan", "Post your implementation plan (files, approach, test plan) as a comment on the issue.",
      {"text": S}, ["text"])
def post_plan(ctx, a):
    if not ctx.issue_id:
        return "error: no issue"
    ctx.fx.stores[ctx.target].comment(ctx.issue_id, author=ctx.actor, body=a["text"], kind="plan", run=ctx.run_id)
    return "plan posted"


@tool("create_issue", "File a new issue. It enters as 'proposed' and a human decides whether to accept it.",
      {"title": S, "body": S, "target": S, "labels": {"type": "array", "items": S},
       "feedback_ids": {"type": "array", "items": {"type": "integer"}}}, ["title", "body"])
def create_issue(ctx, a):
    target = a.get("target") or ctx.target
    if target not in (ctx.allowed_targets or (ctx.target,)):
        return f"error: you may not file issues in target {target!r}"
    if not ctx.fx.budget.take_agent_issue():
        return "error: daily cap on agent-created issues reached"
    ref = ""
    store = ctx.fx.stores[target]
    body = a["body"]
    if a.get("feedback_ids"):
        body += "\n\nFeedback: " + ", ".join(f"#{i}" for i in a["feedback_ids"])
    issue = store.create(title=a["title"], body=body, actor=ctx.actor, labels=a.get("labels") or [],
                         run=ctx.run_id)  # always 'proposed' for agents (enforced by the state machine)
    if a.get("feedback_ids"):
        ref = f"{target}/{issue.id}"
        ctx.fx.db.set_feedback_status([int(i) for i in a["feedback_ids"]], "clustered",
                                      retro_run_id=ctx.run_id, issue_ref=ref)
    return f"created issue {issue.id} in {target} (proposed)"


@tool("ask_question", "Ask the human one clarifying question. Ends your run; the issue waits for an answer.",
      {"text": S}, ["text"])
def ask_question(ctx, a):
    if not ctx.issue_id:
        return "error: no issue"
    store = ctx.fx.stores[ctx.target]
    store.comment(ctx.issue_id, author=ctx.actor, body=a["text"], kind="question", run=ctx.run_id)
    store.transition(ctx.issue_id, Status.NEEDS_INFO, actor=ctx.actor, run=ctx.run_id)
    ctx.done, ctx.question = "asked", a["text"]
    return "question posted; run ends"


@tool("give_feedback", "Tell the Retro agent about friction you hit. Not an issue; needs no human action.",
      {"category": {"type": "string", "enum": list(FEEDBACK_CATEGORIES)}, "text": S,
       "severity": {"type": "string", "enum": ["low", "medium", "high"]}, "step_ref": {"type": "integer"}},
      ["category", "text"])
def give_feedback(ctx, a):
    reason = ctx.fx.budget.feedback_allowed(ctx.run_id)
    if reason:
        return f"feedback not recorded: {reason}"
    fid = ctx.fx.db.add_feedback(run_id=ctx.run_id, role=ctx.role, target=ctx.target, issue_id=ctx.issue_id or "",
                                 category=a["category"], text=a["text"], severity=a.get("severity", ""),
                                 step_ref=a.get("step_ref", ctx.step))
    return f"feedback #{fid} recorded" if fid else "duplicate feedback ignored"


@tool("dismiss_feedback", "Retro only: dismiss feedback items that are not actionable.",
      {"feedback_ids": {"type": "array", "items": {"type": "integer"}}, "reason": S}, ["feedback_ids", "reason"])
def dismiss_feedback(ctx, a):
    ctx.fx.db.set_feedback_status([int(i) for i in a["feedback_ids"]], "dismissed",
                                  retro_run_id=ctx.run_id, reason=a["reason"])
    return f"dismissed {len(a['feedback_ids'])} items"


@tool("finish", "End the run with a short factual summary. Optionally leave feedback about the process.",
      {"summary": S, "feedback": S}, ["summary"])
def finish(ctx, a):
    ctx.done, ctx.summary = "finish", a["summary"]
    if a.get("feedback"):
        give_feedback(ctx, {"category": "other", "text": a["feedback"]})
    return "done"


def specs_for(allowed: list[str]) -> list[ToolSpec]:
    return [TOOLS[n].spec for n in allowed if n in TOOLS]


def execute(name: str, args: dict, ctx: ToolContext, allowed: list[str]) -> tuple[str, bool]:
    if name not in allowed or name not in TOOLS:
        return f"error: tool {name!r} is not available to the {ctx.role} role", True
    try:
        out = TOOLS[name].fn(ctx, args or {})
        return out, out.startswith("error:")
    except BudgetExceeded:
        raise
    except KeyError as e:
        return f"error: missing argument {e}", True
    except Exception as e:  # tool errors go back to the model, not up the stack
        return f"error: {type(e).__name__}: {e}", True
