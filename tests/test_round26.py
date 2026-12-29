"""TDD for review round 26 (pumice: conditional deletes).

1. File-backed SQLite gets a connection per thread (pooled, WAL, busy_timeout): SQLite's own locking
   arbitrates, so a failed batch commits nothing and a read isn't blocked by another thread's open
   write transaction. Only :memory: (tests) keeps the single shared connection.
2. Usernames are plain folder names too (they're a folder under vaults/).
3. A path the walk added must still exist when the save runs under the lock (a purge and a
   re-created vault folder in between can't leave phantom live rows).
4. MCP rename_note with the source missing on disk is a ToolError, not FileNotFoundError.
"""

import os
import threading

import pytest

from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.vault_paths import resolve_vault_dir
from test_service_conditional_delete import setup_vault

META = {"modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}


@pytest.fixture
def file_repo(tmp_path):
    r = SqlAlchemyMetadataRepository(f"sqlite:///{tmp_path / 'pumice.db'}")
    r.init_db()
    if r.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's own connection setup")
    yield r
    r.engine.dispose()


# 1 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_file_sqlite_runs_in_wal_with_a_busy_timeout(file_repo):
    with file_repo.engine.connect() as c:
        assert c.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
        assert c.exec_driver_sql("PRAGMA busy_timeout").scalar() >= 1000


def test_a_failed_batch_commits_nothing_while_another_thread_commits(file_repo):
    r = file_repo
    a_inside, b_done = threading.Event(), threading.Event()
    errors = []

    def a():
        try:
            with r.batch() as batch:
                batch.save_one("alice", "v", "a.md", dict(META, path="a.md"))
                a_inside.set()
                b_done.wait(1.0)
                raise RuntimeError("A fails after a partial write")
        except RuntimeError:
            pass
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def b():
        a_inside.wait(5)
        try:
            r.save_one("alice", "v", "b.md", dict(META, path="b.md"))
        except Exception as e:  # pragma: no cover
            errors.append(e)
        b_done.set()

    ta, tb = threading.Thread(target=a), threading.Thread(target=b)
    ta.start(); tb.start()
    ta.join(40); tb.join(40)
    assert not errors, errors
    assert r.load_one("alice", "v", "a.md") is None  # rolled back -- not committed by B
    assert r.load_one("alice", "v", "b.md") is not None


def test_a_read_on_another_thread_isnt_blocked_by_an_open_write_transaction(file_repo):
    r = file_repo
    r.save_one("alice", "v", "old.md", dict(META, path="old.md"))
    inside, read_done = threading.Event(), threading.Event()
    seen = []

    def writer():
        with r.batch() as batch:
            batch.save_one("alice", "v", "new.md", dict(META, path="new.md"))
            inside.set()
            read_done.wait(5)

    def reader():
        inside.wait(5)
        seen.append(r.load_one("alice", "v", "old.md") is not None)
        read_done.set()

    tw, tr = threading.Thread(target=writer), threading.Thread(target=reader)
    tw.start(); tr.start()
    tr.join(5)
    finished_while_open = read_done.is_set() and tw.is_alive()  # the writer is still inside its batch
    tw.join(10)
    assert finished_while_open, "the read waited for the other thread's write transaction"
    assert seen == [True]


def test_in_memory_sqlite_keeps_one_shared_connection():
    # :memory: is per-connection: every thread must see the same database (tests).
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    if r.engine.dialect.name != "sqlite":
        pytest.skip("SQLite only")
    r.save_one("alice", "v", "a.md", dict(META, path="a.md"))
    seen = []
    t = threading.Thread(target=lambda: seen.append(r.load_one("alice", "v", "a.md") is not None))
    t.start(); t.join(5)
    assert seen == [True]


# 2 ──────────────────────────────────────────────────────────────────────────────────────────

BAD_NAMES = ["", ".", "..", "x/../alice", "a/b", "nul\x00name"] + ([os.altsep + "x"] if os.altsep else [])


@pytest.mark.parametrize("name", BAD_NAMES)
def test_create_user_refuses_a_name_that_isnt_one_plain_folder_name(tmp_path, name):
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    assert r.create_user(name, "pw-hash") is False


@pytest.mark.parametrize("name", BAD_NAMES)
def test_resolve_vault_dir_refuses_such_an_owner(tmp_path, name):
    with pytest.raises(ValueError):
        resolve_vault_dir(str(tmp_path / "vaults"), name, "v")


def test_a_plain_owner_still_resolves_directly_under_vaults(tmp_path):
    root = tmp_path / "vaults"
    assert resolve_vault_dir(str(root), "alice", "v") == str(root / "alice" / "v")


def test_admin_user_create_view_refuses_a_bad_username():
    from types import SimpleNamespace
    from pumice_server import web
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    request = SimpleNamespace(identity={"username": "admin"}, repository=r,
                              json_body={"username": "x/../alice", "password": "pw"})
    response = web.admin_user_create_view(request)
    assert getattr(response, "status_code", 200) == 400
    assert r.get_user_by_username("x/../alice") is None


# 3 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_path_the_walk_added_is_rechecked_under_the_lock(tmp_path):
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    servicer, note, _ = setup_vault(tmp_path, r)
    fresh = note.parent / "fresh.md"
    fresh.write_text("walked")
    walk = servicer._scan_walk(str(note.parent), "alice", "vault1")
    # The file goes after any check made before the lock: while the save is taking it (a purge,
    # then an upload re-creating the vault folder, both ahead of it in the lock).
    import contextlib
    from pumice_server import path_locks
    real_lock = path_locks.vault_lock

    @contextlib.contextmanager
    def lock_then_vanish(*a, **k):
        with real_lock(*a, **k):
            if fresh.exists():  # purged, then the folder re-created by an upload
                import shutil
                key = ("alice", "vault1")
                servicer._purge_generation[key] = servicer._purge_generation.get(key, 0) + 1
                shutil.rmtree(note.parent)
                note.parent.mkdir()
                note.write_text("server version")
            yield

    path_locks.vault_lock = lock_then_vanish
    try:
        servicer._scan_save(str(note.parent), "alice", "vault1", walk)
    finally:
        path_locks.vault_lock = real_lock
    assert r.load_one("alice", "vault1", "fresh.md") is None
    assert r.get_history("alice", "vault1", "fresh.md") == []


# 4 ──────────────────────────────────────────────────────────────────────────────────────────

def test_mcp_rename_with_the_source_missing_on_disk_is_a_tool_error(tmp_path):
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tools import ToolError
    from test_mcp_tools import FakeRepository
    resource = McpResource(FakeRepository(), str(tmp_path))
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    (vault / "new.md").write_bytes(b"there")  # the destination exists, the source doesn't
    with pytest.raises(ToolError, match="not found on disk"):
        resource._move_vault_file("alice", "vault1", "old.md", "new.md")
    assert (vault / "new.md").read_bytes() == b"there"


def test_admin_user_create_view_names_the_trailing_space_where_the_database_pads_keys():
    import json
    from types import SimpleNamespace
    from pumice_server import web
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.pads_key_spaces = True  # as on CUBRID
    request = SimpleNamespace(identity={"username": "admin"}, repository=r,
                              json_body={"username": "bob ", "password": "pw"})
    response = web.admin_user_create_view(request)
    assert response.status_code == 400
    assert "space" in json.loads(response.body)["error"] and "already exists" not in response.text
    assert r.get_user_by_username("bob ") is None
