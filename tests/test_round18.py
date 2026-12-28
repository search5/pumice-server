"""TDD for review round 18 (pumice: conditional deletes).

Only SQLite runs here: MySQL/MariaDB collations are exercised through the probe with a fake
connection and by forcing the path-key function on a SQLite repository; PostgreSQL with a fake
connection.
"""

import asyncio
import hashlib
import json
import os

import pytest

from pumice_server.repository import SqlAlchemyMetadataRepository, make_path_key
from pumice_server.service import SyncServiceServicer
from pumice_server.ws_sync_resource import SyncWsSession


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


TOMB = {"path": "x.md", "modified_at_ms": 5, "size_bytes": 0, "content_hash": "", "is_deleted": True}


# ─── 1+2. the path key follows the column's actual collation ────────────────────────────────


def test_make_path_key_follows_each_flag():
    assert make_path_key(False, False, False) is None  # _bin: exact equality
    ci = make_path_key(True, False, False)
    assert ci("A.md") == ci("a.md") and ci("café.md") != ci("cafe.md") and ci("a.md ") != ci("a.md")
    ai = make_path_key(False, True, False)
    assert ai("café.md") == ai("cafe.md") and ai("A.md") != ai("a.md")
    nfd = "cafe\u0301.md"
    assert ai(nfd) == ai("café.md")
    pad = make_path_key(False, False, True)
    assert pad("a.md ") == pad("a.md") and pad("A.md") != pad("a.md")


class _FakeMySqlConn:
    def __init__(self, collation, flags):
        self.collation = collation
        self.flags = flags
        self.statements = []

    def execute(self, stmt, *args):
        sql = str(stmt)
        self.statements.append(sql)
        outer = self

        class R:
            def scalar(self_inner):
                return outer.collation

            def first(self_inner):
                return outer.flags
        return R()


def test_the_probe_reads_the_columns_collation_and_its_comparisons():
    conn = _FakeMySqlConn("utf8mb4_0900_ai_ci", (1, 1, 0))  # case- and accent-insensitive, NO PAD
    key = SqlAlchemyMetadataRepository._path_key_from_collation(conn)
    assert key("Café.md") == key("cafe.md")
    assert key("a.md ") != key("a.md")
    assert any("COLLATE utf8mb4_0900_ai_ci" in s for s in conn.statements)


def test_a_binary_collation_compares_exactly():
    assert SqlAlchemyMetadataRepository._path_key_from_collation(_FakeMySqlConn("utf8mb4_bin", (0, 0, 0))) is None


def test_an_unexpected_collation_name_is_never_put_into_sql():
    with pytest.raises(ValueError):
        SqlAlchemyMetadataRepository._path_key_from_collation(_FakeMySqlConn("x; DROP TABLE t", (1, 1, 1)))


def test_a_probe_that_fails_falls_back_to_the_dialect_default(repo, caplog):
    class Broken:
        def execute(self, *a):
            raise RuntimeError("no information_schema")

    with caplog.at_level("WARNING"):
        key = repo._probe_path_key(Broken())
    assert key is not None and key("A.md ") == key("a.md")
    assert any("collation" in r.getMessage() for r in caplog.records)


def test_only_mysql_and_mariadb_are_probed(repo):
    probed = []
    repo._probe_path_key = lambda conn: probed.append(1) or make_path_key(True, False, True)
    for name, expect in (("mysql", True), ("mariadb", True), ("sqlite", False), ("postgresql", False), ("cubrid", False)):
        repo._dialect_name = name
        repo._path_key = None
        repo._init_path_key()
        assert (repo.path_key is not None) is expect, name


# ─── scan: one key, one row ───────────────────────────────────────────────────────────────────


def _servicer(tmp_path, repo):
    repo.create_device_token("tok", "alice", "test-device", 0)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    return s, vault


