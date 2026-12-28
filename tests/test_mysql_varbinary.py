"""TDD: on MySQL/MariaDB the key/path columns are VARBINARY holding UTF-8 bytes.

VARBINARY compares bytes exactly -- no collation, no PAD SPACE, no charset aliases -- so equality is
the same in the database, on disk and in Python. Byte lengths keep every primary key and index
within InnoDB's 3072-byte limit (utf8mb4 VARCHAR keys didn't: file_metadata's PK was 3420 bytes).
A path longer than its column's byte width is refused, never truncated. Existing columns are
converted at startup only when their stored bytes are already UTF-8 and fit.
"""

import logging

import pytest
from sqlalchemy import BigInteger, Boolean, Integer, String, Text
from sqlalchemy.dialects import mysql
from sqlalchemy.schema import CreateTable

from pumice_server import repository as repository_module
from pumice_server.repository import (
    KEY_COLUMNS, MYSQL_INDEX_LIMIT_BYTES, OWNER_BYTES, PATH_BYTES, VAULT_ID_BYTES,
    SqlAlchemyMetadataRepository, Utf8Bytes,
)
from pumice_server.service import _storable_path


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def _ddl(repo, table):
    return str(CreateTable(getattr(repo, f"_{table}")).compile(dialect=mysql.dialect()))


def _line(ddl, col):
    return next(l for l in ddl.splitlines() if l.strip().startswith(col + " "))


# ─── schema ──────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("table,column,chars", KEY_COLUMNS)
def test_every_key_column_is_varbinary_with_a_byte_length_on_mysql(repo, table, column, chars):
    expected = {500: PATH_BYTES, 100: OWNER_BYTES, 255: VAULT_ID_BYTES}[chars]
    line = _line(_ddl(repo, table), column)
    assert f"VARBINARY({expected})" in line, line
    assert "COLLATE" not in line and "CHARACTER SET" not in line, line


def _mysql_width(col):
    t = col.type
    if isinstance(t, Utf8Bytes):
        return t.byte_length
    if isinstance(t, BigInteger):
        return 8
    if isinstance(t, Boolean):
        return 1
    if isinstance(t, Integer):
        return 4
    if isinstance(t, Text):
        raise AssertionError(f"TEXT column {col} in an index")
    if isinstance(t, String):
        return 4 * t.length  # utf8mb4, the worst case for a table's default charset
    raise AssertionError(f"unknown width for {col} ({t!r})")


def test_every_primary_key_and_index_fits_innodbs_limit(repo):
    checked = 0
    for table in repo._meta.tables.values():
        groups = []
        if table.primary_key.columns:
            groups.append(("PRIMARY", list(table.primary_key.columns)))
        for ix in table.indexes:
            groups.append((ix.name, list(ix.columns), ix.dialect_options["mysql"]["length"] or {}))
        for name, cols, *prefix in groups:
            prefix = prefix[0] if prefix else {}
            # A prefix index counts its prefix (utf8mb4: 4 bytes a character), not the column.
            width = sum(4 * prefix[c.name] if c.name in prefix else _mysql_width(c) for c in cols)
            assert width <= MYSQL_INDEX_LIMIT_BYTES, f"{table.name}.{name}: {width} bytes"
            checked += 1
    assert checked > 10


def test_the_type_stores_utf8_bytes_and_reads_back_str():
    t = Utf8Bytes(500, PATH_BYTES)
    d = mysql.dialect()
    assert t.process_bind_param("노트/a.md ", d) == "노트/a.md ".encode("utf-8")
    assert t.process_result_value("노트/a.md ".encode("utf-8"), d) == "노트/a.md "
    assert t.process_result_value(None, d) is None


# ─── the whole repository on byte storage (SQLite standing in for VARBINARY) ─────────────────


@pytest.fixture
def byte_repo(monkeypatch):
    monkeypatch.setattr(Utf8Bytes, "BINARY_DIALECTS", frozenset({"mysql", "mariadb", "sqlite"}))
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    if r.engine.dialect.name != "sqlite":
        pytest.skip("simulates MySQL byte storage on SQLite (the real-database run redirects it)")
    r.init_db()
    return r


def _meta(path, h="h", deleted=False):
    return {"path": path, "modified_at_ms": 1, "size_bytes": 1, "content_hash": h, "is_deleted": deleted}


