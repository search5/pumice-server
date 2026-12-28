"""TDD for review round 27 (pumice: conditional deletes).

1. A Delta cancelled while its save is still queued owns the cleanup; the save, starting later,
   doesn't run on the discarded walk.
2. File-backed SQLite opens a connection per use (NullPool): no pool limit to exhaust.
3. resolve_vault_owner reads without the write lock; marking a share accepted never waits.
4. An ADMIN_USER that can't be created stops startup.
5. A path with NUL is refused up front.
"""

import asyncio
import sqlite3
import threading

import pytest

from pumice_server import vault_slots
from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.vault_paths import safe_rel_path
from test_service_conditional_delete import delta, setup_vault


@pytest.fixture
def file_repo(tmp_path):
    r = SqlAlchemyMetadataRepository(f"sqlite:///{tmp_path / 'pumice.db'}")
    r.init_db()
    if r.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's own connection setup")
    yield r
    r.engine.dispose()


# 1 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_save_still_queued_when_the_delta_is_cancelled_doesnt_run(tmp_path, monkeypatch):
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    servicer, note, _ = setup_vault(tmp_path, r)
    (note.parent / "fresh.md").write_text("new on the server")
    queued = []

    async def cancelled_while_queued(owner, vault_id, fn, *a, **k):
        queued.append(fn)
        raise asyncio.CancelledError

    monkeypatch.setattr(vault_slots, "run_for_vault", cancelled_while_queued)
    with pytest.raises(asyncio.CancelledError):
        delta(servicer, [])
    assert queued[0]() is None  # the queued thread, starting after the request ended
    assert r.load_one("alice", "vault1", "fresh.md") is None  # left for the next scan, whole


# 2 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_file_sqlite_has_no_connection_pool_limit(file_repo):
    from sqlalchemy.pool import NullPool
    assert isinstance(file_repo.engine.pool, NullPool)


# 3 ──────────────────────────────────────────────────────────────────────────────────────────

def _shared(file_repo):
    file_repo.create_user("bob", "x", email="bob@example.com")
    file_repo.add_vault_share("alice", "v", "bob@example.com")


def _run_with_writer_holding_the_lock(file_repo, tmp_path, fn):
    holder = sqlite3.connect(str(tmp_path / "pumice.db"), isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("v", fn()), daemon=True)
    t.start()
    t.join(3)
    holder.execute("ROLLBACK")
    holder.close()
    assert not t.is_alive(), "waited for another writer"
    return out.get("v")


def test_checking_a_share_doesnt_wait_for_another_writer(file_repo, tmp_path):
    _shared(file_repo)
    got = _run_with_writer_holding_the_lock(
        file_repo, tmp_path, lambda: file_repo.resolve_vault_owner("bob", "alice", "v"))
    assert got == "alice"


def test_marking_a_share_accepted_doesnt_wait_and_a_later_init_marks_it(file_repo, tmp_path):
    _shared(file_repo)
    got = _run_with_writer_holding_the_lock(
        file_repo, tmp_path, lambda: file_repo.resolve_vault_owner("bob", "alice", "v", mark_accepted=True))
    assert got == "alice"
    assert not file_repo.list_vault_shares("alice", "v")[0]["accepted"]
    file_repo.resolve_vault_owner("bob", "alice", "v", mark_accepted=True)
    assert file_repo.list_vault_shares("alice", "v")[0]["accepted"]


# 4 ──────────────────────────────────────────────────────────────────────────────────────────

def test_an_admin_user_that_cant_be_created_stops_startup(tmp_path, monkeypatch):
    from pumice_server import startup
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    monkeypatch.setenv("ADMIN_USER", "a/b")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    with pytest.raises(SystemExit):
        startup.prepare(startup.parse_args(["--data-dir", str(tmp_path)]), r)


# 5 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_path_with_nul_is_refused_up_front():
    assert safe_rel_path("a\x00b.md") is None
    assert safe_rel_path("a/b.md") == "a/b.md"
