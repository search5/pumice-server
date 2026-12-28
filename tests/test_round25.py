"""TDD for review round 25 (pumice: conditional deletes).

1. A schema-only startup mode for the backup/reload upgrade (no ADMIN_USER row seeded, so the
   data-only dump's users rows load).
2. SQLite: one shared DBAPI connection -> transactions from different threads are serialized.
3. Delta's need_upload filter runs once per path, off the event loop.
4. init_db refuses a mismatched schema before any in-place migration touches it.
5. A bad vault id at push time is a refusal, not an exception.
6. The admin's spelling is computed once and used everywhere admin is compared.
"""

import asyncio
import threading

import pytest

from pumice_server import service as service_module
from pumice_server import wire_types
from pumice_server.repository import SchemaUpgradeRequired, SqlAlchemyMetadataRepository
from test_service_conditional_delete import FakeContext, delta, setup_vault


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


# 1 ──────────────────────────────────────────────────────────────────────────────────────────

def test_init_schema_only_creates_the_schema_and_seeds_nothing(tmp_path, repo, monkeypatch):
    from pumice_server import startup
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    args = startup.parse_args(["--init-schema-only", "--db-type", "sqlite", "--data-dir", str(tmp_path)])
    assert args.init_schema_only is True
    assert startup.prepare(args, repo) is False  # don't serve
    assert repo.get_user_by_username("admin") is None


