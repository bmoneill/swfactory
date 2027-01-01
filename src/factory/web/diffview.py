"""Parse a unified diff (``git diff`` output) into a structure the review template renders as a split or unified view.

Nothing here produces HTML: every piece of diff text stays a plain ``str`` inside :class:`Line.segs` (a list of
``(text, changed)`` pairs), and the template emits it through Jinja's autoescaping. There is no ``|safe`` anywhere
in the path, so a ``<script>`` in a diff line is always shown as text.

The reviewer approves what this shows, so nothing may go missing: characters that a browser would hide, or treat as
a line break or a change of direction, are marked by :func:`visible`, and a line the parser does not understand is
kept in :attr:`FileDiff.unread` instead of being skipped.
"""
from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
TOKEN_RE = re.compile(r"\w+|\s+|[^\w\s]", re.UNICODE)

# Characters that show as nothing or as blank space, break the line, or reorder the text around them: controls (not
# tab), odd spaces, zero-width characters, bidi controls, fillers, variation selectors and tags.
HIDDEN_RE = re.compile(r"([\x00-\x08\x0a-\x1f\x7f-\xa0\xad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2000-\u200f"
                       r"\u2028-\u202f\u205f-\u206f\u2800\u3000\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\ufffb"
                       r"\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff])")

MAX_INTRALINE_CHARS = 1500      # skip word-level highlighting for pathological lines
MIN_INTRALINE_RATIO = 0.35      # lines that share little read better as plain whole-line changes
MAX_LINES_PER_FILE = 6000       # beyond this the page would become unusably heavy; the rest is summarised
LARGE_CHANGED_LINES = 400       # files with more changed lines than this start collapsed

STATUS_LABELS = {"added": "Added", "modified": "Modified", "deleted": "Deleted", "renamed": "Renamed",
                 "copied": "Copied", "mode": "Mode Changed"}
STATUS_TONES = {"added": "green", "modified": "blue", "deleted": "red", "renamed": "violet", "copied": "violet",
                "mode": "gray"}
MODE_NOTES = {"120000": "Symbolic link; the text shown is the path it points to.",
              "160000": "Submodule; the text shown is the commit it points to."}


@dataclass
class Line:
    kind: str                         # "ctx" | "add" | "del"
    old_no: int | None
    new_no: int | None
    segs: list[tuple[str, bool]]      # [(text, highlighted)] without the +/-/space prefix
    noeol: bool = False               # followed by "\ No newline at end of file"

    @property
    def text(self) -> str:
        return "".join(t for t, _ in self.segs)

    @property
    def sign(self) -> str:
        return {"add": "+", "del": "-"}.get(self.kind, " ")


@dataclass
class Hunk:
    section: str                      # text git shows after it (the enclosing function, usually)
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    lines: list[Line] = field(default_factory=list)
    rows: list[tuple[Line | None, Line | None]] = field(default_factory=list)   # split view: (left, right)

    @property
    def title(self) -> str:
        return f"@@ -{self.old_start},{self.old_count} +{self.new_start},{self.new_count} @@"


