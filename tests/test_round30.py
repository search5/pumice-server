"""TDD for review round 30 (pumice: conditional deletes).

1. A purge between a scan's walk and its save is told by a purge counter, not the folder's inode
   (a re-created folder can get the same inode number).
2. Restoring a merged settings file keeps its merge base.
3. MCP resolves the vault folder with the shared rule (no trailing space where keys pad) and
   doesn't write merged settings files.
"""

import asyncio
import os

import pytest

from pumice_server import wire_types
from pumice_server.mcp_tools import ToolError, resolve_vault_file_path
from pumice_server.repository import SqlAlchemyMetadataRepository
from test_service_conditional_delete import FakeContext, setup_vault


def _repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def test_a_purge_counts_up_the_vaults_purge_generation(tmp_path):
    servicer, note, _ = setup_vault(tmp_path, _repo())
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), FakeContext()))
    assert servicer._purge_generation[("alice", "vault1")] == 1


def test_a_walk_records_the_generation_it_saw(tmp_path):
    servicer, note, _ = setup_vault(tmp_path, _repo())
    servicer._purge_generation[("alice", "vault1")] = 7
    assert servicer._scan_walk(str(note.parent), "alice", "vault1")[3] == 7


def test_restoring_a_merged_settings_file_keeps_its_merge_base(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    cfg = note.parent / ".obsidian" / "community-plugins.json"
    cfg.parent.mkdir()
    cfg.write_text('["a"]')
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    [entry] = r.get_history("alice", "vault1", ".obsidian/community-plugins.json")
    base_dir = servicer._merge_base_dir("alice", "vault1", ".obsidian/community-plugins.json")
    if os.path.isdir(base_dir):
        for f in os.listdir(base_dir):
            os.remove(os.path.join(base_dir, f))
    response = asyncio.run(servicer.RestoreHistoryVersion(wire_types.RestoreHistoryRequest(
        vault_id="vault1", path=".obsidian/community-plugins.json", history_id=entry["history_id"]), FakeContext()))
    assert response.ok
    assert os.path.exists(os.path.join(base_dir, entry["content_hash"]))


def test_mcp_refuses_a_trailing_space_vault_where_keys_pad(tmp_path):
    (tmp_path / "vaults" / "alice" / "notes").mkdir(parents=True)
    with pytest.raises(ToolError):
        resolve_vault_file_path(str(tmp_path), "alice", "notes ", "a.md", must_exist=False,
                                refuse_trailing_space=True)
    assert resolve_vault_file_path(str(tmp_path), "alice", "notes", "a.md").endswith("notes/a.md")


def test_mcp_doesnt_change_a_merged_settings_file_but_reads_it(tmp_path):
    (tmp_path / "vaults" / "alice" / "notes").mkdir(parents=True)
    with pytest.raises(ToolError):
        resolve_vault_file_path(str(tmp_path), "alice", "notes", ".obsidian/bookmarks.json", must_exist=False,
                                changing=True)
    # Reads (read_note, and the whole-vault scans of search/write) still reach it (round 31).
    assert resolve_vault_file_path(str(tmp_path), "alice", "notes", ".obsidian/bookmarks.json").endswith("bookmarks.json")


def test_the_purge_generation_counts_up_only_once_the_purge_is_done(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)
    seen = []
    real = r.purge_vault
    r.purge_vault = lambda *a: (seen.append(servicer._purge_generation.get(("alice", "vault1"), 0)), real(*a))[1]
    asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), FakeContext()))
    assert seen == [0]
    assert servicer._purge_generation[("alice", "vault1")] == 1