def test_an_outside_case_only_rename_on_disk_stays_one_live_row(tmp_path, repo):
    # On a case/pad-insensitive collation "a.md" and "A.md" are one row: the scan must rename it,
    # not tombstone one spelling and create the other (which then flip back and forth).
    s, vault = _servicer(tmp_path, repo)
    repo._path_key = make_path_key(True, False, True)
    (vault / "a.md").write_text("note")
    s._scan_and_merge(str(vault), "alice", "vault1")
    os.rename(vault / "a.md", vault / "tmp-rename")
    os.rename(vault / "tmp-rename", vault / "A.md")
    rows_after = []
    for _ in range(3):
        s._scan_and_merge(str(vault), "alice", "vault1")
        rows_after.append(len(repo.get_changes_since("alice", "vault1", 0)))
    live = {p: m for p, m in repo.load_all("alice", "vault1").items() if not m["is_deleted"]}
    assert list(live) == ["A.md"]
    assert rows_after[0] == rows_after[1] == rows_after[2]  # no journal rows after the rename itself
    changes = {c["path"]: c["is_deleted"] for c in repo.get_changes_since("alice", "vault1", 0)}
    assert changes == {"a.md": True, "A.md": False}  # case-sensitive devices drop the old spelling


def test_the_rename_keeps_the_notes_history(tmp_path, repo):
    s, vault = _servicer(tmp_path, repo)
    repo._path_key = make_path_key(True, False, True)
    (vault / "a.md").write_text("note")
    s._scan_and_merge(str(vault), "alice", "vault1")
    os.rename(vault / "a.md", vault / "tmp-rename")
    os.rename(vault / "tmp-rename", vault / "A.md")
    s._scan_and_merge(str(vault), "alice", "vault1")
    assert len(repo.get_history("alice", "vault1", "A.md")) == 1
    assert repo.get_history("alice", "vault1", "a.md") == []


def test_an_exact_collation_keeps_two_spellings_as_two_files(tmp_path, repo):
    s, vault = _servicer(tmp_path, repo)
    repo._path_key = None  # _bin
    (vault / "a.md").write_text("one")
    (vault / "a.md ").write_text("two")
    merged = s._scan_and_merge(str(vault), "alice", "vault1")
    assert "a.md" in merged and "a.md " in merged


# ─── 9. latest change ids fold with the same key ──────────────────────────────────────────────


def test_with_a_path_key_unmatched_paths_need_no_per_path_queries(repo):
    repo._path_key = make_path_key(True, False, True)
    repo.record_change("alice", "v", "Note.md", dict(TOMB, path="Note.md"))
    looked_up = []
    real_one = repo._latest_change_id_for
    repo._latest_change_id_for = lambda conn, o, v, p: (looked_up.append(p), real_one(conn, o, v, p))[1]
    real_rows = repo._grouped_latest_rows

    def ci_rows(conn, owner, vault, paths):  # the DB's IN folds case: "note.md" finds "Note.md"
        rows = real_rows(conn, owner, vault, ["Note.md"] if "note.md" in paths else paths)
        return rows

    repo._grouped_latest_rows = ci_rows
    out = repo.get_paths_latest_change_ids("alice", "v", ["note.md"] + [f"none{i}.md" for i in range(20)])
    assert out == {"note.md": out["note.md"]} and out["note.md"] > 0
    assert looked_up == []


def test_a_row_the_key_cant_place_still_falls_back_to_the_database(repo):
    # The DB folded something the key doesn't (its collation is wider): the database decides.
    repo._path_key = make_path_key(True, False, False)
    repo.record_change("alice", "v", "œuvre.md", dict(TOMB, path="œuvre.md"))
    real_rows = repo._grouped_latest_rows
    repo._grouped_latest_rows = lambda conn, o, v, paths: real_rows(conn, o, v, ["œuvre.md"])
    looked_up = []
    repo._latest_change_id_for = lambda conn, o, v, p: (looked_up.append(p), 7)[1]
    out = repo.get_paths_latest_change_ids("alice", "v", ["oeuvre.md"])
    assert looked_up == ["oeuvre.md"] and out == {"oeuvre.md": 7}


