"""Write locks for vault files: one per path, plus a vault-wide one that excludes them all.

Delta's conditional delete checks a file and then removes it; uploads, history restores and the
MCP note tools must not write that path in between -- they all take the path's lock
(path_lock), so writes to different paths of a vault still run side by side. The vault scan's
save rewrites every path's metadata, so it takes the vault lock (vault_lock), which waits for
every path holder and keeps new ones out meanwhile (it's preferred over newcomers, so a busy
vault can't starve it).

Both are reentrant for the holding thread, and a vault-lock holder may take path locks. Taking
the vault lock while holding a path lock is refused (RuntimeError) -- that upgrade would
deadlock against another thread doing the same. Several paths are taken in one fixed order --
which is also why a caller takes every path it needs in ONE call: a thread that holds a path lock
and then waits for another would deadlock against one doing the opposite. None does
(tests/test_path_locks_callers.py reads the source for it).
Lock keys follow the service's path rules: a backslash is an ordinary filename character (as in
safe_rel_path), "." / ".." / repeated slashes are normalized, and keys are compared
case-insensitively -- deliberately: on a case-insensitive disk "A.md" and "a.md" are one file, so
they must share a lock (on a case-sensitive one that only costs an occasional needless wait).
Entries are dropped once nobody holds or waits for them.

In-process only: the server is meant to run as a single process per data_dir/database.
"""

import posixpath
import threading
from contextlib import contextmanager

_GUARD = threading.Lock()
_VAULT_LOCKS: dict = {}


class _VaultLock:
    def __init__(self):
        self.cond = threading.Condition(_GUARD)
        self.users = 0  # threads holding or waiting for anything here (entry lifetime)
        self.shared = {}  # thread id -> reentry count (path-lock holders)
        self.writer = None
        self.writer_count = 0
        self.waiting_writers = 0
        self.paths = {}  # key -> [owner thread id, reentry count]; waiters wait on cond


def _key(path: str) -> str:
    # No backslash conversion: "a\\b.md" and "a/b.md" are different files (see module docstring).
    # casefold: a deliberate guard for case-insensitive disks, not a DB rule.
    p = posixpath.normpath(path).lstrip("/")
    return p.casefold()


def _ordered_keys(paths) -> list:
    return sorted({_key(p) for p in paths})


def _enter(owner_username: str, vault_id: str) -> _VaultLock:
    vl = _VAULT_LOCKS.get((owner_username, vault_id))
    if vl is None:
        vl = _VAULT_LOCKS[(owner_username, vault_id)] = _VaultLock()
    vl.users += 1
    return vl


def _leave(owner_username: str, vault_id: str, vl: _VaultLock) -> None:
    vl.users -= 1
    if vl.users == 0:
        del _VAULT_LOCKS[(owner_username, vault_id)]


def _release_paths(vl: _VaultLock, me: int, keys: list, shared: bool) -> None:
    for k in reversed(keys):
        entry = vl.paths[k]
        entry[1] -= 1
        if entry[1] == 0:
            del vl.paths[k]
    if shared:
        vl.shared[me] -= 1
        if vl.shared[me] == 0:
            del vl.shared[me]


@contextmanager
def path_lock(owner_username: str, vault_id: str, *paths: str):
    """Holds the lock(s) for the given path(s) of one vault for the duration of the block."""
    me = threading.get_ident()
    keys = _ordered_keys(paths)
    with _GUARD:
        vl = _enter(owner_username, vault_id)
        taken = []
        shared_taken = False
        try:
            if vl.writer != me and me not in vl.shared:
                while vl.writer is not None or vl.waiting_writers > 0:
                    vl.cond.wait()
            vl.shared[me] = vl.shared.get(me, 0) + 1
            shared_taken = True
            for k in keys:
                entry = vl.paths.get(k)
                if entry is not None and entry[0] == me:
                    entry[1] += 1
                    taken.append(k)
                    continue
                while k in vl.paths and vl.paths[k][0] != me:
                    vl.cond.wait()
                vl.paths[k] = [me, 1]
                taken.append(k)
        except BaseException:
            # Interrupted while waiting: undo what was taken, so the vault isn't left blocked.
            _release_paths(vl, me, taken, shared_taken)
            vl.cond.notify_all()
            _leave(owner_username, vault_id, vl)
            raise
    try:
        yield
    finally:
        with _GUARD:
            _release_paths(vl, me, keys, True)
            vl.cond.notify_all()
            _leave(owner_username, vault_id, vl)


@contextmanager
def vault_lock(owner_username: str, vault_id: str):
    """Holds the whole vault (no path lock held by anyone else) for the duration of the block."""
    me = threading.get_ident()
    with _GUARD:
        vl = _enter(owner_username, vault_id)
        if vl.writer == me:
            vl.writer_count += 1
        else:
            if me in vl.shared:
                _leave(owner_username, vault_id, vl)
                raise RuntimeError("vault_lock() while holding one of the vault's path locks")
            vl.waiting_writers += 1
            try:
                while vl.writer is not None or vl.shared:
                    vl.cond.wait()
            except BaseException:
                vl.waiting_writers -= 1
                vl.cond.notify_all()
                _leave(owner_username, vault_id, vl)
                raise
            vl.waiting_writers -= 1
            vl.writer = me
            vl.writer_count = 1
    try:
        yield
    finally:
        with _GUARD:
            vl.writer_count -= 1
            if vl.writer_count == 0:
                vl.writer = None
            vl.cond.notify_all()
            _leave(owner_username, vault_id, vl)
