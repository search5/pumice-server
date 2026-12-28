"""TDD for review round 16 (pumice: conditional deletes) -- the database's own path equality, the
metadata and its journal row in one transaction, the journal baseline sentinel, a push for another
vault, and scan read errors that must not read as deletions."""

import asyncio
import hashlib
import json
import os
import sqlite3
import unicodedata

import pytest
from sqlalchemy import event

from pumice_server import wire_types
from pumice_server.repository import SqlAlchemyMetadataRepository, _SqlAlchemyBatch
from pumice_server.service import SyncServiceServicer
from pumice_server.ws_sync_resource import SyncWsSession


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def _meta(path, h, deleted=False, mtime=1):
    return {"path": path, "modified_at_ms": mtime, "size_bytes": 1, "content_hash": h, "is_deleted": deleted}


def setup_vault(tmp_path, repo, content="server version"):
    repo.create_device_token("tok", "alice", "test-device", 0)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault_path = tmp_path / "vaults" / "alice" / "vault1"
    vault_path.mkdir(parents=True)
    note = vault_path / "note.md"
    note.write_text(content)
    servicer._scan_and_merge(str(vault_path), "alice", "vault1")
    return servicer, note, hashlib.sha256(content.encode()).hexdigest()


# ── 1. the database's own path equality ─────────────────────────────────────────────────────


def _fold(s):
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)).casefold()


def _accentless(a, b):
    fa, fb = _fold(a), _fold(b)
    return (fa > fb) - (fa < fb)


def test_latest_change_ids_keyed_by_the_requested_spelling(repo):
    repo.record_change("alice", "v", "a.md", _meta("a.md", "h"))
    repo.record_change("alice", "v", "b.md", _meta("b.md", "h"))
    repo.record_change("alice", "v", "a.md", _meta("a.md", "h2"))
    assert repo.get_paths_latest_change_ids("alice", "v", ["a.md", "b.md", "c.md"]) == {"a.md": 3, "b.md": 2}


# ── 2. metadata and its journal row commit together ─────────────────────────────────────────


def _failing_journal(monkeypatch):
    def boom(self, *a, **k):
        raise RuntimeError("journal write failed")
    monkeypatch.setattr(_SqlAlchemyBatch, "record_change", boom)
    monkeypatch.setattr(SqlAlchemyMetadataRepository, "record_change", boom)


def test_a_scan_whose_journal_write_fails_saves_no_metadata_either(tmp_path, repo, monkeypatch):
    servicer, note, old_hash = setup_vault(tmp_path, repo)
    note.write_text("edited outside sync")
    os.utime(note, (5000, 5000))
    _failing_journal(monkeypatch)
    with pytest.raises(RuntimeError):
        servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert repo.load_one("alice", "vault1", "note.md")["content_hash"] == old_hash


def test_a_delete_whose_journal_write_fails_saves_no_tombstone_either(tmp_path, repo, monkeypatch):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    old = repo.load_one("alice", "vault1", "note.md")
    _failing_journal(monkeypatch)
    with pytest.raises(RuntimeError):
        servicer._delete_on_server(str(note.parent), "alice", "vault1", "note.md", old, 1, 1, "d", "u", None)
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_a_restore_whose_journal_write_fails_saves_no_metadata_either(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)

    class Ctx:
        def invocation_metadata(self):
            return [("authorization", "Bearer tok")]

        async def abort(self, code, details):
            raise RuntimeError(details)

    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    _failing_journal(monkeypatch)
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="restored.md", history_id=entry["history_id"])
    response = asyncio.run(servicer.RestoreHistoryVersion(request, Ctx()))
    assert response.ok is False
    assert repo.load_one("alice", "vault1", "restored.md") is None


# ── 3. the journal baseline sentinel ────────────────────────────────────────────────────────


def test_the_journal_baseline_is_a_path_no_vault_file_can_have(repo):
    # Not "": CUBRID with Oracle-style empty strings stores '' as NULL (and the column is NOT
    # NULL), and a PAD SPACE collation equals '' to '   '.
    from pumice_server.vault_paths import safe_rel_path
    from pumice_server.repository import MetadataRepository
    assert SqlAlchemyMetadataRepository.JOURNAL_BASELINE_PATH == MetadataRepository.JOURNAL_BASELINE_PATH
    sentinel = SqlAlchemyMetadataRepository.JOURNAL_BASELINE_PATH
    assert sentinel.strip() != "" and safe_rel_path(sentinel) is None
    repo.record_journal_baseline("alice", "v")
    repo.record_change("alice", "v", "   ", _meta("   ", "h"))
    assert [c["path"] for c in repo.get_changes_since("alice", "v", 0)] == ["   "]


# ── 4. a push for another vault than the session's ──────────────────────────────────────────


def test_a_push_for_another_vault_than_the_sessions_is_refused(tmp_path, repo):
    repo.create_device_token("tok", "alice", "test-device", 0)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    sent = []
    session = SyncWsSession(repo, servicer, lambda m: sent.append(m), send_binary=lambda d: None)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"shared"}}')
    assert session.authenticated
    coro = session.handle_text_message(json.dumps({"op": "push_req", "payload": {
        "vaultId": "private", "path": "x.md", "contentHash": "h", "sizeBytes": 1, "modifiedAtMs": 1,
    }}))
    if coro is not None:
        async def bounded():
            try:
                await asyncio.wait_for(coro, 2)  # a server asking for the bytes would wait forever
            except asyncio.TimeoutError:
                pass
        asyncio.run(bounded())
    acks = [m for m in sent if m.get("op") == "push_ack"]
    assert acks and acks[0]["payload"]["ok"] is False
    assert not [m for m in sent if m.get("op") == "push_res"]
    assert not (tmp_path / "vaults" / "alice" / "private").exists()


# ── 5. read errors aren't deletions ─────────────────────────────────────────────────────────


def test_a_file_the_scan_cant_read_keeps_its_metadata(tmp_path, repo, monkeypatch):
    import pumice_server.service as service_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    note.write_text("changed, then unreadable")
    real = service_module.calculate_sha256

    def unreadable(p):
        if str(p).endswith("note.md"):
            raise PermissionError(p)
        return real(p)

    monkeypatch.setattr(service_module, "calculate_sha256", unreadable)
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert merged["note.md"]["is_deleted"] is False
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False
    assert [c["path"] for c in repo.get_changes_since("alice", "vault1", 1)] == []


def test_files_under_a_folder_the_scan_cant_list_keep_their_metadata(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    sub = note.parent / "sub"
    sub.mkdir()
    (sub / "a.md").write_text("a")
    (sub / "deeper").mkdir()
    (sub / "deeper" / "b.md").write_text("b")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    os.chmod(sub, 0)
    try:
        if os.access(sub, os.R_OK):
            pytest.skip("running as a user who can read anything")
        merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    finally:
        os.chmod(sub, 0o755)
    assert merged["sub/a.md"]["is_deleted"] is False
    assert merged["sub/deeper/b.md"]["is_deleted"] is False
    assert repo.load_one("alice", "vault1", "sub/a.md")["is_deleted"] is False