@dataclass
class FileDiff:
    old_path: str
    new_path: str
    status: str = "modified"          # added | modified | deleted | renamed | copied | mode
    binary: bool = False
    old_mode: str = ""
    new_mode: str = ""
    similarity: int | None = None
    hunks: list[Hunk] = field(default_factory=list)
    additions: int = 0
    deletions: int = 0
    truncated: int = 0                # diff lines dropped because the file was enormous
    crlf: bool = False                # every line ends in CRLF; the CRs are left out of the lines
    unread: list[str] = field(default_factory=list)   # raw lines the parser could not place
    index: int = 0

    @property
    def path(self) -> str:
        return self.old_path if self.status == "deleted" else self.new_path

    @property
    def label(self) -> str:
        return STATUS_LABELS.get(self.status, self.status.title())

    @property
    def tone(self) -> str:
        return STATUS_TONES.get(self.status, "gray")

    @property
    def anchor(self) -> str:
        return f"file-{self.index}"

    @property
    def changed(self) -> int:
        return self.additions + self.deletions

    @property
    def large(self) -> bool:
        return self.changed > LARGE_CHANGED_LINES

    @property
    def add_pct(self) -> int:
        """Share of this file's changes that are additions (0-100), for the little proportion bar."""
        return round(100 * self.additions / self.changed) if self.changed else 0

    @property
    def mode_changed(self) -> bool:
        return bool(self.old_mode and self.new_mode and self.old_mode != self.new_mode)

    @property
    def mode_note(self) -> str:
        """What the reviewer should know about an unusual kind of file."""
        if self.status == "added" and self.new_mode == "100755":
            return "Added as an executable file."
        return MODE_NOTES.get(self.new_mode or self.old_mode, "")

    @property
    def note(self) -> str:
        """A one-line explanation when there are no hunks to show."""
        if self.hunks:
            return ""
        if self.binary:
            return "Binary file; contents are not shown."
        if self.status == "renamed":
            return "Renamed without content changes."
        if self.status == "copied":
            return "Copied without content changes."
        if self.status in ("added", "deleted"):
            return "Empty file."
        if self.mode_changed:
            return f"File mode changed from {self.old_mode} to {self.new_mode}."
        return "No textual changes."


@dataclass
class DiffStats:
    files: int
    additions: int
    deletions: int


# ---------------------------------------------------------------- hidden characters
def visible(text: str) -> list[tuple[str, str]]:
    """Split text into ``(piece, name)`` pairs. An ordinary piece has no name; a hidden character becomes a stand-in
    such as ``␍`` or ``U+202E``, with its name for the tooltip."""
    out: list[tuple[str, str]] = []
    for i, piece in enumerate(HIDDEN_RE.split(text)):
        if i % 2:
            cp = ord(piece)
            stand_in = chr(0x2400 + cp) if cp < 0x20 else "␡" if cp == 0x7f else f"U+{cp:04X}"
            out.append((stand_in, f"U+{cp:04X} {unicodedata.name(piece, 'control character')}"))
        elif piece:
            out.append((piece, ""))
    return out


# ---------------------------------------------------------------- intra-line highlighting
def _tokens(s: str) -> list[str]:
    return TOKEN_RE.findall(s)


def intraline(old: str, new: str) -> tuple[list[tuple[str, bool]], list[tuple[str, bool]]]:
    """Word-level diff of two lines -> (old segments, new segments). Falls back to one unhighlighted segment each
    (the whole line is already tinted) when the lines are too long or too dissimilar for highlighting to help."""
    plain = ([(old, False)] if old else [], [(new, False)] if new else [])
    if not old or not new or len(old) > MAX_INTRALINE_CHARS or len(new) > MAX_INTRALINE_CHARS:
        return plain
    a, b = _tokens(old), _tokens(new)
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.ratio() < MIN_INTRALINE_RATIO:
        return plain
    left: list[tuple[str, bool]] = []
    right: list[tuple[str, bool]] = []

    def push(out: list, text: str, changed: bool) -> None:
        if not text:
            return
        if out and out[-1][1] == changed:
            out[-1] = (out[-1][0] + text, changed)
        else:
            out.append((text, changed))

    for op, i1, i2, j1, j2 in sm.get_opcodes():
        same = op == "equal"
        push(left, "".join(a[i1:i2]), not same)
        push(right, "".join(b[j1:j2]), not same)
    return left, right


# ---------------------------------------------------------------- pairing
def pair_rows(lines: list[Line]) -> list[tuple[Line | None, Line | None]]:
    """Split-view rows. Context lines sit on both sides
    a run of deletions followed by a run of additions is paired
    row by row (with word-level highlights), and the shorter side is padded with blank filler cells (``None``)."""
    rows: list[tuple[Line | None, Line | None]] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        if ln.kind == "ctx":
            rows.append((ln, ln))
            i += 1
            continue
        dels: list[Line] = []
        adds: list[Line] = []
        while i < n and lines[i].kind == "del":
            dels.append(lines[i])
            i += 1
        while i < n and lines[i].kind == "add":
            adds.append(lines[i])
            i += 1
        for k in range(max(len(dels), len(adds))):
            d = dels[k] if k < len(dels) else None
            a = adds[k] if k < len(adds) else None
            if d is not None and a is not None:
                d.segs, a.segs = intraline(d.text, a.text)
            rows.append((d, a))
    return rows


