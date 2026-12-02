"""Parse-once cache keyed on (path, mtime, size)."""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)


class FileCache:
    """Calls ``loader(path)`` only when a file is new or has changed on disk."""

    def __init__(self, loader: Callable[[Path], Any]):
        self._loader = loader
        self._entries: dict[Path, tuple[int, int, Any]] = {}
        self._lock = threading.Lock()

    def get(self, path: Path) -> Any:
        path = Path(path)
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            hit = self._entries.get(path)
            if hit and hit[:2] == key:
                return hit[2]
        result = self._loader(path)
        with self._lock:
            self._entries[path] = (*key, result)
        return result

    def changed(self, path: Path) -> bool:
        """True if ``path`` is new or differs from the cached version."""
        try:
            st = os.stat(path)
        except OSError:
            return False
        hit = self._entries.get(Path(path))
        return not hit or hit[:2] != (st.st_mtime_ns, st.st_size)

    def prune(self, keep: set[Path]) -> None:
        with self._lock:
            for p in list(self._entries):
                if p not in keep:
                    del self._entries[p]

    def signature(self) -> tuple:
        with self._lock:
            return tuple(sorted((str(p), e[0], e[1]) for p, e in self._entries.items()))
