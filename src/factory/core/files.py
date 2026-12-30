"""Files that only the factory's own user may read: the database, the signing key, messages in the outbox."""
from __future__ import annotations

import logging
import os
import stat
import uuid
from pathlib import Path

log = logging.getLogger("factory.files")


def restrict(path: Path) -> None:
    """Take group and other access away from an existing file or directory: older installs created them readable by
    everyone. If it is not ours to change, warn and carry on."""
    try:
        st = os.stat(path)
        mode = stat.S_IMODE(st.st_mode)
        if not mode & 0o077:
            return
        if st.st_uid != os.geteuid():  # checked because root's chmod would succeed
            log.warning("%s belongs to another user and has mode %04o: other users may be able to read it", path, mode)
            return
        os.chmod(path, mode & ~0o077)
        log.info("%s had mode %04o; it is now private to this user", path, mode)
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("cannot make %s private to this user: %s", path, e.strerror)


def private_dir(path: Path) -> None:
    """Create `path` with mode 0700, or restrict it if it exists."""
    Path(path).mkdir(mode=0o700, parents=True, exist_ok=True)
    restrict(path)


def private_file(path: Path) -> None:
    """Create `path` empty with mode 0600, or restrict it if it exists. An existing file is never opened: closing it
    would drop the locks SQLite holds on it in this process."""
    try:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except FileExistsError:
        restrict(path)


def write_private(path: Path, text: str) -> None:
    """Write `path` with mode 0600 from the first byte. It appears complete or not at all."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    os.replace(tmp, path)