# ---------------------------------------------------------------- parsing
_ESC = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "a": "\a", "b": "\b", "f": "\f", "v": "\v"}


def _unquote(s: str) -> str:
    """Undo git's C-style quoting of unusual paths (``"a/caf\\303\\251.txt"``)."""
    if not (len(s) >= 2 and s[0] == '"' and s[-1] == '"'):
        return s
    body, out, i = s[1:-1], bytearray(), 0
    while i < len(body):
        c = body[i]
        if c == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            if nxt in "01234567":
                j = i + 1
                while j < len(body) and j < i + 4 and body[j] in "01234567":
                    j += 1
                out.append(int(body[i + 1:j], 8) & 0xFF)
                i = j
                continue
            out += _ESC.get(nxt, nxt).encode()
            i += 2
            continue
        out += c.encode()
        i += 1
    return out.decode("utf-8", "replace")


def _strip_prefix(p: str) -> str:
    p = _unquote(p)
    return p[2:] if p[:2] in ("a/", "b/") else p


def _paths_from_header(rest: str) -> tuple[str, str]:
    """``a/X b/Y`` (from ``diff --git``) -> (X, Y). Paths may hold spaces
    when X == Y the split is unambiguous."""
    if rest.startswith('"') or " \"b/" in rest:
        m = re.match(r'^("(?:[^"\\]|\\.)*"|\S+) ("(?:[^"\\]|\\.)*"|.+)$', rest)
        if m:
            return _strip_prefix(m.group(1)), _strip_prefix(m.group(2))
    body = rest[2:] if rest.startswith("a/") else rest
    n = (len(rest) - 5) // 2
    if len(rest) % 2 == 1 and rest[2:2 + n] == rest[n + 5:] and rest[2 + n:5 + n] == " b/":
        return rest[2:2 + n], rest[n + 5:]
    if " b/" in body:
        x, _, y = body.rpartition(" b/")
        return x, y
    parts = rest.split(" ", 1)
    return _strip_prefix(parts[0]), _strip_prefix(parts[-1])


