"""TDD for review round 32 (pumice: conditional deletes).

1. Downloads use the one path rule: a backslash is part of a name, "..draft.md" is a name.
2. A path the scan skips (but an upload stored) keeps what's known -- no tombstone.
3. Purge removes the vault's merge bases.
4. MCP refuses only the config folder's merged settings, not research/bookmarks.json.
"""

import asyncio
import os

from pumice_server import wire_types
from pumice_server.mcp_tools import resolve_vault_file_path
from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.service import SyncServiceServicer
from test_service_conditional_delete import FakeContext as AuthContext, setup_vault
from test_service_download_files import FakeContext, FakeRepository, make_vault, paths_with_eof


def test_downloads_keep_backslashes_and_double_dot_names(tmp_path):
    files = {"a\\b.md": b"x", "..draft.md": b"y"}
    make_vault(tmp_path, files=files)
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=FakeRepository())
    context = FakeContext()
    asyncio.run(servicer.DownloadFiles(
        wire_types.DownloadBatchRequest(vault_id="vault1", paths=list(files)), context))
    assert paths_with_eof(context) == set(files)


def test_downloads_still_refuse_a_way_out(tmp_path):
    make_vault(tmp_path, files={"a.md": b"x"})
    (tmp_path / "vaults" / "secret.md").write_bytes(b"s")
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=FakeRepository())
    context = FakeContext()
    asyncio.run(servicer.DownloadFiles(
        wire_types.DownloadBatchRequest(vault_id="vault1", paths=["../../secret.md", "/etc/passwd"]), context))
    assert paths_with_eof(context) == set()


