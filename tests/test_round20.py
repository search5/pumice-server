"""TDD for review round 20 (what remains of it after the startup conversion was dropped -- upgrades
are a backup and reload now, see test_schema_check.py):

- vault_id / owner_username key columns are exact in new schemas, like paths.
- Delta never asks a client to upload a path the store can't hold.
- Path lock keys follow the service's path rules (a backslash is a filename character).
"""

import asyncio

import pytest
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from pumice_server import path_locks, wire_types
from pumice_server.repository import SqlAlchemyMetadataRepository  # noqa: F401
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