def test_init_schema_only_needs_no_admin_credentials(tmp_path, repo, monkeypatch):
    from pumice_server import startup
    monkeypatch.delenv("ADMIN_USER", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    args = startup.parse_args(["--init-schema-only", "--data-dir", str(tmp_path)])
    assert startup.prepare(args, repo) is False


def test_a_normal_start_still_seeds_the_admin(tmp_path, repo, monkeypatch):
    from pumice_server import startup
    monkeypatch.setenv("ADMIN_USER", "admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "pw")
    args = startup.parse_args(["--data-dir", str(tmp_path)])
    assert args.init_schema_only is False
    assert startup.prepare(args, repo) is True
    assert repo.get_user_by_username("admin") is not None


def test_a_normal_start_without_admin_credentials_exits(tmp_path, repo, monkeypatch):
    from pumice_server import startup
    monkeypatch.delenv("ADMIN_USER", raising=False)
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    with pytest.raises(SystemExit):
        startup.prepare(startup.parse_args(["--data-dir", str(tmp_path)]), repo)


# 2 ──────────────────────────────────────────────────────────────────────────────────────────

def test_sqlite_transactions_from_two_threads_dont_commit_each_others_writes():
    # One DBAPI connection for every thread (StaticPool): without serialization, B's commit also
    # commits A's half-written batch, which A then can't roll back.
    import time
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    meta = {"modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    a_inside, b_done = threading.Event(), threading.Event()
    errors = []

    def a():
        try:
            with r.batch() as batch:
                batch.save_one("alice", "v", "a.md", dict(meta, path="a.md"))
                a_inside.set()
                b_done.wait(1.0)  # serialized: B is blocked, this times out
                raise RuntimeError("A fails after a partial write")
        except RuntimeError:
            pass
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def b():
        a_inside.wait(5)
        try:
            r.save_one("alice", "v", "b.md", dict(meta, path="b.md"))
        except Exception as e:  # pragma: no cover
            errors.append(e)
        b_done.set()

    ta, tb = threading.Thread(target=a), threading.Thread(target=b)
    ta.start(); tb.start()
    ta.join(10); tb.join(10)
    assert not errors, errors
    assert r.load_one("alice", "v", "a.md") is None  # rolled back -- not committed by B
    assert r.load_one("alice", "v", "b.md") is not None


# 3 ──────────────────────────────────────────────────────────────────────────────────────────

def test_deltas_upload_filter_runs_once_per_path_off_the_event_loop(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    calls = []
    real = service_module._upload_refusal

    def spy(repository, vault_path, rel_path):
        calls.append((rel_path, threading.current_thread() is threading.main_thread()))
        return real(repository, vault_path, rel_path)

    monkeypatch.setattr(service_module, "_upload_refusal", spy)
    files = [wire_types.FileMeta(path=p, modified_at_ms=10**15, size_bytes=1, content_hash="x", is_deleted=False)
             for p in ("new.md", "a//b.md")]
    response = delta(servicer, files)
    assert list(response.need_upload) == ["new.md"]
    assert list(response.rejected_paths) == ["a//b.md"]
    assert sorted(p for p, _ in calls) == ["a//b.md", "new.md"]  # once each
    assert not any(on_main for _, on_main in calls)  # not on the event loop's thread


# 4 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_mismatched_schema_is_refused_before_any_in_place_migration(monkeypatch):
    touched = []

    def refuse(self):
        raise SchemaUpgradeRequired("mismatch")

    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_check_key_columns", refuse)
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_migrate_to_owner_scoped_schema", lambda self: touched.append("owner"))
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_migrate_plugin_enablement_to_vault_scoped_schema", lambda self: touched.append("plugin"))
    executed = []
    import sqlalchemy.engine.base as base
    real = base.Connection.exec_driver_sql
    monkeypatch.setattr(base.Connection, "exec_driver_sql", lambda self, sql, *a, **k: (executed.append(sql), real(self, sql, *a, **k))[1])
    with pytest.raises(SchemaUpgradeRequired):
        SqlAlchemyMetadataRepository("sqlite:///:memory:")
    assert touched == []
    assert not [s for s in executed if "ALTER TABLE" in s]


# 5 ──────────────────────────────────────────────────────────────────────────────────────────

def test_a_bad_vault_id_at_push_time_is_a_refusal_not_an_exception(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)

    def bad(*a, **k):
        raise ValueError("Invalid vault ID")

    monkeypatch.setattr(servicer, "_get_vault_path", bad)
    ok, reason = servicer.finalize_pushed_file("alice", "..", "a.md", b"x", 1, 1, "", "d", "u")
    assert ok is False and "Invalid vault ID" in reason
    meta = {"path": "note.md", "content_hash": "h", "size_bytes": 1, "modified_at_ms": 1, "is_deleted": False}
    assert servicer.finalize_deduped_file("alice", "..", "copy.md", meta, 1, "d", "u") is False


# 6 ──────────────────────────────────────────────────────────────────────────────────────────

class _CountingRepo:
    def __init__(self, row):
        self.row = row
        self.lookups = 0

    def get_user_by_username(self, username):
        self.lookups += 1
        return self.row


def test_the_admin_spelling_is_looked_up_once_not_per_request(monkeypatch):
    from pumice_server import web
    monkeypatch.setenv("ADMIN_USER", "Admin")
    r = _CountingRepo({"username": "admin"})
    assert web._admin_username(r) == "admin"
    assert web._admin_username(r) == "admin"
    assert web._admin_username(r) == "admin"
    assert r.lookups == 1


def test_the_profile_update_block_uses_the_same_admin_spelling(monkeypatch):
    from pumice_server import web
    monkeypatch.setenv("ADMIN_USER", "Admin")
    r = _CountingRepo({"username": "admin"})

    class Req:
        repository = r
        identity = {"username": "admin"}
        json_body = {"name": "x", "email": "x@example.com"}

    updated = []
    r.update_user_profile = lambda *a: updated.append(a)
    response = web.user_profile_update_view(Req())
    assert getattr(response, "status_code", None) == 400
    assert b"default system administrator" in response.body
    assert updated == []


def test_cubrid_skips_key_tables_that_dont_exist_yet(repo):
    from test_schema_check import FakeCubrid
    conn = FakeCubrid(collation="utf8_en_ci")
    assert repo._key_column_problems(conn, "cubrid", existing_tables={"file_history"}) == sorted(
        f"file_history.{c} (collation utf8_en_ci)" for t, c, _ in __import__("pumice_server.repository", fromlist=["KEY_COLUMNS"]).KEY_COLUMNS if t == "file_history")
    assert all('"file_history"' in s for s in conn.statements)
