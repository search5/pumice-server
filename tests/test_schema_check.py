"""TDD: the startup schema check (read-only). Upgrades are done by backing up the data and
reloading it into a freshly created schema -- the server never converts key columns in place.
When an existing database's key columns don't match this version's schema, the server refuses to
start, naming the columns and the upgrade procedure."""

import pytest

from pumice_server.repository import KEY_COLUMNS, SchemaUpgradeRequired, SqlAlchemyMetadataRepository


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakePg:
    """pg catalog: every key column has `collation` (deterministic flag), except `odd` ones."""

    def __init__(self, version=180000, collation="C", deterministic=True, odd=None):
        self.version = version
        self.default = (collation, deterministic)
        self.odd = odd or {}
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        if "server_version_num" in sql:
            return _Result([(str(self.version),)])
        if "pg_collation" in sql:
            key = (params["t"], params["c"])
            name, det = self.odd.get(key, self.default)
            return _Result([(name, det)])
        raise AssertionError(f"unexpected SQL: {sql}")


class FakeCubrid:
    def __init__(self, collation="utf8_bin", odd=None):
        self.collation = collation
        self.odd = odd or {}
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        if sql.startswith("SHOW FULL COLUMNS FROM"):
            table = sql.split('"')[1]
            cols = {c for t, c, _ in KEY_COLUMNS if t == table}
            return _Result([(c, "VARCHAR(500)", self.odd.get((table, c), self.collation), "NO") for c in cols])
        raise AssertionError(f"unexpected SQL: {sql}")


class FakeMysql:
    def __init__(self, data_type="varbinary", odd=None):
        self.data_type = data_type
        self.odd = odd or {}
        self.statements = []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        if "information_schema.columns" in sql.lower():
            return _Result([(t, c, self.odd.get((t, c), self.data_type)) for t, c, _ in KEY_COLUMNS])
        raise AssertionError(f"unexpected SQL: {sql}")


def test_a_fresh_postgres_schema_passes(repo):
    assert repo._key_column_problems(FakePg(), "postgresql") == []


def test_a_deterministic_postgres_collation_compares_exactly_and_passes(repo):
    # Any built-in/libc collation is deterministic: equal means byte-equal.
    assert repo._key_column_problems(FakePg(collation="en_US.utf8", deterministic=True), "postgresql") == []


def test_a_nondeterministic_postgres_key_column_is_a_problem(repo):
    conn = FakePg(odd={("file_metadata", "path"): ("ci_icu", False)})
    assert repo._key_column_problems(conn, "postgresql") == ["file_metadata.path (collation ci_icu)"]


def test_postgres_before_12_has_only_deterministic_collations(repo):
    conn = FakePg(version=110000)
    assert repo._key_column_problems(conn, "postgresql") == []
    assert not any("pg_collation" in s for s in conn.statements)


def test_cubrid_needs_utf8_bin(repo):
    assert repo._key_column_problems(FakeCubrid(), "cubrid") == []
    conn = FakeCubrid(odd={("vault_change_log", "vault_id"): "utf8_en_ci"})
    assert repo._key_column_problems(conn, "cubrid") == ["vault_change_log.vault_id (collation utf8_en_ci)"]


def test_mysql_needs_varbinary(repo):
    assert repo._key_column_problems(FakeMysql(), "mysql") == []
    conn = FakeMysql(odd={("file_history", "path"): "varchar"})
    assert repo._key_column_problems(conn, "mariadb") == ["file_history.path (type varchar)"]


def test_the_check_is_read_only(repo):
    for conn, dialect in ((FakePg(), "postgresql"), (FakeCubrid(), "cubrid"), (FakeMysql(), "mysql")):
        repo._key_column_problems(conn, dialect)
        writes = [s for s in conn.statements if s.split()[0].upper() in ("ALTER", "SET", "RESET", "UPDATE", "CREATE", "DROP")]
        assert writes == [], dialect


def test_a_mismatch_refuses_to_start_naming_the_columns_and_the_procedure(repo, monkeypatch, caplog):
    monkeypatch.setattr(repo, "_dialect_name", "postgresql")
    monkeypatch.setattr(repo, "_key_column_problems", lambda conn, d, existing=None: ["file_metadata.path (collation ci_icu)"])
    with caplog.at_level("ERROR"):
        with pytest.raises(SchemaUpgradeRequired) as err:
            repo._check_key_columns()
    message = str(err.value)
    assert "file_metadata.path" in message
    assert "back up" in message.lower() and "data" in message.lower()
    assert any("file_metadata.path" in r.getMessage() for r in caplog.records)


def test_a_matching_schema_starts(repo, monkeypatch):
    monkeypatch.setattr(repo, "_dialect_name", "postgresql")
    monkeypatch.setattr(repo, "_key_column_problems", lambda conn, d, existing=None: [])
    repo._check_key_columns()  # no exception


def test_sqlite_has_nothing_to_check(repo, monkeypatch):
    monkeypatch.setattr(repo, "_dialect_name", "sqlite")
    called = []
    monkeypatch.setattr(repo, "_key_column_problems", lambda conn, d, existing=None: called.append(d) or [])
    repo._check_key_columns()
    assert called == []


def test_init_db_runs_the_check(monkeypatch):
    called = []
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_check_key_columns", lambda self: called.append(1))
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    called.clear()
    r.init_db()
    assert called == [1]


def test_no_startup_conversion_or_degraded_mode_remains():
    for name in ("_run_path_collation_upgrade", "_upgrade_path_collations", "_upgrade_postgres",
                 "_upgrade_cubrid", "_verdict", "_cubrid_behavior", "_alter"):
        assert not hasattr(SqlAlchemyMetadataRepository, name), name
    assert not hasattr(SqlAlchemyMetadataRepository, "exact_paths")


def test_pads_come_from_the_dialect(repo):
    expected = repo.engine.dialect.name == "cubrid"  # only CUBRID pads; this repo is whatever DB the run uses
    assert repo.pads_trailing_spaces is expected and repo.pads_key_spaces is expected
    assert SqlAlchemyMetadataRepository._pads_for("cubrid") is True
    assert SqlAlchemyMetadataRepository._pads_for("postgresql") is False
