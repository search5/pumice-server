import os
"""TDD for conditional deletes (pumice: "delete only what this device last had").

A client tombstone used to delete the server's live copy unconditionally -- even a version
another device had just written, or a different note another device put at the same path. The
client can't reliably tell those cases apart on its own (it only has its local records), but the
server knows its current version and every change to it. So a tombstone now carries what the
client knows, and the server deletes only when it's provably the version the client had:

* ``base_hash`` on the tombstone: the hash of the server version this device last had (its merge
  base). Equal to the server's current hash -> delete.
* ``synced_change_id`` on the request: the server change id as of this device's last full sync.
  The path's latest change at or below it -> this device had synced the current version ->
  delete (covers files without a recorded base, e.g. synced before bases existed).

Neither holds -> not deleted: the path comes back in need_download (the client restores the
server version) and is listed in conflicts. A tombstone carrying neither field (an older
client) keeps the old unconditional behaviour.
"""

import asyncio
import hashlib
import json

import pytest

from pumice_server import wire_types
from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.service import SyncServiceServicer
from pumice_server.ws_sync_resource import SyncWsSession


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


class FakeContext:
    def invocation_metadata(self):
        return [("authorization", "Bearer tok")]

    async def abort(self, code, details):
        raise RuntimeError(f"aborted: {details}")


def setup_vault(tmp_path, repo, content="server version"):
    repo.create_device_token("tok", "alice", "test-device", 0)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault_path = tmp_path / "vaults" / "alice" / "vault1"
    vault_path.mkdir(parents=True)
    note = vault_path / "note.md"
    note.write_text(content)
    servicer._scan_and_merge(str(vault_path), "alice", "vault1")  # records note.md's change
    return servicer, note, hashlib.sha256(content.encode()).hexdigest()


def tombstone(base_hash="", path="note.md", local_hash=""):
    return wire_types.FileMeta(path=path, modified_at_ms=10**15, size_bytes=0, content_hash="",
                               is_deleted=True, base_hash=base_hash, local_hash=local_hash)


def delta(servicer, files, synced_change_id=None, synced_change_stamp=None):
    request = wire_types.DeltaRequest(vault_id="vault1", local_files=files, synced_change_id=synced_change_id,
                                      synced_change_stamp=synced_change_stamp)
    return asyncio.run(servicer.Delta(request, FakeContext()))


def test_a_tombstone_without_base_or_cursor_still_deletes_unconditionally(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone()])
    assert not note.exists()
    assert response.conflicts == []


def test_a_new_client_with_no_sync_yet_sends_0_and_gets_the_conditional_check(tmp_path, repo):
    # 0 ("never fully synced") is not "field absent": a new install's first delete of a path it
    # never had must not delete another device's note there.
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone()], synced_change_id=0)
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)


def test_deletes_when_base_hash_matches_the_servers_current_version(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone(base_hash=server_hash)])
    assert not note.exists()
    assert response.conflicts == []


def test_keeps_the_file_and_sends_it_back_when_base_hash_differs(tmp_path, repo):
    # Another device changed it (or put its own note there) since this device last had it.
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone(base_hash="an-older-version")])
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)
    [back] = response.need_download
    assert back.path == "note.md" and back.is_deleted is False and back.content_hash == server_hash


def test_deletes_without_a_base_when_this_device_had_synced_past_the_paths_latest_change(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    synced = repo.get_latest_change_id("alice", "vault1")
    response = delta(servicer, [tombstone()], synced_change_id=synced, synced_change_stamp=repo.get_change_stamp("alice", "vault1", synced))
    assert not note.exists()
    assert response.conflicts == []


def test_keeps_the_file_without_a_base_when_it_changed_after_this_devices_last_sync(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    synced = repo.get_latest_change_id("alice", "vault1")
    note.write_text("edited on another device")  # a later change this device never saw
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    response = delta(servicer, [tombstone()], synced_change_id=synced)
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)


def test_base_hash_match_wins_even_if_the_change_is_newer_than_the_cursor(tmp_path, repo):
    # This device's own upload since its last full sync: newer than the cursor, but its base.
    servicer, note, _ = setup_vault(tmp_path, repo)
    synced = repo.get_latest_change_id("alice", "vault1")
    note.write_text("this device's own later upload")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    own_hash = hashlib.sha256(b"this device's own later upload").hexdigest()
    response = delta(servicer, [tombstone(base_hash=own_hash)], synced_change_id=synced)
    assert not note.exists()
    assert response.conflicts == []


def test_the_response_carries_the_servers_change_id_as_of_this_delta(tmp_path, repo):
    servicer, _, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [])
    assert response.latest_change_id == repo.get_latest_change_id("alice", "vault1")
    assert response.latest_change_id > 0


def test_repository_reports_a_paths_latest_change_id(tmp_path, repo):
    setup_vault(tmp_path, repo)
    assert repo.get_paths_latest_change_ids("alice", "vault1", ["note.md"]) == {"note.md": repo.get_latest_change_id("alice", "vault1")}
    assert repo.get_paths_latest_change_ids("alice", "vault1", ["missing.md"]) == {}


# ─── over the WS wire ───────────────────────────────────────────────────────────────────────


class RecordingSender:
    def __init__(self):
        self.sent = []

    def __call__(self, message):
        self.sent.append(message)


def test_ws_delta_req_passes_base_hash_and_synced_change_id_and_returns_conflicts_and_latest_change_id(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    sender = RecordingSender()
    session = SyncWsSession(repo, servicer, sender)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"vault1","deviceName":"PC","userName":"A"}}')
    payload = {
        "vaultId": "vault1",
        "syncedChangeId": 0,
        "localFiles": [{"path": "note.md", "modifiedAtMs": 10**15, "sizeBytes": 0, "contentHash": "",
                        "isDeleted": True, "baseHash": "an-older-version"}],
    }

    asyncio.run(session.handle_text_message('{"op":"delta_req","payload":' + json.dumps(payload) + "}"))

    res = sender.sent[-1]
    assert res["op"] == "delta_res"
    assert note.exists()
    assert "note.md" in [f["path"] for f in res["payload"]["needDownload"]]
    assert res["payload"]["latestChangeId"] == repo.get_latest_change_id("alice", "vault1")


def test_a_tombstone_whose_deleted_version_is_the_servers_is_applied_even_with_a_wrong_base(tmp_path, repo):
    # The version the device deleted is known exactly (local_hash): no merge base needed.
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone(base_hash="another-vaults-base", local_hash=server_hash)], synced_change_id=0)
    assert response.conflicts == []
    assert not note.exists()


def test_a_tombstone_matching_neither_its_base_nor_its_deleted_version_is_refused(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone(base_hash="old", local_hash="also-old")], synced_change_id=0)
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)
    assert note.exists()


def test_a_local_hash_alone_makes_a_tombstone_conditional(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone(local_hash="not-the-current-one")])
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)
    assert note.exists()


