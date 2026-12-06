# After Hermes Conduit's notifier plugin (hermes-conduit-notifier v0.238.1, client.py).
# MIT License, Copyright (c) 2026 Hermes Conduit contributors: see LICENSE-CONDUIT in this folder.
# Changed for PLUK Island: a PLUK stand-in, with only the lock a state file is written under, and no push of Conduit's own.
"""Conduit's push client: here only its lock around a state file (the bot's screen file), and no push.
PLUK's notifications go out through pluk_notify's own delivery."""
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt
except ImportError:
    msvcrt = None


def state_lock_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.lock")


@contextmanager
def state_file_lock(path: Path) -> Iterator[None]:
    """Serializes writers of ``path`` across processes."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state_lock_path(path), "a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            handle.seek(0)
            for attempt in range(6):
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    if attempt == 5:
                        raise
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            yield


def enqueue(event: Any) -> bool:
    """Conduit's push queue: PLUK sends nothing through it."""
    return False
