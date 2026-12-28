"""TDD for exact path equality on every supported database (the path-collation root fix).

Path keys compare byte for byte -- in the database, on disk and in Python -- so the server never
has to guess how a collation folds spellings together. Each path column is declared with an exact
(binary) collation per dialect; existing databases are converted at startup. Where the exact
collation available still ignores trailing spaces (PAD SPACE), paths ending in a space are
refused rather than stored ambiguously.
"""

import hashlib

import pytest
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.service import SyncServiceServicer


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


PATH_COLUMNS = {
    "file_metadata": ["path"],
    "file_history": ["path", "related_path"],
    "vault_change_log": ["path"],
    "published_files": ["path"],
    "published_file_aliases": ["alias_path", "path"],
}


def _ddl(repo, table, dialect):
    return str(CreateTable(getattr(repo, f"_{table}")).compile(dialect=dialect))


# ─── schema ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("table", sorted(PATH_COLUMNS))
def test_every_path_column_is_exact_on_mysql(repo, table):
    ddl = _ddl(repo, table, mysql.dialect())
    for col in PATH_COLUMNS[table]:
        line = next(l for l in ddl.splitlines() if l.strip().startswith(col + " "))
        assert "COLLATE utf8mb4_0900_bin" in line or "COLLATE utf8mb4_bin" in line, line


@pytest.mark.parametrize("table", sorted(PATH_COLUMNS))
def test_every_path_column_is_exact_on_postgres(repo, table):
    ddl = _ddl(repo, table, postgresql.dialect())
    for col in PATH_COLUMNS[table]:
        line = next(l for l in ddl.splitlines() if l.strip().startswith(col + " "))
        assert 'COLLATE "C"' in line, line


@pytest.mark.parametrize("table", sorted(PATH_COLUMNS))
def test_every_path_column_is_exact_on_cubrid(repo, table):
    from sqlalchemy_cubrid.dialect import CubridDialect
    ddl = _ddl(repo, table, CubridDialect())
    for col in PATH_COLUMNS[table]:
        line = next(l for l in ddl.splitlines() if l.strip().startswith(col + " "))
        assert "COLLATE utf8_bin" in line, line


def test_non_path_columns_keep_their_collation(repo):
    ddl = _ddl(repo, "file_metadata", mysql.dialect())
    line = next(l for l in ddl.splitlines() if l.strip().startswith("content_hash "))
    assert "COLLATE" not in line


# ─── which exact collation (MySQL/MariaDB) ───────────────────────────────────────────────────


class _CollationConn:
    def __init__(self, available):
        self.available = set(available)

    def execute(self, stmt, params=None):
        sql = str(stmt)
        name = (params or {}).get("name")
        rows = [(name,)] if name in self.available else []

        class R:
            def first(self_inner):
                return rows[0] if rows else None
        return R()


@pytest.mark.parametrize("available,expected", [
    ({"utf8mb4_0900_bin", "utf8mb4_bin"}, ("utf8mb4_0900_bin", False)),  # MySQL 8: NO PAD
    ({"utf8mb4_nopad_bin", "utf8mb4_bin"}, ("utf8mb4_nopad_bin", False)),  # MariaDB: NO PAD
    ({"utf8mb4_bin"}, ("utf8mb4_bin", True)),  # older: PAD SPACE
])
def test_mysql_prefers_a_no_pad_binary_collation(available, expected):
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(_CollationConn(available)) == expected


def test_other_dialects_pad_or_not():
    assert SqlAlchemyMetadataRepository._pads_for("postgresql") is False
    assert SqlAlchemyMetadataRepository._pads_for("sqlite") is False
    assert SqlAlchemyMetadataRepository._pads_for("cubrid") is True  # utf8_bin compares space-padded


# ─── converting an existing database ─────────────────────────────────────────────────────────


class _RecordingConn:
    def __init__(self, answers):
        self.answers = answers  # sql substring -> rows
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append((sql, dict(params or {})))
        rows = []
        for key, value in self.answers.items():
            if key in sql:
                rows = value(params or {}) if callable(value) else value
                break

        class R:
            def first(self_inner):
                return rows[0] if rows else None

            def fetchall(self_inner):
                return rows
        return R()


def _alters(conn):
    return [s for s, _ in conn.statements if s.lstrip().upper().startswith("ALTER TABLE")]


def test_mysql_converts_a_case_insensitive_path_column(repo):
    conn = _RecordingConn({"information_schema.COLUMNS": lambda p: [("utf8mb4_general_ci", "NO")]})
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    alters = _alters(conn)
    assert len(alters) == sum(len(c) for c in PATH_COLUMNS.values())
    assert any("MODIFY COLUMN `path` VARCHAR(500) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL" in a for a in alters)


def test_mysql_leaves_an_already_exact_column_alone(repo):
    conn = _RecordingConn({"information_schema.COLUMNS": lambda p: [("utf8mb4_0900_bin", "NO")]})
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert _alters(conn) == []


def test_mysql_keeps_a_nullable_column_nullable(repo):
    conn = _RecordingConn({"information_schema.COLUMNS": lambda p: [("utf8mb4_general_ci", "YES" if p.get("c") == "related_path" else "NO")]})
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    related = [a for a in _alters(conn) if "`related_path`" in a]
    assert related and related[0].rstrip().endswith("NULL") and "NOT NULL" not in related[0]


def test_postgres_converts_only_a_nondeterministic_column(repo):
    det = _RecordingConn({"pg_collation": [(True,)]})
    repo._upgrade_path_collations(det, "postgresql", None)
    assert _alters(det) == []
    nondet = _RecordingConn({"pg_collation": [(False,)]})
    repo._upgrade_path_collations(nondet, "postgresql", None)
    assert any('ALTER COLUMN "path" TYPE VARCHAR(500) COLLATE "C"' in a for a in _alters(nondet))