def test_ws_delta_req_passes_local_hash(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    sender = RecordingSender()
    session = SyncWsSession(repo, servicer, sender)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"vault1","deviceName":"PC","userName":"A"}}')
    payload = {
        "vaultId": "vault1",
        "syncedChangeId": 0,
        "localFiles": [{"path": "note.md", "modifiedAtMs": 10**15, "sizeBytes": 0, "contentHash": "",
                        "isDeleted": True, "baseHash": "", "localHash": server_hash}],
    }
    asyncio.run(session.handle_text_message('{"op":"delta_req","payload":' + json.dumps(payload) + "}"))
    assert sender.sent[-1]["payload"]["conflicts"] == []
    assert not note.exists()


def test_ws_delta_req_without_synced_change_id_is_a_legacy_request(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    sender = RecordingSender()
    session = SyncWsSession(repo, servicer, sender)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"vault1","deviceName":"PC","userName":"A"}}')
    payload = {"vaultId": "vault1", "localFiles": [{"path": "note.md", "modifiedAtMs": 10**15, "sizeBytes": 0, "contentHash": "", "isDeleted": True}]}

    asyncio.run(session.handle_text_message('{"op":"delta_req","payload":' + json.dumps(payload) + "}"))

    assert not note.exists()


# ─── review follow-ups ──────────────────────────────────────────────────────────────────────


def test_latest_change_id_includes_changes_this_deltas_own_scan_recorded(tmp_path, repo):
    # A server-side edit the scan finds is in this very response: the client gets to see it.
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("added on the server since the last scan")
    response = delta(servicer, [])
    assert response.latest_change_id == repo.get_latest_change_id("alice", "vault1")


def test_latest_change_id_excludes_an_upload_recorded_concurrently_with_the_scan(tmp_path, repo):
    # Another device's upload lands mid-scan: this response may not show it, so it's not covered.
    servicer, note, _ = setup_vault(tmp_path, repo)
    before = repo.get_latest_change_id("alice", "vault1")
    real_scan = servicer._scan_and_merge

    def scan_with_concurrent_upload(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        repo.record_change("alice", "vault1", "other.md", {"path": "other.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "x", "is_deleted": False})
        return result

    servicer._scan_and_merge = scan_with_concurrent_upload
    response = delta(servicer, [])
    assert response.latest_change_id == before


def test_a_version_written_after_the_check_is_not_deleted(tmp_path, repo):
    # Another device uploads between this Delta's scan/check and the delete itself.
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    real_scan = servicer._scan_with_cursor

    def scan_then_upload(*args):
        result = real_scan(*args)
        note.write_text("uploaded by another device just now")
        return result

    servicer._scan_with_cursor = scan_then_upload
    response = delta(servicer, [tombstone(base_hash=server_hash)])
    assert note.read_text() == "uploaded by another device just now"
    assert response.conflicts == ["note.md"]


def test_a_cursor_beyond_the_servers_latest_change_is_not_trusted(tmp_path, repo):
    # e.g. the server DB was restored from an older backup.
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone()], synced_change_id=repo.get_latest_change_id("alice", "vault1") + 100)
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)


def test_repository_reports_latest_change_ids_for_many_paths_in_one_query(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "b.md").write_text("b")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    ids = repo.get_paths_latest_change_ids("alice", "vault1", ["note.md", "b.md", "missing.md"])
    assert set(ids) == {"note.md", "b.md"}
    assert ids["b.md"] > ids["note.md"]


def test_delta_looks_up_all_tombstoned_paths_at_once(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "b.md").write_text("b")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    calls = []
    real = repo.get_paths_latest_change_ids
    repo.get_paths_latest_change_ids = lambda *a: calls.append(a) or real(*a)
    two = [tombstone(), wire_types.FileMeta(path="b.md", modified_at_ms=10**15, size_bytes=0, content_hash="", is_deleted=True)]
    cursor = repo.get_latest_change_id("alice", "vault1")
    delta(servicer, two, synced_change_id=cursor, synced_change_stamp=repo.get_change_stamp("alice", "vault1", cursor))
    assert len(calls) == 1


def test_init_db_adds_the_path_index_to_an_existing_change_log(tmp_path):
    from sqlalchemy import inspect, text
    url = f"sqlite:///{tmp_path / 'm.db'}"
    r = SqlAlchemyMetadataRepository(url)
    r.init_db()
    with r.engine.begin() as conn:
        if r.engine.dialect.name in ("mysql", "mariadb"):
            conn.execute(text("DROP INDEX idx_change_log_owner_vault_path ON vault_change_log"))
        else:
            conn.execute(text("DROP INDEX IF EXISTS idx_change_log_owner_vault_path"))
    r2 = SqlAlchemyMetadataRepository(url)
    r2.init_db()
    names = {i["name"] for i in inspect(r2.engine).get_indexes("vault_change_log")}
    assert "idx_change_log_owner_vault_path" in names


@pytest.mark.parametrize("bad", ["abc", True, -5, 1.5])
def test_ws_an_invalid_synced_change_id_is_treated_as_never_synced_not_as_absent(tmp_path, repo, bad):
    servicer, note, _ = setup_vault(tmp_path, repo)
    sender = RecordingSender()
    session = SyncWsSession(repo, servicer, sender)
    session.handle_text_message('{"op":"init","payload":{"token":"tok","vaultId":"vault1","deviceName":"PC","userName":"A"}}')
    payload = {"vaultId": "vault1", "syncedChangeId": bad,
               "localFiles": [{"path": "note.md", "modifiedAtMs": 10**15, "sizeBytes": 0, "contentHash": "", "isDeleted": True}]}

    asyncio.run(session.handle_text_message('{"op":"delta_req","payload":' + json.dumps(payload) + "}"))

    assert sender.sent[-1]["op"] == "delta_res"
    assert note.exists()  # conditional (cursor 0), not the legacy unconditional delete


def test_a_path_with_no_recorded_change_is_not_deletable_on_a_cursor_of_0(tmp_path, repo):
    # e.g. a file that predates the change journal: a never-synced device knows nothing about it.
    from sqlalchemy import text
    servicer, note, _ = setup_vault(tmp_path, repo)
    with repo.engine.begin() as conn:
        conn.execute(text("DELETE FROM vault_change_log WHERE path = 'note.md'"))
    response = delta(servicer, [tombstone()], synced_change_id=0)
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)


def test_a_path_with_no_recorded_change_is_deletable_by_a_device_that_synced_since(tmp_path, repo):
    from sqlalchemy import text
    servicer, note, _ = setup_vault(tmp_path, repo)
    with repo.engine.begin() as conn:
        conn.execute(text("DELETE FROM vault_change_log WHERE path = 'note.md'"))
    (note.parent / "b.md").write_text("b")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    cursor = repo.get_latest_change_id("alice", "vault1")
    response = delta(servicer, [tombstone()], synced_change_id=cursor, synced_change_stamp=repo.get_change_stamp("alice", "vault1", cursor))
    assert not note.exists()
    assert response.conflicts == []


def test_the_response_carries_the_stamp_of_its_change_id(tmp_path, repo):
    servicer, _, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [])
    assert response.latest_change_stamp == repo.get_change_stamp("alice", "vault1", response.latest_change_id)
    assert response.latest_change_stamp


def test_a_cursor_whose_stamp_doesnt_match_isnt_trusted(tmp_path, repo):
    # The DB was restored and the id reissued (or this is another server): same number, other row.
    servicer, note, _ = setup_vault(tmp_path, repo)
    cursor = repo.get_latest_change_id("alice", "vault1")
    response = delta(servicer, [tombstone()], synced_change_id=cursor, synced_change_stamp=12345)
    assert note.exists()
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)


