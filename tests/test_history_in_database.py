"""A note's history versions are rows in the database (history_contents), not .bak files; an older
release's .bak versions stay readable and `--migrate-history-to-db` moves the notes' into it."""

import os

import pytest

from pumice_server import history_policy, history_store, startup
from pumice_server.mcp_tools import ToolError, read_file_version
from pumice_server.repository import SqlAlchemyMetadataRepository


@pytest.fixture
def repo():
    return SqlAlchemyMetadataRepository("sqlite:///:memory:")


def _add(repo, path, content=None, backup_file_path="", owner="alice", vault="v"):
    repo.add_history(owner, vault, path, 1, len(content or b""), "h", backup_file_path, "dev", "user", content=content)
    return repo.get_history(owner, vault, path)[0]


def test_any_bytes_round_trip_through_the_database(repo):
    for payload in (b"", b"plain", "한글 노트\n".encode(), bytes(range(256)) * 4096):  # up to 1 MiB, not UTF-8
        row = _add(repo, "n.md", payload)
        assert row["backup_file_path"].startswith("db:")
        assert repo.get_history_content("alice", row["backup_file_path"]) == payload


def test_another_accounts_token_reads_nothing_and_a_path_is_never_a_token(repo):
    row = _add(repo, "n.md", b"secret")
    assert repo.get_history_content("bob", row["backup_file_path"]) is None
    assert repo.get_history_content("alice", "/etc/passwd") is None
    assert repo.get_history_content("alice", "db:") is None


def test_purging_a_vault_removes_its_versions_and_only_its(repo):
    mine = _add(repo, "n.md", b"mine", vault="v")
    other = _add(repo, "n.md", b"other", vault="w")
    assert repo.purge_vault("alice", "v") == []  # nothing for the caller to delete as a file
    assert repo.get_history_content("alice", mine["backup_file_path"]) is None
    assert repo.get_history_content("alice", other["backup_file_path"]) == b"other"


def test_only_notes_are_kept_and_the_machine_managed_ones_are_not():
    assert history_policy.is_history_kept_path("a/b.md") and history_policy.is_history_kept_path("A.MD")
    assert not history_policy.is_history_kept_path("pic.png")
    assert not history_policy.is_history_kept_path("doc.pdf")
    assert not history_policy.is_history_kept_path(".obsidian/plugins/x/README.md")
    assert not history_policy.is_history_kept_path(".obsidian/bookmarks.json")


def test_a_version_an_older_release_kept_as_a_file_is_still_read(repo, tmp_path):
    f = tmp_path / "1_old.bak"
    f.write_bytes(b"old release")
    row = _add(repo, "n.md", None, backup_file_path=str(f))
    assert history_store.read_backup(repo, "alice", row) == b"old release"
    f.unlink()
    assert history_store.read_backup(repo, "alice", row) is None
    assert history_store.read_backup(repo, "alice", {"backup_file_path": ""}) is None


def test_read_file_version_reads_a_database_version_and_says_when_it_is_gone(repo):
    row = _add(repo, "n.md", b"# hello")
    assert read_file_version(repo, "alice", row["history_id"])["content"] == "# hello"
    with repo._write() as conn:
        conn.execute(repo._history_contents.delete())
    with pytest.raises(ToolError, match="not there any more"):
        read_file_version(repo, "alice", row["history_id"])


def test_the_migration_moves_notes_and_leaves_the_files_and_everything_else(repo, tmp_path, monkeypatch):
    note = tmp_path / "1.bak"
    note.write_bytes(b"a note")
    image = tmp_path / "2.bak"
    image.write_bytes(b"png")
    big = tmp_path / "3.bak"
    big.write_bytes(b"0123456789")
    _add(repo, "n.md", None, backup_file_path=str(note))
    _add(repo, "pic.png", None, backup_file_path=str(image))
    _add(repo, "gone.md", None, backup_file_path=str(tmp_path / "missing.bak"))
    _add(repo, "big.md", None, backup_file_path=str(big))
    _add(repo, "already.md", b"in the db")
    repo.add_history("alice", "v", "n.md", 5, 0, "", "", "dev", "user", deleted=True)  # a deletion marker
    monkeypatch.setattr(history_policy, "HISTORY_MAX_BYTES", 8)

    counts = history_store.migrate_history_to_db(repo, batch_size=2)

    assert counts == {"moved": 1, "missing": 1, "too_big": 1, "other": 1, "already": 1, "failed": 0}
    moved = repo.get_history("alice", "v", "n.md")[-1]
    assert repo.get_history_content("alice", moved["backup_file_path"]) == b"a note"
    assert note.exists() and image.exists()  # the files stay for the operator to remove
    assert repo.get_history("alice", "v", "pic.png")[0]["backup_file_path"] == str(image)
    # Again: the moved row now counts as already in the database, nothing else changes.
    again = history_store.migrate_history_to_db(repo)
    assert again["moved"] == 0 and again["already"] == 2


def test_the_migration_flag_runs_it_and_stops_the_start(repo, tmp_path):
    f = tmp_path / "1.bak"
    f.write_bytes(b"a note")
    _add(repo, "n.md", None, backup_file_path=str(f))
    args = startup.parse_args(["--migrate-history-to-db", "--data-dir", str(tmp_path)])
    assert startup.prepare(args, repo) is False
    assert repo.get_history("alice", "v", "n.md")[0]["backup_file_path"].startswith("db:")


def test_a_note_at_the_size_limit_round_trips(repo):
    # The biggest version history keeps: it has to fit one statement on every database (MariaDB's
    # default packet is 16 MiB; CUBRID stores it as base64, a third larger).
    payload = (b"0123456789abcdef" * 1024) * 512  # 8 MiB
    assert len(payload) == history_policy.HISTORY_MAX_BYTES
    row = _add(repo, "big.md", payload)
    assert repo.get_history_content("alice", row["backup_file_path"]) == payload