# ─── 3. MCP case-only rename on a one-key database ────────────────────────────────────────────


def test_a_case_only_mcp_rename_on_a_one_key_database_journals_the_old_spelling_deleted():
    from test_path_locks import _CaseInsensitiveRepository
    from pumice_server.mcp_tools import rename_note
    repo = _CaseInsensitiveRepository()
    repo.seed_file("alice", "vault1", "Note.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    rename_note(repo, "alice", "vault1", "Note.md", "note.md", move_file=lambda *_: {})
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False
    journaled = [(p, m["is_deleted"]) for (_o, _v, p, m) in repo.record_change_calls]
    assert ("Note.md", True) in journaled and ("note.md", False) in journaled


# ─── 4. MCP writes create a vault's folder ────────────────────────────────────────────────────


def test_mcp_write_into_a_vault_with_no_folder_yet_creates_it(tmp_path):
    from pumice_server.mcp_resource import McpResource
    from test_mcp_tools import FakeRepository
    resource = McpResource(FakeRepository(), str(tmp_path))
    resource._write_vault_file("alice", "fresh", "a.md", b"first note")
    assert (tmp_path / "vaults" / "alice" / "fresh" / "a.md").read_bytes() == b"first note"


def test_mcp_reads_still_require_the_vault_folder(tmp_path):
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tools import ToolError
    from test_mcp_tools import FakeRepository
    resource = McpResource(FakeRepository(), str(tmp_path))
    with pytest.raises(ToolError):
        resource._read_vault_file("alice", "nowhere", "a.md")


# ─── 5. every WS op stays in the session's vault ──────────────────────────────────────────────


class _Sender:
    def __init__(self):
        self.sent = []

    def __call__(self, message):
        self.sent.append(message)


def _session(tmp_path, repo):
    repo.create_device_token("tok", "alice", "dev", 0)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    for v in ("shared", "private"):
        (tmp_path / "vaults" / "alice" / v).mkdir(parents=True)
    (tmp_path / "vaults" / "alice" / "private" / "keep.md").write_text("private note")
    sender = _Sender()
    session = SyncWsSession(repo, servicer, sender, send_binary=lambda b: None)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"shared"}}')
    assert session.authenticated
    return session, sender


def _send(session, op, payload):
    coro = session.handle_text_message(json.dumps({"op": op, "payload": payload}))
    if coro is not None:
        asyncio.run(coro)


@pytest.mark.parametrize("op,payload", [
    ("purge_req", {"vaultId": "private"}),
    ("delta_req", {"vaultId": "private", "localFiles": [{"path": "keep.md", "modifiedAtMs": 10**15, "sizeBytes": 0, "contentHash": "", "isDeleted": True}]}),
    ("restore_req", {"vaultId": "private", "historyId": 1}),
    ("history_req", {"vaultId": "private", "path": "keep.md"}),
    ("size_req", {"vaultId": "private"}),
    ("usernames_req", {"vaultId": "private"}),
    ("download_req", {"vaultId": "private", "paths": ["keep.md"]}),
    ("history_dl_req", {"vaultId": "private", "path": "keep.md", "historyId": 1}),
])
def test_an_op_for_another_vault_than_the_sessions_is_refused(tmp_path, repo, op, payload):
    session, sender = _session(tmp_path, repo)
    _send(session, op, payload)
    assert (tmp_path / "vaults" / "alice" / "private" / "keep.md").exists()
    assert sender.sent and sender.sent[-1]["op"] == "error"
    assert not any(m["op"] in ("purge_res", "delta_res", "restore_res", "history_res", "size_res", "usernames_res", "file_chunk_header")
                   for m in sender.sent)


def test_an_op_without_a_vault_id_means_the_sessions_vault(tmp_path, repo):
    session, sender = _session(tmp_path, repo)
    _send(session, "size_req", {})
    assert sender.sent[-1]["op"] == "size_res"


