"""TDD for review round 28 (pumice: conditional deletes).

1. A Delta cancelled during its walk leaves none of the walk's first-scan backups behind.
2. The startup refusal names --init-schema-only (a normal start seeds the admin row).
3. A vault id with NUL isn't a plain vault id (MCP refuses it as a ToolError).
"""

import asyncio
import os
import threading

import pytest

from pumice_server.repository import SqlAlchemyMetadataRepository
from pumice_server.vault_paths import is_plain_vault_id
from test_service_conditional_delete import FakeContext, setup_vault
from pumice_server import wire_types


def _backups(tmp_path):
    root = tmp_path / "history"
    return sorted(str(p) for p in root.rglob("*") if p.is_file()) if root.exists() else []


def test_a_delta_cancelled_during_its_walk_leaves_no_first_scan_backups(tmp_path):
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    servicer, note, _ = setup_vault(tmp_path, r)
    before = _backups(tmp_path)
    (note.parent / "fresh.md").write_text("new on the server")
    release, walking = threading.Event(), threading.Event()
    real_walk = servicer._scan_walk

    def slow_walk(*a):
        walking.set()
        release.wait(5)
        return real_walk(*a)

    servicer._scan_walk = slow_walk

    async def run():
        task = asyncio.ensure_future(servicer.Delta(
            wire_types.DeltaRequest(vault_id="vault1", local_files=[]), FakeContext()))
        await asyncio.to_thread(walking.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        for _ in range(100):  # the walk thread finishing, then its cleanup
            await asyncio.sleep(0.02)
        return _backups(tmp_path)

    assert asyncio.run(run()) == before


def test_the_startup_refusal_names_init_schema_only():
    assert "--init-schema-only" in SqlAlchemyMetadataRepository._UPGRADE_PROCEDURE


def test_a_vault_id_with_nul_isnt_plain():
    assert not is_plain_vault_id("v\x00x")
    assert is_plain_vault_id("v")


def test_mcp_refuses_a_vault_id_with_nul_as_a_tool_error(tmp_path):
    from pumice_server.mcp_tools import ToolError, resolve_vault_file_path
    with pytest.raises(ToolError):
        resolve_vault_file_path(str(tmp_path), "alice", "v\x00x", "a.md")