def test_a_nonzero_cursor_without_a_stamp_isnt_trusted(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [tombstone()], synced_change_id=repo.get_latest_change_id("alice", "vault1"))
    assert note.exists()


def _blocks_while_path_lock_held(servicer, fn):
    import threading
    from pumice_server import path_locks
    done = threading.Event()
    with path_locks.path_lock("alice", "vault1", "note.md"):
        t = threading.Thread(target=lambda: (fn(), done.set()))
        t.start()
        blocked = not done.wait(0.3)
    t.join(5)
    return blocked and done.is_set()


def test_an_ordinary_upload_takes_the_paths_lock(tmp_path, repo):
    servicer, _, _ = setup_vault(tmp_path, repo)
    data = b"pushed"
    fn = lambda: servicer.finalize_pushed_file("alice", "vault1", "note.md", data, len(data), 1, "", "PC", "A")
    assert _blocks_while_path_lock_held(servicer, fn)


def test_a_conditional_delete_takes_the_paths_lock(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    vault_path = str(note.parent)
    meta = repo.load_one("alice", "vault1", "note.md")
    fn = lambda: servicer._delete_on_server(vault_path, "alice", "vault1", "note.md", meta, 1, 1, "PC", "A", server_hash)
    assert _blocks_while_path_lock_held(servicer, fn)


def test_an_unreadable_file_at_recheck_is_logged(tmp_path, repo, caplog, monkeypatch):
    import pumice_server.service as service_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)

    def unreadable(_path):
        raise OSError("locked by another process")

    real_delete = servicer._delete_on_server_locked

    def delete_with_an_unreadable_changed_file(*a, **k):
        # Touched since its record (so it has to be re-read), and that read fails.
        os.utime(note, (12345, 12345))
        monkeypatch.setattr(service_module, "calculate_sha256", unreadable)
        return real_delete(*a, **k)

    servicer._delete_on_server_locked = delete_with_an_unreadable_changed_file
    with caplog.at_level("WARNING"):
        delta(servicer, [tombstone(base_hash=server_hash)])
    assert note.exists()
    assert any("note.md" in r.getMessage() for r in caplog.records)