# ─── 6. vault ids name one folder ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [".", "..", "../alice2/v", "v/.", "v/x", ""])
def test_vault_paths_refuse_anything_but_one_plain_folder(tmp_path, repo, bad):
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    with pytest.raises(ValueError):
        s._get_vault_path("alice", bad)


def test_a_plain_vault_id_resolves_under_the_owner(tmp_path, repo):
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    assert s._get_vault_path("alice", "notes") == os.path.abspath(str(tmp_path / "vaults" / "alice" / "notes"))


# ─── 7. CUBRID's sentinel can't be real data ──────────────────────────────────────────────────


def test_cubrids_sentinel_is_a_control_character(repo):
    sentinel = SqlAlchemyMetadataRepository._empty_sentinel_for("cubrid")
    assert sentinel is not None and len(sentinel) == 1 and ord(sentinel) < 32


def test_a_real_dash_survives_on_cubrid(repo):
    repo._empty_sentinel = SqlAlchemyMetadataRepository._empty_sentinel_for("cubrid")
    repo.add_history(owner_username="alice", vault_id="v", path="a.md", modified_at_ms=1, size_bytes=1,
                     content_hash="h", backup_file_path="", device_name="-", user_name="")
    [h] = repo.get_history("alice", "v", "a.md")
    assert h["device_name"] == "-" and h["user_name"] == "" and h["backup_file_path"] == ""


# ─── 8. PostgreSQL: one instance upgrades the index at a time ─────────────────────────────────


class _FakePg:
    def __init__(self, lock_ok=True, valid=None):
        self.lock_ok = lock_ok
        self.valid = valid
        self.statements = []

    def execute(self, stmt, *args):
        sql = str(stmt)
        self.statements.append(sql)
        outer = self

        class R:
            def first(self_inner):
                if "pg_try_advisory_lock" in sql:
                    return (outer.lock_ok,)
                if "indisvalid" in sql:
                    return None if outer.valid is None else (outer.valid,)
                return None
        return R()


def test_an_index_being_built_by_another_instance_is_left_alone():
    conn = _FakePg(lock_ok=False, valid=False)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    assert not any(s.startswith(("DROP", "CREATE")) for s in conn.statements)


def test_the_upgrade_holds_and_releases_the_advisory_lock():
    conn = _FakePg(lock_ok=True, valid=False)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    kinds = [s.split()[0] for s in conn.statements]
    assert "pg_try_advisory_lock" in conn.statements[0]
    assert kinds.index("DROP") < kinds.index("CREATE")
    assert "pg_advisory_unlock" in conn.statements[-1]


def test_the_path_component_check_stands_on_its_own(tmp_path, repo, monkeypatch):
    # Defense in depth: even if a non-plain id got past the id check, "../alice2/v" (a sibling
    # owner whose name starts with "alice") is not inside alice's folder.
    import pumice_server.service as service_module
    monkeypatch.setattr(service_module, "is_plain_vault_id", lambda v: True)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    for bad in ("../alice2/v", "."):
        with pytest.raises(ValueError):
            s._get_vault_path("alice", bad)


def test_a_recorded_spelling_isnt_tombstoned_while_its_key_is_on_disk(tmp_path, repo):
    # The other spelling already has a row (a tombstone): no rename, but the recorded spelling
    # still isn't tombstoned -- on a one-key database that would be the file's own row.
    s, vault = _servicer(tmp_path, repo)
    repo._path_key = make_path_key(True, False, True)
    repo.save_one("alice", "vault1", "a.md", {"path": "a.md", "modified_at_ms": 1, "size_bytes": 4, "content_hash": "h", "is_deleted": False})
    repo.save_one("alice", "vault1", "A.md", {"path": "A.md", "modified_at_ms": 1, "size_bytes": 0, "content_hash": "", "is_deleted": True})
    (vault / "A.md").write_text("note")
    merged = s._scan_and_merge(str(vault), "alice", "vault1")
    assert merged["A.md"]["is_deleted"] is False
    assert "a.md" not in merged or merged["a.md"]["is_deleted"] is False
