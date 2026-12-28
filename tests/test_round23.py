"""TDD for review round 23 (server runs as exactly one process).

1+2. No username canonicalization: a token names exactly the owner it was issued for, on every
     database ('Bob' never becomes 'bob'). (MySQL/MariaDB are utf8mb4 fresh installs only, so
     there's no case-insensitive owner data to merge.)
5. permalink stays a case-insensitive VARCHAR on MySQL/MariaDB (a prefix index keeps its index
   within InnoDB's limit).
6. The web vault-path helper refuses a trailing-space name where the keys pad, as the sync path does.
"""

import os

import pytest
from sqlalchemy import text

from test_service_conditional_delete import repo  # noqa: F401

MYSQL = ("mysql", "mariadb")


def _mysql_only(r):
    if r.engine.dialect.name not in MYSQL:
        pytest.skip("needs a real MySQL/MariaDB server")


def test_an_exact_database_never_maps_a_token_to_another_spelling(repo):  # noqa: F811
    # 'Bob' was deleted (his token stayed); 'bob' is someone else.
    repo.create_user("bob", "x")
    repo.create_device_token("tok", "Bob", "dev", 0)
    assert repo.get_device_token("tok")["username"] == "Bob"
    repo.init_db()  # a restart
    with repo.engine.connect() as conn:
        stored = conn.execute(text("SELECT username FROM device_tokens WHERE token = 'tok'")).scalar()
    assert stored == "Bob"


def test_permalink_is_a_varchar_with_a_prefix_index_on_mysql(repo):  # noqa: F811
    from sqlalchemy.dialects import mysql
    from sqlalchemy.schema import CreateIndex, CreateTable
    ddl = str(CreateTable(repo._published_files).compile(dialect=mysql.dialect()))
    line = [ln for ln in ddl.splitlines() if "permalink" in ln][0]
    assert "VARCHAR(500)" in line and "VARBINARY" not in line, line
    ix = [i for i in repo._published_files.indexes if i.name == "idx_published_files_permalink"][0]
    assert "permalink(" in str(CreateIndex(ix).compile(dialect=mysql.dialect()))


def test_a_permalink_lookup_ignores_case_on_mysql_as_before(repo):  # noqa: F811
    _mysql_only(repo)
    repo.add_published_file("alice", "v", "a.md", "h", permalink="my-page", updated_at_ms=1)
    found = repo.get_published_file_by_permalink("alice", "v", "My-Page")
    assert found is not None and found["path"] == "a.md"


def test_the_web_vault_path_refuses_a_trailing_space_where_keys_pad(tmp_path):
    from pumice_server import web

    class Repo:
        pads_key_spaces = True

    with pytest.raises(ValueError):
        web.get_vault_path(str(tmp_path), "alice", "v ", repository=Repo())
    assert web.get_vault_path(str(tmp_path), "alice", "v", repository=Repo()).endswith(os.sep + "v")


# ─── round 24, item 6: the env admin's token uses the users row's spelling ─────────────────────

def test_env_admin_login_issues_the_token_under_the_users_rows_spelling(monkeypatch):
    from types import SimpleNamespace
    from pumice_server import web
    issued = []
    users = {"admin": {"username": "admin", "password_hash": web.hash_password("x"), "is_admin": True}}

    class Repo:
        def get_user_by_username(self, name):
            return users.get(name.lower())  # like a case-insensitive users table

        def create_device_token(self, token, username, device, at):
            issued.append(username)

    monkeypatch.setattr(web, "set_session_cookie", lambda request, token: None)
    monkeypatch.setenv("ADMIN_USER", "Admin")
    monkeypatch.setenv("ADMIN_PASSWORD", "secret")
    request = SimpleNamespace(json_body={"username": "Admin", "password": "secret"}, repository=Repo())
    result = web.user_login_view(request)
    assert issued == ["admin"]
    assert result["username"] == "admin" and result["is_admin"] is True


def test_the_admin_is_recognized_by_the_users_rows_spelling(monkeypatch):
    from types import SimpleNamespace
    from pumice_server import web

    class Repo:
        def get_device_token(self, token):
            return {"username": "admin"}

        def get_user_by_username(self, name):
            return {"username": "admin"} if name.lower() == "admin" else None

    monkeypatch.setenv("ADMIN_USER", "Admin")
    monkeypatch.setattr(web, "extract_token", lambda request: "tok")
    request = SimpleNamespace(repository=Repo())
    assert web.get_authenticated_user(request)["is_admin"] is True
    assert web.DeviceTokenSecurityPolicy().identity(request)["is_admin"] is True


def test_without_a_users_row_the_env_spelling_is_the_admin(monkeypatch):
    from types import SimpleNamespace
    from pumice_server import web

    class Repo:
        def get_device_token(self, token):
            return {"username": "Admin"}

        def get_user_by_username(self, name):
            return None

    monkeypatch.setenv("ADMIN_USER", "Admin")
    monkeypatch.setattr(web, "extract_token", lambda request: "tok")
    assert web.get_authenticated_user(SimpleNamespace(repository=Repo()))["is_admin"] is True


# ─── round 24, item 7: a share is found under the owner's users-row spelling ───────────────────

def test_a_share_lookup_uses_the_owners_users_row_spelling(repo, monkeypatch):  # noqa: F811
    repo.create_user("alice", "x")
    repo.create_user("carol", "y")
    _set_email(repo, "carol", "carol@example.com")
    repo.add_vault_share("alice", "v", "carol@example.com")
    real = repo.get_user_by_username
    # A users table that matches case-insensitively (MySQL/MariaDB): 'Alice' finds 'alice'.
    monkeypatch.setattr(repo, "get_user_by_username", lambda n: real(n.lower()) if n.lower() == "alice" else real(n))
    assert repo.resolve_vault_owner("carol", "Alice", "v") == "alice"


def test_on_an_exact_users_table_another_spelling_finds_no_share(repo):  # noqa: F811
    from pumice_server.repository import VaultAccessDenied
    if repo.engine.dialect.name in MYSQL:
        pytest.skip("MySQL/MariaDB's users table matches case-insensitively: 'Alice' is alice there")
    repo.create_user("alice", "x")
    repo.create_user("carol", "y")
    _set_email(repo, "carol", "carol@example.com")
    repo.add_vault_share("alice", "v", "carol@example.com")
    with pytest.raises(VaultAccessDenied):
        repo.resolve_vault_owner("carol", "Alice", "v")


def _set_email(repo, username, email):
    with repo.engine.begin() as conn:
        conn.execute(repo._users.update().where(repo._users.c.username == username).values(email=email))