def test_a_deduped_upload_takes_the_paths_lock(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    (note.parent / "src.md").write_text("server version")
    source = {"path": "src.md", "size_bytes": len("server version"), "content_hash": server_hash}
    fn = lambda: servicer.finalize_deduped_file("alice", "vault1", "note.md", source, 1, "PC", "A")
    assert _blocks_while_path_lock_held(servicer, fn)


def test_another_vaults_write_during_the_scan_doesnt_hold_the_cursor_back(tmp_path, repo):
    # Change ids are global; only this vault's rows matter.
    servicer, note, _ = setup_vault(tmp_path, repo)
    real_scan = servicer._scan_and_merge

    def scan_while_another_vault_writes(*args, **kwargs):
        repo.record_change("bob", "other-vault", "x.md", {"path": "x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "x", "is_deleted": False})
        return real_scan(*args, **kwargs)

    (note.parent / "new.md").write_text("server-side edit")
    servicer._scan_and_merge = scan_while_another_vault_writes
    response = delta(servicer, [])
    assert response.latest_change_id == repo.get_latest_change_id("alice", "vault1")


def test_a_failed_disk_remove_records_no_tombstone_and_reports_a_conflict(tmp_path, repo, monkeypatch):
    import os as os_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    real_remove = os_module.remove

    def failing_remove(p):
        if str(p).endswith("note.md"):
            raise PermissionError("file locked")
        return real_remove(p)

    monkeypatch.setattr("pumice_server.service.os.remove", failing_remove)
    response = delta(servicer, [tombstone(base_hash=server_hash)])
    assert note.exists()
    assert response.conflicts == ["note.md"]
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_a_refused_recheck_sends_back_the_current_version_not_the_scanned_one(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    real_scan = servicer._scan_with_cursor

    def scan_then_upload(*args, **kwargs):
        result = real_scan(*args, **kwargs)
        note.write_text("V3")
        return result

    servicer._scan_with_cursor = scan_then_upload
    response = delta(servicer, [tombstone(base_hash=server_hash)])
    [back] = response.need_download
    assert back.content_hash == hashlib.sha256(b"V3").hexdigest()


def test_history_restore_takes_the_paths_lock(tmp_path, repo):
    import threading
    from pumice_server import path_locks
    servicer, note, _ = setup_vault(tmp_path, repo)
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="note.md", history_id=entry["history_id"])
    done = threading.Event()
    with path_locks.path_lock("alice", "vault1", "note.md"):
        t = threading.Thread(target=lambda: (asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext())), done.set()))
        t.start()
        blocked = not done.wait(0.3)
    t.join(5)
    assert blocked and done.is_set()


def test_a_refused_delete_leaves_the_history_untouched(tmp_path, repo, monkeypatch):
    import os as os_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    before = len(repo.get_history("alice", "vault1", "note.md"))
    real_remove = os_module.remove
    monkeypatch.setattr("pumice_server.service.os.remove", lambda p: (_ for _ in ()).throw(PermissionError("locked")) if str(p).endswith("note.md") else real_remove(p))
    delta(servicer, [tombstone(base_hash=server_hash)])
    assert len(repo.get_history("alice", "vault1", "note.md")) == before


def test_a_file_gone_right_after_the_recheck_doesnt_fail_the_delta(tmp_path, repo, monkeypatch):
    import pumice_server.service as service_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    real_delete, real_stat = servicer._delete_on_server, service_module.os.stat
    real_exists = service_module.os.path.exists

    seen = {"n": 0}

    def stat(p, *a, **k):
        if str(p).endswith("note.md"):
            seen["n"] += 1
            if seen["n"] > 1:  # there when the delete starts, gone right after the re-check
                raise FileNotFoundError(p)
        return real_stat(p, *a, **k)

    def delete_while_the_file_vanishes(*args, **kwargs):
        # Only during the delete: the scan before it sees the file as usual.
        monkeypatch.setattr(service_module, "calculate_sha256", lambda p: "something-else")
        monkeypatch.setattr(service_module.os, "stat", stat)
        monkeypatch.setattr(service_module.os.path, "exists", lambda p: True if str(p).endswith("note.md") else real_exists(p))
        return real_delete(*args, **kwargs)

    servicer._delete_on_server = delete_while_the_file_vanishes
    # Allowed by its base hash; then the re-check finds another version and the file vanishes.
    response = delta(servicer, [tombstone(base_hash=server_hash)])
    assert response.conflicts == ["note.md"]


def _held_elsewhere(owner="alice", vault="vault1"):
    import threading
    from pumice_server import path_locks
    got = threading.Event()

    def probe():
        with path_locks.path_lock(owner, vault, "note.md"):
            got.set()

    threading.Thread(target=probe, daemon=True).start()
    return not got.wait(0.2)


def test_the_scan_saves_under_the_vaults_write_lock_rereading_the_metadata_there(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    seen = []
    from pumice_server.repository import _SqlAlchemyBatch
    real_load_all, real_save_all = repo.load_all, _SqlAlchemyBatch.save_all
    repo.load_all = lambda *a: (seen.append(("load", _held_elsewhere())), real_load_all(*a))[1]

    def save_all(self, *a):
        seen.append(("save", _held_elsewhere()))
        return real_save_all(self, *a)

    monkeypatch.setattr(_SqlAlchemyBatch, "save_all", save_all)
    note.write_text("changed, so the scan has a row to save")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert seen[-2:] == [("load", True), ("save", True)]


def test_the_scan_walks_and_hashes_without_the_lock(tmp_path, repo, monkeypatch):
    # A whole-vault walk under the lock would hold up every upload of the vault (and park a
    # worker thread for each) until it's done.
    import pumice_server.service as service_module
    servicer, note, _ = setup_vault(tmp_path, repo)
    note.write_text("changed on disk, so it's re-hashed")
    held = []
    real_hash = service_module.calculate_sha256
    monkeypatch.setattr(service_module, "calculate_sha256", lambda p: (held.append(_held_elsewhere()), real_hash(p))[1])
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert held and not any(held)


def test_a_write_between_the_scans_walk_and_its_save_wins(tmp_path, repo):
    # The delete (or upload) landed after the walk read the file: its metadata is what's saved,
    # not the walk's stale view of the path.
    servicer, note, _ = setup_vault(tmp_path, repo)
    tomb = {"path": "note.md", "modified_at_ms": 10**15, "size_bytes": 0, "content_hash": "", "is_deleted": True}
    real_load_all = repo.load_all
    calls = {"n": 0}

    def load_all(*args):
        calls["n"] += 1
        if calls["n"] == 2:  # the re-read under the lock: the delete has landed meanwhile
            repo.save_one("alice", "vault1", "note.md", tomb)
        return real_load_all(*args)

    repo.load_all = load_all
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is True


def test_no_first_scan_history_for_a_file_a_writer_recorded_between_the_walk_and_the_save(tmp_path, repo):
    # Two Deltas (or a Delta and an upload) on a new file would otherwise each add a
    # "first scan" version of it.
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("fresh")
    real_load_all = repo.load_all
    calls = {"n": 0}

    def load_all(*args):
        calls["n"] += 1
        if calls["n"] == 2:  # the re-read under the lock: an upload recorded new.md meanwhile
            repo.save_one("alice", "vault1", "new.md", {"path": "new.md", "modified_at_ms": 5, "size_bytes": 5, "content_hash": "up", "is_deleted": False})
        return real_load_all(*args)

    repo.load_all = load_all
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert [h for h in repo.get_history("alice", "vault1", "new.md") if h["device_name"] == "Server Scan"] == []


def test_first_scan_history_is_still_recorded_for_a_new_file(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("fresh")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert len([h for h in repo.get_history("alice", "vault1", "new.md") if h["device_name"] == "Server Scan"]) == 1


def test_purge_takes_the_vaults_lock(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    seen = []
    real_purge = repo.purge_vault
    repo.purge_vault = lambda *a: (seen.append(_held_elsewhere()), real_purge(*a))[1]
    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), FakeContext()))
    assert response.ok is True
    assert seen == [True]


def test_the_scan_journals_its_changes_in_one_batch(tmp_path, repo):
    # One commit for all of them, not one per changed file while every writer waits.
    servicer, note, _ = setup_vault(tmp_path, repo)
    for i in range(3):
        (note.parent / f"n{i}.md").write_text(str(i))
    direct = []
    real = repo.record_change
    repo.record_change = lambda *a: (direct.append(a[2]), real(*a))[1]
    before = repo.get_latest_change_id("alice", "vault1")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert direct == []
    assert repo.count_changes_in_range("alice", "vault1", before, repo.get_latest_change_id("alice", "vault1")) == 3


def test_a_refused_tombstone_sends_back_the_version_there_now_not_the_scans(tmp_path, repo):
    # An upload can land between the scan and the decision.
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    real = servicer._scan_with_cursor
    newer = {"path": "note.md", "modified_at_ms": 7777, "size_bytes": 3, "content_hash": "uploaded-meanwhile", "is_deleted": False}

    def scan_then_an_upload_lands(*a, **k):
        result = real(*a, **k)
        repo.save_one("alice", "vault1", "note.md", newer)
        return result

    servicer._scan_with_cursor = scan_then_an_upload_lands
    response = delta(servicer, [tombstone(base_hash="something-old")])
    assert "note.md" in [f.path for f in response.need_download]  # refused (no history hash sent: silently)
    [back] = [f for f in response.need_download if f.path == "note.md"]
    assert back.content_hash == "uploaded-meanwhile"


def test_a_purge_between_the_walk_and_the_save_leaves_no_rows_for_the_files_it_removed(tmp_path, repo):
    import shutil
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("walked, then purged")
    real_load_all = repo.load_all
    calls = {"n": 0}

    def load_all(*args):
        calls["n"] += 1
        if calls["n"] == 2:  # the purge ran to completion after the walk (as PurgeVault does it)
            servicer._purge_generation[("alice", "vault1")] = servicer._purge_generation.get(("alice", "vault1"), 0) + 1
            repo.purge_vault("alice", "vault1")
            shutil.rmtree(note.parent)
        return real_load_all(*args)

    repo.load_all = load_all
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert repo.load_one("alice", "vault1", "new.md") is None
    assert repo.get_history("alice", "vault1", "new.md") == []


def test_an_uploads_temporary_file_is_written_in_the_shared_temp_dir_outside_every_vault(tmp_path, repo, monkeypatch):
    # data_dir/vaults/.pumice-tmp: on the vaults' filesystem, and in no vault's tree -- so no user
    # folder can ever be mistaken for it (or it for one).
    import builtins
    import hashlib
    servicer, note, _ = setup_vault(tmp_path, repo)
    opened = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    data = b"pushed"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "p.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok
    assert any(p.startswith(str(tmp_path / "vaults" / ".pumice-tmp") + "/") for p in opened)
    assert not (note.parent / ".pumice-tmp").exists()  # nothing made inside the vault


def test_an_upload_that_fails_to_land_leaves_the_old_file_in_place(tmp_path, repo, monkeypatch):
    # Replaced in one step: never removed first.
    import hashlib
    import pumice_server.service as service_module
    servicer, note, _ = setup_vault(tmp_path, repo)
    before = note.read_bytes()
    monkeypatch.setattr(service_module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("no space")))
    data = b"new content"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "note.md", data, len(data), 5000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is False
    assert note.read_bytes() == before


