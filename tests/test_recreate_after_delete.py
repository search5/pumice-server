"""docs/specs/recreate-after-delete.md: a file made again at a path the server holds a deletion
record for (an editor reuses the lowest free "Untitled N" name) is uploaded, not deleted. Only an
old copy of the deleted file, which the deleting change never reached, is still removed."""

import hashlib

import pytest

from pumice_server import wire_types
from pumice_server.repository import SqlAlchemyMetadataRepository
from test_service_conditional_delete import delta, setup_vault, tombstone

EMPTY = hashlib.sha256(b"").hexdigest()


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


def live(path, mtime, content=b"", size=None):
    return wire_types.FileMeta(path=path, modified_at_ms=mtime, size_bytes=len(content) if size is None else size,
                               content_hash=hashlib.sha256(content).hexdigest(), is_deleted=False)


def cursor(repo, change_id):
    return {"synced_change_id": change_id, "synced_change_stamp": repo.get_change_stamp("alice", "vault1", change_id)}


def deleted_note(tmp_path, repo):
    """A vault whose note.md was synced and then deleted by another device. Returns the servicer,
    the cursor before the deletion (a device that had not seen it) and the deletion's own record."""
    servicer, note, _ = setup_vault(tmp_path, repo)
    before_deletion = repo.get_latest_change_id("alice", "vault1")
    delta(servicer, [tombstone()])  # an older client's delete: applied unconditionally
    assert not note.exists()
    row = repo.load_one("alice", "vault1", "note.md")
    assert row["is_deleted"] is True
    return servicer, before_deletion, row


def answered_with_deletion(response, path="note.md"):
    return [f for f in response.need_download if f.path == path and f.is_deleted]


def test_a_file_made_again_after_the_deletion_is_uploaded_not_deleted(tmp_path, repo):
    # The reported case: "Untitled 9" was deleted months ago, a new empty one is created now.
    servicer, _, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"] + 60_000)])
    assert "note.md" in response.need_upload
    assert answered_with_deletion(response) == []


def test_a_device_that_already_saw_the_deletion_uploads_even_with_an_older_clock(tmp_path, repo):
    # Its file can't be the deleted one: it had the deletion applied. The mtime may be anything.
    servicer, _, row = deleted_note(tmp_path, repo)
    seen = repo.get_latest_change_id("alice", "vault1")
    response = delta(servicer, [live("note.md", 1)], **cursor(repo, seen))
    assert "note.md" in response.need_upload
    assert answered_with_deletion(response) == []


def test_an_old_copy_the_deletion_never_reached_is_still_deleted(tmp_path, repo):
    servicer, before, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"] - 60_000)], **cursor(repo, before))
    assert [f.path for f in answered_with_deletion(response)] == ["note.md"]
    assert "note.md" not in response.need_upload


def test_an_older_client_without_a_cursor_still_gets_the_old_copy_deleted(tmp_path, repo):
    servicer, _, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"] - 60_000)])
    assert [f.path for f in answered_with_deletion(response)] == ["note.md"]
    assert "note.md" not in response.need_upload


def test_an_edit_made_after_the_deletion_is_kept_even_if_the_deletion_was_not_seen(tmp_path, repo):
    servicer, before, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"] + 1, b"edited later")], **cursor(repo, before))
    assert "note.md" in response.need_upload
    assert answered_with_deletion(response) == []


def test_the_same_time_keeps_the_file(tmp_path, repo):
    # Unclear which came first: never destroy a file on a tie.
    servicer, before, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"])], **cursor(repo, before))
    assert "note.md" in response.need_upload
    assert answered_with_deletion(response) == []


def test_a_cursor_from_another_database_is_not_trusted_as_having_seen_the_deletion(tmp_path, repo):
    # A restored database reissues change ids: a stamp that doesn't match counts as no cursor.
    servicer, _, row = deleted_note(tmp_path, repo)
    seen = repo.get_latest_change_id("alice", "vault1")
    response = delta(servicer, [live("note.md", row["modified_at_ms"] - 60_000)],
                     synced_change_id=seen, synced_change_stamp=-12345)
    assert [f.path for f in answered_with_deletion(response)] == ["note.md"]
    assert "note.md" not in response.need_upload


def test_a_never_synced_device_cursor_zero_has_seen_nothing(tmp_path, repo):
    servicer, _, row = deleted_note(tmp_path, repo)
    response = delta(servicer, [live("note.md", row["modified_at_ms"] - 60_000)], synced_change_id=0)
    assert [f.path for f in answered_with_deletion(response)] == ["note.md"]


def test_uploading_the_new_file_brings_the_path_back_and_the_next_delta_is_quiet(tmp_path, repo):
    servicer, _, row = deleted_note(tmp_path, repo)
    mtime = row["modified_at_ms"] + 60_000
    response = delta(servicer, [live("note.md", mtime, b"new note")])
    assert "note.md" in response.need_upload
    new_hash = hashlib.sha256(b"new note").hexdigest()
    ok, err = servicer.finalize_pushed_file("alice", "vault1", "note.md", b"new note", 8, mtime, new_hash, "dev", "user")
    assert (ok, err) == (True, "")
    stored = repo.load_one("alice", "vault1", "note.md")
    assert stored["is_deleted"] is False and stored["content_hash"] == new_hash
    assert (tmp_path / "vaults" / "alice" / "vault1" / "note.md").read_bytes() == b"new note"
    again = delta(servicer, [live("note.md", mtime, b"new note")])
    assert "note.md" not in again.need_upload
    assert [f.path for f in again.need_download] == []


def test_the_untitled_note_story_end_to_end(tmp_path, repo):
    # "Untitled 9.md" (empty) is synced, deleted on this device, and months later made again.
    servicer, note, _ = setup_vault(tmp_path, repo, content="")
    note.rename(note.with_name("무제 9.md"))
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    first = repo.load_one("alice", "vault1", "무제 9.md")
    assert first["content_hash"] == EMPTY
    synced = repo.get_latest_change_id("alice", "vault1")
    delta(servicer, [tombstone(path="무제 9.md", base_hash=EMPTY)], **cursor(repo, synced))
    assert repo.load_one("alice", "vault1", "무제 9.md")["is_deleted"] is True
    after_delete = repo.get_latest_change_id("alice", "vault1")
    new_note = live("무제 9.md", first["modified_at_ms"] + 90 * 24 * 3600 * 1000)
    response = delta(servicer, [new_note], **cursor(repo, after_delete))
    assert "무제 9.md" in response.need_upload
    assert answered_with_deletion(response, "무제 9.md") == []


def test_paths_without_a_deletion_record_are_judged_as_before(tmp_path, repo):
    servicer, note, server_hash = setup_vault(tmp_path, repo)
    row = repo.load_one("alice", "vault1", "note.md")
    same = wire_types.FileMeta(path="note.md", modified_at_ms=row["modified_at_ms"], size_bytes=row["size_bytes"],
                               content_hash=server_hash, is_deleted=False)
    response = delta(servicer, [same, live("only-here.md", 5, b"x")])
    assert "note.md" not in response.need_upload and response.need_download == []
    assert response.need_upload == ["only-here.md"]
