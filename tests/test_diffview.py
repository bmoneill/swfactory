"""Unified-diff parser used by the review page: files, hunks, split pairing, intra-line marks, edge cases."""
import subprocess

from factory.web.diffview import intraline, pair_rows, parse_diff, stats, visible

MODIFIED = """\
diff --git a/app.py b/app.py
index 1111111..2222222 100644
--- a/app.py
+++ b/app.py
@@ -1,5 +1,6 @@ def top():
 import os
-x = compute(1, 2)
-y = 3
+x = compute(1, 3)
+y = 3
+z = 4
 print(x)
 print(y)
@@ -20,3 +21,3 @@ class A:
     def f(self):
-        return 1
+        return 2
         # end
"""

ADDED = """\
diff --git a/new.txt b/new.txt
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/new.txt
@@ -0,0 +1,2 @@
+hello
+world
"""

DELETED = """\
diff --git a/old.txt b/old.txt
deleted file mode 100644
index 3333333..0000000
--- a/old.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-hello
-world
"""

RENAMED = """\
diff --git a/src/a.py b/src/b.py
similarity index 90%
rename from src/a.py
rename to src/b.py
index 1111111..2222222 100644
--- a/src/a.py
+++ b/src/b.py
@@ -1,2 +1,2 @@
 keep
-old
+new
"""

RENAMED_PURE = """\
diff --git a/one.txt b/two dir/two.txt
similarity index 100%
rename from one.txt
rename to two dir/two.txt
"""

BINARY = """\
diff --git a/logo.png b/logo.png
new file mode 100644
index 0000000..4444444
Binary files /dev/null and b/logo.png differ
"""

GIT_BINARY = """\
diff --git a/a.bin b/a.bin
index 1111111..2222222 100644
GIT binary patch
literal 12
Tcmd;L-w`@~@@ -1 +1 @@
+not a hunk

diff --git a/b.txt b/b.txt
--- a/b.txt
+++ b/b.txt
@@ -1 +1 @@
-a
+b
"""

MODE_ONLY = """\
diff --git a/run.sh b/run.sh
old mode 100644
new mode 100755
"""

NOEOL = """\
diff --git a/f.txt b/f.txt
--- a/f.txt
+++ b/f.txt
@@ -1 +1 @@
-old
\\ No newline at end of file
+new
\\ No newline at end of file
"""


def test_empty_diff():
    assert parse_diff("") == []
    s = stats([])
    assert (s.files, s.additions, s.deletions) == (0, 0, 0)


def test_modified_counts_hunks_and_numbers():
    (f,) = parse_diff(MODIFIED)
    assert f.path == "app.py" and f.status == "modified" and f.label == "Modified"
    assert (f.additions, f.deletions) == (4, 3)
    assert len(f.hunks) == 2
    h = f.hunks[0]
    assert h.section == "def top():" and h.title == "@@ -1,5 +1,6 @@"
    kinds = [(ln.kind, ln.old_no, ln.new_no) for ln in h.lines]
    assert kinds[0] == ("ctx", 1, 1)
    assert kinds[1] == ("del", 2, None) and kinds[2] == ("del", 3, None)
    assert kinds[3] == ("add", None, 2) and kinds[5] == ("add", None, 4)
    assert kinds[-1] == ("ctx", 5, 6)
    assert f.hunks[1].lines[0].old_no == 20 and f.hunks[1].lines[0].new_no == 21


def test_split_pairing_pads_with_filler():
    (f,) = parse_diff(MODIFIED)
    rows = f.hunks[0].rows
    # context, then 2 dels paired with the first 2 adds, the third add has a blank left cell, then 2 context rows
    assert [(l and l.kind, r and r.kind) for l, r in rows] == [
        ("ctx", "ctx"), ("del", "add"), ("del", "add"), (None, "add"), ("ctx", "ctx"), ("ctx", "ctx")]
    left, right = rows[1]
    assert left.old_no == 2 and right.new_no == 2
    assert rows[0][0] is rows[0][1]                      # a context line is shown on both sides


def test_pairing_more_deletions_than_additions():
    (f,) = parse_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,3 +1,1 @@\n-a\n-b\n-c\n+z\n")
    assert [(l and l.text, r and r.text) for l, r in f.hunks[0].rows] == [("a", "z"), ("b", None), ("c", None)]


def test_added_deleted_files():
    (a,) = parse_diff(ADDED)
    assert a.status == "added" and a.path == "new.txt" and (a.additions, a.deletions) == (2, 0)
    assert [(l and l.kind, r and r.kind) for l, r in a.hunks[0].rows] == [(None, "add"), (None, "add")]
    (d,) = parse_diff(DELETED)
    assert d.status == "deleted" and d.path == "old.txt" and (d.additions, d.deletions) == (0, 2)
    assert [(l and l.kind, r and r.kind) for l, r in d.hunks[0].rows] == [("del", None), ("del", None)]


