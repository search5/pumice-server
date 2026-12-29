"""docs/specs/profile-email-locked.md: the profile email is set when an admin creates the account;
the self-service profile update can't change it (vault shares and site invitations match by it)."""

import json

import pytest

from pumice_server import web
from pumice_server.repository import SqlAlchemyMetadataRepository


@pytest.fixture
def repo(monkeypatch):
    monkeypatch.setenv("ADMIN_USER", "root")
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.create_user("root", "x", name="Root", email="root@example.com", is_admin=True)
    r.create_user("alice", "old-hash", name="Alice", email="Alice@Example.com", is_admin=False)
    r.create_user("noemail", "old-hash", name="No Email", email=None, is_admin=False)
    return r


class Req:
    def __init__(self, repo, username, body):
        self.repository = repo
        self.identity = {"username": username}
        self.json_body = body


def _call(repo, username, body):
    response = web.user_profile_update_view(Req(repo, username, body))
    if hasattr(response, "status_code"):
        return response.status_code, json.loads(response.body)
    return 200, response


def _user(repo, username):
    return repo.get_user_by_username(username)


def test_a_different_email_is_refused_and_changes_nothing_at_all(repo):
    before = _user(repo, "alice")
    status, body = _call(repo, "alice", {"name": "Mallory", "email": "victim@example.com", "password": "new-password"})
    assert status == 400 and "can't be changed" in body["error"]
    after = _user(repo, "alice")
    assert after["email"] == before["email"] and after["name"] == "Alice"
    assert after["password_hash"] == before["password_hash"]  # not the password either


@pytest.mark.parametrize("email", ["Alice@Example.com", "alice@example.com", "  ALICE@EXAMPLE.COM ", None])
def test_the_same_email_or_none_still_updates_the_name_and_password(repo, email):
    body = {"name": "Alice B", "password": "new-password"}
    if email is not None:
        body["email"] = email
    status, result = _call(repo, "alice", body)
    assert status == 200 and result["ok"] is True
    user = _user(repo, "alice")
    assert user["name"] == "Alice B"
    assert user["email"] == "Alice@Example.com"  # the stored value, not the request's spelling
    assert user["password_hash"] != "old-hash"


def test_an_account_without_an_email_can_still_change_its_name(repo):
    assert _call(repo, "noemail", {"name": "New Name", "email": ""})[0] == 200
    assert _user(repo, "noemail")["name"] == "New Name"
    status, body = _call(repo, "noemail", {"name": "New Name", "email": "someone@example.com"})
    assert status == 400 and not _user(repo, "noemail").get("email")


def test_a_name_is_still_required(repo):
    assert _call(repo, "alice", {"email": "alice@example.com"})[0] == 400


def test_the_default_admin_account_still_cant_edit_its_profile(repo):
    status, body = _call(repo, "root", {"name": "x", "email": "root@example.com"})
    assert status == 400 and "default system administrator" in body["error"]


def test_the_dashboards_email_field_is_read_only():
    import pathlib
    template = (pathlib.Path(web.__file__).parent / "templates" / "dashboard.jinja2").read_text(encoding="utf-8")
    line = next(l for l in template.splitlines() if 'id="mypageEmail"' in l)
    assert " readonly" in line
