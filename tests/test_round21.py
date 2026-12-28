"""TDD for review round 21 (server runs as exactly one process).

- A scanned file the store can't hold keeps its known metadata (never a tombstone).
- Path limits follow the actual column storage (a VARCHAR(500) path column -> 500 characters).
- Login stores the canonical username; MCP rename never overwrites an unscanned file on disk.
- Delta reports every client path a writer would refuse, not only unstorable ones.
- CUBRID: no server-wide parameter is changed at startup.
"""

import asyncio
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from pumice_server import wire_types
from pumice_server.mcp_tools import ToolError
from pumice_server.service import _storable_path
from test_service_conditional_delete import FakeContext, delta, repo, setup_vault  # noqa: F401


# ─── 1. a known file the store can't hold isn't tombstoned ─────────────────────────────────────

def test_a_known_file_that_becomes_unstorable_keeps_its_metadata(tmp_path, repo):  # noqa: F811
    servicer, note, _ = setup_vault(tmp_path, repo)
    (note.parent / "a.md ").write_text("ends in a space")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    assert repo.load_one("alice", "vault1", "a.md ")["is_deleted"] is False
    # Now the store compares space-padded (e.g. a column left unconverted): the scan skips it...
    repo.pads_trailing_spaces = True
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    # ...but it's still there: no tombstone sent to every device.
    assert repo.load_one("alice", "vault1", "a.md ")["is_deleted"] is False


# ─── 2. limits from the actual columns ─────────────────────────────────────────────────────────

def test_storable_checks_a_character_limit_too():
    r = SimpleNamespace(pads_trailing_spaces=False, max_path_bytes=None, max_path_chars=500)
    assert _storable_path(r, "a" * 500) is True
    assert _storable_path(r, "a" * 501) is False
    r = SimpleNamespace(pads_trailing_spaces=False, max_path_bytes=1600, max_path_chars=None)
    assert _storable_path(r, "\ud55c" * 533) is True    # 1599 bytes
    assert _storable_path(r, "\ud55c" * 534) is False   # 1602 bytes


def test_the_repository_applies_the_limits_found_by_the_upgrade(repo, monkeypatch):  # noqa: F811
    repo._dialect_name = "postgresql"

    def upgrade(conn, dialect, target):
        repo._path_limits = (None, 500)
        return {}

    monkeypatch.setattr(repo, "_upgrade_path_collations", upgrade)
    repo._run_path_collation_upgrade()
    assert (repo.max_path_bytes, repo.max_path_chars) == (None, 500)


# ─── 5. login stores the canonical username ────────────────────────────────────────────────────

def test_login_issues_the_token_for_the_stored_username_not_the_typed_one(monkeypatch):
    from pumice_server import web
    issued = []
    users = {"alice": {"username": "alice", "password_hash": web.hash_password("pw"), "is_admin": False}}

    class Repo:
        def get_user_by_username(self, name):
            return users.get(name.lower())  # like a case-insensitive users table

        def create_device_token(self, token, username, device, at):
            issued.append(username)

    monkeypatch.setattr(web, "set_session_cookie", lambda request, token: None)
    monkeypatch.delenv("ADMIN_USER", raising=False)
    request = SimpleNamespace(json_body={"username": "Alice", "password": "pw"}, repository=Repo())
    result = web.user_login_view(request)
    assert result["username"] == "alice"
    assert issued == ["alice"]


# ─── 6. MCP rename never overwrites an unscanned file ──────────────────────────────────────────

def test_mcp_rename_refuses_a_destination_that_exists_on_disk(tmp_path, repo):  # noqa: F811
    from pumice_server.mcp_resource import McpResource
    resource = McpResource(repo, str(tmp_path))
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    (vault / "a.md").write_text("mine")
    (vault / "b.md").write_text("put there outside sync, not scanned yet")
    with pytest.raises(ToolError):
        resource._move_vault_file("alice", "vault1", "a.md", "b.md")
    assert (vault / "b.md").read_text() == "put there outside sync, not scanned yet"
    assert (vault / "a.md").exists()


def test_mcp_rename_of_a_file_onto_another_spelling_of_itself_is_allowed(tmp_path, repo):  # noqa: F811
    # On a case-insensitive disk "A.md" and "a.md" are the same file: a case-only rename.
    from pumice_server.mcp_resource import McpResource
    resource = McpResource(repo, str(tmp_path))
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    (vault / "a.md").write_text("note")
    if not os.path.exists(vault / "A.md"):
        pytest.skip("case-sensitive filesystem: no second spelling of one file")
    resource._move_vault_file("alice", "vault1", "a.md", "A.md")
    assert "A.md" in os.listdir(vault)


# ─── 7. Delta reports every path a writer would refuse ─────────────────────────────────────────

def _live(path):
    return wire_types.FileMeta(path=path, modified_at_ms=10**15, size_bytes=1, content_hash="h", is_deleted=False)


def test_delta_reports_client_paths_not_in_normal_form(tmp_path, repo):  # noqa: F811
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [_live("dir//b.md"), _live("ok.md")])
    assert "dir//b.md" in response.rejected_paths
    assert "dir//b.md" not in response.need_upload
    assert "ok.md" in response.need_upload


def test_delta_reports_client_paths_inside_a_server_temp_dir(tmp_path, repo):  # noqa: F811
    from pumice_server.vault_paths import TEMP_DIR_MARKER
    servicer, note, _ = setup_vault(tmp_path, repo)
    response = delta(servicer, [_live(f"x/{TEMP_DIR_MARKER}")])
    assert f"x/{TEMP_DIR_MARKER}" in response.rejected_paths
    assert f"x/{TEMP_DIR_MARKER}" not in response.need_upload


# ─── CUBRID: no server-wide parameter changed ──────────────────────────────────────────────────

def test_the_cubrid_upgrade_changes_no_system_parameter(repo):  # noqa: F811
    from test_path_collation import _RecordingConn
    conn = _RecordingConn({"SHOW FULL COLUMNS": lambda p: [("path", "VARCHAR(500)", "utf8_bin", "NO")]})
    repo._upgrade_path_collations(conn, "cubrid", "utf8_bin")
    assert not any("SYSTEM PARAMETERS" in s for s, _ in conn.statements)


def test_mcp_refuses_a_path_longer_than_the_varchar_column_holds():
    from pumice_server.mcp_tools import write_note
    from test_mcp_tools import FakeRepository, FakeWriter
    repo = FakeRepository()
    repo.max_path_bytes, repo.max_path_chars = None, 8
    with pytest.raises(ToolError):
        write_note(repo, "alice", "vault1", "123456789", "x", read_file=lambda *_: b"", write_file=FakeWriter())
    write_note(repo, "alice", "vault1", "12345678", "x", read_file=lambda *_: b"", write_file=FakeWriter())
