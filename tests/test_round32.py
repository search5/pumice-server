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


# Round 34 ─────────────────────────────────────────────────────────────────────────────────────

def test_a_purge_whose_removal_fails_leaves_nothing_a_scan_takes_for_new(tmp_path, monkeypatch):
    import shutil
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    real = shutil.rmtree

    def rmtree(p, *a, **k):
        if "purge-" in str(p) or str(p) == str(note.parent):
            return  # nothing removed (a busy file, say)
        return real(p, *a, **k)

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert not note.parent.exists()  # moved out of the vault before the rows went
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert r.load_one("alice", "vault1", "note.md") is None


def test_a_purge_that_cant_move_the_vault_deletes_nothing(tmp_path, monkeypatch):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    real_rename = os.rename

    def rename(src, dst, *a, **k):
        if str(src) == str(note.parent):
            raise OSError("busy")
        return real_rename(src, dst, *a, **k)

    monkeypatch.setattr(os, "rename", rename)
    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))
    assert response.ok is False
    assert r.load_one("alice", "vault1", "note.md") is not None
    assert note.exists()
