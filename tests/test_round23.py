"""TDD for review round 23 (server runs as exactly one process).

1+2. No runtime / token-only username canonicalization. A one-time owner-spelling migration runs on
     MySQL/MariaDB only, while the owner key columns still compare case-insensitively (before the
     VARBINARY conversion): every owner-keyed table and device_tokens move to the users row's
     spelling, and the owner's folders are renamed. Exact-comparing databases never map a token
     to another spelling.
3. MySQL key columns in a non-UTF-8 charset (latin1) are rebuilt as VARBINARY with their text
   decoded correctly, not left as VARCHAR with byte binds.
4. A failed MySQL key-column check assumes padding (conservative).
5. permalink stays a case-insensitive VARCHAR on MySQL/MariaDB (a prefix index keeps its index
   within InnoDB's limit).
6. The web vault-path helper refuses a trailing-space name where the keys pad, as the sync path does.
"""

import logging
import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from pumice_server import vault_paths
from pumice_server.repository import KEY_COLUMNS, SqlAlchemyMetadataRepository
from test_service_conditional_delete import repo  # noqa: F401

MYSQL = ("mysql", "mariadb")


def _url(r):
    return r.engine.url.render_as_string(hide_password=False)


def _mysql_only(r):
    if r.engine.dialect.name not in MYSQL:
        pytest.skip("needs a real MySQL/MariaDB server")


def _make_owner_columns_case_insensitive(r):
    """Puts a MySQL/MariaDB database back into the pre-conversion state of an existing
    deployment: every key column a utf8mb3 VARCHAR with a case-insensitive collation."""
    with r.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        for table, column, length in KEY_COLUMNS:
            row = conn.execute(text(
                "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"),
                {"t": table, "c": column}).first()
            if row is None:
                continue
            null = "NULL" if row[0] == "YES" else "NOT NULL"
            conn.execute(text(f"ALTER TABLE `{table}` MODIFY `{column}` VARCHAR({length}) "
                              f"CHARACTER SET utf8mb3 COLLATE utf8mb3_general_ci {null}"))


# ─── 1+2. owner spelling ─────────────────────────────────────────────────────────────────────

def test_an_exact_database_never_maps_a_token_to_another_spelling(repo):  # noqa: F811
    # 'Bob' was deleted (his token stayed); 'bob' is someone else.
    repo.create_user("bob", "x")
    repo.create_device_token("tok", "Bob", "dev", 0)
    assert repo.get_device_token("tok")["username"] == "Bob"
    repo.init_db()  # a restart
    with repo.engine.connect() as conn:
        stored = conn.execute(text("SELECT username FROM device_tokens WHERE token = 'tok'")).scalar()
    assert stored == "Bob"
    assert repo.owner_spelling_changes == {}


def test_mysql_moves_every_owner_spelling_to_the_users_row_before_the_conversion(repo):  # noqa: F811
    _mysql_only(repo)
    repo.engine.dispose()
    _make_owner_columns_case_insensitive(repo)
    with repo.engine.begin() as conn:
        conn.execute(text("INSERT INTO users (username, password_hash, is_admin) VALUES ('alice', 'x', 0)"))
        conn.execute(text("INSERT INTO device_tokens (token, username, device_name, created_at_ms) "
                          "VALUES ('tok', 'Alice', 'dev', 0)"))
        conn.execute(text("INSERT INTO file_metadata (owner_username, vault_id, path, modified_at_ms, size_bytes, "
                          "content_hash, is_deleted) VALUES ('Alice', 'v', 'a.md', 1, 1, 'h', 0)"))
        conn.execute(text("INSERT INTO vault_change_log (owner_username, vault_id, path, content_hash, size_bytes, "
                          "modified_at_ms, is_deleted, recorded_at_ms) VALUES ('Alice', 'v', 'a.md', 'h', 1, 1, 0, 1)"))
    repo.engine.dispose()
    r2 = SqlAlchemyMetadataRepository(_url(repo))
    assert r2.owner_spelling_changes == {"Alice": "alice"}
    assert r2.get_device_token("tok")["username"] == "alice"
    assert r2.load_one("alice", "v", "a.md") is not None
    with r2.engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM vault_change_log WHERE owner_username = :o"),
                            {"o": "alice".encode()}).scalar() == 1
    assert r2.exact_paths is True


