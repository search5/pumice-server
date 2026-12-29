"""docs/specs/mcp-live-change-notify.md: a note changed by an MCP tool is pushed live to the vault's
connected devices through the same ChangeNotifier the sync service uses."""

import asyncio

import pytest

from pumice_server.change_notifier import ChangeNotifier
from pumice_server.mcp_resource import McpResource
from pumice_server.mcp_tools import ToolError, delete_note, rename_note, write_note
from pumice_server.repository import SqlAlchemyMetadataRepository
from test_mcp_tools import FakeDeleter, FakeMover, FakeRepository, FakeWriter


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, owner, vault_id, meta):
        self.calls.append((owner, vault_id, dict(meta)))


def _read_empty(*_):
    return b""


def test_write_note_notifies_once_with_the_saved_note():
    repo, notify = FakeRepository(), Recorder()
    write_note(repo, "alice", "vault1", "a.md", "hello", read_file=_read_empty, write_file=FakeWriter(), notify=notify)
    [(owner, vault_id, meta)] = notify.calls
    assert (owner, vault_id, meta["path"], meta["is_deleted"]) == ("alice", "vault1", "a.md", False)
    assert meta["content_hash"] == repo.load_one("alice", "vault1", "a.md")["content_hash"]


def test_delete_note_notifies_the_deletion():
    repo, notify = FakeRepository(), Recorder()
    repo.seed_file("alice", "vault1", "a.md", modified_at_ms=1, size_bytes=10, content_hash="h1")
    delete_note(repo, "alice", "vault1", "a.md", delete_file=FakeDeleter(deleted_at_ms=999), notify=notify)
    [(_, _, meta)] = notify.calls
    assert (meta["path"], meta["is_deleted"], meta["modified_at_ms"], meta["content_hash"]) == ("a.md", True, 999, "")


def test_rename_note_notifies_the_old_path_gone_then_the_new_path():
    repo, notify = FakeRepository(), Recorder()
    repo.seed_file("alice", "vault1", "a.md", content_hash="h1", size_bytes=10, modified_at_ms=5)
    rename_note(repo, "alice", "vault1", "a.md", "b.md", move_file=FakeMover(), notify=notify)
    assert [(m["path"], m["is_deleted"]) for _, _, m in notify.calls] == [("a.md", True), ("b.md", False)]
    assert notify.calls[1][2]["content_hash"] == "h1"


def test_a_refused_tool_notifies_nothing():
    repo, notify = FakeRepository(), Recorder()
    with pytest.raises(ToolError):
        delete_note(repo, "alice", "vault1", "missing.md", delete_file=FakeDeleter(), notify=notify)
    with pytest.raises(ToolError):
        rename_note(repo, "alice", "vault1", "missing.md", "b.md", move_file=FakeMover(), notify=notify)
    assert notify.calls == []


def test_a_notifier_that_raises_never_changes_the_tools_result(caplog):
    def broken(*_):
        raise RuntimeError("reactor gone")

    repo = FakeRepository()
    result = write_note(repo, "alice", "vault1", "a.md", "hello", read_file=_read_empty, write_file=FakeWriter(), notify=broken)
    assert result["path"] == "a.md" and repo.load_one("alice", "vault1", "a.md") is not None
    assert "live change notification" in caplog.text


def test_the_resource_pushes_a_tool_change_to_a_subscribed_device(tmp_path):
    repo = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    notifier = ChangeNotifier()
    resource = McpResource(repo, str(tmp_path), change_notifier=notifier)
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    pushed, other_vault = [], []
    notifier.subscribe("alice", "vault1", pushed.append)
    notifier.subscribe("alice", "vault2", other_vault.append)

    asyncio.run(resource._call_tool(repo, "alice", "write_note", {"vault_id": "vault1", "path": "n.md", "content": "hi"}))
    asyncio.run(resource._call_tool(repo, "alice", "rename_note", {"vault_id": "vault1", "old_path": "n.md", "new_path": "m.md"}))
    asyncio.run(resource._call_tool(repo, "alice", "delete_note", {"vault_id": "vault1", "path": "m.md"}))

    assert [(m["path"], m["is_deleted"]) for m in pushed] == [
        ("n.md", False), ("n.md", True), ("m.md", False), ("m.md", True)]
    assert other_vault == []  # only that vault's devices


def test_without_a_notifier_the_tools_work_as_before(tmp_path):
    repo = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    resource = McpResource(repo, str(tmp_path))
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    result = asyncio.run(resource._call_tool(repo, "alice", "write_note", {"vault_id": "vault1", "path": "n.md", "content": "hi"}))
    assert result["path"] == "n.md"
