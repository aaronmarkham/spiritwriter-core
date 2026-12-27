"""One exclusive lock on an open file, on Linux, macOS and Windows.

Advisory everywhere: it only keeps out others that ask for the same lock.
"""

from __future__ import annotations

import errno
import os
import time
from contextlib import contextmanager
from typing import Iterator

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]
    import msvcrt

TIMEOUT = 60.0  # seconds, Windows only: flock waits for as long as it takes

# Windows locks bytes, and nobody else can read a locked one. Lock one that no
# file is long enough to have, so that readers aren't disturbed.
_FAR = 2**31 - 2


@contextmanager
def exclusive(fd: int, *, at: int = _FAR) -> Iterator[None]:
    """Hold an exclusive lock on the open file ``fd``, waiting for it if need be.

    ``at`` is the byte that Windows locks. Everyone who shares a lock has to use
    the same one. The file position is left as it was.
    """
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
        return
    _windows(fd, at, msvcrt.LK_NBLCK)  # pragma: no cover - Windows
    try:  # pragma: no cover - Windows
        yield
    finally:  # pragma: no cover - Windows
        _windows(fd, at, msvcrt.LK_UNLCK)


def _windows(fd: int, at: int, mode: int) -> None:  # pragma: no cover - Windows
    deadline = time.monotonic() + TIMEOUT
    while True:
        back = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, at, os.SEEK_SET)
            msvcrt.locking(fd, mode, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out after {TIMEOUT:.0f}s waiting for a file lock") from exc
        finally:
            os.lseek(fd, back, os.SEEK_SET)
        time.sleep(0.01)
