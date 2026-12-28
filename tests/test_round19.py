"""TDD for review round 19 (items 2 and 6): history restore keeps a backslash as part of the
file name (as uploads and the scan do), and every vault-path helper refuses vault ids that
escape the owner's folder."""

import asyncio
import os

import pytest

from pumice_server import wire_types
from pumice_server.web import get_vault_path
from test_service_conditional_delete import FakeContext, repo, setup_vault  # noqa: F401  (repo is a fixture)


def test_a_history_restore_keeps_a_backslash_in_the_file_name(tmp_path, repo):  # noqa: F811
    # On POSIX a backslash is an ordinary filename character: uploads and the scan keep it, so
    # the restore must too (not turn notes\x.md into notes/x.md).
    servicer, note, _ = setup_vault(tmp_path, repo)
    odd = note.parent / "notes\\x.md"
    odd.write_text("v1")
    servicer._scan_and_merge(str(note.parent), "alice", "vault1")
    [entry] = repo.get_history("alice", "vault1", "notes\\x.md")[:1]
    # Replaced, as every vault write does (the first-scan backup is a hard link to the old inode).
    tmp = note.parent / "v2.tmp"
    tmp.write_text("v2")
    os.replace(tmp, odd)

    request = wire_types.RestoreHistoryRequest(vault_id="vault1", path="", history_id=entry["history_id"])
    response = asyncio.run(servicer.RestoreHistoryVersion(request, FakeContext()))

    assert response.ok is True
    assert odd.read_text() == "v1"
    assert not (note.parent / "notes").exists()
    assert repo.load_one("alice", "vault1", "notes/x.md") is None


@pytest.mark.parametrize("bad", ["../alice2/v", ".", "..", "v/../../alice2/v", "", "a/b"])
def test_the_web_vault_path_helper_refuses_ids_that_leave_the_owners_folder(tmp_path, bad):
    (tmp_path / "vaults" / "alice2" / "v").mkdir(parents=True)
    with pytest.raises(ValueError):
        get_vault_path(str(tmp_path), "alice", bad)


def test_the_web_vault_path_helper_resolves_a_plain_id(tmp_path):
    path = get_vault_path(str(tmp_path), "alice", "notes")
    assert path == os.path.abspath(os.path.join(str(tmp_path), "vaults", "alice", "notes"))
