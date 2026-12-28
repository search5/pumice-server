"""TDD for the shared vault write lock (pumice: conditional deletes).

A conditional delete checks the file and then removes it; every other writer of the vault
(uploads, history restore, MCP write/delete/rename, the scan) has to take the same lock, or one
can land between the check and the remove. One lock per vault, never one per path.
"""

import threading

from pumice_server import path_locks
from pumice_server.mcp_tools import delete_note, rename_note, write_note
from test_mcp_tools import FakeDeleter, FakeRepository, FakeWriter


def blocks_while_held(fn, *paths):
    done = threading.Event()
    with path_locks.path_lock("alice", "vault1", *paths):
        t = threading.Thread(target=lambda: (fn(), done.set()))
        t.start()
        blocked = not done.wait(0.3)
    t.join(5)
    return blocked and done.is_set()


def _runs_while_held(holder, fn):
    """True if fn() completes in another thread while `holder` (a context manager) is held."""
    done = threading.Event()

    def run():
        fn()
        done.set()

    with holder:
        threading.Thread(target=run, daemon=True).start()
        ran = done.wait(0.3)
    done.wait(2)
    return ran


def _take(ctx):
    def fn():
        with ctx():
            pass
    return fn


def test_different_paths_of_a_vault_dont_wait_for_each_other():
    assert _runs_while_held(path_locks.path_lock("alice", "vault1", "a.md"),
                            _take(lambda: path_locks.path_lock("alice", "vault1", "b.md")))


def test_the_same_path_waits():
    assert not _runs_while_held(path_locks.path_lock("alice", "vault1", "a.md"),
                                _take(lambda: path_locks.path_lock("alice", "vault1", "a.md")))


def test_differently_written_paths_of_one_file_share_a_lock():
    for other in ("notes//a.md", "./notes/a.md", "/notes/a.md", "notes\\a.md", "Notes/A.md"):
        assert not _runs_while_held(path_locks.path_lock("alice", "vault1", "notes/a.md"),
                                    _take(lambda: path_locks.path_lock("alice", "vault1", other))), other


def test_the_vault_lock_excludes_every_path_lock_both_ways():
    # The scan's save rewrites every path's metadata.
    assert not _runs_while_held(path_locks.vault_lock("alice", "vault1"),
                                _take(lambda: path_locks.path_lock("alice", "vault1", "x.md")))
    assert not _runs_while_held(path_locks.path_lock("alice", "vault1", "x.md"),
                                _take(lambda: path_locks.vault_lock("alice", "vault1")))


def test_another_vault_isnt_blocked():
    assert _runs_while_held(path_locks.vault_lock("alice", "vault1"),
                            _take(lambda: path_locks.vault_lock("alice", "vault2")))


def test_several_paths_are_taken_in_one_order_whatever_order_they_are_given_in():
    paths = [f"p{i}.md" for i in range(6)]
    assert path_locks._ordered_keys(paths) == path_locks._ordered_keys(list(reversed(paths)))


def test_no_lock_is_kept_once_nobody_holds_or_waits_for_it():
    for i in range(200):
        with path_locks.path_lock("alice", "cleanup-vault", f"note-{i}.md"):
            pass
    with path_locks.vault_lock("alice", "cleanup-vault"):
        pass
    assert ("alice", "cleanup-vault") not in path_locks._VAULT_LOCKS


def test_reentrant_for_the_holding_thread():
    done = threading.Event()

    def nested():
        with path_locks.path_lock("reentrancy-probe", "v", "p.md"):
            with path_locks.path_lock("reentrancy-probe", "v", "p.md", "q.md"):
                pass
        with path_locks.vault_lock("reentrancy-probe", "v"):
            with path_locks.vault_lock("reentrancy-probe", "v"):
                with path_locks.path_lock("reentrancy-probe", "v", "p.md"):
                    done.set()

    threading.Thread(target=nested, daemon=True).start()  # a deadlock must fail the test, not hang it
    assert done.wait(2)


