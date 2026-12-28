"""TDD for review round 29 (pumice: conditional deletes).

1. A first-scan backup is a copy, not a hard link to the file found outside sync.
2. The walk's new paths are checked before the lock; under it only when the vault folder was replaced.
"""

import os

from pumice_server.repository import SqlAlchemyMetadataRepository
from test_service_conditional_delete import setup_vault


def _repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def test_a_first_scan_backup_is_a_copy_not_a_link(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    backups = [p for p in (tmp_path / "history").rglob("*") if p.is_file()]
    assert backups
    assert all(os.stat(b).st_ino != os.stat(note).st_ino for b in backups)


def test_new_paths_are_statted_once_outside_the_lock_when_the_folder_is_the_same(tmp_path, monkeypatch):
    from pumice_server import path_locks
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    for i in range(5):
        (note.parent / f"n{i}.md").write_text(str(i))
    walk = servicer._scan_walk(str(note.parent), "alice", "vault1")
    stats = []
    real_exists = os.path.exists
    def exists(p):
        lock = path_locks._VAULT_LOCKS.get(("alice", "vault1"))
        stats.append((os.path.basename(str(p)), lock is not None and lock.writer is not None))
        return real_exists(p)
    monkeypatch.setattr(os.path, "exists", exists)
    servicer._scan_save(str(note.parent), "alice", "vault1", walk)
    assert not [s for s in stats if s[0].endswith(".md") and s[1]]  # none under the lock
    assert sum(1 for s in stats if s[0] == "n0.md") == 1
    assert r.load_one("alice", "vault1", "n0.md") is not None
