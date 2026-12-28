"""TDD: on MySQL/MariaDB the key/path columns are VARBINARY holding UTF-8 bytes.

VARBINARY compares bytes exactly -- no collation, no PAD SPACE, no charset aliases -- so equality is
the same in the database, on disk and in Python. Byte lengths keep every primary key and index
within InnoDB's 3072-byte limit (utf8mb4 VARCHAR keys didn't: file_metadata's PK was 3420 bytes).
A path longer than its column's byte width is refused, never truncated. Existing columns are
converted at startup only when their stored bytes are already UTF-8 and fit.
"""

import logging
import re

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


# ─── converting an existing MySQL/MariaDB database ───────────────────────────────────────────


class FakeMySQL:
    """information_schema rows per (table, column): [data_type, charset, nullable, longest_bytes]."""

    def __init__(self, columns, lock=1):
        self.columns = {k: list(v) for k, v in columns.items()}
        self.lock = lock
        self.statements = []
        self.fail_alter = set()

    def execute(self, stmt, params=None):
        sql = str(stmt)
        params = dict(params or {})
        self.statements.append((sql, params))
        rows = []
        if "@@SESSION.lock_wait_timeout" in sql:
            rows = [(31536000,)]
        elif sql.startswith("SET SESSION"):
            rows = [(1,)]
        elif "information_schema.COLUMNS" in sql:
            info = self.columns.get((params["t"], params["c"]))
            if info:
                # DATA_TYPE, CHARACTER_SET_NAME, IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH
                width = info[4] if len(info) > 4 else (PATH_BYTES if info[0] == "varbinary" else 500)
                rows = [(info[0], info[1], "YES" if info[2] else "NO", width)]
        elif "MAX(LENGTH(" in sql:
            m = re.search(r"MAX\(LENGTH\(`(\w+)`\)\), 0\) FROM `(\w+)`", sql)
            rows = [(self.columns[(m.group(2), m.group(1))][3],)]
        elif sql.lstrip().upper().startswith("ALTER TABLE"):
            table = re.search(r"ALTER TABLE `(\w+)`", sql).group(1)
            column = re.search(r"MODIFY COLUMN `(\w+)`", sql).group(1)
            if (table, column) in self.fail_alter:
                raise RuntimeError("lock wait timeout")
            assert re.search(r"VARBINARY\(\d+\)", sql)
            self.columns[(table, column)][0] = "varbinary"
            self.columns[(table, column)][1] = None

        class R:
            def first(self_inner):
                return rows[0] if rows else None

            def fetchall(self_inner):
                return rows
        return R()


def all_columns(data_type="varchar", charset="utf8mb4", longest=10):
    cols = {(t, c): (data_type, charset, c == "related_path", longest) for t, c, _ in KEY_COLUMNS}
    for t, c, _, _ in repository_module.MYSQL_EXTRA_BINARY_COLUMNS:
        cols[(t, c)] = (data_type, charset, True, longest)
    return cols


def _alters(conn):
    return [s for s, _ in conn.statements if s.lstrip().upper().startswith("ALTER TABLE")]


def test_utf8_varchar_columns_become_varbinary_with_their_nullability(repo):
    conn = FakeMySQL(all_columns())
    state = repo._upgrade_path_collations(conn, "mysql", None)
    alters = _alters(conn)
    assert any(f"MODIFY COLUMN `path` VARBINARY({PATH_BYTES}) NOT NULL" in a and "`file_metadata`" in a for a in alters)
    assert any(f"MODIFY COLUMN `related_path` VARBINARY({PATH_BYTES}) NULL" in a for a in alters)
    assert any(f"MODIFY COLUMN `vault_id` VARBINARY({VAULT_ID_BYTES}) NOT NULL" in a for a in alters)
    assert any(f"MODIFY COLUMN `owner_username` VARBINARY({OWNER_BYTES}) NOT NULL" in a for a in alters)
    assert any("MODIFY COLUMN `plugin_id` VARBINARY(" in a for a in alters)  # an index member, converted too
    assert not any("`permalink` VARBINARY(" in a for a in alters)  # a user-typed key: stays a VARCHAR
    assert set(state) == {(t, c) for t, c, _ in KEY_COLUMNS}  # the verdict covers key columns only
    assert all(s == (True, False) for s in state.values())


