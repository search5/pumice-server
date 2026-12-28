"""TDD for review round 22 (server runs as exactly one process).

1. The legacy owner-scoping migration runs before the key-column conversion, and decodes bytes
   (a VARBINARY column read raw returns bytes) -- rows keep their owner.
2. CUBRID: when the owner/vault key columns compare space-padded, a vault id or username ending in
   a space is refused (two vaults would share rows).
3. SQLite enforces no VARCHAR length: no path length limit there.
4. On POSIX a backslash is an ordinary vault-name character.
5. Upload refusals name the real reason.
6. device_tokens spelled differently from the users row are canonicalized (startup + lookup).
"""

import hashlib
import os

import pytest
from sqlalchemy import text

from pumice_server import vault_paths
from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.vault_paths import is_plain_vault_id, resolve_vault_dir, unstorable_reason
from test_service_conditional_delete import repo, setup_vault  # noqa: F401


def _sqlite_only(r):
    if r.engine.dialect.name != "sqlite":
        pytest.skip("builds a legacy SQLite schema by hand")


# ─── 1. migration order + bytes ──────────────────────────────────────────────────────────────

def test_init_db_migrates_owners_before_converting_key_columns(monkeypatch):
    order = []
    real_migrate = SqlAlchemyMetadataRepository._migrate_to_owner_scoped_schema
    real_upgrade = SqlAlchemyMetadataRepository._run_path_collation_upgrade
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_migrate_to_owner_scoped_schema",
                        lambda self: (order.append("migrate"), real_migrate(self))[1])
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_run_path_collation_upgrade",
                        lambda self: (order.append("convert"), real_upgrade(self))[1])
    SqlAlchemyMetadataRepository("sqlite:///:memory:")
    assert order.index("migrate") < order.index("convert")


def test_the_owner_migration_decodes_bytes_read_back_raw(monkeypatch):
    # A VARBINARY column read with exec_driver_sql gives bytes: the owner map must still match.
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    _sqlite_only(r)
    with r.engine.begin() as conn:
        conn.exec_driver_sql("DROP TABLE file_metadata")
        conn.exec_driver_sql("CREATE TABLE file_metadata (vault_id BLOB, path BLOB, modified_at_ms INTEGER, "
                             "size_bytes INTEGER, content_hash VARCHAR(64), is_deleted BOOLEAN, PRIMARY KEY (vault_id, path))")
        conn.exec_driver_sql("INSERT INTO file_metadata VALUES (?, ?, 1, 1, 'h', 0)", (b"MyVault", b"a.md"))
        conn.exec_driver_sql("CREATE TABLE vault_owner (vault_id BLOB PRIMARY KEY, owner_username BLOB)")
        conn.exec_driver_sql("INSERT INTO vault_owner VALUES (?, ?)", (b"MyVault", b"alice"))
    r._migrate_to_owner_scoped_schema()
    row = r.load_one("alice", "MyVault", "a.md")
    assert row is not None and row["owner_username"] == "alice"


# ─── 2. space-padded key columns ─────────────────────────────────────────────────────────────

def test_the_pads_verdict_covers_owner_and_vault_key_columns():
    states = {("file_metadata", "path"): (True, False), ("file_metadata", "vault_id"): (True, True)}
    exact, pads_paths, pads_keys = SqlAlchemyMetadataRepository._verdict(states)
    assert (exact, pads_paths, pads_keys) == (True, False, True)


def test_a_vault_id_or_owner_ending_in_a_space_is_refused_when_keys_pad(tmp_path):
    root = str(tmp_path)
    assert resolve_vault_dir(root, "alice", "Notes ")  # exact keys: fine
    with pytest.raises(ValueError):
        resolve_vault_dir(root, "alice", "Notes ", refuse_trailing_space=True)
    with pytest.raises(ValueError):
        resolve_vault_dir(root, "alice ", "Notes", refuse_trailing_space=True)


def test_the_service_refuses_such_a_vault_on_a_padding_database(tmp_path, repo):  # noqa: F811
    servicer, note, _ = setup_vault(tmp_path, repo)
    repo.pads_key_spaces = True
    with pytest.raises(ValueError):
        servicer._get_vault_path("alice", "vault1 ")
    assert servicer._get_vault_path("alice", "vault1")


def test_create_user_refuses_a_username_ending_in_a_space_when_keys_pad(repo):  # noqa: F811
    repo.pads_key_spaces = True
    assert repo.create_user("bob ", "x") is False
    assert repo.create_user("bob", "x") is True


# ─── 3. SQLite: no length limit ──────────────────────────────────────────────────────────────