def test_owner_folders_follow_the_spelling_change(tmp_path):
    for top in ("vaults", "history", "publish_meta"):
        (tmp_path / top / "Alice").mkdir(parents=True)
        (tmp_path / top / "Alice" / "marker").write_text(top)
    vault_paths.rename_owner_folders(str(tmp_path), {"Alice": "alice"})
    for top in ("vaults", "history", "publish_meta"):
        assert (tmp_path / top / "alice" / "marker").read_text() == top
        assert not (tmp_path / top / "Alice").exists() or os.path.samefile(tmp_path / top / "Alice", tmp_path / top / "alice")


def test_owner_folders_are_renamed_where_the_disk_tells_the_spellings_apart(tmp_path):
    # Distinct folders (a case-sensitive disk, or any two names): a plain rename.
    (tmp_path / "vaults" / "Old").mkdir(parents=True)
    (tmp_path / "vaults" / "Old" / "m").write_text("x")
    vault_paths.rename_owner_folders(str(tmp_path), {"Old": "new"})
    assert (tmp_path / "vaults" / "new" / "m").read_text() == "x"
    assert not (tmp_path / "vaults" / "Old").exists()


def test_owner_folders_are_left_alone_when_both_spellings_exist(tmp_path, caplog, monkeypatch):
    (tmp_path / "vaults" / "Alice").mkdir(parents=True)
    (tmp_path / "vaults" / "Alice" / "x").write_text("old")
    # On a case-insensitive disk both spellings are one folder; simulate a case-sensitive one.
    monkeypatch.setattr(vault_paths, "_same_folder", lambda a, b: False)
    real_exists = os.path.exists
    monkeypatch.setattr(vault_paths.os.path, "exists",
                        lambda p: True if str(p).endswith(os.sep + "alice") else real_exists(p))
    with caplog.at_level(logging.ERROR):
        vault_paths.rename_owner_folders(str(tmp_path), {"Alice": "alice"})
    assert (tmp_path / "vaults" / "Alice" / "x").read_text() == "old"
    assert any("Alice" in r.getMessage() and "alice" in r.getMessage() for r in caplog.records)


# ─── 3. latin1 key columns ───────────────────────────────────────────────────────────────────

def test_mysql_rebuilds_latin1_key_columns_with_their_text_intact(repo):  # noqa: F811
    _mysql_only(repo)
    base = make_url(_url(repo))
    admin = create_engine(base.set(database="mysql"), isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text("DROP DATABASE IF EXISTS pumice_latin1_probe"))
        c.execute(text("CREATE DATABASE pumice_latin1_probe CHARACTER SET latin1 COLLATE latin1_swedish_ci"))
    url = base.set(database="pumice_latin1_probe").render_as_string(hide_password=False)
    try:
        r1 = SqlAlchemyMetadataRepository(url)
        r1.engine.dispose()
        eng = create_engine(url, isolation_level="AUTOCOMMIT")
        with eng.connect() as conn:
            for table, column, length in KEY_COLUMNS:
                row = conn.execute(text(
                    "SELECT IS_NULLABLE FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"),
                    {"t": table, "c": column}).first()
                if row is None:
                    continue
                null = "NULL" if row[0] == "YES" else "NOT NULL"
                conn.execute(text(f"ALTER TABLE `{table}` MODIFY `{column}` VARCHAR({length}) "
                                  f"CHARACTER SET latin1 COLLATE latin1_swedish_ci {null}"))
            conn.execute(text("INSERT INTO file_metadata (owner_username, vault_id, path, modified_at_ms, size_bytes, "
                              "content_hash, is_deleted) VALUES ('alice', 'v', 'caf\u00e9.md', 1, 1, 'h', 0)"))
        eng.dispose()
        r2 = SqlAlchemyMetadataRepository(url)
        assert r2.exact_paths is True
        assert r2.load_all("alice", "v").keys() == {"caf\u00e9.md"}
        assert r2.load_one("alice", "v", "caf\u00e9.md") is not None
        assert r2.load_one("alice", "v", "cafe.md") is None
        with r2.engine.connect() as conn:
            dtype = conn.execute(text(
                "SELECT DATA_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'file_metadata' AND COLUMN_NAME = 'path'")).scalar()
        assert dtype == "varbinary"
        r2.engine.dispose()
    finally:
        with admin.connect() as c:
            c.execute(text("DROP DATABASE IF EXISTS pumice_latin1_probe"))
        admin.dispose()


