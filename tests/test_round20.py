"""TDD for review round 20: the exact-collation startup upgrade, judged by what the database does.

- (MySQL/MariaDB key columns became VARBINARY afterwards -- no collation to judge there; see
  test_mysql_varbinary.py.)
- If the key columns still aren't exact after the upgrade (a failed ALTER, a charset that isn't
  converted), the server runs degraded: a tombstone can no longer delete by cursor alone.
- vault_id / owner_username key columns get the same treatment as paths.
- The upgrade runs under a cross-instance lock with bounded waits.
- Delta never asks a client to upload a path the store can't hold.
- Path lock keys follow the service's path rules (a backslash is a filename character).
"""

import asyncio
import hashlib
import logging

import pytest
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from pumice_server import path_locks, wire_types
from pumice_server.repository import KEY_COLUMNS, SqlAlchemyMetadataRepository  # noqa: F401
from pumice_server.service import SyncServiceServicer


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


# MySQL/MariaDB key columns are VARBINARY now (no collation to choose or probe): see
# test_mysql_varbinary.py for their schema and conversion.


# ─── PostgreSQL ──────────────────────────────────────────────────────────────────────────────


class FakePG:
    def __init__(self, deterministic=False, version=180004):
        self.deterministic = deterministic
        self.version = version
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        rows = []
        if "server_version_num" in sql:
            rows = [(str(self.version),)]
        elif "pg_collation" in sql:
            rows = [(self.deterministic,)]
        elif sql.lstrip().upper().startswith("ALTER TABLE"):
            self.deterministic = True

        class R:
            def first(self_inner):
                return rows[0] if rows else None
        return R()


def test_postgres_upgrade_bounds_waits_and_resets_without_a_cross_instance_lock(repo):
    conn = FakePG(deterministic=False)
    repo._upgrade_path_collations(conn, "postgresql", None)
    s = conn.statements
    assert not any("advisory" in x for x in s)
    assert any(x.startswith("SET lock_timeout") for x in s)
    assert s[-1] == "RESET lock_timeout"
    assert any('COLLATE "C"' in x for x in s)


def test_postgres_before_12_has_only_deterministic_collations(repo):
    # pg_collation.collisdeterministic only exists from PostgreSQL 12 (nondeterministic
    # collations came with it): before that, every collation compares exactly.
    conn = FakePG(deterministic=False, version=110022)
    state = repo._upgrade_path_collations(conn, "postgresql", None)
    assert not any("pg_collation" in x for x in conn.statements)
    assert not any(x.lstrip().upper().startswith("ALTER TABLE") for x in conn.statements)
    assert state and all(s == (True, False) for s in state.values())


# ─── the repository's verdict, and degraded mode ─────────────────────────────────────────────


def test_the_verdict_is_taken_from_the_actual_columns():
    states = {k[:2]: (True, False) for k in KEY_COLUMNS}
    assert SqlAlchemyMetadataRepository._verdict(states) == (True, False, False)
    states[("file_history", "path")] = (True, True)
    assert SqlAlchemyMetadataRepository._verdict(states) == (True, True, False)
    states[("vault_change_log", "vault_id")] = (False, False)
    assert SqlAlchemyMetadataRepository._verdict(states)[0] is False


def test_sqlite_is_exact(repo):
    assert repo.exact_paths is True and repo.pads_trailing_spaces is False


def test_a_failed_check_leaves_the_repository_degraded_with_one_error(repo, caplog, monkeypatch):
    # (PostgreSQL / CUBRID: MySQL/MariaDB are fresh installs, nothing is checked there.)
    repo._dialect_name = "postgresql"
    monkeypatch.setattr(repo, "_upgrade_path_collations", lambda *a: (_ for _ in ()).throw(RuntimeError("gone")))
    with caplog.at_level(logging.ERROR):
        repo._run_path_collation_upgrade()
    assert repo.exact_paths is False
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


def _setup(tmp_path, repo):
    repo.create_device_token("tok", "alice", "test-device", 0)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    note = vault / "note.md"
    note.write_text("server version")
    s._scan_and_merge(str(vault), "alice", "vault1")
    return s, note


class _Ctx:
    def invocation_metadata(self):
        return [("authorization", "Bearer tok")]

    async def abort(self, code, details):
        raise RuntimeError(details)


def _delta(s, files, synced_change_id=None, stamp=None):
    req = wire_types.DeltaRequest(vault_id="vault1", local_files=files, synced_change_id=synced_change_id,
                                  synced_change_stamp=stamp)
    return asyncio.run(s.Delta(req, _Ctx()))


def _tombstone(path="note.md"):
    return wire_types.FileMeta(path=path, modified_at_ms=10**15, size_bytes=0, content_hash="", is_deleted=True)


def _cursor(s):
    first = _delta(s, [], synced_change_id=0)
    return first.latest_change_id, first.latest_change_stamp


def test_cursor_alone_deletes_when_the_keys_are_exact(tmp_path, repo):
    s, note = _setup(tmp_path, repo)
    cid, stamp = _cursor(s)
    _delta(s, [_tombstone()], synced_change_id=cid, stamp=stamp)
    assert not note.exists()


def test_degraded_mode_needs_a_matching_hash_cursor_alone_never_deletes(tmp_path, repo):
    s, note = _setup(tmp_path, repo)
    cid, stamp = _cursor(s)
    repo.exact_paths = False
    _delta(s, [_tombstone()], synced_change_id=cid, stamp=stamp)
    assert note.exists()
    server_hash = hashlib.sha256(b"server version").hexdigest()
    tomb = wire_types.FileMeta(path="note.md", modified_at_ms=10**15, size_bytes=0, content_hash="",
                               is_deleted=True, base_hash=server_hash)
    _delta(s, [tomb], synced_change_id=cid, stamp=stamp)
    assert not note.exists()


# ─── Delta never asks for an upload the store can't hold ─────────────────────────────────────


def test_an_unstorable_client_path_is_reported_not_requested(tmp_path, repo):
    s, _ = _setup(tmp_path, repo)
    repo.pads_trailing_spaces = True
    local = wire_types.FileMeta(path="a.md ", modified_at_ms=5, size_bytes=1, content_hash="h", is_deleted=False)
    response = _delta(s, [local])
    assert "a.md " not in response.need_upload
    assert response.rejected_paths == ["a.md "]


def test_the_ws_delta_response_carries_rejected_paths():
    from pumice_server.ws_sync_resource import _delta_response_to_dict
    d = _delta_response_to_dict(wire_types.DeltaResponse(rejected_paths=["x "]))
    assert d["rejectedPaths"] == ["x "]


# ─── schema: vault/owner key columns are exact too ───────────────────────────────────────────


def test_vault_and_owner_columns_are_exact_in_new_schemas(repo):
    ddl = str(CreateTable(repo._file_metadata).compile(dialect=mysql.dialect()))
    for col in ("vault_id", "owner_username"):
        line = next(l for l in ddl.splitlines() if l.strip().startswith(col + " "))
        assert "VARBINARY(" in line and "COLLATE" not in line, line
    pg = str(CreateTable(repo._vault_change_log).compile(dialect=postgresql.dialect()))
    line = next(l for l in pg.splitlines() if l.strip().startswith("vault_id "))
    assert 'COLLATE "C"' in line


# ─── path lock keys follow the service's path rules ──────────────────────────────────────────


def test_a_backslash_is_a_filename_character_for_path_locks():
    assert path_locks._key("a\\b.md") != path_locks._key("a/b.md")