def test_cubrid_converts_a_non_binary_path_column(repo):
    conn = _RecordingConn({"SHOW FULL COLUMNS": lambda p: [("path", "VARCHAR(500)", "utf8_en_ci", "NO"), ("related_path", "VARCHAR(500)", "utf8_en_ci", "YES"), ("alias_path", "VARCHAR(500)", "utf8_en_ci", "NO")]})
    repo._upgrade_path_collations(conn, "cubrid", "utf8_bin")
    alters = _alters(conn)
    assert any('MODIFY "path" VARCHAR(500) COLLATE utf8_bin NOT NULL' in a for a in alters)


def test_a_failed_conversion_is_logged_and_the_rest_still_run(repo, caplog):
    class Failing(_RecordingConn):
        def execute(self, stmt, params=None):
            if str(stmt).lstrip().upper().startswith("ALTER TABLE") and "file_metadata" in str(stmt):
                raise RuntimeError("lock wait timeout")
            return super().execute(stmt, params)

    conn = Failing({"information_schema.COLUMNS": lambda p: [("utf8mb4_general_ci", "NO")]})
    with caplog.at_level("INFO"):
        repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert any(r.levelname == "ERROR" and "file_metadata" in r.getMessage() for r in caplog.records)
    assert any("vault_change_log" in a for a in _alters(conn))


# ─── no emulation left ───────────────────────────────────────────────────────────────────────


def test_the_repository_has_no_collation_emulation(repo):
    for name in ("path_key", "path_keys_fold", "_path_key_from_collation", "_latest_change_id_for"):
        assert not hasattr(repo, name), name


def test_latest_change_ids_are_mapped_by_exact_spelling_in_one_query(repo, monkeypatch):
    repo.record_change("alice", "v", "note.md", {"content_hash": "h", "size_bytes": 1, "modified_at_ms": 1, "is_deleted": False})
    calls = []
    real = repo._grouped_latest_rows
    monkeypatch.setattr(repo, "_grouped_latest_rows", lambda *a: (calls.append(1), real(*a))[1])
    assert repo.get_paths_latest_change_ids("alice", "v", ["note.md", "Note.md"]) == {"note.md": 1}
    assert calls == [1]


# ─── trailing spaces where the exact collation still pads ────────────────────────────────────


def _servicer(tmp_path, repo):
    repo.create_device_token("tok", "alice", "test-device", 0)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    return s, vault


def test_a_path_ending_in_a_space_is_refused_where_the_database_pads(tmp_path, repo):
    s, vault = _servicer(tmp_path, repo)
    repo.pads_trailing_spaces = True
    data = b"x"
    ok, err = s.finalize_pushed_file("alice", "vault1", "a.md ", data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is False and "space" in err.lower()
    assert not (vault / "a.md ").exists()


def test_a_path_ending_in_a_space_is_fine_where_the_database_doesnt_pad(tmp_path, repo):
    s, vault = _servicer(tmp_path, repo)
    assert repo.pads_trailing_spaces is False  # SQLite
    data = b"x"
    ok, _ = s.finalize_pushed_file("alice", "vault1", "a.md ", data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is True


def test_the_scan_skips_a_disk_file_ending_in_a_space_where_the_database_pads(tmp_path, repo, caplog):
    s, vault = _servicer(tmp_path, repo)
    repo.pads_trailing_spaces = True
    (vault / "a.md").write_text("one")
    (vault / "a.md ").write_text("two")
    with caplog.at_level("WARNING"):
        merged = s._scan_and_merge(str(vault), "alice", "vault1")
    assert "a.md" in merged and "a.md " not in merged
    assert any("a.md " in r.getMessage() for r in caplog.records)


def test_mcp_write_refuses_a_path_ending_in_a_space_where_the_database_pads(tmp_path, repo):
    from pumice_server.mcp_tools import ToolError, write_note
    repo.pads_trailing_spaces = True
    with pytest.raises(ToolError):
        write_note(repo, "alice", "vault1", "a.md ", "x", read_file=lambda *_: b"", write_file=lambda *a: {"modified_at_ms": 1, "size_bytes": 1})


def test_a_restore_onto_a_path_ending_in_a_space_is_refused_where_the_database_pads(tmp_path, repo):
    import asyncio
    from pumice_server import wire_types
    s, vault = _servicer(tmp_path, repo)
    (vault / "a.md").write_text("one")
    s._scan_and_merge(str(vault), "alice", "vault1")
    [entry] = repo.get_history("alice", "vault1", "a.md")[:1]
    repo.pads_trailing_spaces = True

    class Ctx:
        def invocation_metadata(self):
            return [("authorization", "Bearer tok")]

        async def abort(self, code, details):
            raise RuntimeError(details)

    response = asyncio.run(s.RestoreHistoryVersion(
        wire_types.RestoreHistoryRequest(vault_id="vault1", path="a.md ", history_id=entry["history_id"]), Ctx()))
    assert response.ok is False
    assert not (vault / "a.md ").exists()


def test_the_abstract_repository_doesnt_pad_by_default():
    from pumice_server.repository import MetadataRepository
    assert MetadataRepository.pads_trailing_spaces is False


def test_cubrid_leaves_an_already_binary_column_alone(repo):
    conn = _RecordingConn({"SHOW FULL COLUMNS": lambda p: [("path", "VARCHAR(500)", "utf8_bin", "NO"), ("related_path", "VARCHAR(500)", "utf8_bin", "YES"), ("alias_path", "VARCHAR(500)", "utf8_bin", "NO")]})
    repo._upgrade_path_collations(conn, "cubrid", "utf8_bin")
    assert _alters(conn) == []