def test_a_push_path_that_escapes_the_vault_is_refused(tmp_path, repo):
    import hashlib
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"x"
    for bad in ("../../bob/vault1/note.md", "/etc/passwd", "a/../../x.md", ".", ""):
        ok, err = servicer.finalize_pushed_file("alice", "vault1", bad, data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
        assert ok is False, bad
    assert not (tmp_path / "vaults" / "bob").exists()


def test_a_dedup_into_an_escaping_path_is_refused(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    meta = repo.load_one("alice", "vault1", "note.md")
    assert servicer.finalize_deduped_file("alice", "vault1", "../../bob/vault1/x.md", meta, 1, "d", "u") is False
    assert not (tmp_path / "vaults" / "bob").exists()


def test_a_restore_onto_the_vault_root_itself_is_refused(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    for bad in ("notes/..", "./"):
        request = wire_types.RestoreHistoryRequest(vault_id="vault1", path=bad, history_id=entry["history_id"])
        response = asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext()))
        assert response.ok is False, bad
        assert "Invalid target path" in response.error, bad  # refused up front, not a failed copy onto a directory
        assert repo.load_one("alice", "vault1", ".") is None


def test_a_refused_tombstone_whose_path_was_deleted_meanwhile_isnt_a_conflict(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    real = servicer._scan_with_cursor
    gone = {"path": "note.md", "modified_at_ms": 9999, "size_bytes": 0, "content_hash": "", "is_deleted": True}

    def scan_then_another_device_deletes(*a, **k):
        result = real(*a, **k)
        repo.save_one("alice", "vault1", "note.md", gone)
        return result

    servicer._scan_with_cursor = scan_then_another_device_deletes
    response = delta(servicer, [tombstone(base_hash="something-old")])
    assert response.conflicts == []
    assert [(f.path, f.is_deleted) for f in response.need_download if f.path == "note.md"] == [("note.md", True)]


def test_a_conditional_delete_doesnt_rehash_a_file_whose_size_and_mtime_match_its_record(tmp_path, repo, monkeypatch):
    # The re-check runs under the path lock; a big file would hold up the vault meanwhile.
    import pumice_server.service as service_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    hashed = []
    real_hash = service_module.calculate_sha256
    servicer._scan_with_cursor  # (scan below still hashes as usual)
    real_delete = servicer._delete_on_server_locked

    def delete_watching(*a, **k):
        monkeypatch.setattr(service_module, "calculate_sha256", lambda p: (hashed.append(p), real_hash(p))[1])
        return real_delete(*a, **k)

    servicer._delete_on_server_locked = delete_watching
    delta(servicer, [tombstone(base_hash=server_hash)])
    assert not note.exists()
    assert not [p for p in hashed if str(p).endswith("note.md")]


def test_a_filtered_first_scan_entry_leaves_no_orphan_backup(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("walked, then deleted")
    history_dir = tmp_path / "history" / "alice" / "vault1"
    before = set(history_dir.glob("*.bak")) if history_dir.exists() else set()
    walk = servicer._scan_walk(str(note.parent), "alice", "vault1")
    (note.parent / "new.md").unlink()  # gone before the save
    servicer._scan_save(str(note.parent), "alice", "vault1", walk)
    after = set(history_dir.glob("*.bak")) if history_dir.exists() else set()
    assert after == before
    assert repo.load_one("alice", "vault1", "new.md") is None


def test_the_scan_records_a_file_named_like_a_temp_file(tmp_path, repo):
    # Upload temp files no longer live in the vault, so nothing is filtered by name.
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "backup.tmp-deadbeef").write_text("a real file")
    assert "backup.tmp-deadbeef" in servicer._scan_and_merge(str(note.parent), "alice", "vault1")


def test_history_restore_stores_the_normalized_path(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="./sub//restored.md", history_id=entry["history_id"])
    response = asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext()))
    assert response.ok is True
    assert repo.load_one("alice", "vault1", "sub/restored.md") is not None
    assert repo.load_one("alice", "vault1", "./sub//restored.md") is None


def test_a_restores_temp_file_is_fresh_so_the_temp_sweep_cant_take_it(tmp_path, repo, monkeypatch):
    import time as time_module
    import pumice_server.service as service_module
    servicer, note, _ = setup_vault(tmp_path, repo)
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    os.utime(entry["backup_file_path"], (1000, 1000))  # an old backup
    ages = []
    real_replace = service_module.os.replace

    def replace(src, dst):
        if ".pumice-tmp" in str(src):
            ages.append(time_module.time() - os.stat(src).st_mtime)
        return real_replace(src, dst)

    monkeypatch.setattr(service_module.os, "replace", replace)
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="", history_id=entry["history_id"])
    assert asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext())).ok is True
    assert ages and ages[0] < 60


def test_refused_tombstones_current_versions_are_read_in_one_go(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    for i in range(3):
        (note.parent / f"n{i}.md").write_text(str(i))
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    calls = []
    real = servicer._current_metas
    servicer._current_metas = lambda *a: (calls.append(a[2]), real(*a))[1]
    for i in range(3):
        (note.parent / f"n{i}.md").write_text(f"changed {i}")  # changed since the device had it
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    olds = {f"n{i}.md": hashlib.sha256(str(i).encode()).hexdigest() for i in range(3)}
    response = delta(servicer, [tombstone(path=p, base_hash=h) for p, h in olds.items()])
    assert sorted(response.conflicts) == ["n0.md", "n1.md", "n2.md"]
    assert len(calls) == 1 and sorted(calls[0]) == ["n0.md", "n1.md", "n2.md"]


def test_a_vault_without_any_journal_row_gets_a_baseline_so_the_cursor_can_be_expressed(tmp_path, repo):
    # A vault from before the journal: its files have no change rows. Without a row to point at,
    # a device that fully synced couldn't say so, and every delete it can't hash would be refused.
    repo.create_device_token("tok", "alice", "test-device", 0)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    note = vault / "old.md"
    note.write_text("from before the journal")
    st = note.stat()
    h = hashlib.sha256(note.read_bytes()).hexdigest()
    repo.save_one("alice", "vault1", "old.md", {"path": "old.md", "modified_at_ms": int(st.st_mtime * 1000), "size_bytes": st.st_size, "content_hash": h, "is_deleted": False})
    assert repo.get_latest_change_id("alice", "vault1") == 0

    first = delta(servicer, [], synced_change_id=0)
    assert first.latest_change_id > 0
    assert repo.get_changes_since("alice", "vault1", 0) == []  # the baseline isn't a change anyone applies

    second = delta(servicer, [tombstone(path="old.md")], synced_change_id=first.latest_change_id,
                   synced_change_stamp=first.latest_change_stamp)
    assert second.conflicts == []
    assert not note.exists()


def test_a_temp_file_goes_next_to_its_destination_when_that_is_another_device(tmp_path, repo, monkeypatch):
    import builtins
    import pumice_server.vault_paths as vault_paths
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "mnt").mkdir()
    monkeypatch.setattr(vault_paths, "_same_device", lambda a, b: False)
    opened = []
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: (opened.append(str(p)), real_open(p, *a, **k))[1])
    data = b"pushed"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "mnt/p.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok
    assert any(p.startswith(str(note.parent / "mnt" / ".pumice-tmp-")) for p in opened)
    assert sorted(os.listdir(note.parent / "mnt")) == ["p.md"]  # the fallback dir is gone again


def test_a_dedup_source_gone_right_after_the_check_falls_back_to_the_bytes(tmp_path, repo, monkeypatch):
    import pumice_server.service as service_module
    servicer, note, _ = setup_vault(tmp_path, repo)
    meta = repo.load_one("alice", "vault1", "note.md")
    real_exists = service_module.os.path.exists

    def vanished_after_check(p):
        result = real_exists(p)
        if str(p).endswith("note.md") and result:
            note.unlink()
        return result

    monkeypatch.setattr(service_module.os.path, "exists", vanished_after_check)
    assert servicer.finalize_deduped_file("alice", "vault1", "copy.md", meta, 1, "d", "u") is False


