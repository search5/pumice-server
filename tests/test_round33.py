"""Purge never reaches a vault whose name differs only in case: the server runs on Linux, whose
disks keep such names apart, so (unlike on macOS/Windows) the two never share a folder."""

import asyncio

import pytest

from pumice_server import wire_types
from pumice_server.repository import SqlAlchemyMetadataRepository
from test_service_conditional_delete import FakeContext as AuthContext, setup_vault


def _repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def test_purging_a_vault_leaves_one_named_in_another_case_alone(tmp_path):
    r = _repo()
    servicer, note, _ = setup_vault(tmp_path, r)  # alice/vault1
    other = note.parent.parent / "Vault1"
    other.mkdir()
    if other.samefile(note.parent):
        pytest.skip("this disk folds case; the server is meant for Linux disks that don't")
    (other / "x.md").write_text("x")
    meta = {"path": "x.md", "modified_at_ms": 1, "size_bytes": 1, "content_hash": "h", "is_deleted": False}
    r.save_one("alice", "Vault1", "x.md", meta)

    response = asyncio.run(servicer.PurgeVault(wire_types.PurgeRequest(vault_id="vault1"), AuthContext()))

    assert response.ok is True
    assert not note.exists()
    assert (other / "x.md").read_text() == "x"
    assert r.load_one("alice", "Vault1", "x.md")["is_deleted"] is False