def parse_diff(text: str) -> list[FileDiff]:
    """Parse ``git diff`` output (multi-file, any mix of added/deleted/renamed/binary/mode-only files)."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    hunk: Hunk | None = None
    old_left = new_left = 0
    old_no = new_no = 0
    in_binary_patch = False
    last: Line | None = None
    file_lines = 0
    lf_lines: list[int] = []                  # per file: how many hunk lines do not end in CR

    lines = text.split("\n") if text else []  # never splitlines(): it also splits on CR, FF, U+2028 and others
    if lines and lines[-1] == "":
        lines.pop()

    for raw in lines:
        in_hunk = hunk is not None and (old_left > 0 or new_left > 0)
        if in_hunk and raw and raw[0] in " +-":
            file_lines += 1
            lf_lines[-1] += not raw.endswith("\r")
            if file_lines > MAX_LINES_PER_FILE:
                cur.truncated += 1
                last = None
                if raw[0] == " ":
                    old_left -= 1
                    new_left -= 1
                elif raw[0] == "+":
                    new_left -= 1
                    cur.additions += 1
                else:
                    old_left -= 1
                    cur.deletions += 1
                continue
            body = raw[1:]
            if raw[0] == " ":
                last = Line("ctx", old_no, new_no, [(body, False)] if body else [])
                old_no += 1
                new_no += 1
                old_left -= 1
                new_left -= 1
            elif raw[0] == "+":
                last = Line("add", None, new_no, [(body, False)] if body else [])
                new_no += 1
                new_left -= 1
                cur.additions += 1
            else:
                last = Line("del", old_no, None, [(body, False)] if body else [])
                old_no += 1
                old_left -= 1
                cur.deletions += 1
            hunk.lines.append(last)
            continue
        if in_hunk and raw == "":            # a context line whose lone space was stripped by some tool
            file_lines += 1
            lf_lines[-1] += 1
            last = Line("ctx", old_no, new_no, [])
            old_no += 1
            new_no += 1
            old_left -= 1
            new_left -= 1
            hunk.lines.append(last)
            continue
        if raw.startswith("\\ ") and hunk is not None and (last is not None or cur.truncated):
            if last is not None:
                last.noeol = True
                lf_lines[-1] -= not last.text.endswith("\r")     # it has no line ending to compare
            continue

        if raw.startswith("diff --git "):
            hunk = None
            old_p, new_p = _paths_from_header(raw[len("diff --git "):])
            cur = FileDiff(old_p, new_p, index=len(files))
            files.append(cur)
            lf_lines.append(0)
            old_left = new_left = 0
            in_binary_patch = False
            last = None
            file_lines = 0
            continue
        if cur is None:
            continue                          # preamble (e.g. a commit message) before the first file

        m = HUNK_RE.match(raw) if not in_binary_patch else None
        if m:
            os_, oc, ns, nc, section = m.groups()
            hunk = Hunk(section.strip(), int(os_),
                        int(oc) if oc is not None else 1, int(ns), int(nc) if nc is not None else 1)
            cur.hunks.append(hunk)
            old_no, new_no = hunk.old_start, hunk.new_start
            old_left, new_left = hunk.old_count, hunk.new_count
            last = None
            continue
        if raw.startswith("GIT binary patch"):
            cur.binary = in_binary_patch = True
            continue
        if in_binary_patch:
            continue
        if raw.startswith("Binary files "):
            cur.binary = True
        elif raw.startswith("new file mode "):
            cur.status, cur.new_mode = "added", raw.split()[-1]
        elif raw.startswith("deleted file mode "):
            cur.status, cur.old_mode = "deleted", raw.split()[-1]
        elif raw.startswith("index "):
            if len(raw.split()) == 3:         # the mode is given here when it did not change
                cur.old_mode = cur.new_mode = raw.split()[-1]
        elif raw.startswith("old mode "):
            cur.old_mode = raw.split()[-1]
        elif raw.startswith("new mode "):
            cur.new_mode = raw.split()[-1]
        elif raw.startswith("similarity index "):
            try:
                cur.similarity = int(raw.split()[-1].rstrip("%"))
            except ValueError:
                pass
        elif raw.startswith("rename from "):
            cur.status, cur.old_path = "renamed", _unquote(raw[len("rename from "):])
        elif raw.startswith("rename to "):
            cur.status, cur.new_path = "renamed", _unquote(raw[len("rename to "):])
        elif raw.startswith("copy from "):
            cur.status, cur.old_path = "copied", _unquote(raw[len("copy from "):])
        elif raw.startswith("copy to "):
            cur.status, cur.new_path = "copied", _unquote(raw[len("copy to "):])
        elif raw.startswith("--- "):
            p = raw[4:].split("\t")[0]
            if p == "/dev/null":
                cur.status = "added"
            else:
                cur.old_path = _strip_prefix(p)
        elif raw.startswith("+++ "):
            p = raw[4:].split("\t")[0]
            if p == "/dev/null":
                cur.status = "deleted"
            else:
                cur.new_path = _strip_prefix(p)
        elif not raw.startswith("dissimilarity index "):
            cur.unread.append(raw)

    for f, lf in zip(files, lf_lines, strict=True):
        shown = [ln for h in f.hunks for ln in h.lines]
        # A file that is CRLF throughout gets one note. Otherwise the CRs stay in the text, so that a change of line
        # endings is visible, and so is a lone CR at the end of a file.
        f.crlf = not lf and any(ln.text.endswith("\r") and not ln.noeol for ln in shown)
        for ln in shown if f.crlf else []:
            if not ln.noeol:
                ln.segs = [(ln.text[:-1], False)] if ln.text != "\r" else []
        for h in f.hunks:
            h.rows = pair_rows(h.lines)
        if f.status == "modified" and not f.hunks and not f.binary and f.mode_changed:
            f.status = "mode"
    return files


def stats(files: list[FileDiff]) -> DiffStats:
    return DiffStats(len(files), sum(f.additions for f in files), sum(f.deletions for f in files))