def _repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def test_a_stored_path_the_scan_skips_isnt_tombstoned(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": "notes/._x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    (note.parent / "notes").mkdir()
    (note.parent / "notes" / "._x.md").write_text("x")
    r.save_one("alice", "vault1", "notes/._x.md", meta)
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", "notes/._x.md")["is_deleted"] is False


def test_purge_removes_the_vaults_merge_bases(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b"{}", "h1")
    base_dir = os.path.join(str(tmp_path), "merge_bases", "alice", "vault1")
    assert os.path.isdir(base_dir)
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert not os.path.exists(base_dir)


def test_mcp_changes_a_bookmarks_json_outside_the_config_folder(tmp_path):
    (tmp_path / "vaults" / "alice" / "notes").mkdir(parents=True)
    assert resolve_vault_file_path(str(tmp_path), "alice", "notes", "research/bookmarks.json",
                                   must_exist=False, changing=True).endswith("research/bookmarks.json")


# Round 33 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_skipped_paths_row_is_tombstoned_once_its_file_is_gone(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": ".trash/old.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", ".trash/old.md", meta)
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")  # no .trash/old.md on disk
    assert r.load_one("alice", "vault1", ".trash/old.md")["is_deleted"] is True


def test_purge_removes_merge_bases_even_if_the_vault_folder_wont_go(tmp_path, monkeypatch):
    import shutil
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b"{}", "h1")
    base_dir = os.path.join(str(tmp_path), "merge_bases", "alice", "vault1")
    real = shutil.rmtree

    def rmtree(p, *a, **k):
        if str(p).endswith(os.path.join("vaults", "alice", "vault1")):
            raise OSError("busy")
        return real(p, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert not os.path.exists(base_dir)


# Round 34/35: the purge's move-first order was taken back (round 35: it broke purges of vaults on
# another filesystem, and a failed DB purge could lose files to the temp sweep). A purge whose
# folder removal fails half way is a listed, accepted case.

def test_a_skipped_paths_row_is_tombstoned_once_it_is_a_folder(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": ".trash/n.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", ".trash/n.md", meta)
    (note.parent / ".trash" / "n.md").mkdir(parents=True)
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", ".trash/n.md")["is_deleted"] is True


# Round 36 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_skipped_paths_row_is_kept_when_checking_it_errors(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": ".trash/old.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", ".trash/old.md", meta)
    real_stat = os.stat

    def stat(p, *a, **k):
        if str(p).endswith(".trash/old.md"):
            raise PermissionError("blip")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "stat", stat)
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", ".trash/old.md")["is_deleted"] is False


def test_an_old_row_named_like_the_marker_is_kept(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    (note.parent / "notes").mkdir()
    (note.parent / "notes" / ".pumice-owned").write_text("user file")
    meta = {"path": "notes/.pumice-owned", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", "notes/.pumice-owned", meta)
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", "notes/.pumice-owned")["is_deleted"] is False


def test_downloads_never_stream_the_servers_temp_files(tmp_path):
    make_vault(tmp_path, files={"a.md": b"x", "sub/.pumice-tmp-ab/.pumice-owned": b"",
                                "sub/.pumice-tmp-ab/upload-1": b"half"})
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=FakeRepository())
    context = FakeContext()
    asyncio.run(servicer.DownloadFiles(wire_types.DownloadBatchRequest(
        vault_id="vault1", paths=["sub/.pumice-tmp-ab/upload-1", "a.md"]), context))
    assert paths_with_eof(context) == {"a.md"}



# Round 37 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_marker_named_user_file_outside_a_temp_folder_still_downloads(tmp_path):
    make_vault(tmp_path, files={"notes/.pumice-owned": b"user file"})
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=FakeRepository())
    context = FakeContext()
    asyncio.run(servicer.DownloadFiles(wire_types.DownloadBatchRequest(
        vault_id="vault1", paths=["notes/.pumice-owned"]), context))
    assert paths_with_eof(context) == {"notes/.pumice-owned"}


def test_a_skipped_path_now_a_symlink_to_a_folder_is_tombstoned(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": ".trash/old.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", ".trash/old.md", meta)
    (note.parent / ".trash").mkdir()
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", note.parent / ".trash" / "old.md")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", ".trash/old.md")["is_deleted"] is True


# Round 38 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_skipped_path_that_links_to_a_file_is_kept(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": ".obsidian/workspace.json", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "vault1", ".obsidian/workspace.json", meta)
    (note.parent / ".obsidian").mkdir()
    (tmp_path / "real.json").write_text("{}")
    os.symlink(tmp_path / "real.json", note.parent / ".obsidian" / "workspace.json")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", ".obsidian/workspace.json")["is_deleted"] is False


class _CollaboratorContext:
    def invocation_metadata(self):
        return [("authorization", "Bearer bobtok"), ("x-vault-owner", "alice")]

    async def abort(self, code, details):
        raise RuntimeError(details)


def test_a_collaborator_cant_purge_the_owners_vault(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    r.create_device_token("bobtok", "bob", "bob-device", 0)
    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), _CollaboratorContext()))
    assert response.ok is False
    assert note.exists()
    assert r.load_one("alice", "vault1", "note.md") is not None


