"""Per-path lock manager with bounded LRU eviction.

JsonDB previously held a single process-wide ``threading.Lock`` for all
write operations. That lock is correct (it serializes cross-thread writes
from places like ``DBLogHandler`` that call ``asyncio.run`` in side
threads), but it's coarse: a write to ``node/A.json`` blocks an unrelated
write to ``edge/B.json``.

This module provides a lock manager keyed by string path (or any hashable
key) with the following properties:

* **Cross-thread safe.** Locks are ``threading.Lock`` so they work from
  worker threads, side threads, and signal handlers.
* **Per-key isolation.** Concurrent writes to different paths run in
  parallel.
* **Bounded memory.** A simple LRU policy evicts unused locks once the
  cache fills, so a long-running process churning through millions of
  unique node ids can't grow the lock table unbounded.
* **Eviction-safe.** A lock is never evicted while held; eviction
  candidates are scanned in LRU order and skipped if currently locked.
"""

from __future__ import annotations

import threading
from collections import Counter, OrderedDict
from contextlib import contextmanager
from typing import Iterator

# Default cap. ~1024 locks * (~100 bytes each) = ~100 KB worst case --
# trivial. Tuned higher than typical concurrent-writer count for any
# realistic workload, low enough to bound the table.
DEFAULT_MAX_LOCKS = 1024


class PathLockManager:
    """Bounded-LRU manager for per-path ``threading.Lock`` instances.

    Usage:
        manager = PathLockManager()
        with manager.lock("node/A.json"):
            ... do the write ...

    Thread-safe.
    """

    def __init__(self, max_locks: int = DEFAULT_MAX_LOCKS) -> None:
        if max_locks < 1:
            raise ValueError("max_locks must be >= 1")
        self._max_locks = max_locks
        # OrderedDict gives us O(1) move-to-end for LRU.
        self._locks: "OrderedDict[str, threading.Lock]" = OrderedDict()
        # Count both waiting and active users. A lock stays pinned from lookup
        # until its final caller releases it, including handoff between threads.
        self._users: Counter[str] = Counter()
        self._registry_lock = threading.Lock()

    def _trim(self) -> None:
        """Evict idle entries under the registry lock, oldest first."""
        if len(self._locks) > self._max_locks:
            for key in list(self._locks):
                if key not in self._users:
                    del self._locks[key]
                    if len(self._locks) <= self._max_locks:
                        break

    @contextmanager
    def lock(self, key: str) -> Iterator[None]:
        """Acquire the lock for ``key`` for the duration of the ``with`` block."""
        with self._registry_lock:
            if key not in self._locks:
                self._locks[key] = threading.Lock()
            lock = self._locks[key]
            self._locks.move_to_end(key)
            self._users[key] += 1
            self._trim()
        try:
            with lock:
                yield
        finally:
            with self._registry_lock:
                self._users[key] -= 1
                if not self._users[key]:
                    del self._users[key]
                self._trim()

    def __len__(self) -> int:
        """Return the current number of cached locks (for tests + ops)."""
        with self._registry_lock:
            return len(self._locks)


__all__ = ["PathLockManager", "DEFAULT_MAX_LOCKS"]