def test_queries_keep_working_and_return_str_on_byte_storage(byte_repo):
    r = byte_repo
    raw = r.engine.connect().exec_driver_sql("SELECT typeof(path) FROM file_metadata").fetchall()
    assert raw == []  # (empty -- just proving the table exists)
    r.save_one("alice", "v", "노트/a.md", _meta("노트/a.md"))
    r.save_one("alice", "v", "a.md ", _meta("a.md ", "h2"))
    r.save_one("alice", "v", "a.md", _meta("a.md", "h3"))
    stored = r.engine.connect().exec_driver_sql("SELECT typeof(path) FROM file_metadata").fetchall()
    assert {row[0] for row in stored} == {"blob"}
    assert set(r.load_all("alice", "v")) == {"노트/a.md", "a.md ", "a.md"}  # trailing space significant
    assert r.load_one("alice", "v", "노트/a.md")["content_hash"] == "h"
    assert isinstance(r.load_one("alice", "v", "a.md ")["path"], str)
    for p in ("노트/a.md", "a.md"):
        r.record_change("alice", "v", p, _meta(p))
    assert set(r.get_paths_latest_change_ids("alice", "v", ["노트/a.md", "a.md", "none.md"])) == {"노트/a.md", "a.md"}
    assert {c["path"] for c in r.get_changes_since("alice", "v", 0)} == {"노트/a.md", "a.md"}
    assert r.get_vaults_by_owner("alice") == ["v"]


# ─── storable paths ──────────────────────────────────────────────────────────────────────────


def test_a_path_longer_than_the_mysql_column_is_refused_not_truncated(repo):
    repo.max_path_bytes, repo.max_path_chars = PATH_BYTES, None  # VARBINARY: bytes, no character limit
    assert _storable_path(repo, "a" * PATH_BYTES) is True
    assert _storable_path(repo, "a" * (PATH_BYTES + 1)) is False
    korean = "가" * (PATH_BYTES // 3 + 1)  # 3 bytes each
    assert _storable_path(repo, korean) is False


def test_other_databases_have_no_byte_limit_only_the_varchar_character_limit(repo):
    if repo.engine.dialect.name in ("mysql", "mariadb"):
        pytest.skip("on MySQL/MariaDB the key columns are VARBINARY: the byte limit applies (tests above)")
    # VARCHAR(500) holds 500 characters, whatever their UTF-8 width -- where the database enforces
    # it; SQLite doesn't, so there's no limit at all.
    assert repo.max_path_bytes is None
    if repo.engine.dialect.name == "sqlite":
        assert repo.max_path_chars is None
        assert _storable_path(repo, "a" * 501) is True
        return
    assert repo.max_path_chars == 500
    assert _storable_path(repo, "\uac00" * 500) is True   # 1500 bytes
    assert _storable_path(repo, "a" * 501) is False


def test_mysql_never_pads_and_probing_is_gone(repo):
    assert SqlAlchemyMetadataRepository._pads_for("mysql") is False
    assert SqlAlchemyMetadataRepository._pads_for("mariadb") is False
    for name in ("_mysql_exact_collation", "_probe_mysql_collation", "_mysql_target", "_mysql_path_collation"):
        assert not hasattr(repo, name), name


# ─── no conversion of an existing MySQL/MariaDB database ─────────────────────────────────────


def test_mysql_startup_converts_nothing_it_is_fresh_install_only(repo):
    # utf8mb4 only, and fresh installs only: before this schema the server couldn't even create
    # its tables on a utf8mb4 MySQL/MariaDB (file_metadata's PK was 3420 bytes > 3072), so there's
    # no existing database to convert -- the VARBINARY key columns come from the schema itself.
    for name in ("_upgrade_mysql", "_convert_mysql_column", "_rebuild_non_utf8_mysql_tables",
                 "_restore_mysql_permalink", "_merge_owner_spellings_mysql"):
        assert not hasattr(repo, name), name

    class NoEngine:
        def connect(self):
            raise AssertionError("MySQL startup must not inspect or ALTER the key columns")

    repo._dialect_name = "mysql"
    repo.engine = NoEngine()
    repo.exact_paths = True
    repo._run_path_collation_upgrade()
    assert repo.exact_paths is True


def test_the_extra_index_members_are_varbinary_on_mysql_only(repo):
    from sqlalchemy.dialects import postgresql
    # (permalink is the exception: a user-typed key, kept as a case-insensitive VARCHAR -- test_round23.)
    assert "VARBINARY(255)" in _line(_ddl(repo, "plugin_config"), "entry_id")
    pg = str(CreateTable(repo._published_files).compile(dialect=postgresql.dialect()))
    line = _line(pg, "permalink")
    assert "VARCHAR(500)" in line and "COLLATE" not in line, line


def test_max_path_bytes_follows_the_storage(byte_repo):
    assert byte_repo.max_path_bytes == PATH_BYTES


def test_mcp_refuses_a_path_longer_than_the_database_holds():
    from pumice_server.mcp_tools import ToolError, write_note
    from test_mcp_tools import FakeRepository, FakeWriter
    repo = FakeRepository()
    repo.max_path_bytes = 10
    with pytest.raises(ToolError):
        write_note(repo, "alice", "vault1", "a-long-name.md", "x", read_file=lambda *_: b"", write_file=FakeWriter())
    write_note(repo, "alice", "vault1", "short.md", "x", read_file=lambda *_: b"", write_file=FakeWriter())