def test_the_owner_can_still_purge(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert response.ok is True
    assert not note.exists()


def test_downloads_refuse_a_temp_folder_named_in_another_case(tmp_path):
    from pumice_server.vault_paths import is_server_temp_dir
    d = tmp_path / ".PUMICE-TMP-ab"
    d.mkdir()
    (d / ".pumice-owned").write_text("")
    assert is_server_temp_dir(str(d))


# Round 39 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_delete_whose_history_fails_keeps_the_backup(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    before = set((tmp_path / "history").rglob("*.bak"))
    real_batch = r.batch

    class FailingHistory:
        def __init__(self):
            self._cm = real_batch()

        def __enter__(self):
            b = self._cm.__enter__()

            def boom(**k):
                raise RuntimeError("db blip")
            b.add_history = boom
            return b

        def __exit__(self, *a):
            return self._cm.__exit__(*a)

    from test_service_conditional_delete import delta, tombstone
    import hashlib
    h = hashlib.sha256(b"server version").hexdigest()
    monkeypatch.setattr(r, "batch", FailingHistory)
    try:
        delta(servicer, [tombstone(base_hash=h)])
    except Exception:
        pass
    assert not note.exists()
    assert set((tmp_path / "history").rglob("*.bak")) - before  # its last version, kept


# Round 40 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_delete_whose_backup_fails_is_refused(tmp_path, monkeypatch):
    import hashlib
    import pumice_server.service as service_mod
    from test_service_conditional_delete import delta, tombstone
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)

    def no_backup(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(service_mod, "_backup_file", no_backup)
    delta(servicer, [tombstone(base_hash=hashlib.sha256(b"server version").hexdigest())])
    assert note.exists()
    assert r.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_a_merge_base_is_never_left_cut_short(tmp_path, monkeypatch):
    import builtins
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    real_open = builtins.open

    class Short:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def write(self, data):
            self.f.write(data[:1])
            raise OSError("disk full")

    def opener(path, mode="r", *a, **k):
        f = real_open(path, mode, *a, **k)
        return Short(f) if "merge_bases" in str(path) and "w" in mode else f

    monkeypatch.setattr(builtins, "open", opener)
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b'{"items":[]}', "h1")
    monkeypatch.setattr(builtins, "open", real_open)
    base = os.path.join(servicer._merge_base_dir("alice", "vault1", ".obsidian/bookmarks.json"), "h1")
    assert not os.path.exists(base)
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b'{"items":[]}', "h1")
    assert open(base, "rb").read() == b'{"items":[]}'


def test_a_download_sends_no_header_for_a_file_it_cant_open(tmp_path):
    make_vault(tmp_path, files={"a.md": b"x"})
    (tmp_path / "vaults" / "alice" / "vault1" / "dir.md").mkdir() if (tmp_path / "vaults" / "alice").exists() else None
    servicer = SyncServiceServicer(data_dir=str(tmp_path), repository=FakeRepository())
    context = FakeContext()
    asyncio.run(servicer.DownloadFiles(wire_types.DownloadBatchRequest(
        vault_id="vault1", paths=["gone.md", "a.md"]), context))
    headers = {m.header.path for m in context.written if m.header is not None}
    assert headers == {"a.md"}


def test_a_non_string_hash_is_no_hash():
    from pumice_server.ws_sync_resource import _file_meta_from_dict
    m = _file_meta_from_dict({"path": "a.md", "isDeleted": True, "baseHash": ["x"], "localHash": {"a": 1}})
    assert m.base_hash == "" and m.local_hash == ""


# Round 41 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_refused_delete_leaves_another_versions_backup_alone(tmp_path, monkeypatch):
    # (Round 44: a copy cut short is _backup_file's own to remove -- round 42; a name already
    # taken belongs to another version, which the refusal must not touch.)
    import hashlib
    import pumice_server.service as service_mod
    from test_service_conditional_delete import delta, tombstone
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    monkeypatch.setattr(service_mod.time, "time", lambda: 1.0)
    monkeypatch.setattr(service_mod.secrets, "token_hex", lambda n: "abcd")
    taken = tmp_path / "history" / "alice" / "vault1" / "1000_abcd.bak"
    taken.parent.mkdir(parents=True, exist_ok=True)
    taken.write_text("another version")
    delta(servicer, [tombstone(base_hash=hashlib.sha256(b"server version").hexdigest())])
    assert note.exists()
    assert taken.read_text() == "another version"


def test_an_old_part_file_isnt_a_kept_merge_base_version(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    base_dir = servicer._merge_base_dir("alice", "vault1", ".obsidian/bookmarks.json")
    os.makedirs(base_dir)
    part = os.path.join(base_dir, "h0.abcd.part")
    open(part, "wb").close()
    os.utime(part, (1, 1))
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b"{}", "h1")
    assert not os.path.exists(part)