def _server_temp_dir(dir_path):
    # A temp dir as the server makes one on another device (inside the destination, marked).
    os.makedirs(dir_path, exist_ok=True)
    (dir_path / ".pumice-owned").write_text("")
    return dir_path


def test_paths_into_a_server_temp_dir_are_refused(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    _server_temp_dir(note.parent / ".pumice-tmp-abc")
    data = b"x"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", ".pumice-tmp-abc/note.md", data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is False
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path=".pumice-tmp-abc/r.md", history_id=entry["history_id"])
    assert asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext())).ok is False


def test_a_users_own_folder_with_that_name_is_synced_like_any_other(tmp_path, repo):
    # Only a temp dir the server made (its marker) is reserved -- never the user's folder.
    servicer, note, _ = setup_vault(tmp_path, repo)
    mine = note.parent / "notes" / ".pumice-tmp"
    mine.mkdir(parents=True)
    draft = mine / "draft.md"
    draft.write_text("mine")
    os.utime(draft, (1000, 1000))
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert "notes/.pumice-tmp/draft.md" in merged
    assert draft.exists()
    data = b"edit"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "notes/.pumice-tmp/draft.md", data, len(data), 5000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is True


def test_the_scan_skips_and_sweeps_server_temp_dirs_at_any_depth(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    nested = _server_temp_dir(note.parent / "attachments" / ".pumice-tmp-abc")
    old = nested / "upload-old"
    old.write_text("left by a crash")
    os.utime(old, (1000, 1000))
    fresh = nested / "upload-fresh"
    fresh.write_text("being written")
    os.utime(nested / ".pumice-owned", (1000, 1000))  # the marker is old too -- and must stay
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert not any(".pumice-tmp" in p for p in merged)
    assert not old.exists() and fresh.exists()
    assert (nested / ".pumice-owned").exists()


def test_an_upload_into_a_new_folder_leaves_no_temp_dir_behind_there(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"pushed"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "NewFolder/a.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok
    assert sorted(os.listdir(note.parent / "NewFolder")) == ["a.md"]


def test_a_push_path_that_isnt_in_normal_form_is_refused_not_rewritten(tmp_path, repo):
    # Stored under another key than the client's, it would upload and download forever.
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"x"
    for odd in ("dir//a.md", "./a.md", "dir/./a.md"):
        ok, err = servicer.finalize_pushed_file("alice", "vault1", odd, data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
        assert ok is False, odd
    meta = repo.load_one("alice", "vault1", "note.md")
    assert servicer.finalize_deduped_file("alice", "vault1", "dir//copy.md", meta, 1, "d", "u") is False


def test_locked_work_for_one_vault_takes_at_most_a_few_threads_and_never_holds_up_another(tmp_path):
    import threading
    from pumice_server import vault_slots
    release = threading.Event()
    running = []
    peak = []

    def busy():
        running.append(1)
        peak.append(len(running))
        release.wait(5)
        running.pop()

    def other():
        return "done"

    async def scenario():
        jobs = [asyncio.ensure_future(vault_slots.run_for_vault("alice", "busy", busy)) for _ in range(6)]
        await asyncio.sleep(0.2)
        result = await asyncio.wait_for(vault_slots.run_for_vault("bob", "calm", other), 2)
        release.set()
        await asyncio.gather(*jobs)
        return result

    assert asyncio.run(scenario()) == "done"
    assert max(peak) <= vault_slots.SLOTS_PER_VAULT


def test_deltas_locked_work_goes_through_the_vault_slots(tmp_path, repo, monkeypatch):
    from pumice_server import vault_slots
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    used = []
    real = vault_slots.run_for_vault

    async def counting(owner, vault, fn, *a, **k):
        used.append(getattr(fn, "__name__", str(fn)))
        return await real(owner, vault, fn, *a, **k)

    monkeypatch.setattr(vault_slots, "run_for_vault", counting)
    delta(servicer, [tombstone(base_hash=server_hash)])
    assert "save_with_cursor" in used and "_delete_on_server" in used


def test_a_file_named_like_the_temp_marker_is_never_written(tmp_path, repo):
    # It would turn its folder into a "server temp dir": hidden from sync, then swept.
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"x"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "Projects/.pumice-owned", data, 1, 1, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok is False
    assert not (note.parent / "Projects" / ".pumice-owned").exists()


def test_a_users_folder_that_already_has_the_temp_name_is_never_taken_over(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    mine = note.parent / ".pumice-tmp"
    mine.mkdir()
    (mine / "draft.md").write_text("mine")
    data = b"pushed"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", "p.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok
    assert not (mine / ".pumice-owned").exists()
    assert ".pumice-tmp/draft.md" in servicer._scan_and_merge(str(note.parent), "alice", "vault1")


def test_deltas_walk_doesnt_take_a_vault_slot__only_its_locked_save_does(tmp_path, repo, monkeypatch):
    from pumice_server import vault_slots
    servicer, note, _ = setup_vault(tmp_path, repo)
    used = []
    real = vault_slots.run_for_vault

    in_slot = []

    async def counting(owner, vault, fn, *a, **k):
        used.append(getattr(fn, "__name__", str(fn)))

        def inside(*a2, **k2):
            in_slot.append(1)
            try:
                return fn(*a2, **k2)
            finally:
                in_slot.pop()

        return await real(owner, vault, inside, *a, **k)

    monkeypatch.setattr(vault_slots, "run_for_vault", counting)
    walked = []
    real_walk = servicer._scan_walk
    servicer._scan_walk = lambda *a, **k: (walked.append(bool(in_slot)), real_walk(*a, **k))[1]
    delta(servicer, [])
    assert walked == [False]  # walked once, and not inside a slot
    assert "save_with_cursor" in used


def test_a_dedup_source_whose_recorded_mtime_reads_back_a_millisecond_off_still_dedups(tmp_path, repo):
    # A float utime can read back truncated by 1 ms.
    servicer, note, _ = setup_vault(tmp_path, repo)
    meta = dict(repo.load_one("alice", "vault1", "note.md"))
    meta["modified_at_ms"] += 1
    repo.save_one("alice", "vault1", "note.md", meta)
    assert servicer.finalize_deduped_file("alice", "vault1", "copy.md", meta, 1, "d", "u") is True


def test_a_conditional_delete_skips_the_rehash_with_a_millisecond_off_mtime_too(tmp_path, repo, monkeypatch):
    import pumice_server.service as service_module
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    hashed = []
    real_hash = service_module.calculate_sha256
    real_delete = servicer._delete_on_server_locked

    def delete_watching(*a, **k):
        # As recorded by an upload whose float utime read back 1 ms short.
        meta = dict(repo.load_one("alice", "vault1", "note.md"))
        meta["modified_at_ms"] += 1
        repo.save_one("alice", "vault1", "note.md", meta)
        monkeypatch.setattr(service_module, "calculate_sha256", lambda p: (hashed.append(p), real_hash(p))[1])
        return real_delete(*a, **k)

    servicer._delete_on_server_locked = delete_watching
    delta(servicer, [tombstone(base_hash=server_hash)])
    assert not note.exists()
    assert not [p for p in hashed if str(p).endswith("note.md")]


def test_a_users_folder_named_like_the_temp_dir_at_the_vault_root_syncs_after_uploads_too(tmp_path, repo):
    # The server never makes a temp dir inside a vault any more, so no upload can claim it.
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"some upload first"
    assert servicer.finalize_pushed_file("alice", "vault1", "p.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")[0]
    todo = b"my todo"
    ok, _ = servicer.finalize_pushed_file("alice", "vault1", ".pumice-tmp/todo.md", todo, len(todo), 1000, hashlib.sha256(todo).hexdigest(), "d", "u")
    assert ok is True
    assert ".pumice-tmp/todo.md" in servicer._scan_and_merge(str(note.parent), "alice", "vault1")


def test_an_owner_named_like_the_shared_temp_dir_is_refused(tmp_path, repo):
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=repo)
    import pytest
    with pytest.raises(ValueError):
        servicer._get_vault_path(".pumice-tmp", "v")
    assert repo.create_user(".pumice-tmp", "x") is False
    assert repo.create_user(".PUMICE-TMP", "x") is False


def test_first_scan_backups_are_removed_when_delta_fails_after_the_walk(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("walked")
    history_dir = tmp_path / "history" / "alice" / "vault1"
    before = set(history_dir.glob("*.bak"))

    def boom(*a, **k):
        raise RuntimeError("save failed")

    servicer._scan_with_cursor = boom
    try:
        delta(servicer, [])
    except Exception:
        pass
    assert set(history_dir.glob("*.bak")) == before


def test_first_scan_backups_are_removed_when_delta_is_cancelled_waiting_for_its_slot(tmp_path, repo, monkeypatch):
    import threading
    from pumice_server import vault_slots
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("walked")
    history_dir = tmp_path / "history" / "alice" / "vault1"
    before = set(history_dir.glob("*.bak"))
    monkeypatch.setattr(vault_slots, "SLOTS_PER_VAULT", 1)
    release = threading.Event()

    async def scenario():
        hold = asyncio.ensure_future(vault_slots.run_for_vault("alice", "vault1", release.wait, 5))
        await asyncio.sleep(0.05)
        request = wire_types.DeltaRequest(vault_id="vault1", local_files=[], synced_change_id=None, synced_change_stamp=None)
        d = asyncio.ensure_future(servicer.Delta(request, FakeContext()))
        for _ in range(100):  # until the walk has run and the Delta waits for the slot
            await asyncio.sleep(0.02)
            if set(history_dir.glob("*.bak")) != before:
                break
        await asyncio.sleep(0.05)
        d.cancel()
        try:
            await d
        except asyncio.CancelledError:
            pass
        release.set()
        await hold

    asyncio.run(scenario())
    assert set(history_dir.glob("*.bak")) == before


def test_a_refused_tombstone_is_a_conflict_only_if_its_version_was_once_the_servers(tmp_path, repo):
    # The device demonstrably had a server version (it's in this path's history) that has since
    # changed: a conflict (the client tells the user). Otherwise -- a version the server never had,
    # e.g. a never-synced note renamed away while another device has its own there -- refused
    # silently; the server's file still comes back in need_download.
    servicer, note, first_hash = setup_vault(tmp_path, repo)
    note.write_text("changed on another device")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    had = delta(servicer, [tombstone(base_hash=first_hash)], synced_change_id=0)
    assert had.conflicts == ["note.md"]
    never = delta(servicer, [tombstone(local_hash="a-version-never-uploaded")], synced_change_id=0)
    assert never.conflicts == []
    assert [f.path for f in never.need_download] == ["note.md"]
    assert note.exists()


def test_the_save_doesnt_stat_files_the_database_already_had(tmp_path, repo, monkeypatch):
    # Only paths new since the walk's snapshot are re-checked -- before the lock (round 29: a first
    # scan's stats would hold every writer); under it only if the vault folder was replaced.
    import pumice_server.service as service_module
    from pumice_server import path_locks
    servicer, note, _ = setup_vault(tmp_path, repo)
    for i in range(5):
        (note.parent / f"k{i}.md").write_text(str(i))
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")  # all recorded
    (note.parent / "fresh.md").write_text("new")
    checked = []
    real_exists = service_module.os.path.exists

    def exists(p):
        if str(p).endswith(".md"):
            checked.append((os.path.basename(str(p)), path_locks._VAULT_LOCKS.get(("alice", "vault1")) is not None and path_locks._VAULT_LOCKS[("alice", "vault1")].writer is not None))
        return real_exists(p)

    walk = servicer._scan_walk(str(note.parent), "alice", "vault1")
    monkeypatch.setattr(service_module.os.path, "exists", exists)
    servicer._scan_save(str(note.parent), "alice", "vault1", walk)
    assert [c for c in checked if c[0].startswith("k")] == []
    assert ("fresh.md", False) in checked
    assert ("fresh.md", True) not in checked


def test_a_successful_deltas_first_scan_backups_stay_with_their_history_rows(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "new.md").write_text("new")
    delta(servicer, [])
    [row] = [h for h in repo.get_history("alice", "vault1", "new.md") if h["device_name"] == "Server Scan"]
    assert os.path.exists(row["backup_file_path"])


def test_a_users_folder_holding_a_marker_file_is_synced_and_never_swept(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    projects = note.parent / "Projects"
    projects.mkdir()
    (projects / ".pumice-owned").write_text("")
    old = projects / "old.md"
    old.write_text("mine")
    os.utime(old, (1000, 1000))
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert "Projects/old.md" in merged
    assert old.exists()


def test_the_marker_file_itself_is_never_recorded(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "Projects").mkdir()
    (note.parent / "Projects" / ".pumice-owned").write_text("")
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert not any(p.endswith(".pumice-owned") for p in merged)


def test_a_fallback_temp_dir_marked_after_its_parent_was_listed_is_still_skipped(tmp_path, repo, monkeypatch):
    # os.walk lists notes/ (the temp dir is still unmarked and empty), then the writer marks it and
    # starts its temp file before the walk descends.
    import pumice_server.service as service_module
    servicer, note, _ = setup_vault(tmp_path, repo)
    notes = note.parent / "notes"
    notes.mkdir()
    temp = notes / ".pumice-tmp-race"
    temp.mkdir()
    real_walk = service_module.os.walk

    def walk(top, *a, **k):
        for root, dirs, files in real_walk(top, *a, **k):
            if root == str(notes):
                yield root, dirs, files  # listed while unmarked
                (temp / ".pumice-owned").write_text("")
                (temp / "upload-1234").write_text("half written")
                continue
            yield root, dirs, files

    monkeypatch.setattr(service_module.os, "walk", walk)
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert not any(".pumice-tmp-race" in p for p in merged)


def test_a_push_with_a_backslash_in_its_name_lands(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    data = b"png"
    ok, err = servicer.finalize_pushed_file("alice", "vault1", "a\\b.png", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok, err
    assert (note.parent / "a\\b.png").read_bytes() == b"png"


def test_the_scan_keys_a_backslash_name_as_is(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "a\\b.png").write_bytes(b"png")
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert "a\\b.png" in merged and "a/b.png" not in merged


# ─── round 17 ────────────────────────────────────────────────────────────────────────────────


def _spy_saves(repo, monkeypatch):
    from pumice_server import repository as repository_module
    saved = []
    real_save_all = repository_module._SqlAlchemyBatch.save_all
    real_save_one = repository_module._SqlAlchemyBatch.save_one
    monkeypatch.setattr(repository_module._SqlAlchemyBatch, "save_all",
                        lambda self, o, v, files: (saved.extend(files), real_save_all(self, o, v, files))[1])
    monkeypatch.setattr(repository_module._SqlAlchemyBatch, "save_one",
                        lambda self, o, v, p, m: (saved.append(p), real_save_one(self, o, v, p, m))[1])
    return saved


def test_a_no_op_scan_writes_no_metadata_rows(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "b.md").write_text("b")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    saved = _spy_saves(repo, monkeypatch)
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert saved == []
    assert set(merged) == {"note.md", "b.md"}


def test_a_scan_saves_just_the_paths_whose_record_changed(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "b.md").write_text("b")
    (note.parent / "c.md").write_text("untouched")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    saved = _spy_saves(repo, monkeypatch)
    note.write_text("edited outside sync")
    os.utime(note.parent / "b.md", (2000, 2000))  # same content, new mtime: still re-recorded
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert sorted(saved) == ["b.md", "note.md"]
    assert repo.load_one("alice", "vault1", "note.md")["content_hash"] == hashlib.sha256(b"edited outside sync").hexdigest()
    assert repo.load_one("alice", "vault1", "b.md")["modified_at_ms"] == 2000 * 1000
    assert set(merged) == {"note.md", "b.md", "c.md"}


def _exdev_once_for_the_shared_temp(monkeypatch):
    import errno
    from pumice_server import vault_paths
    real_replace = vault_paths.os.replace
    raised = []

    def replace(src, dst):
        if f"{os.sep}vaults{os.sep}{vault_paths.SHARED_TEMP_DIR}{os.sep}" in str(src) and not raised:
            raised.append(src)
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(src, dst)

    monkeypatch.setattr(vault_paths.os, "replace", replace)
    return raised


def _no_fallback_dirs_left(vault):
    from pumice_server.vault_paths import FALLBACK_TEMP_PREFIX
    return not [p for p in vault.rglob("*") if p.name.startswith(FALLBACK_TEMP_PREFIX)]


def test_an_upload_retries_inside_the_destination_when_the_rename_crosses_mounts(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    raised = _exdev_once_for_the_shared_temp(monkeypatch)
    data = b"pushed across mounts"
    ok, err = servicer.finalize_pushed_file("alice", "vault1", "sub/p.md", data, len(data), 1000, hashlib.sha256(data).hexdigest(), "d", "u")
    assert ok, err
    assert raised
    assert (note.parent / "sub" / "p.md").read_bytes() == data
    assert _no_fallback_dirs_left(note.parent)


def test_a_dedup_retries_inside_the_destination_when_the_rename_crosses_mounts(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    meta = repo.load_one("alice", "vault1", "note.md")
    raised = _exdev_once_for_the_shared_temp(monkeypatch)
    assert servicer.finalize_deduped_file("alice", "vault1", "copy.md", meta, 1, "d", "u") is True
    assert raised
    assert (note.parent / "copy.md").read_bytes() == note.read_bytes()
    assert _no_fallback_dirs_left(note.parent)


def test_a_restore_retries_inside_the_destination_when_the_rename_crosses_mounts(tmp_path, repo, monkeypatch):
    servicer, note, _ = setup_vault(tmp_path, repo)
    [entry] = repo.get_history("alice", "vault1", "note.md")[:1]
    raised = _exdev_once_for_the_shared_temp(monkeypatch)
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="restored.md", history_id=entry["history_id"])
    response = asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext()))
    assert response.ok is True, response.error
    assert raised
    assert (note.parent / "restored.md").read_text() == "server version"
    assert _no_fallback_dirs_left(note.parent)


def test_an_mcp_write_retries_inside_the_destination_when_the_rename_crosses_mounts(tmp_path, repo, monkeypatch):
    from pumice_server.mcp_resource import McpResource
    servicer, note, _ = setup_vault(tmp_path, repo)
    resource = McpResource(repo, str(tmp_path))
    raised = _exdev_once_for_the_shared_temp(monkeypatch)
    resource._write_vault_file("alice", "vault1", "m.md", b"from mcp")
    assert raised
    assert (note.parent / "m.md").read_bytes() == b"from mcp"
    assert _no_fallback_dirs_left(note.parent)


def test_without_a_folding_collation_both_spellings_are_files(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    if repo.pads_trailing_spaces:
        pytest.skip("this database compares trailing spaces as padding (CUBRID), so 'name' and 'name ' are one file there; the padding case is covered by the tests that set pads_trailing_spaces")
    (note.parent / "note.md ").write_text("a different file")
    merged = servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert "note.md" in merged and "note.md " in merged


def test_history_restore_rejects_another_vaults_history_entry(tmp_path, repo):
    servicer, note, _ = setup_vault(tmp_path, repo)
    other = tmp_path / "vaults" / "alice" / "vault2"
    other.mkdir(parents=True)
    (other / "secret.md").write_text("vault2 only")
    servicer._scan_and_merge(str(other), "alice", "vault2")
    [entry] = repo.get_history("alice", "vault2", "secret.md")[:1]
    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="", history_id=entry["history_id"])
    response = asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext()))
    assert response.ok is False
    assert not (note.parent / "secret.md").exists()


def test_a_delta_delete_is_pushed_live_to_the_devices_connected_to_the_vault(tmp_path, repo):
    from pumice_server.change_notifier import ChangeNotifier
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    servicer.change_notifier = ChangeNotifier()
    seen = []
    servicer.change_notifier.subscribe("alice", "vault1", seen.append)
    delta(servicer, [tombstone(base_hash=server_hash)])
    assert not note.exists()
    assert [(m["path"], m["is_deleted"]) for m in seen] == [("note.md", True)]


def test_a_refused_delta_delete_pushes_nothing(tmp_path, repo):
    from pumice_server.change_notifier import ChangeNotifier
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    servicer.change_notifier = ChangeNotifier()
    seen = []
    servicer.change_notifier.subscribe("alice", "vault1", seen.append)
    delta(servicer, [tombstone(base_hash="0" * 64)])  # not the version on the server
    assert note.exists() and seen == []


def test_an_unconditional_delete_records_the_version_it_actually_backs_up(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    scanned = repo.load_one("alice", "vault1", "note.md")
    newer = note.parent / "incoming.tmp"
    newer.write_text("a newer version written since the scan")
    os.replace(newer, note)  # another device's upload (a new file, as an upload does: the first-scan backup keeps the old bytes)
    note_bytes = note.read_bytes()
    new_hash = hashlib.sha256(note_bytes).hexdigest()
    servicer._delete_on_server(str(note.parent), "alice", "vault1", "note.md", scanned, 1, 1, "dev", "user", None)
    backed_up = [h for h in repo.get_history("alice", "vault1", "note.md")
                 if h.get("backup_file_path") and open(h["backup_file_path"], "rb").read() == note_bytes]
    assert backed_up and all(h["content_hash"] == new_hash for h in backed_up) and new_hash != server_hash