def test_sqlite_has_no_path_length_limit():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    _sqlite_only(r)  # SQLite's own rule (other databases enforce VARCHAR lengths)
    assert (r.max_path_bytes, r.max_path_chars) == (None, None)
    long_path = "\ud55c" * 600 + ".md"
    r.save_one("alice", "v", long_path, {"path": long_path, "modified_at_ms": 1, "size_bytes": 1,
                                        "content_hash": "h", "is_deleted": False})
    assert r.load_one("alice", "v", long_path) is not None


def test_a_600_character_path_uploads_on_sqlite(tmp_path):
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    if r.engine.dialect.name != "sqlite":
        pytest.skip("SQLite's own limit")
    r.create_device_token("tok", "alice", "dev", 0)
    from pumice_server.service import SyncServiceServicer
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=r)
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    rel = "d" * 100 + "/" + "n" * 496 + ".md"
    data = b"x"
    ok, err = servicer.finalize_pushed_file("alice", "vault1", rel, data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
    if not ok and "File name too long" in err:
        pytest.skip("the filesystem's own name limit")
    assert ok, err


# ─── 4. backslash in vault names ─────────────────────────────────────────────────────────────

@pytest.mark.skipif(os.sep != "/", reason="POSIX rule")
def test_a_backslash_is_a_plain_vault_name_character_on_posix():
    assert is_plain_vault_id("Work\\2024") is True
    assert is_plain_vault_id("a/b") is False
    for bad in ("", ".", ".."):
        assert is_plain_vault_id(bad) is False


def test_a_backslash_is_a_separator_where_the_os_says_so(monkeypatch):
    monkeypatch.setattr(vault_paths.os, "sep", "\\")
    monkeypatch.setattr(vault_paths.os, "altsep", "/")
    assert is_plain_vault_id("Work\\2024") is False
    assert is_plain_vault_id("a/b") is False


# ─── 5. refusal reasons ──────────────────────────────────────────────────────────────────────

class _Store:
    def __init__(self, pads=False, max_bytes=None, max_chars=None):
        self.pads_trailing_spaces, self.max_path_bytes, self.max_path_chars = pads, max_bytes, max_chars


def test_unstorable_reason_names_each_cause():
    assert unstorable_reason(_Store(), "a.md") is None
    assert "space" in unstorable_reason(_Store(pads=True), "a.md ")
    assert "bytes" in unstorable_reason(_Store(max_bytes=10), "\ud55c" * 4)
    assert "characters" in unstorable_reason(_Store(max_chars=3), "abcd")


def test_an_upload_refusal_says_why(tmp_path, repo):  # noqa: F811
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"x"
    h = hashlib.sha256(data).hexdigest()
    repo.max_path_bytes = 5
    ok, err = servicer.finalize_pushed_file("alice", "vault1", "\ud55c\ud55c.md", data, 1, 1, h, "d", "u")
    assert not ok and "bytes" in err and "space" not in err
    repo.max_path_bytes = None
    ok, err = servicer.finalize_pushed_file("alice", "vault1", "a//b.md", data, 1, 1, h, "d", "u")
    assert not ok and "normal form" in err


# ─── 6. device_tokens spelling ───────────────────────────────────────────────────────────────

def test_startup_canonicalizes_device_token_usernames(repo):  # noqa: F811
    repo.create_user("alice", "x")
    repo.create_device_token("tok", "Alice", "dev", 0)  # made before canonical-username login
    repo._canonicalize_device_token_usernames()
    # The stored row itself (the lookup fallback would hide a missing startup pass).
    with repo.engine.connect() as conn:
        stored = conn.execute(text("SELECT username FROM device_tokens WHERE token = 'tok'")).scalar()
    assert stored == "alice"


def test_token_lookup_canonicalizes_too(repo):  # noqa: F811
    repo.create_user("alice", "x")
    repo.create_device_token("tok", "ALICE", "dev", 0)
    assert repo.get_device_token("tok")["username"] == "alice"


def test_an_ambiguous_spelling_is_left_alone(repo):  # noqa: F811
    if repo.engine.dialect.name in ("mysql", "mariadb"):
        pytest.skip("a case-insensitive users.username can't hold two spellings of one name")
    # Two users differing only in case (a case-sensitive database): no guessing.
    repo.create_user("alice", "x")
    repo.create_user("Alice", "y")
    repo.create_device_token("tok", "ALICE", "dev", 0)
    repo._canonicalize_device_token_usernames()
    assert repo.get_device_token("tok")["username"] == "ALICE"


def test_init_db_runs_the_token_canonicalization(monkeypatch):
    called = []
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "_canonicalize_device_token_usernames",
                        lambda self: called.append(1))
    SqlAlchemyMetadataRepository("sqlite:///:memory:")
    assert called == [1]