def test_only_a_real_true_is_deleted_and_a_path_is_a_string():
    from pumice_server.ws_sync_resource import _file_meta_from_dict
    assert _file_meta_from_dict({"path": "a.md", "isDeleted": "false"}).is_deleted is False
    assert _file_meta_from_dict({"path": "a.md", "isDeleted": True}).is_deleted is True
    assert _file_meta_from_dict({"path": ["a"]}).path == ""


# Round 42 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_backup_copy_cut_short_is_removed_by_the_backup_itself(tmp_path, monkeypatch):
    import shutil
    import pytest
    import pumice_server.service as service_mod
    src = tmp_path / "a.md"
    src.write_text("content")
    dst = tmp_path / "a.bak"
    monkeypatch.setattr(os, "link", lambda *a: (_ for _ in ()).throw(OSError("cross-device")))

    def half_copy(s, d, *a, **k):
        open(d, "wb").write(b"c")
        raise OSError("disk full")

    monkeypatch.setattr(shutil, "copyfile", half_copy)
    with pytest.raises(OSError):
        service_mod._backup_file(str(src), str(dst))
    assert not dst.exists()


def test_a_merge_base_is_only_ever_a_content_hash(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    base_dir = servicer._merge_base_dir("alice", "vault1", ".obsidian/bookmarks.json")
    os.makedirs(base_dir)
    open(os.path.join(base_dir, "h0.abcd.part"), "wb").write(b"cut")
    assert servicer._load_merge_base("alice", "vault1", ".obsidian/bookmarks.json", "h0.abcd.part") is None
    good = "a" * 64
    open(os.path.join(base_dir, good), "wb").write(b"{}")
    assert servicer._load_merge_base("alice", "vault1", ".obsidian/bookmarks.json", good) == b"{}"


# Round 43 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_long_device_name_doesnt_fail_the_history_insert():
    r = _repo()
    r.add_history(owner_username="alice", vault_id="v", path="a.md", modified_at_ms=1, size_bytes=1,
                  content_hash="h", backup_file_path="/b", device_name="d" * 300, user_name="u" * 300)
    [row] = r.get_history("alice", "v", "a.md")
    assert row["device_name"] == "d" * 100 and row["user_name"] == "u" * 100


def test_a_backup_never_copies_over_a_name_already_taken(tmp_path):
    import pytest
    import pumice_server.service as service_mod
    src = tmp_path / "a.md"
    src.write_text("new")
    taken = tmp_path / "a.bak"
    taken.write_text("an older version")
    with pytest.raises(FileExistsError):
        service_mod._backup_file(str(src), str(taken))
    assert taken.read_text() == "an older version"


def test_a_failed_upload_batch_keeps_its_backup(tmp_path, monkeypatch):
    # (Round 45: the commit may have gone through though the call raised -- a row may point at
    # it. An orphan is removed by a purge, with the vault's history folder.)
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    before = set((tmp_path / "history").rglob("*.bak"))

    def broken_batch():
        raise RuntimeError("db gone")

    monkeypatch.setattr(r, "batch", broken_batch)
    try:
        servicer._write_pushed_file("alice", "vault1", "note.md", b"v2", 5,
                                    __import__("hashlib").sha256(b"v2").hexdigest(), "dev", "user")
    except Exception:
        pass
    assert len(set((tmp_path / "history").rglob("*.bak")) - before) == 1


# Round 44 ─────────────────────────────────────────────────────────────────────────────────────

def test_an_mcp_backup_never_copies_over_a_name_already_taken(tmp_path, monkeypatch):
    import pytest
    import pumice_server.mcp_resource as mcp_mod
    from pumice_server.mcp_resource import McpResource
    res = McpResource(_repo(), str(tmp_path))
    src = tmp_path / "a.md"
    src.write_text("new")
    backup_dir = tmp_path / "history" / "alice" / "v"
    backup_dir.mkdir(parents=True)
    monkeypatch.setattr(mcp_mod.time, "time", lambda: 1.0)
    monkeypatch.setattr(mcp_mod.secrets, "token_hex", lambda n: "abcd")
    taken = backup_dir / "1000_abcd.bak"
    taken.write_text("an older version")
    with pytest.raises(FileExistsError):
        res._backup_vault_file("alice", "v", str(src))
    assert taken.read_text() == "an older version"



# Round 45 ─────────────────────────────────────────────────────────────────────────────────────

def test_purge_removes_backups_no_row_names(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    orphan = tmp_path / "history" / "alice" / "vault1" / "1_orphan.bak"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    orphan.write_text("a deleted note's only copy")
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert not orphan.exists()


def test_a_backup_copy_whose_metadata_cant_be_set_is_kept(tmp_path, monkeypatch):
    import shutil
    import pumice_server.service as service_mod
    src = tmp_path / "a.md"
    src.write_text("content")
    dst = tmp_path / "a.bak"
    monkeypatch.setattr(os, "link", lambda *a: (_ for _ in ()).throw(OSError("cross-device")))
    monkeypatch.setattr(shutil, "copystat", lambda *a, **k: (_ for _ in ()).throw(PermissionError("no chmod")))
    service_mod._backup_file(str(src), str(dst))
    assert dst.read_text() == "content"


def test_a_delete_of_a_file_it_cant_stat_is_refused(tmp_path, monkeypatch):
    import hashlib
    from test_service_conditional_delete import delta, tombstone
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    real_stat = os.stat

    def stat(p, *a, **k):
        if str(p) == str(note):
            raise PermissionError("blip")
        return real_stat(p, *a, **k)

    real_walk = servicer._scan_walk
    def walk(*a):
        w = real_walk(*a)
        monkeypatch.setattr(os, "stat", stat)
        return w
    servicer._scan_walk = walk
    delta(servicer, [tombstone(base_hash=hashlib.sha256(b"server version").hexdigest())])
    monkeypatch.setattr(os, "stat", real_stat)
    assert note.exists()
    assert r.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_resaving_a_merge_base_refreshes_it(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b"{}", "a" * 64)
    base = os.path.join(servicer._merge_base_dir("alice", "vault1", ".obsidian/bookmarks.json"), "a" * 64)
    os.utime(base, (1, 1))
    servicer._save_merge_base("alice", "vault1", ".obsidian/bookmarks.json", b"{}", "a" * 64)
    assert os.path.getmtime(base) > 1000


# Round 46 ─────────────────────────────────────────────────────────────────────────────────────

def test_first_scan_backups_are_kept_once_their_commit_may_have_gone_through(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    (note.parent / "fresh.md").write_text("new")
    walk = servicer._scan_walk(str(note.parent), "alice", "vault1")
    backups = [e[4] for e in walk[2]]
    assert backups
    real_batch = r.batch

    class CommitLost:
        def __enter__(self):
            self._cm = real_batch()
            return self._cm.__enter__()

        def __exit__(self, *a):
            self._cm.__exit__(*a)
            raise RuntimeError("connection lost on the commit's reply")

    monkeypatch.setattr(r, "batch", CommitLost)
    try:
        servicer._scan_save(str(note.parent), "alice", "vault1", walk)
    except RuntimeError:
        pass
    servicer._discard_first_scan(walk)
    assert all(os.path.exists(b) for b in backups)


def test_a_vault_sharing_its_folder_with_another_isnt_purged(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": "x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "Vault1", "x.md", meta)
    real_samefile = os.path.samefile
    monkeypatch.setattr(os.path, "samefile", lambda a, b: a.lower() == b.lower() or real_samefile(a, b))
    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert response.ok is False
    assert note.exists()


def test_mcp_doesnt_delete_a_note_it_cant_stat(tmp_path, monkeypatch):
    import pytest
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tools import ToolError
    (tmp_path / "vaults" / "alice" / "v").mkdir(parents=True)
    note = tmp_path / "vaults" / "alice" / "v" / "a.md"
    note.write_text("x")
    res = McpResource(_repo(), str(tmp_path))
    real_stat = os.stat

    def stat(p, *a, **k):
        if str(p) == str(note):
            raise PermissionError("blip")
        return real_stat(p, *a, **k)

    monkeypatch.setattr(os, "stat", stat)
    with pytest.raises(ToolError):
        res._delete_vault_file("alice", "v", "a.md")
    monkeypatch.setattr(os, "stat", real_stat)
    assert note.exists()


def test_a_non_string_device_name_is_stored_as_text():
    r = _repo()
    r.add_history(owner_username="alice", vault_id="v", path="a.md", modified_at_ms=1, size_bytes=1,
                  content_hash="h", backup_file_path="/b", device_name=12345, user_name=None)
    [row] = r.get_history("alice", "v", "a.md")
    assert row["device_name"] == "12345" and row["user_name"] == ""


# Round 47 ─────────────────────────────────────────────────────────────────────────────────────

def _purge_with_folded_disk(tmp_path, monkeypatch, r, servicer):
    import unicodedata
    real_samefile = os.path.samefile

    def fold(p):
        return unicodedata.normalize("NFC", p).casefold()

    monkeypatch.setattr(os.path, "samefile", lambda a, b: fold(a) == fold(b) or real_samefile(a, b))
    return asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))


def test_a_vault_of_another_owner_sharing_the_folder_isnt_purged(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    meta = {"path": "x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("Alice", "vault1", "x.md", meta)
    assert _purge_with_folded_disk(tmp_path, monkeypatch, r, servicer).ok is False
    assert note.exists()


def test_a_vault_named_in_another_normalization_isnt_purged(tmp_path, monkeypatch):
    import unicodedata
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    nfc = unicodedata.normalize("NFC", "Café")
    nfd = unicodedata.normalize("NFD", "Café")
    (tmp_path / "vaults" / "alice" / nfc).mkdir()
    meta = {"path": "x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", nfd, "x.md", meta)
    import unicodedata as u
    real_samefile = os.path.samefile
    monkeypatch.setattr(os.path, "samefile",
                        lambda a, b: u.normalize("NFC", a).casefold() == u.normalize("NFC", b).casefold() or real_samefile(a, b))
    assert servicer._same_folder_vault("alice", nfc) == f"alice/{nfd}"


def test_mcp_delete_whose_remove_fails_leaves_no_backup(tmp_path, monkeypatch):
    import pytest
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tools import ToolError
    (tmp_path / "vaults" / "alice" / "v").mkdir(parents=True)
    note = tmp_path / "vaults" / "alice" / "v" / "a.md"
    note.write_text("x")
    res = McpResource(_repo(), str(tmp_path))
    real_remove = os.remove

    def remove(p, *a, **k):
        if str(p) == str(note):
            raise PermissionError("read-only")
        return real_remove(p, *a, **k)

    monkeypatch.setattr(os, "remove", remove)
    with pytest.raises(ToolError):
        res._delete_vault_file("alice", "v", "a.md")
    monkeypatch.setattr(os, "remove", real_remove)
    assert note.exists()
    assert not list((tmp_path / "history").rglob("*.bak"))


# Round 48 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_vault_folder_out_of_sight_tombstones_nothing(tmp_path):
    import shutil
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    shutil.move(str(note.parent), str(tmp_path / "unmounted"))
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_change_callbacks_go_through_the_dispatcher():
    from pumice_server.change_notifier import ChangeNotifier
    queued, seen = [], []
    n = ChangeNotifier(dispatch=lambda fn, *a: queued.append((fn, a)))
    n.subscribe("alice", "v", seen.append)
    n.notify_change("alice", "v", {"path": "a.md"})
    assert seen == [] and len(queued) == 1
    fn, a = queued[0]
    fn(*a)
    assert seen == [{"path": "a.md"}]