def test_taking_the_vault_lock_while_holding_a_path_lock_is_refused_not_a_deadlock():
    outcome = []

    def attempt():
        with path_locks.path_lock("upgrade-probe", "v", "p.md"):
            try:
                with path_locks.vault_lock("upgrade-probe", "v"):
                    outcome.append("taken")
            except RuntimeError:
                outcome.append("refused")

    t = threading.Thread(target=attempt, daemon=True)  # a deadlock must fail the test, not hang it
    t.start()
    t.join(2)
    assert outcome == ["refused"]


def test_mcp_write_note_takes_the_paths_lock():
    repo = FakeRepository()
    fn = lambda: write_note(repo, "alice", "vault1", "a.md", "x", read_file=lambda *_: b"", write_file=FakeWriter())
    assert blocks_while_held(fn, "a.md")


def test_mcp_delete_note_takes_the_paths_lock():
    repo = FakeRepository()
    repo.seed_file("alice", "vault1", "a.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    fn = lambda: delete_note(repo, "alice", "vault1", "a.md", delete_file=FakeDeleter(deleted_at_ms=9))
    assert blocks_while_held(fn, "a.md")


def test_mcp_rename_note_takes_both_paths_locks():
    repo = FakeRepository()
    repo.seed_file("alice", "vault1", "a.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    fn = lambda: rename_note(repo, "alice", "vault1", "a.md", "b.md", move_file=lambda *_: {})
    assert blocks_while_held(fn, "b.md")


def test_mcp_write_note_derives_the_e2ee_key_before_taking_the_lock(monkeypatch):
    # The KDF is deliberately slow; it touches no vault state.
    import pumice_server.mcp_tools as mcp_tools
    held = []

    def derive_key(password, vault_id):
        got = threading.Event()

        def probe():
            with path_locks.path_lock("alice", "vault1", "a.md"):
                got.set()

        threading.Thread(target=probe, daemon=True).start()
        held.append(not got.wait(0.2))
        return b"k" * 32

    monkeypatch.setattr(mcp_tools, "derive_key", derive_key)
    monkeypatch.setattr(mcp_tools, "encrypt", lambda data, key: data)
    write_note(FakeRepository(), "alice", "vault1", "a.md", "x", read_file=lambda *_: b"", write_file=FakeWriter(), e2ee_password="pw")
    assert held == [False]


def test_a_fresh_postgres_install_creates_the_index_in_create_all_without_concurrently():
    # CONCURRENTLY can't run inside create_all's transaction.
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.schema import CreateIndex
    from pumice_server.repository import SqlAlchemyMetadataRepository
    repo = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    assert "CONCURRENTLY" not in str(CreateIndex(repo._idx_change_log_path).compile(dialect=postgresql.dialect()))


class _FakePgConn:
    def __init__(self, valid):
        self.valid = valid
        self.statements = []

    def execute(self, stmt, *args):
        sql = str(stmt)
        self.statements.append(sql)
        valid = self.valid

        class R:
            def first(self_inner):
                if "pg_try_advisory_lock" in sql:
                    return (True,)  # this instance does the upgrade (see test_round18)
                return None if valid is None else (valid,)
        return R()


def test_an_upgrade_on_postgres_builds_the_index_concurrently():
    from pumice_server.repository import SqlAlchemyMetadataRepository
    conn = _FakePgConn(valid=None)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    creates = [s for s in conn.statements if s.startswith("CREATE INDEX")]
    assert creates and "CONCURRENTLY" in creates[0] and "IF NOT EXISTS" in creates[0]
    assert not any(s.startswith("DROP") for s in conn.statements)


def test_an_invalid_index_left_by_a_failed_build_is_dropped_and_rebuilt():
    from pumice_server.repository import SqlAlchemyMetadataRepository
    conn = _FakePgConn(valid=False)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    kinds = [s.split()[0] for s in conn.statements if s.split()[0] in ("DROP", "CREATE")]
    assert kinds == ["DROP", "CREATE"]
    assert "CONCURRENTLY" in [s for s in conn.statements if s.startswith("DROP")][0]


def test_mcp_rename_note_leaves_a_tombstone_at_the_old_path():
    # Otherwise a device still holding the old file is asked to upload it (a duplicate).
    repo = FakeRepository()
    repo.seed_file("alice", "vault1", "a.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    rename_note(repo, "alice", "vault1", "a.md", "b.md", move_file=lambda *_: {})
    assert repo.load_one("alice", "vault1", "a.md")["is_deleted"] is True
    assert repo.load_one("alice", "vault1", "b.md")["is_deleted"] is False


def test_renaming_onto_a_tombstoned_path_relabels_the_metadata_without_a_key_clash():
    from pumice_server.repository import SqlAlchemyMetadataRepository
    repo = SqlAlchemyMetadataRepository("sqlite:///:memory:")
    repo.init_db()
    repo.save_one("alice", "vault1", "x.md", {"path": "x.md", "modified_at_ms": 1, "size_bytes": 0, "content_hash": "", "is_deleted": True})
    repo.save_one("alice", "vault1", "y.md", {"path": "y.md", "modified_at_ms": 2, "size_bytes": 1, "content_hash": "h", "is_deleted": False})
    repo.migrate_history_on_rename("alice", "vault1", "y.md", "x.md")
    moved = repo.load_one("alice", "vault1", "x.md")
    assert moved["is_deleted"] is False and moved["content_hash"] == "h"


def test_a_case_only_mcp_rename_still_tombstones_the_old_spelling():
    # A case-sensitive device (Linux, Android) holds both spellings apart: without it the old one
    # is uploaded back as a duplicate. (Case-insensitive devices apply the delete before the
    # download, and never delete through the adapter outside the config dir.)
    repo = FakeRepository()
    repo.seed_file("alice", "vault1", "Note.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    rename_note(repo, "alice", "vault1", "Note.md", "note.md", move_file=lambda *_: {})
    assert repo.load_one("alice", "vault1", "Note.md")["is_deleted"] is True
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_mcp_rename_stores_and_journals_the_same_tombstone():
    repo = FakeRepository()
    repo.seed_file("alice", "vault1", "a.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    rename_note(repo, "alice", "vault1", "a.md", "b.md", move_file=lambda *_: {})
    journaled = [m for (_o, _v, p, m) in repo.record_change_calls if p == "a.md"][0]
    stored = repo.load_one("alice", "vault1", "a.md")
    assert stored["modified_at_ms"] == journaled["modified_at_ms"]


def test_an_interrupted_wait_for_the_vault_lock_leaves_the_vault_usable():
    # Otherwise a waiting-writer count left behind blocks every later path lock of the vault.
    holder_in, release = threading.Event(), threading.Event()

    def hold():
        with path_locks.path_lock("interrupt-probe", "v", "p.md"):
            holder_in.set()
            release.wait(5)

    threading.Thread(target=hold, daemon=True).start()
    assert holder_in.wait(2)
    vl = path_locks._VAULT_LOCKS[("interrupt-probe", "v")]
    real_wait = vl.cond.wait

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    vl.cond.wait = interrupted
    outcome = []

    def try_vault():
        try:
            with path_locks.vault_lock("interrupt-probe", "v"):
                outcome.append("taken")
        except KeyboardInterrupt:
            outcome.append("interrupted")

    t = threading.Thread(target=try_vault, daemon=True)
    t.start()
    t.join(2)
    vl.cond.wait = real_wait
    release.set()
    assert outcome == ["interrupted"]
    assert _runs_while_held(path_locks.path_lock("other", "v2", "x.md"),
                            _take(lambda: path_locks.path_lock("interrupt-probe", "v", "q.md")))


def test_the_postgres_index_check_is_scoped_to_the_current_schema():
    from pumice_server.repository import SqlAlchemyMetadataRepository
    conn = _FakePgConn(valid=None)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    assert any("to_regclass" in s for s in conn.statements)


class _CaseInsensitiveRepository(FakeRepository):
    # Like MySQL's default *_ci collation: "Note.md" and "note.md" are one key.
    def _k(self, path):
        return path.casefold()

    def seed_file(self, owner, vault, path, **kw):
        super().seed_file(owner, vault, path, **kw)
        files = self._files[(owner, vault)]
        files[self._k(path)] = files.pop(path)

    def load_one(self, owner, vault, path):
        return self._files.get((owner, vault), {}).get(self._k(path))

    def save_one(self, owner, vault, path, meta):
        self._files.setdefault((owner, vault), {})[self._k(path)] = dict(meta)

    def migrate_history_on_rename(self, owner, vault, old_path, new_path):
        files = self._files.get((owner, vault), {})
        row = files.pop(self._k(old_path), None)
        if row is not None:
            files[self._k(new_path)] = dict(row, path=new_path)


def test_a_case_only_mcp_rename_on_a_case_insensitive_database_keeps_the_note_live():
    repo = _CaseInsensitiveRepository()
    repo.seed_file("alice", "vault1", "Note.md", modified_at_ms=1, size_bytes=1, content_hash="h")
    rename_note(repo, "alice", "vault1", "Note.md", "note.md", move_file=lambda *_: {})
    assert repo.load_one("alice", "vault1", "note.md")["is_deleted"] is False


def test_mcp_note_paths_are_normalized_and_checked():
    import pytest
    from pumice_server.mcp_tools import ToolError
    repo = FakeRepository()
    write_note(repo, "alice", "vault1", "./notes//a.md", "x", read_file=lambda *_: b"", write_file=FakeWriter())
    assert repo.load_one("alice", "vault1", "notes/a.md") is not None
    assert repo.load_one("alice", "vault1", "./notes//a.md") is None
    for bad in ("../x.md", ""):
        with pytest.raises(ToolError):
            write_note(repo, "alice", "vault1", bad, "x", read_file=lambda *_: b"", write_file=FakeWriter())


def test_mcp_write_replaces_the_note_in_one_step(tmp_path, monkeypatch):
    # Never removed first: a failed move leaves the old note as it was.
    import pumice_server.mcp_resource as mcp_resource_module
    from pumice_server.mcp_resource import McpResource
    resource = McpResource(FakeRepository(), str(tmp_path))
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    (vault / "a.md").write_bytes(b"old")
    monkeypatch.setattr(mcp_resource_module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("EXDEV")))
    import pytest
    with pytest.raises(OSError):
        resource._write_vault_file("alice", "vault1", "a.md", b"new")
    assert (vault / "a.md").read_bytes() == b"old"


def test_the_temp_sweep_survives_a_vault_folder_vanishing_mid_walk(tmp_path, monkeypatch):
    import os as os_module
    from pumice_server import temp_gc as main_module
    (tmp_path / "vaults" / "alice" / "v").mkdir(parents=True)
    real_listdir = os_module.listdir

    def listdir(p):
        if str(p).endswith("alice"):
            raise FileNotFoundError(p)
        return real_listdir(p)

    monkeypatch.setattr(main_module.os, "listdir", listdir)
    main_module.clean_temp_files(str(tmp_path))  # must not raise (it would stop the LoopingCall)


def test_the_abstract_repository_declares_the_journal_baseline():
    from pumice_server.repository import MetadataRepository
    assert "record_journal_baseline" in MetadataRepository.__abstractmethods__


def test_the_temp_sweep_cleans_the_shared_temp_dir_and_data_tmp(tmp_path):
    import os as os_module
    from pumice_server import temp_gc
    shared = tmp_path / "vaults" / ".pumice-tmp"
    shared.mkdir(parents=True)
    (tmp_path / "tmp").mkdir()
    old1, old2, fresh = shared / "upload-old", tmp_path / "tmp" / "x", shared / "upload-fresh"
    for f in (old1, old2, fresh):
        f.write_text("x")
    os_module.utime(old1, (1000, 1000))
    os_module.utime(old2, (1000, 1000))
    temp_gc.clean_temp_files(str(tmp_path))
    assert not old1.exists() and not old2.exists() and fresh.exists()


def test_the_temp_sweep_leaves_a_users_own_folder_of_that_name_alone(tmp_path):
    import os as os_module
    from pumice_server import temp_gc
    mine = tmp_path / "vaults" / "alice" / "v" / ".pumice-tmp"
    mine.mkdir(parents=True)
    note = mine / "old-note.md"
    note.write_text("mine")
    os_module.utime(note, (1000, 1000))
    temp_gc.clean_temp_files(str(tmp_path))
    assert note.exists()


def test_mcp_rename_and_write_into_a_server_temp_dir_are_refused(tmp_path):
    import pytest
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tools import ToolError
    resource = McpResource(FakeRepository(), str(tmp_path))
    vault = tmp_path / "vaults" / "alice" / "vault1"
    vault.mkdir(parents=True)
    (vault / "a.md").write_bytes(b"note")
    marked = vault / "sub" / ".pumice-tmp-abc"  # a fallback temp dir the server made (marked)
    marked.mkdir(parents=True)
    (marked / ".pumice-owned").write_text("")
    with pytest.raises(ToolError):
        resource._move_vault_file("alice", "vault1", "a.md", "sub/.pumice-tmp-abc/a.md")
    with pytest.raises(ToolError):
        resource._write_vault_file("alice", "vault1", "x/.pumice-owned", b"x")
    assert (vault / "a.md").exists()


def test_only_the_lock_taking_mcp_tools_go_through_the_vault_slots():
    from pumice_server.mcp_resource import _uses_vault_slots
    assert _uses_vault_slots("write_note", {"vault_id": "v"}) is True
    assert _uses_vault_slots("rename_note", {"vault_id": "v"}) is True
    assert _uses_vault_slots("read_note", {"vault_id": "v"}) is False
    assert _uses_vault_slots("write_note", {"vault_id": {"not": "a string"}}) is False


def test_the_periodic_temp_sweep_runs_off_the_reactor_thread(tmp_path, monkeypatch):
    from pumice_server import temp_gc
    calls = []
    monkeypatch.setattr(temp_gc, "_defer_to_thread", lambda fn, *a: calls.append((fn, a)) or "deferred")
    assert temp_gc.periodic_sweep(str(tmp_path))() == "deferred"
    assert calls == [(temp_gc.clean_temp_files, (str(tmp_path),))]


def test_a_cancelled_callers_slot_stays_taken_until_its_thread_really_ends(monkeypatch):
    import asyncio
    from pumice_server import vault_slots
    monkeypatch.setattr(vault_slots, "SLOTS_PER_VAULT", 1)
    release = threading.Event()
    started = []

    async def scenario():
        first = asyncio.ensure_future(vault_slots.run_for_vault("alice", "slot-probe", release.wait, 5))
        await asyncio.sleep(0.05)
        first.cancel()
        try:
            await first
        except asyncio.CancelledError:
            pass
        second = asyncio.ensure_future(vault_slots.run_for_vault("alice", "slot-probe", lambda: started.append(1)))
        await asyncio.sleep(0.2)
        early = list(started)
        release.set()
        await asyncio.wait_for(second, 5)
        return early

    assert asyncio.run(scenario()) == []
    assert started == [1]


def test_mcp_write_note_encodes_outside_the_vault_slots(tmp_path, monkeypatch):
    # The KDF and the encrypted-vault sampling take no lock: they mustn't hold one of the
    # vault's few thread slots either.
    import asyncio
    import pumice_server.mcp_tools as mcp_tools
    from pumice_server import vault_slots
    from pumice_server.mcp_resource import McpResource
    monkeypatch.setattr(vault_slots, "SLOTS_PER_VAULT", 1)
    resource = McpResource(FakeRepository(), str(tmp_path))
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    release = threading.Event()
    derived_while_slot_taken = []

    def derive_key(password, vault_id):
        derived_while_slot_taken.append(not release.is_set())
        return b"k" * 32

    monkeypatch.setattr(mcp_tools, "derive_key", derive_key)
    monkeypatch.setattr(mcp_tools, "encrypt", lambda data, key: data)

    async def scenario():
        hold = asyncio.ensure_future(vault_slots.run_for_vault("alice", "vault1", release.wait, 5))
        await asyncio.sleep(0.05)
        call = asyncio.ensure_future(resource._call_tool(resource._repository, "alice", "write_note",
                                                         {"vault_id": "vault1", "path": "a.md", "content": "x", "e2ee_password": "pw"}))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if derived_while_slot_taken:
                break
        release.set()
        await hold
        return await asyncio.wait_for(call, 5)

    asyncio.run(scenario())
    assert derived_while_slot_taken == [True]


# ── round 15 ────────────────────────────────────────────────────────────────────────────────

def test_mcp_tools_refuse_a_vault_id_that_leaves_the_owners_folder(tmp_path):
    # vault_id=".." made vaults/<owner>/.. == vaults/, so "bob/vault1/note.md" reached Bob's vault.
    import pytest
    from pumice_server.mcp_resource import McpResource
    from pumice_server.mcp_tool_registry import dispatch_tool_call
    from pumice_server.mcp_tools import ToolError
    resource = McpResource(FakeRepository(), str(tmp_path))
    bob = tmp_path / "vaults" / "bob" / "vault1"
    bob.mkdir(parents=True)
    (bob / "note.md").write_bytes(b"bob's note")
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    kwargs = dict(read_vault_file=resource._read_vault_file, write_vault_file=resource._write_vault_file,
                  delete_vault_file=resource._delete_vault_file, move_vault_file=resource._move_vault_file)
    for bad in ("..", ".", "", "../bob", "a/b", "a\\b"):
        for tool, args in (("write_note", {"path": "bob/vault1/note.md", "content": "pwned"}),
                           ("read_note", {"path": "bob/vault1/note.md"})):
            with pytest.raises(ToolError):
                dispatch_tool_call(FakeRepository(), "alice", tool, {"vault_id": bad, **args}, **kwargs)
    assert (bob / "note.md").read_bytes() == b"bob's note"


def test_resolving_a_note_path_needs_a_vault_the_owner_has(tmp_path):
    import pytest
    from pumice_server.mcp_tools import ToolError, resolve_vault_file_path
    (tmp_path / "vaults" / "alice" / "vault1").mkdir(parents=True)
    assert resolve_vault_file_path(str(tmp_path), "alice", "vault1", "a.md").endswith("vaults/alice/vault1/a.md")
    for bad in ("..", "nope", "a/b"):
        with pytest.raises(ToolError):
            resolve_vault_file_path(str(tmp_path), "alice", bad, "a.md")


def test_a_backslash_is_an_ordinary_filename_character():
    from pumice_server.vault_paths import safe_rel_path
    assert safe_rel_path("a\\b.png") == "a\\b.png"
    assert safe_rel_path("dir/a\\b.png") == "dir/a\\b.png"
    for bad in ("", "/x", ".", "..", "../x", "a/../../x"):
        assert safe_rel_path(bad) is None, bad
    assert safe_rel_path("a//b") != "a//b" and safe_rel_path("./a") != "./a"


def test_a_folder_holding_a_marker_file_is_not_a_server_temp_dir_unless_the_server_named_it(tmp_path):
    from pumice_server.vault_paths import TEMP_DIR_MARKER, in_server_temp_dir, is_server_temp_dir, writable_target
    vault = tmp_path / "v"
    (vault / "Projects").mkdir(parents=True)
    (vault / "Projects" / TEMP_DIR_MARKER).write_text("")
    assert not is_server_temp_dir(str(vault / "Projects"))
    assert writable_target(str(vault), "Projects/note.md")
    (vault / ".pumice-tmp-abc").mkdir()
    (vault / ".pumice-tmp-abc" / TEMP_DIR_MARKER).write_text("")
    assert is_server_temp_dir(str(vault / ".pumice-tmp-abc"))
    assert in_server_temp_dir(str(vault), ".pumice-tmp-abc/x.md")
    assert not writable_target(str(vault), ".pumice-tmp-abc/x.md")


def test_the_dispatcher_refuses_a_non_plain_vault_id_before_any_lookup():
    # Also for tools that only query the database (their locks and keys would name a fake vault).
    import pytest
    from pumice_server.mcp_tool_registry import dispatch_tool_call
    from pumice_server.mcp_tools import ToolError
    repo = FakeRepository()
    for bad in ("..", ".", "a/b", "a\\b"):
        with pytest.raises(ToolError, match="vault_id"):
            dispatch_tool_call(repo, "alice", "list_files", {"vault_id": bad})


def test_the_postgres_index_build_sets_a_lock_timeout_first():
    # CONCURRENTLY waits for every transaction that can see the table: a startup must not hang on one.
    from pumice_server.repository import SqlAlchemyMetadataRepository
    conn = _FakePgConn(valid=None)
    SqlAlchemyMetadataRepository._upgrade_change_log_path_index_pg(conn)
    create_at = next(i for i, s in enumerate(conn.statements) if s.startswith("CREATE INDEX"))
    timeouts = [i for i, s in enumerate(conn.statements) if s.upper().startswith("SET LOCK_TIMEOUT")]
    assert timeouts and timeouts[0] < create_at


def test_the_index_upgrade_on_other_databases_doesnt_rely_on_checkfirst(tmp_path, monkeypatch, caplog):
    # MySQL / CUBRID dialects may not support has_index: create, and take "already exists" as done.
    from sqlalchemy import Index
    from pumice_server.repository import SqlAlchemyMetadataRepository
    url = f"sqlite:///{tmp_path / 'idx.db'}"
    SqlAlchemyMetadataRepository(url).init_db()
    calls = []
    real_create = Index.create

    def create(self, bind, checkfirst=False):
        calls.append(checkfirst)
        return real_create(self, bind, checkfirst=checkfirst)

    monkeypatch.setattr(Index, "create", create)
    with caplog.at_level("WARNING"):
        SqlAlchemyMetadataRepository(url).init_db()  # the index exists already
    assert calls and not any(calls)
    assert not [r for r in caplog.records if "idx_change_log_owner_vault_path" in r.getMessage()]


def test_an_index_build_that_really_fails_is_logged_as_an_error(tmp_path, monkeypatch, caplog):
    from sqlalchemy import Index
    from pumice_server.repository import SqlAlchemyMetadataRepository

    def create(self, bind, checkfirst=False):
        raise RuntimeError("disk full")

    import sqlite3
    db = tmp_path / "f.db"
    SqlAlchemyMetadataRepository(f"sqlite:///{db}").init_db()
    raw = sqlite3.connect(db)
    raw.execute("DROP INDEX idx_change_log_owner_vault_path")  # an upgrade: the table without it
    raw.commit()
    raw.close()
    monkeypatch.setattr(Index, "create", create)
    with caplog.at_level("WARNING"):
        SqlAlchemyMetadataRepository(f"sqlite:///{db}").init_db()
    assert [r for r in caplog.records if r.levelname == "ERROR" and "idx_change_log_owner_vault_path" in r.getMessage()]
