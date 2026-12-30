"""Keeps two requests from deciding the same thing at once, e.g. two approvals of one merge."""
from __future__ import annotations

import threading
from contextlib import contextmanager


class Claims:
    """Locks that are never waited for: a request that finds one held is answered at once, not parked in a thread."""
    def __init__(self):
        self._lock, self._held = threading.Lock(), set()

    @contextmanager
    def take(self, *keys):
        """Hold every key for the block, or none. Yields whether they were free."""
        with self._lock:
            free = self._held.isdisjoint(keys)
            if free:
                self._held.update(keys)
        try:
            yield free
        finally:
            if free:
                with self._lock:
                    self._held.difference_update(keys)
