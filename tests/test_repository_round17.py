"""TDD for the repository-level items of review round 17 (pumice: conditional deletes).

Only SQLite runs here: the dialect-specific behavior (CUBRID's empty-string handling and index
catalog, PostgreSQL's session settings, MySQL's folding collations) is exercised by forcing the
dialect switches on a SQLite repository, or with fake connections.
"""

import pytest
from sqlalchemy import event, select

from pumice_server.repository import SqlAlchemyMetadataRepository


@pytest.fixture
def repo():
    r = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    r.init_db()
    return r


TOMB = {"path": "gone.md", "modified_at_ms": 5, "size_bytes": 0, "content_hash": "", "is_deleted": True}


# ─── 1. CUBRID: '' is stored as NULL (oracle_style_empty_string) ──────────────────────────────


def test_only_cubrid_gets_an_empty_string_sentinel():
    assert SqlAlchemyMetadataRepository._empty_sentinel_for("cubrid") == "\x1f"
    for other in ("sqlite", "postgresql", "mysql", "mariadb"):
        assert SqlAlchemyMetadataRepository._empty_sentinel_for(other) is None


def _raw(repo, table, column):
    with repo.engine.connect() as conn:
        return [r[0] for r in conn.execute(select(getattr(table.c, column)))]


def test_cubrid_stores_a_sentinel_for_empty_strings_and_reads_it_back_as_empty(repo):
    repo._empty_sentinel = "\x1f"  # as on CUBRID
    repo.save_one("alice", "v", "gone.md", TOMB)
    repo.record_change("alice", "v", "gone.md", TOMB)
    repo.record_journal_baseline("alice", "v")
    repo.add_history(owner_username="alice", vault_id="v", path="gone.md", modified_at_ms=5, size_bytes=0,
                     content_hash="", backup_file_path="", device_name="", user_name="", deleted=True)
    with repo.batch() as batch:
        batch.save_one("alice", "v", "b.md", dict(TOMB, path="b.md"))
        batch.save_all("alice", "v", {"c.md": dict(TOMB, path="c.md")})
        batch.record_change("alice", "v", "b.md", dict(TOMB, path="b.md"))
        batch.add_history(owner_username="alice", vault_id="v", path="b.md", modified_at_ms=5, size_bytes=0,
                          content_hash="", backup_file_path="", device_name="", user_name="", deleted=True)

    # Never '' in the database (CUBRID would make it NULL in a NOT NULL column) ...
    assert "" not in _raw(repo, repo._file_metadata, "content_hash")
    assert "" not in _raw(repo, repo._vault_change_log, "content_hash")
    for col in ("content_hash", "backup_file_path", "device_name", "user_name"):
        assert "" not in _raw(repo, repo._file_history, col), col
    # ... and '' everywhere it's read.
    assert repo.load_one("alice", "v", "gone.md")["content_hash"] == ""
    assert repo.load_all("alice", "v")["c.md"]["content_hash"] == ""
    with repo.batch() as batch:
        assert batch.load_one("alice", "v", "b.md")["content_hash"] == ""
    assert {c["path"]: c["content_hash"] for c in repo.get_changes_since("alice", "v", 0)} == {"gone.md": "", "b.md": ""}
    [h] = repo.get_history("alice", "v", "gone.md")
    assert (h["content_hash"], h["backup_file_path"], h["device_name"], h["user_name"]) == ("", "", "", "")
    assert repo.get_history_by_id("alice", h["history_id"])["backup_file_path"] == ""
    assert repo.find_live_file_by_content_hash("alice", "v", "") is None


def test_other_dialects_store_empty_strings_as_they_are(repo):
    repo.save_one("alice", "v", "gone.md", TOMB)
    assert _raw(repo, repo._file_metadata, "content_hash") == [""]


# ─── 2. PostgreSQL: lock_timeout reset before the connection goes back to the pool ────────────


class _FakePgConn:
    def __init__(self, fail_on=None):
        self.statements = []
        self.fail_on = fail_on

    def execute(self, stmt, *args):
        sql = str(stmt)
        self.statements.append(sql)
        if self.fail_on and sql.startswith(self.fail_on):
            raise RuntimeError("lock timeout")

        class R:
            def first(self_inner):
                return (True,) if "pg_try_advisory_lock" in sql else None
        return R()


