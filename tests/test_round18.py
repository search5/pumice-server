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

from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.service import SyncServiceServicer
from pumice_server.ws_sync_resource import SyncWsSession


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


TOMB = {"path": "x.md", "modified_at_ms": 5, "size_bytes": 0, "content_hash": "", "is_deleted": True}


# ─── scan: exact path keys ────────────────────────────────────────────────────────────────────


def _servicer(tmp_path, repo):
    repo.create_device_token("tok", "alice", "test-device", 0)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    return s, vault


def test_two_spellings_are_two_files(tmp_path, repo):
    s, vault = _servicer(tmp_path, repo)
    if repo.pads_trailing_spaces:
        pytest.skip("this database compares trailing spaces as padding (CUBRID), so 'name' and 'name ' are one file there; the padding case is covered by the tests that set pads_trailing_spaces")
    (vault / "a.md").write_text("one")
    (vault / "a.md ").write_text("two")
    merged = s._scan_and_merge(str(vault), "alice", "vault1")
    assert "a.md" in merged and "a.md " in merged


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


def test_an_invalid_index_is_dropped_then_rebuilt_without_a_cross_instance_lock():
    # One server process: an INVALID index is a build that failed, never one in progress.
    conn = _FakePg(lock_ok=True, valid=False)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    kinds = [s.split()[0] for s in conn.statements]
    assert kinds.index("DROP") < kinds.index("CREATE")
    assert not any("advisory" in x for x in conn.statements)


def test_the_path_component_check_stands_on_its_own(tmp_path, repo, monkeypatch):
    # Defense in depth: even if a non-plain id got past the id check, "../alice2/v" (a sibling
    # owner whose name starts with "alice") is not inside alice's folder.
    import pumice_server.vault_paths as vault_paths_module
    monkeypatch.setattr(vault_paths_module, "is_plain_vault_id", lambda v: True)
    s = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    for bad in ("../alice2/v", "."):
        with pytest.raises(ValueError):
            s._get_vault_path("alice", bad)


