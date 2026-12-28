"""TDD for review round 20: the exact-collation startup upgrade, judged by what the database does.

- Exactness and padding are found by asking the database to compare ('A' = 'a', 'a' = 'a ',
  'e' = 'é' under the collation), never by the collation's name -- so an alias never re-ALTERs a
  column on every start, and a NO PAD collation is never swapped for a PAD one.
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
import re

import pytest
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.schema import CreateTable

from pumice_server import path_locks, wire_types
from pumice_server.repository import KEY_COLUMNS, SqlAlchemyMetadataRepository
from pumice_server.service import SyncServiceServicer


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


# ─── a fake MySQL/MariaDB that compares like its collations do ───────────────────────────────

# name -> (case_insensitive, accent_insensitive, pads)
COLLATIONS = {
    "utf8mb4_0900_ai_ci": (True, True, False),
    "utf8mb4_general_ci": (True, False, True),
    "utf8mb4_bin": (False, False, True),
    "utf8mb4_0900_bin": (False, False, False),
    "utf8mb4_nopad_bin": (False, False, False),
    "latin1_swedish_ci": (True, True, True),
    "latin1_bin": (False, False, True),
}


class FakeMySQL:
    def __init__(self, columns, available=None, version="8.0.36", lock=1, alias=None):
        # (table, column) -> [charset, collation, nullable]
        self.columns = {k: list(v) for k, v in columns.items()}
        self.available = set(available if available is not None else COLLATIONS)
        self.version = version
        self.lock = lock
        self.alias = alias or {}  # what information_schema reports for a collation name
        self.statements = []
        self.fail_alter = set()

    def _behavior(self, name):
        if name not in self.available:
            raise RuntimeError(f"Unknown collation: '{name}'")
        return COLLATIONS[name]

    def execute(self, stmt, params=None):
        sql = str(stmt)
        params = dict(params or {})
        self.statements.append((sql, params))
        rows = []
        if "VERSION()" in sql:
            rows = [(self.version,)]
        elif "GET_LOCK" in sql:
            rows = [(self.lock,)]
        elif "RELEASE_LOCK" in sql or sql.startswith("SET SESSION"):
            rows = [(1,)]
        elif "AS ci" in sql:  # a probe: SELECT 'A' = 'a' COLLATE c AS ci, ... AS pad, ... AS ai
            name = re.search(r"COLLATE (\w+) AS ci", sql).group(1)
            ci, ai, pads = self._behavior(name)
            rows = [(int(ci), int(pads), int(ai))]
        elif "information_schema.COLUMNS" in sql:
            info = self.columns.get((params["t"], params["c"]))
            if info:
                cs, coll, nullable = info
                rows = [(cs, self.alias.get(coll, coll), "YES" if nullable else "NO")]
        elif sql.lstrip().upper().startswith("ALTER TABLE"):
            table = re.search(r"ALTER TABLE `(\w+)`", sql).group(1)
            column = re.search(r"MODIFY COLUMN `(\w+)`", sql).group(1)
            if (table, column) in self.fail_alter:
                raise RuntimeError("lock wait timeout")
            coll = re.search(r"COLLATE (\w+)", sql).group(1)
            self._behavior(coll)
            self.columns[(table, column)][1] = coll

        class R:
            def first(self_inner):
                return rows[0] if rows else None

            def fetchall(self_inner):
                return rows
        return R()


def _all_columns(charset="utf8mb4", collation="utf8mb4_0900_ai_ci"):
    return {(t, c): (charset, collation, c == "related_path") for t, c, _ in KEY_COLUMNS}


def _alters(conn):
    return [s for s, _ in conn.statements if s.lstrip().upper().startswith("ALTER TABLE")]


# ─── choosing the target by probing ──────────────────────────────────────────────────────────


def test_mariadb_prefers_nopad_bin_and_probing_decides_padding():
    conn = FakeMySQL({}, version="11.4.5-MariaDB")
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(conn) == ("utf8mb4_nopad_bin", False)


def test_mysql8_prefers_0900_bin():
    conn = FakeMySQL({}, version="8.0.36")
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(conn) == ("utf8mb4_0900_bin", False)


def test_an_old_server_falls_back_to_utf8mb4_bin_which_pads():
    conn = FakeMySQL({}, version="5.7.44", available={"utf8mb4_bin", "utf8mb4_general_ci"})
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(conn) == ("utf8mb4_bin", True)


def test_a_name_that_probes_inexact_is_never_chosen():
    conn = FakeMySQL({}, version="8.0.36", available=set(COLLATIONS) - {"utf8mb4_nopad_bin"})
    real = conn._behavior
    conn._behavior = lambda name: (True, True, False) if name == "utf8mb4_0900_bin" else real(name)
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(conn) == ("utf8mb4_bin", True)


def test_detection_failure_yields_none():
    class Broken(FakeMySQL):
        def execute(self, stmt, params=None):
            raise RuntimeError("connection reset")
    assert SqlAlchemyMetadataRepository._mysql_exact_collation(Broken({})) is None


# ─── converting columns: by behavior, never downgrading ──────────────────────────────────────


def test_a_column_already_exact_under_an_alias_name_is_left_alone(repo):
    conn = FakeMySQL(_all_columns(collation="utf8mb4_nopad_bin"))
    state = repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert _alters(conn) == []
    assert all(s == (True, False) for s in state.values())


def test_pad_space_to_no_pad_is_an_upgrade(repo):
    conn = FakeMySQL(_all_columns(collation="utf8mb4_bin"))
    state = repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert len(_alters(conn)) == len(KEY_COLUMNS)
    assert all(s == (True, False) for s in state.values())


def test_no_pad_is_never_downgraded_to_pad(repo):
    conn = FakeMySQL(_all_columns(collation="utf8mb4_0900_bin"))
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_bin")
    assert _alters(conn) == []


def test_without_a_target_nothing_is_altered_and_the_columns_are_judged_as_they_are(repo):
    conn = FakeMySQL(_all_columns(collation="utf8mb4_general_ci"))
    state = repo._upgrade_path_collations(conn, "mysql", None)
    assert _alters(conn) == []
    assert not any(exact for exact, _ in state.values())


def test_a_column_in_another_charset_is_left_with_a_warning_and_counts_as_not_exact(repo, caplog):
    cols = _all_columns(collation="utf8mb4_0900_ai_ci")
    cols[("file_metadata", "path")] = ("latin1", "latin1_swedish_ci", False)
    conn = FakeMySQL(cols)
    with caplog.at_level(logging.WARNING):
        state = repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert not any("ALTER TABLE `file_metadata` MODIFY COLUMN `path`" in a for a in _alters(conn))
    assert state[("file_metadata", "path")][0] is False
    assert any("latin1" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)


def test_vault_and_owner_key_columns_are_converted_too(repo):
    conn = FakeMySQL(_all_columns())
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    alters = _alters(conn)
    assert any("MODIFY COLUMN `vault_id` VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin" in a for a in alters)
    assert any("MODIFY COLUMN `owner_username` VARCHAR(100) CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin" in a for a in alters)


def test_the_upgrade_runs_under_get_lock_with_a_bounded_wait_and_releases_it(repo):
    conn = FakeMySQL(_all_columns())
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    sqls = [s for s, _ in conn.statements]
    lock_at = next(i for i, s in enumerate(sqls) if "GET_LOCK" in s)
    first_read = next(i for i, s in enumerate(sqls) if "information_schema.COLUMNS" in s)
    assert lock_at < first_read  # columns are (re-)checked under the lock
    assert any(s.startswith("SET SESSION lock_wait_timeout") for s in sqls)
    assert "RELEASE_LOCK" in sqls[-1]


def test_another_instance_holding_the_lock_means_no_alter(repo):
    conn = FakeMySQL(_all_columns(), lock=0)
    repo._upgrade_path_collations(conn, "mysql", "utf8mb4_0900_bin")
    assert _alters(conn) == []


# ─── PostgreSQL ──────────────────────────────────────────────────────────────────────────────


class FakePG:
    def __init__(self, deterministic=False, lock=True):
        self.deterministic = deterministic
        self.lock = lock
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        rows = []
        if "pg_try_advisory_lock" in sql:
            rows = [(self.lock,)]
        elif "pg_collation" in sql:
            rows = [(self.deterministic,)]
        elif sql.lstrip().upper().startswith("ALTER TABLE"):
            self.deterministic = True

        class R:
            def first(self_inner):
                return rows[0] if rows else None
        return R()


def test_postgres_upgrade_takes_an_advisory_lock_bounds_waits_and_resets(repo):
    conn = FakePG(deterministic=False)
    repo._upgrade_path_collations(conn, "postgresql", None)
    s = conn.statements
    assert any("pg_try_advisory_lock" in x for x in s)
    assert any(x.startswith("SET lock_timeout") for x in s)
    assert any("RESET lock_timeout" in x for x in s)
    assert any("pg_advisory_unlock" in x for x in s)
    assert any('COLLATE "C"' in x for x in s)


def test_postgres_upgrade_skips_when_another_instance_holds_the_lock(repo):
    conn = FakePG(deterministic=False, lock=False)
    state = repo._upgrade_path_collations(conn, "postgresql", None)
    assert not any(x.lstrip().upper().startswith("ALTER TABLE") for x in conn.statements)
    assert not any(exact for exact, _ in state.values())


# ─── the repository's verdict, and degraded mode ─────────────────────────────────────────────


def test_the_verdict_is_taken_from_the_actual_columns():
    states = {k[:2]: (True, False) for k in KEY_COLUMNS}
    assert SqlAlchemyMetadataRepository._verdict(states) == (True, False)
    states[("file_history", "path")] = (True, True)
    assert SqlAlchemyMetadataRepository._verdict(states) == (True, True)
    states[("vault_change_log", "vault_id")] = (False, False)
    assert SqlAlchemyMetadataRepository._verdict(states)[0] is False


def test_sqlite_is_exact(repo):
    assert repo.exact_paths is True and repo.pads_trailing_spaces is False


def test_a_failed_check_leaves_the_repository_degraded_with_one_error(repo, caplog, monkeypatch):
    repo._dialect_name = "mysql"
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
        assert "COLLATE utf8mb4_" in line and "_bin" in line, line
    pg = str(CreateTable(repo._vault_change_log).compile(dialect=postgresql.dialect()))
    line = next(l for l in pg.splitlines() if l.strip().startswith("vault_id "))
    assert 'COLLATE "C"' in line


# ─── path lock keys follow the service's path rules ──────────────────────────────────────────


def test_a_backslash_is_a_filename_character_for_path_locks():
    assert path_locks._key("a\\b.md") != path_locks._key("a/b.md")
