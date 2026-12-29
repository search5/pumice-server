"""publish_paths: the one gateway from request input to a path under a vault's published folder."""

import os

import pytest

from pumice_server import publish_paths
from pumice_server.publish_paths import InvalidPublishPath, resolve, vault_base


@pytest.fixture
def base(tmp_path):
    folder = tmp_path / "published" / "alice" / "vault1"
    folder.mkdir(parents=True)
    return str(folder)


def reason(base_folder, rel, **kwargs):
    with pytest.raises(InvalidPublishPath) as caught:
        resolve(base_folder, rel, **kwargs)
    return caught.value.reason


def test_a_plain_path_resolves_to_its_canonical_spelling(base):
    for sent in ("a.md", "./a.md", "x/../a.md", "x//../a.md"):
        target = resolve(base, sent)
        assert (target.rel, target.abs, target.base) == ("a.md", os.path.join(base, "a.md"), base)
    assert resolve(base, "notes/sub/../b.md").rel == "notes/b.md"


@pytest.mark.parametrize("sent", [5, None, ["a.md"], "a\x00b.md", "\ud800", "x" * 256 + ".md", "/".join(["d" * 100] * 50)])
def test_input_that_cant_be_a_path_is_refused_as_text(base, sent):
    assert reason(base, sent) == publish_paths.TEXT


def test_the_disk_limits_can_be_left_out_for_a_url_that_may_be_a_permalink(base):
    long_name = "가" * 90  # 270 bytes
    assert reason(base, long_name) == publish_paths.TEXT
    assert resolve(base, long_name, disk_limits=False).rel == long_name


@pytest.mark.parametrize("sent", [".upload-ab12", "d/.upload-ab12", "d/.upload-ab12/", "d/.upload-ab12/.", "d/x/../.upload-ab12"])
def test_a_staged_upload_name_is_refused_however_it_is_spelled(base, sent):
    assert reason(base, sent) == publish_paths.STAGING
    assert resolve(base, sent, staging_names=False).rel.endswith(".upload-ab12")  # a removal may still name it


@pytest.mark.parametrize("sent", ["../x.md", "../vault10/x.md", "a/../../x.md", "/etc/passwd", "../../bob/vault1/a.md"])
def test_a_path_that_leaves_the_vault_is_a_traversal(base, sent):
    assert reason(base, sent) == publish_paths.TRAVERSAL


def test_a_sibling_vault_that_shares_the_name_prefix_is_a_traversal(tmp_path):
    (tmp_path / "published" / "alice" / "a2").mkdir(parents=True)
    folder = str(tmp_path / "published" / "alice" / "a")
    os.makedirs(folder)
    assert reason(folder, "../a2/x.md") == publish_paths.TRAVERSAL


@pytest.mark.parametrize("sent", [".", "", "x/..", "./"])
def test_the_vaults_own_folder_names_no_file(base, sent):
    assert reason(base, sent) == publish_paths.BASE


def test_a_link_inside_the_vault_that_points_out_of_it_is_a_traversal(base, tmp_path):
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "s.md").write_text("secret")
    os.symlink(outside, os.path.join(base, "link"))
    assert reason(base, "link/s.md") == publish_paths.TRAVERSAL
    inside = tmp_path / "published" / "alice" / "vault1" / "real"
    inside.mkdir()
    os.symlink(inside, os.path.join(base, "alias"))
    assert resolve(base, "alias/n.md").rel == "alias/n.md"  # a link that stays inside is fine


class _Repo:
    def __init__(self, pads=False):
        self.pads_key_spaces = pads


@pytest.mark.parametrize("owner,vault", [("..", "v"), ("alice", ".."), ("alice", "a/b"), ("alice", ""), ("a/b", "v"), (None, "v")])
def test_owner_and_vault_must_be_plain_folder_names(tmp_path, owner, vault):
    with pytest.raises(InvalidPublishPath) as caught:
        vault_base(str(tmp_path), _Repo(), owner, vault)
    assert caught.value.reason == publish_paths.IDS


def test_ids_ending_in_a_space_are_refused_only_where_the_database_pads(tmp_path):
    assert vault_base(str(tmp_path), _Repo(pads=False), "alice", "vault1 ").endswith("vault1 ")
    with pytest.raises(InvalidPublishPath):
        vault_base(str(tmp_path), _Repo(pads=True), "alice", "vault1 ")
    assert vault_base(str(tmp_path), _Repo(), "alice", "vault1") == os.path.join(str(tmp_path), "published", "alice", "vault1")


def test_a_listing_can_leave_out_the_link_check(base, tmp_path):
    outside = tmp_path / "secret"
    outside.mkdir()
    os.symlink(outside, os.path.join(base, "link"))
    assert reason(base, "link/s.md") == publish_paths.TRAVERSAL
    assert resolve(base, "link/s.md", check_links=False).rel == "link/s.md"
