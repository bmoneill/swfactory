"""Agent tools. No tool here can reach `accepted` or `merged`; create_issue only makes `proposed` issues."""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import struct
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable

from ..core.db import FEEDBACK_CATEGORIES
from ..core.models import Status
from ..llm.types import ImageBlock, ToolSpec
from ..orchestrator.budget import BudgetExceeded
from ..sandbox.base import SandboxError
from .context import MAX_FILE_BYTES, SKIP_DIRS

log = logging.getLogger("factory.tools")

MAX_OUTPUT = 20_000
MAX_MATCHES = 200
SEARCH_SECONDS = 10
SEARCH_WORKER = Path(__file__).with_name("search_worker.py")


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
    size = p.stat().st_size
    if size > MAX_FILE_BYTES:
        if not (a.get("start") or a.get("end")):
            return f"error: {a['path']} is {size} bytes; read part of it with start and end"
        return _line_range(p, int(a.get("start") or 1), int(a["end"]) if a.get("end") else None)
    lines = p.read_text(errors="replace").splitlines()
    s, e = int(a.get("start") or 1), int(a.get("end") or len(lines))
    return _trim("\n".join(f"{i}\t{l}" for i, l in enumerate(lines[s - 1:e], s)))


def _line_range(p: Path, start: int, end: int | None) -> str:
    """Lines `start` to `end` of a file too large to load: read in pieces, stopping once there is enough to show."""
    out, size, n, at_start = [], 0, 1, True
    with p.open(errors="replace") as f:
        while (end is None or n <= end) and size <= MAX_OUTPUT:
            piece = f.readline(MAX_OUTPUT)
            if not piece:
                break
            if at_start and n >= start:  # only the beginning of a line longer than a piece is shown
                out.append(f"{n}\t" + piece.rstrip("\n"))
                size += len(out[-1]) + 1
            at_start = piece.endswith("\n")
            n += at_start
    return _trim("\n".join(out))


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
    files, large = [], 0
    # os.walk yields nothing for a file, and does not descend into symlinked directories
    for dirpath, dirnames, filenames in [(base.parent, [], [base.name])] if base.is_file() else os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d.lower() != ".git" and d not in SKIP_DIRS)
        for name in sorted(filenames):
            rel = (Path(dirpath) / name).relative_to(root)
            try:
                f = sb.resolve(str(rel))  # a symlink may point anywhere on the host: confine it
                if not f.is_file():
                    continue
                if f.stat().st_size > MAX_FILE_BYTES:
                    large += 1
                    continue
            except (SandboxError, OSError):
                continue
            files.append((str(rel), str(f)))
    job = {"pattern": a["pattern"], "files": files, "limit": MAX_MATCHES, "seconds": SEARCH_SECONDS + 5}
    try:
        p = subprocess.run([sys.executable, "-I", "-S", str(SEARCH_WORKER)], input=json.dumps(job).encode(),
                           capture_output=True, timeout=SEARCH_SECONDS)
    except subprocess.TimeoutExpired:
        return f"error: the search did not finish within {SEARCH_SECONDS} seconds; use a simpler pattern or a narrower path"
    if p.returncode != 0:
        log.warning("search worker failed (%s): %s", p.returncode, p.stderr.decode(errors="replace")[-500:])
        return "error: the search failed; use a simpler pattern or a narrower path"
    result = json.loads(p.stdout)
    if "error" in result:
        return f"error: {result['error']}"
    note = f"\n[{large} files over {MAX_FILE_BYTES} bytes were not searched]" if large else ""
    return ("\n".join(result["matches"]) or "no matches") + note


@tool("write_file", "Create or overwrite a file in the workspace.", {"path": S, "content": S}, ["path", "content"])
def write_file(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    if p.exists() and not p.is_file():  # opening a FIFO for writing waits for a reader that never comes
        return f"error: {a['path']} is not a regular file"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(a["content"])
    return f"wrote {a['path']} ({len(a['content'])} chars)"


def _crlf(s: str) -> str:
    return re.sub(r"\r?\n", "\r\n", s)


@tool("apply_patch", "Replace one exact occurrence of old_text with new_text in an existing file.",
      {"path": S, "old_text": S, "new_text": S}, ["path", "old_text", "new_text"])
def apply_patch(ctx, a):
    p = _sb(ctx).resolve(a["path"])
    if not p.is_file():
        return f"error: {a['path']} does not exist"
    if p.stat().st_size > MAX_FILE_BYTES:
        return f"error: {a['path']} is over {MAX_FILE_BYTES} bytes, too large to patch; edit it with a command"
    with p.open(newline="") as f:  # keep every line ending as it is
        text = f.read()
    old, new = a["old_text"], a["new_text"]
    if "\r\n" in text:  # the model writes "\n" whatever the file uses
        if old not in text:
            old = _crlf(old)
        if "\r\n" in old or "\n" not in old:
            new = _crlf(new)
    n = text.count(old)
    if n != 1:
        return f"error: old_text must match exactly once, found {n} matches"
    with p.open("w", newline="") as f:
        f.write(text.replace(old, new, 1))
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
    ids = a.get("feedback_ids") or []
    # checked before anything is filed: an error afterwards would lead the agent to file the issue again
    if not isinstance(ids, list) or not all(str(i).isdecimal() and 0 < int(str(i)) < 2**63 for i in ids):
        return f"error: feedback_ids must be a list of feedback numbers, got {ids!r}; no issue was created"
    ids = [int(str(i)) for i in ids]
    if not ctx.fx.budget.take_agent_issue():
        return "error: daily cap on agent-created issues reached"
    store = ctx.fx.stores[target]
    body = a["body"]
    if ids:
        body += "\n\nFeedback: " + ", ".join(f"#{i}" for i in ids)
    issue = store.create(title=a["title"], body=body, actor=ctx.actor, labels=a.get("labels") or [],
                         run=ctx.run_id)  # always 'proposed' for agents (enforced by the state machine)
    note = ""
    if ids:
        try:
            ctx.fx.db.set_feedback_status(ids, "clustered", retro_run_id=ctx.run_id, issue_ref=f"{target}/{issue.id}")
        except Exception as e:  # the issue exists, so this must not read as a failure to create it
            log.warning("could not mark feedback %s as filed in %s/%s: %s", ids, target, issue.id, e)
            note = "; the feedback could not be marked, do not file the issue again"
    return f"created issue {issue.id} in {target} (proposed){note}"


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