def test_the_postgres_index_upgrade_resets_lock_timeout_afterwards():
    conn = _FakePgConn()
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    # Reset before the connection goes back to the pool -- only the advisory unlock comes after it.
    assert conn.statements[-2] == "RESET lock_timeout" and "pg_advisory_unlock" in conn.statements[-1]


def test_the_postgres_index_upgrade_resets_lock_timeout_even_when_the_build_fails():
    conn = _FakePgConn(fail_on="CREATE INDEX")
    with pytest.raises(RuntimeError):
        SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    # Reset before the connection goes back to the pool -- only the advisory unlock comes after it.
    assert conn.statements[-2] == "RESET lock_timeout" and "pg_advisory_unlock" in conn.statements[-1]


# ─── 6. CUBRID: an existing index is recognized, not logged as a failure ───────────────────────


def test_cubrid_checks_its_index_catalog_and_doesnt_recreate_an_existing_index(repo, caplog):
    repo._dialect_name = "cubrid"
    repo._cubrid_index_exists = lambda: True
    created = []
    repo._idx_change_log_path.create = lambda *a, **k: created.append(1)
    with caplog.at_level("ERROR"):
        repo._ensure_change_log_path_index()
    assert created == []
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_cubrids_already_exists_error_is_taken_as_done(repo, caplog, monkeypatch):
    import pumice_server.repository as repository_module
    repo._dialect_name = "cubrid"
    repo._cubrid_index_exists = lambda: False  # e.g. created by another instance meanwhile

    def no_reflection(*a, **k):
        raise NotImplementedError("no index reflection")

    monkeypatch.setattr(repository_module, "inspect", no_reflection)  # the message alone must tell

    def create(*a, **k):
        raise RuntimeError("Index idx_change_log_owner_vault_path already exist in class vault_change_log")

    repo._idx_change_log_path.create = create
    with caplog.at_level("ERROR"):
        repo._ensure_change_log_path_index()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_cubrid_creates_a_missing_index(repo):
    repo._dialect_name = "cubrid"
    repo._cubrid_index_exists = lambda: False
    created = []
    repo._idx_change_log_path.create = lambda *a, **k: created.append(1)
    repo._ensure_change_log_path_index()
    assert created == [1]


# ─── 7. latest change ids: one grouped query, per-path only where needed ──────────────────────


def _count_queries(repo):
    seen = []
    event.listen(repo.engine, "before_cursor_execute", lambda *a, **k: seen.append(a[2]))
    return seen


def test_latest_change_ids_take_one_grouped_query_for_many_paths(repo):
    for i in range(50):
        repo.record_change("alice", "v", f"n{i}.md", dict(TOMB, path=f"n{i}.md"))
    seen = _count_queries(repo)
    out = repo.get_paths_latest_change_ids("alice", "v", [f"n{i}.md" for i in range(50)] + ["never.md"])
    assert len(out) == 50 and "never.md" not in out
    assert len(seen) == 1


def test_a_spelling_the_database_hands_back_differently_falls_back_to_per_path_lookups(repo):
    repo.record_change("alice", "v", "café.md", dict(TOMB, path="café.md"))
    real = repo._grouped_latest_rows

    def folded(*args):
        rows = real(*args)
        return {"cafe.md" if p == "café.md" else p: v for p, v in rows.items()}  # an accent-insensitive collation

    repo._grouped_latest_rows = folded
    looked_up = []
    real_one = repo._latest_change_id_for

    def one(conn, owner, vault, p):
        looked_up.append(p)
        return real_one(conn, owner, vault, p)

    repo._latest_change_id_for = one
    out = repo.get_paths_latest_change_ids("alice", "v", ["café.md", "other.md"])
    assert "café.md" in out
    assert "café.md" in looked_up


def test_on_a_folding_collation_unmatched_paths_are_placed_by_key_not_looked_up_one_by_one(repo):
    from pumice_server.repository import make_path_key
    repo._path_key = make_path_key(True, False, True)  # as probed on a MySQL *_ci collation
    repo.record_change("alice", "v", "a.md", dict(TOMB, path="a.md"))
    looked_up = []
    real_one = repo._latest_change_id_for
    repo._latest_change_id_for = lambda conn, o, v, p: (looked_up.append(p), real_one(conn, o, v, p))[1]
    out = repo.get_paths_latest_change_ids("alice", "v", ["a.md", "b.md"])
    assert looked_up == [] and "a.md" in out and "b.md" not in out