@pytest.mark.parametrize("charset", ["utf8mb3", "utf8"])
def test_utf8mb3_columns_hold_utf8_bytes_too_and_are_converted(repo, charset):
    conn = FakeMySQL(all_columns(charset=charset))
    repo._upgrade_path_collations(conn, "mysql", None)
    assert len(_alters(conn)) == len(KEY_COLUMNS) + len(repository_module.MYSQL_EXTRA_BINARY_COLUMNS)


def test_a_column_already_varbinary_is_left_alone(repo):
    conn = FakeMySQL(all_columns(data_type="varbinary", charset=None))
    state = repo._upgrade_path_collations(conn, "mysql", None)
    assert _alters(conn) == []
    assert all(s == (True, False) for s in state.values())


def test_a_latin1_column_is_left_with_a_warning_and_counts_as_not_exact(repo, caplog):
    cols = all_columns()
    cols[("file_metadata", "path")] = ("varchar", "latin1", False, 10)
    conn = FakeMySQL(cols)
    with caplog.at_level(logging.WARNING):
        state = repo._upgrade_path_collations(conn, "mysql", None)
    assert not any("`file_metadata` MODIFY COLUMN `path`" in a for a in _alters(conn))
    assert state[("file_metadata", "path")][0] is False
    assert any("latin1" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_a_column_with_values_longer_than_the_byte_width_is_never_truncated(repo, caplog):
    cols = all_columns()
    cols[("vault_change_log", "path")] = ("varchar", "utf8mb4", False, PATH_BYTES + 1)
    conn = FakeMySQL(cols)
    with caplog.at_level(logging.ERROR):
        state = repo._upgrade_path_collations(conn, "mysql", None)
    assert not any("`vault_change_log` MODIFY COLUMN `path`" in a for a in _alters(conn))
    assert state[("vault_change_log", "path")][0] is False
    assert any(r.levelno == logging.ERROR and "vault_change_log.path" in r.getMessage() for r in caplog.records)


def test_a_failed_alter_is_logged_and_the_rest_still_run(repo, caplog):
    conn = FakeMySQL(all_columns())
    conn.fail_alter = {("file_metadata", "path")}
    with caplog.at_level(logging.ERROR):
        state = repo._upgrade_path_collations(conn, "mysql", None)
    assert state[("file_metadata", "path")][0] is False
    assert any("`vault_change_log`" in a for a in _alters(conn))
    assert any(r.levelno == logging.ERROR and "file_metadata" in r.getMessage() for r in caplog.records)


def test_the_conversion_bounds_lock_waits_and_restores_the_session_setting(repo):
    # One server process: no cross-instance lock. The bounded wait is a session setting -- put back
    # before the connection goes back to the pool.
    conn = FakeMySQL(all_columns())
    repo._upgrade_path_collations(conn, "mysql", None)
    sqls = [s for s, _ in conn.statements]
    assert not any("GET_LOCK" in s or "RELEASE_LOCK" in s for s in sqls)
    set_at = next(i for i, s in enumerate(sqls) if s.startswith("SET SESSION lock_wait_timeout = 10"))
    first_read = next(i for i, s in enumerate(sqls) if "information_schema.COLUMNS" in s)
    assert set_at < first_read
    assert sqls[-1] == "SET SESSION lock_wait_timeout = 31536000"


def test_the_session_setting_is_restored_even_when_a_read_fails(repo):
    conn = FakeMySQL(all_columns())
    real = conn.execute

    def failing(stmt, params=None):
        if "MAX(LENGTH(" in str(stmt):
            raise RuntimeError("connection lost")
        return real(stmt, params)

    conn.execute = failing
    with pytest.raises(RuntimeError):
        repo._upgrade_path_collations(conn, "mysql", None)
    assert conn.statements[-1][0] == "SET SESSION lock_wait_timeout = 31536000"


def test_path_limits_come_from_the_actual_columns(repo):
    # VARBINARY path columns: a byte limit. One left as VARCHAR(500) (not converted): a
    # 500-character limit for every path, and no byte limit from that column.
    cols = all_columns(data_type="varbinary", charset=None)
    repo._dialect_name = "mysql"
    repo._upgrade_path_collations(FakeMySQL(cols), "mysql", None)
    assert repo._path_limits == (PATH_BYTES, None)
    cols[("file_history", "path")] = ("varchar", "latin1", False, 10, 500)
    repo._upgrade_path_collations(FakeMySQL(cols), "mysql", None)
    assert repo._path_limits == (PATH_BYTES, 500)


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
