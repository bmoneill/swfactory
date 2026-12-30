"""Run a sandboxed command while holding only a bounded part of its output. PROTECTED PATH."""
from __future__ import annotations

import codecs
import os
import selectors
import subprocess
import time
from collections.abc import Callable

from .base import ExecResult

KEEP = 256 * 1024                  # bytes kept from each end of the output; callers trim further for display
OUTPUT_LIMIT = 64 * 1024 * 1024    # a command that prints more than this is runaway and gets killed
POLL_SECONDS = 0.2


class BoundedOutput:
    """The first and last KEEP bytes of a stream, in constant memory."""

    def __init__(self, keep: int = KEEP):
        self.keep, self.total, self.head, self.tail = keep, 0, bytearray(), bytearray()

    def add(self, data: bytes) -> None:
        self.total += len(data)
        room = self.keep - len(self.head)
        self.head += data[:room]
        self.tail += data[room:]
        if len(self.tail) > 2 * self.keep:  # not on every chunk: that would copy the tail each time
            del self.tail[:-self.keep]

    def text(self) -> str:
        """Decoded only here, so a character split between two reads survives. Bytes that are not UTF-8 are replaced."""
        tail = bytes(self.tail[-self.keep:])
        omitted = self.total - len(self.head) - len(tail)
        if not omitted:
            s = bytes(self.head + tail).decode(errors="replace")
        else:  # both cuts can fall inside a character: drop its remains
            cut = next((i for i, b in enumerate(tail[:4]) if b & 0xC0 != 0x80), 0)
            s = (codecs.getincrementaldecoder("utf-8")("replace").decode(bytes(self.head))
                 + f"\n...[{omitted} bytes omitted]...\n" + tail[cut:].decode(errors="replace"))
        return s.replace("\r\n", "\n").replace("\r", "\n")


def run_bounded(cmd: list[str], timeout: float, kill: Callable[[subprocess.Popen], None], **popen) -> ExecResult:
    """Run `cmd` and return its exit code and output, stderr interleaved with stdout.

    `kill` must stop everything the command started. It is called when the command runs past `timeout` or
    OUTPUT_LIMIT, and when the command has exited but something it left behind still holds the output open."""
    out, deadline, finished = BoundedOutput(), time.monotonic() + timeout, False
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **popen)
    try:
        with p.stdout, selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                exited = p.poll() is not None  # asked before reading, so nothing printed before the exit is missed
                if sel.select(0 if exited else min(left, POLL_SECONDS)):
                    data = os.read(p.stdout.fileno(), 65536)
                    if not data:
                        break
                    out.add(data)
                    if out.total > OUTPUT_LIMIT:
                        note = f"\n[killed: the command printed more than {OUTPUT_LIMIT} bytes]"
                        return ExecResult(137, out.text() + note)
                elif exited:
                    return ExecResult(p.returncode, out.text())
        code = p.wait(max(deadline - time.monotonic(), 0))  # output can be closed long before the exit
        finished = True
        return ExecResult(code, out.text())
    except subprocess.TimeoutExpired:
        return ExecResult(124, out.text() + "\n[timed out]", True)
    finally:
        if not finished:
            kill(p)
            p.wait()