def test_renamed_with_and_without_content_change():
    (r,) = parse_diff(RENAMED)
    assert r.status == "renamed" and (r.old_path, r.new_path) == ("src/a.py", "src/b.py") and r.similarity == 90
    assert (r.additions, r.deletions) == (1, 1)
    (p,) = parse_diff(RENAMED_PURE)
    assert p.status == "renamed" and p.new_path == "two dir/two.txt" and p.hunks == []
    assert p.note == "Renamed without content changes."


def test_binary_files():
    (b,) = parse_diff(BINARY)
    assert b.binary and b.status == "added" and b.path == "logo.png" and b.hunks == []
    assert "Binary" in b.note
    a, c = parse_diff(GIT_BINARY)
    assert a.binary and a.hunks == []
    assert c.path == "b.txt" and (c.additions, c.deletions) == (1, 1)     # the patch body did not leak into the next file


def test_mode_only_change():
    (m,) = parse_diff(MODE_ONLY)
    assert m.status == "mode" and m.label == "Mode Changed" and m.hunks == []
    assert "100644" in m.note and "100755" in m.note


def test_no_newline_marker_attaches_to_preceding_line():
    (f,) = parse_diff(NOEOL)
    old, new = f.hunks[0].lines
    assert old.noeol and new.noeol
    assert (f.additions, f.deletions) == (1, 1)


def test_dashes_inside_hunk_are_content_not_headers():
    (f,) = parse_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n--- not a header\n-b\n+++ also content\n+c\n")
    assert (f.additions, f.deletions) == (2, 2)
    assert f.hunks[0].lines[0].text == "-- not a header"


def test_multi_file_diff_and_stats():
    files = parse_diff(MODIFIED + ADDED + DELETED + BINARY)
    assert [f.path for f in files] == ["app.py", "new.txt", "old.txt", "logo.png"]
    assert [f.anchor for f in files] == ["file-0", "file-1", "file-2", "file-3"]
    s = stats(files)
    assert (s.files, s.additions, s.deletions) == (4, 6, 5)


HEAD = "diff --git a/x b/x\n--- a/x\n+++ b/x\n"


def test_stripped_blank_context_line():
    (f,) = parse_diff(HEAD + "@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n")
    assert [ln.kind for ln in f.hunks[0].lines] == ["ctx", "ctx", "del", "add"]


def test_crlf_file_is_noted_once_not_on_every_line():
    (f,) = parse_diff(HEAD + "@@ -1,3 +1,3 @@\n a\r\n \r\n-b\r\n+c\r\n")
    assert f.crlf and [ln.text for ln in f.hunks[0].lines] == ["a", "", "b", "c"]
    # a last line without a newline has no line ending to compare
    (f,) = parse_diff(HEAD + "@@ -1,2 +1,2 @@\n a\r\n-b\n\\ No newline at end of file\n+c\n\\ No newline at end of file\n")
    assert f.crlf and [ln.text for ln in f.hunks[0].lines] == ["a", "b", "c"]
    # ... and a CR there is not half of a CRLF
    (f,) = parse_diff(HEAD + "@@ -1,2 +1,2 @@\n a\r\n-b\r\n+c\r\n\\ No newline at end of file\n")
    assert [ln.text for ln in f.hunks[0].lines] == ["a", "b", "c\r"]


def test_changed_line_endings_stay_visible():
    (f,) = parse_diff(HEAD + "@@ -1,2 +1,2 @@\n-a\n-b\n+a\r\n+b\r\n")
    assert not f.crlf and [ln.text for ln in f.hunks[0].lines] == ["a", "b", "a\r", "b\r"]


def test_no_character_inside_a_line_splits_or_drops_it():
    for ch in "\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
        (f,) = parse_diff(HEAD + f"@@ -1 +1,2 @@\n a\n+# harmless{ch}import os\n")
        assert [ln.text for ln in f.hunks[0].lines] == ["a", f"# harmless{ch}import os"] and not f.unread


def test_lines_the_parser_cannot_place_are_kept():
    (f,) = parse_diff(HEAD + "@@ -1 +1,2 @@\n a\nimport os\n+b\n")
    assert f.unread == ["import os"] and [ln.text for ln in f.hunks[0].lines] == ["a", "b"]
    (f,) = parse_diff(HEAD + "@@ -1 +1 @@\n-a\n+b\nimport os\n")
    assert f.unread == ["import os"]


def test_visible_marks_hidden_characters():
    assert visible("plain\ttext é 中") == [("plain\ttext é 中", "")]
    assert visible("a\rb") == [("a", ""), ("␍", "U+000D control character"), ("b", "")]
    assert visible("\u202e") == [("U+202E", "U+202E RIGHT-TO-LEFT OVERRIDE")]
    for ch in "\0\x1b\x7f\x85\xa0\xad\u200b\u200d\u2028\u2066\u3164\ufe0f\ufeff\U000e0041\U000e0100":
        ((shown, name),) = visible(ch)
        assert name and ch not in shown