# ─── 4. failed check ─────────────────────────────────────────────────────────────────────────

def test_a_failed_mysql_key_column_check_assumes_padding(repo, monkeypatch):  # noqa: F811
    repo._dialect_name = "mysql"

    def boom(*a, **k):
        raise RuntimeError("information_schema denied")

    monkeypatch.setattr(repo, "_upgrade_path_collations", boom)
    repo._run_path_collation_upgrade()
    assert repo.exact_paths is False
    assert repo.pads_trailing_spaces is True and repo.pads_key_spaces is True


# ─── 5. permalink ────────────────────────────────────────────────────────────────────────────

def test_permalink_is_a_varchar_with_a_prefix_index_on_mysql(repo):  # noqa: F811
    from sqlalchemy.dialects import mysql
    from sqlalchemy.schema import CreateIndex, CreateTable
    ddl = str(CreateTable(repo._published_files).compile(dialect=mysql.dialect()))
    line = [ln for ln in ddl.splitlines() if "permalink" in ln][0]
    assert "VARCHAR(500)" in line and "VARBINARY" not in line, line
    ix = [i for i in repo._published_files.indexes if i.name == "idx_published_files_permalink"][0]
    assert "permalink(" in str(CreateIndex(ix).compile(dialect=mysql.dialect()))


def test_a_permalink_lookup_ignores_case_on_mysql_as_before(repo):  # noqa: F811
    _mysql_only(repo)
    repo.add_published_file("alice", "v", "a.md", "h", permalink="my-page", updated_at_ms=1)
    found = repo.get_published_file_by_permalink("alice", "v", "My-Page")
    assert found is not None and found["path"] == "a.md"


def test_a_varbinary_permalink_from_an_earlier_upgrade_goes_back_to_varchar(repo):  # noqa: F811
    _mysql_only(repo)
    repo.add_published_file("alice", "v", "a.md", "h", permalink="caf\u00e9-page", updated_at_ms=1)
    repo.engine.dispose()
    with repo.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text("ALTER TABLE published_files DROP INDEX idx_published_files_permalink, "
                          "MODIFY permalink VARBINARY(1600) NULL, "
                          "ADD INDEX idx_published_files_permalink (owner_username, vault_id, permalink)"))
    repo.engine.dispose()
    r2 = SqlAlchemyMetadataRepository(_url(repo))
    with r2.engine.connect() as conn:
        dtype = conn.execute(text(
            "SELECT DATA_TYPE FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'published_files' AND COLUMN_NAME = 'permalink'")).scalar()
    assert dtype == "varchar"
    found = r2.get_published_file_by_permalink("alice", "v", "CAF\u00c9-PAGE")
    assert found is not None and found["path"] == "a.md"


# ─── 6. web vault path ───────────────────────────────────────────────────────────────────────

def test_the_web_vault_path_refuses_a_trailing_space_where_keys_pad(tmp_path):
    from pumice_server import web

    class Repo:
        pads_key_spaces = True

    with pytest.raises(ValueError):
        web.get_vault_path(str(tmp_path), "alice", "v ", repository=Repo())
    assert web.get_vault_path(str(tmp_path), "alice", "v", repository=Repo()).endswith(os.sep + "v")
