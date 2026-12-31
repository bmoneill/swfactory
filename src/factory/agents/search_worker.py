"""One regex search, in a process of its own.

The pattern comes from an agent, and a pattern such as `(a+)+$` can backtrack for longer than anyone will wait. `re`
holds the interpreter lock while it does, so inside the server that would freeze every thread. Here it can be killed.

Reads {"pattern", "files": [[name, path], ...], "limit", "seconds"} as JSON from stdin and writes {"matches": [...]}
or {"error": ...} to stdout. The paths were checked by the caller.
"""
import json
import re
import signal
import sys


def main() -> None:
    job = json.load(sys.stdin)
    signal.alarm(job["seconds"])  # ends this process even if the server that would have killed it is gone
    try:
        rx = re.compile(job["pattern"])
    except (re.error, OverflowError, RecursionError) as e:
        json.dump({"error": f"invalid pattern: {e}"}, sys.stdout)
        return
    out: list[str] = []
    for name, path in job["files"]:
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except (UnicodeDecodeError, OSError):
            continue
        out += [f"{name}:{i}:{line[:200]}" for i, line in enumerate(lines, 1) if rx.search(line)]
        if len(out) >= job["limit"]:
            break
    json.dump({"matches": out[:job["limit"]]}, sys.stdout)


if __name__ == "__main__":
    main()