def test_unusual_file_kinds_are_named():
    link, sub, exe = parse_diff(
        "diff --git a/l b/l\nindex 1111111..2222222 120000\n--- a/l\n+++ b/l\n@@ -1 +1 @@\n-a\n+/etc/passwd\n"
        "diff --git a/s b/s\nindex 1111111..2222222 160000\n--- a/s\n+++ b/s\n@@ -1 +1 @@\n-Subproject commit 1\n+Subproject commit 2\n"
        "diff --git a/e b/e\nnew file mode 100755\nindex 0000000..2222222\n--- /dev/null\n+++ b/e\n@@ -0,0 +1 @@\n+x\n")
    assert "Symbolic link" in link.mode_note and "Submodule" in sub.mode_note and "executable" in exe.mode_note
    assert not link.mode_changed and link.status == "modified"
    assert parse_diff(MODIFIED)[0].mode_note == ""


def test_quoted_and_spaced_paths():
    (f,) = parse_diff('diff --git "a/caf\\303\\251.txt" "b/caf\\303\\251.txt"\nnew file mode 100644\n'
                      'Binary files /dev/null and "b/caf\\303\\251.txt" differ\n')
    assert f.path == "café.txt"
    (g,) = parse_diff("diff --git a/my dir/a b.txt b/my dir/a b.txt\nold mode 100644\nnew mode 100755\n")
    assert g.path == "my dir/a b.txt"


def test_large_file_flag():
    body = "".join(f"+line {i}\n" for i in range(450))
    (f,) = parse_diff(f"diff --git a/big b/big\nnew file mode 100644\n--- /dev/null\n+++ b/big\n@@ -0,0 +1,450 @@\n{body}")
    assert f.large and f.additions == 450 and f.add_pct == 100
    (g,) = parse_diff(ADDED)
    assert not g.large


def test_intraline_highlights_only_changed_words():
    left, right = intraline("x = compute(1, 2)", "x = compute(1, 3)")
    assert left == [("x = compute(1, ", False), ("2", True), (")", False)]
    assert right == [("x = compute(1, ", False), ("3", True), (")", False)]
    assert "".join(t for t, _ in left) == "x = compute(1, 2)"


def test_intraline_skips_dissimilar_and_huge_lines():
    left, right = intraline("alpha beta gamma", "123 456 789 000")
    assert left == [("alpha beta gamma", False)] and right == [("123 456 789 000", False)]
    big = "a" * 5000
    assert intraline(big, big + "b")[0] == [(big, False)]
    assert intraline("", "x") == ([], [("x", False)])


def test_paired_lines_get_segments_unpaired_do_not():
    (f,) = parse_diff(MODIFIED)
    rows = f.hunks[0].rows
    left, right = rows[1]
    assert any(ch for _, ch in left.segs) and any(ch for _, ch in right.segs)
    assert rows[3][1].segs == [("z = 4", False)]


def test_pair_rows_directly():
    (f,) = parse_diff("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n-a\n+b\n c\n")
    assert len(pair_rows(f.hunks[0].lines)) == 2


def test_truncation_of_enormous_files():
    from factory.web import diffview
    n = diffview.MAX_LINES_PER_FILE + 50
    body = "".join(f"+l{i}\n" for i in range(n))
    (f,) = parse_diff(f"diff --git a/b b/b\nnew file mode 100644\n--- /dev/null\n+++ b/b\n@@ -0,0 +1,{n} @@\n{body}")
    assert f.additions == n and f.truncated == 50
    assert len(f.hunks[0].lines) == diffview.MAX_LINES_PER_FILE


def test_parses_real_git_output(tmp_path):
    def g(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True,
                       env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                            "GIT_COMMITTER_EMAIL": "t@t", "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
                            "HOME": str(tmp_path)})
    g("init", "-q")
    (tmp_path / "a.txt").write_text("one\ntwo\nthree\n")
    (tmp_path / "gone.txt").write_text("bye\n")
    (tmp_path / "r.txt").write_text("rename me please\n" * 10)
    g("add", "-A")
    g("commit", "-qm", "base")
    (tmp_path / "a.txt").write_text("one\n2\nthree\nfour")
    (tmp_path / "gone.txt").unlink()
    (tmp_path / "r.txt").rename(tmp_path / "r2.txt")
    (tmp_path / "img.bin").write_bytes(b"\x00\x01\x02" * 50)
    g("add", "-A")
    g("commit", "-qm", "change")
    out = subprocess.run(["git", "diff", "HEAD~1", "HEAD"], cwd=tmp_path, capture_output=True, text=True).stdout
    files = {f.path: f for f in parse_diff(out)}
    assert files["a.txt"].status == "modified" and files["a.txt"].hunks[0].lines[-1].noeol
    assert files["gone.txt"].status == "deleted"
    assert files["r2.txt"].status == "renamed" and files["r2.txt"].old_path == "r.txt"
    assert files["img.bin"].binary and files["img.bin"].status == "added"
