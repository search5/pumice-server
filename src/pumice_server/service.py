import asyncio
import contextvars
import functools
import os
import re
import shutil
import stat as stat_module
import time
import hashlib
import logging
import secrets
import threading
from typing import Optional
from urllib.parse import unquote

from . import path_locks, wire_types
from .change_notifier import diff_changed_files
from .config_merge import is_server_merged_path, merge_config_bytes
from .history_policy import is_history_excluded_path
from .repository import MetadataRepository
from .status_codes import StatusCode

logger = logging.getLogger(__name__)

_UNSTORABLE_WARNED: set = set()


def _warn_once_unstorable(owner_username: str, vault_id: str, rel_path: str, reason) -> None:
    """The scan runs on every sync of every device: a file the database can't store is logged the
    first time (per path and vault, until the server restarts), not once per cycle."""
    key = (owner_username, vault_id, rel_path)
    if key in _UNSTORABLE_WARNED:
        return
    if len(_UNSTORABLE_WARNED) >= 10000:
        _UNSTORABLE_WARNED.clear()
    _UNSTORABLE_WARNED.add(key)
    logger.warning(f"Skipping {rel_path!r}: this database can't store the path ({reason})")

def calculate_sha256(filepath: str) -> str:
    h = hashlib.sha256()
    with open(filepath, 'rb') as f:
        while chunk := f.read(8192):
            h.update(chunk)
    return h.hexdigest()

def _backup_file(src_path: str, dst_path: str) -> None:
    # A hard link is a directory-entry-only operation (no data copy), so it's far cheaper than
    # shutil.copy2 for backups. It's safe here because the vault write path never edits a file
    # in place — it always writes to a temp file and os.rename()s it in, so the old inode (and
    # anything hard-linked to it) is left untouched. Falls back to an actual copy when hard
    # links aren't available (e.g. history dir on a different filesystem). A copy that fails part
    # way is removed: no row would ever point at it.
    try:
        os.link(src_path, dst_path)
    except FileExistsError:
        raise  # a name already taken: never copied over (it may be linked to another version)
    except OSError:
        _copy_whole(src_path, dst_path)


def _copy_whole(src_path: str, dst_path: str) -> None:
    # The bytes, whole or not at all; then the times and mode, best effort (a CIFS/NFS mount can
    # refuse chmod/utime -- the copy is still a good backup).
    try:
        shutil.copyfile(src_path, dst_path)
    except BaseException:
        try:
            os.remove(dst_path)
        except OSError:
            pass
        raise
    try:
        shutil.copystat(src_path, dst_path)
    except OSError:
        pass

MERGE_BASE_RETENTION_SECONDS = 180 * 24 * 3600  # see _save_merge_base
DEFAULT_MAX_FILE_SIZE_BYTES = 2 * 1024 ** 3  # 2 GiB -- see max_file_size_bytes below


from .vault_paths import resolve_vault_dir, unstorable_reason, FALLBACK_TEMP_PREFIX, in_server_temp_dir, TEMP_DIR_MARKER, is_server_temp_dir, replace_into, writable_target, safe_rel_path as _safe_rel_path  # noqa: E402
from . import vault_slots  # noqa: E402

TEMP_MAX_AGE_SECONDS = 3600  # same as temp_gc.clean_temp_files' max age
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _to_vault_key(os_rel_path: str) -> str:
    # The OS separator to "/" -- and nothing else: on POSIX a backslash is part of a name.
    return os_rel_path.replace(os.sep, "/") if os.sep != "/" else os_rel_path


def _sweep_temp_dir(path: str) -> None:
    # A fallback temp folder inside the vault (see vault_paths): leftovers of a crashed write are
    # removed (anything being written is far younger), and the folder itself once only its old
    # marker is left.
    now = time.time()
    try:
        names = os.listdir(path)
        for name in names:
            if name == TEMP_DIR_MARKER:
                continue
            f = os.path.join(path, name)
            try:
                if os.path.isfile(f) and now - os.stat(f).st_mtime > TEMP_MAX_AGE_SECONDS:
                    os.remove(f)
            except OSError:
                pass
        marker = os.path.join(path, TEMP_DIR_MARKER)
        if os.listdir(path) == [TEMP_DIR_MARKER] and now - os.stat(marker).st_mtime > TEMP_MAX_AGE_SECONDS:
            os.remove(marker)
            os.rmdir(path)
    except OSError:
        pass


def _stored_fields(meta: Optional[dict]):
    if meta is None:
        return None
    return (meta["modified_at_ms"], meta["size_bytes"], meta["content_hash"], bool(meta["is_deleted"]))


def _storable_path(repository, rel_path: str) -> bool:
    # See vault_paths.unstorable_reason.
    return unstorable_reason(repository, rel_path) is None


def _upload_refusal(repository, vault_path: str, rel_path: str) -> Optional[str]:
    """Why a writer refuses rel_path (the reason sent back), or None."""
    if _safe_rel_path(rel_path) != rel_path:
        return "Invalid path: not in normal form (empty, absolute, '.'/'..' or doubled separators)"
    if not writable_target(vault_path, rel_path):
        return "Invalid path: reserved for the server's temporary files"
    reason = unstorable_reason(repository, rel_path)
    return f"Invalid path: {reason}" if reason else None


def _scan_excluded(rel_path: str) -> bool:
    """Paths the scan never lists (the walk skips them). One a writer still stored keeps what's
    known of it -- the walk not seeing it is no deletion (never a tombstone for every device)."""
    parts = rel_path.split("/")
    name = parts[-1]
    if name.startswith("._") or name == TEMP_DIR_MARKER or ".git" in parts[:-1]:
        return True
    if rel_path in (".obsidian/workspace", ".obsidian/workspace.json", ".obsidian/workspace-mobile.json"):
        return True
    return any(rel_path.startswith(d + "/") for d in (".trash", ".obsidian/cache", ".obsidian/plugins/pumice"))


def _sha256_of_open_file(f) -> str:
    # The open file's own bytes (then back to its start for streaming).
    h = hashlib.sha256()
    for block in iter(lambda: f.read(1024 * 1024), b""):
        h.update(block)
    f.seek(0)
    return h.hexdigest()


def _still_a_file(full_path: str) -> bool:
    # Gone only when it really is: not there, or now something other than a file. Any other error
    # (permissions, a network-mount blip) keeps it -- never a tombstone for every device.
    try:
        # Followed, as the walk does: a link to a file is a file; to a folder (or a FIFO), not.
        return stat_module.S_ISREG(os.stat(full_path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


def _meta_fields(meta: Optional[dict]) -> Optional[dict]:
    # The five FileMeta fields -- load_all() returns whole DB rows.
    if meta is None:
        return None
    return {k: meta[k] for k in ("path", "modified_at_ms", "size_bytes", "content_hash", "is_deleted")}


class SyncServiceServicer:
    def __init__(self, data_dir: str, repository: MetadataRepository, change_notifier=None,
                 download_concurrency: int = 8, max_file_size_bytes: int = DEFAULT_MAX_FILE_SIZE_BYTES):
        self.data_dir = data_dir
        self.vaults_dir = os.path.join(data_dir, "vaults")
        # Per vault, how many purges this process has run (one process, so in memory): a scan's
        # save tells from it whether its vault was purged after the walk began.
        self._purge_generation: dict = {}
        self.repository = repository
        # Optional: real usage always passes one (see main.py); tests that don't care about
        # /watch notifications can omit it and these call sites just no-op.
        self.change_notifier = change_notifier
        # Bounds how many files DownloadFiles streams at once. A DownloadBatchRequest carries
        # as many paths as the client's whole need-download set for one sync pass -- for a
        # fresh vault's first sync that can be thousands of files -- and this used to spawn one
        # unbounded asyncio task per path (see DownloadFiles below).
        self._download_semaphore = asyncio.Semaphore(download_concurrency)
        # Per-file upload cap, enforced in ws_sync_resource.py's _run_push (PR6 of
        # #14_옵시디언싱크_정렬_구현계획.md) and advertised to the client as maxFileSizeBytes in
        # init_ok (_handle_init reads this attribute directly). No cap existed at all before
        # this -- 2 GiB is a deliberately generous
        # default chosen not to break any existing self-hosted deployment's real usage, matching
        # this project's small/personal-scale design (see #11_websocket_동기화_프로토콜_설계.md).
        self.max_file_size_bytes = max_file_size_bytes
        os.makedirs(self.vaults_dir, exist_ok=True)

    def _verify_vault_access(self, vault_id: str, context) -> str:
        return self._verify_vault_access_and_caller(vault_id, context)[0]

    def _verify_vault_access_and_caller(self, vault_id: str, context):
        """Resolves and returns the vault owner this call is authorized against, aborting the
        RPC if the token is missing/invalid. Still authenticates via the token exactly as
        before; the returned owner is the caller's own username UNLESS an 'x-vault-owner'
        metadata entry is present, in which case that value wins.

        That metadata entry is never client input -- for the WS path it's synthesized by
        WsServicerContext.invocation_metadata() straight from SyncWsSession.owner_username,
        which _handle_init only ever assigns the verified return value of
        repository.resolve_vault_owner() to (see 14_vault_sharing_설계.md, pumice repo). REST
        callers of this servicer never set the header, so they keep resolving to their own
        username exactly like before vault sharing existed."""
        metadata = dict(context.invocation_metadata())
        auth_header = metadata.get('authorization', '')
        if not auth_header:
            context.abort(StatusCode.UNAUTHENTICATED, "Missing authorization metadata")
            return "", ""

        if auth_header.startswith('Bearer '):
            token = auth_header[7:].strip()
        else:
            token = auth_header.strip()

        device = self.repository.get_device_token(token)
        if not device:
            context.abort(StatusCode.UNAUTHENTICATED, "Invalid or missing auth token")
            return "", ""

        # (the vault owner this call acts on, the token's own user -- they differ for a share)
        owner_hint = unquote(metadata.get('x-vault-owner', ''))
        return (owner_hint if owner_hint else device["username"]), device["username"]

    def _get_vault_path(self, owner_username: str, vault_id: str) -> str:
        # One plain folder under the owner's (see vault_paths.resolve_vault_dir): not ".", "..", a
        # separator, or empty, never the shared temp dir's name as an owner.
        return resolve_vault_dir(self.vaults_dir, owner_username, vault_id,
                                 refuse_trailing_space=getattr(self.repository, "pads_key_spaces", False) is True)

    def _scan_and_merge(self, vault_path: str, owner_username: str, vault_id: str, recorded: Optional[list] = None,
                        cursor: Optional[dict] = None) -> dict:
        return self._scan_save(vault_path, owner_username, vault_id, self._scan_walk(vault_path, owner_username, vault_id),
                               recorded, cursor)

    def _scan_walk(self, vault_path: str, owner_username: str, vault_id: str):
        # The lock-free part (see _scan_save): Delta runs it outside the vault's thread slots.
        snapshot = self.repository.load_all(owner_username, vault_id)
        first_scan: list = []
        generation = self._purge_generation.get((owner_username, vault_id), 0)
        current_files = self._walk_vault(vault_path, owner_username, vault_id, snapshot, first_scan)
        return snapshot, current_files, first_scan, generation

    def _scan_save(self, vault_path: str, owner_username: str, vault_id: str, walk, recorded: Optional[list] = None,
                   cursor: Optional[dict] = None) -> dict:
        # The walk (and its hashing) runs without the vault's write lock -- it can take long, and
        # every upload of the vault would wait. The save then runs under it, against the metadata
        # re-read there: a path some writer (upload, delete, restore, MCP) changed since the walk
        # began keeps that writer's version, never the walk's stale view of it. cursor, if given,
        # gets this vault's latest change id right before and after the save (both under the lock).
        snapshot, current_files, first_scan, walked_generation = walk
        # The walk's new paths (not in its snapshot): still there? Checked here, before the lock
        # (a stat each -- a first scan of a large vault would hold every writer for them), and
        # again under it only if the vault was purged meanwhile (below).
        for path in [p for p in current_files if p not in snapshot]:
            if not os.path.exists(os.path.join(vault_path, path)):
                del current_files[path]
        with path_locks.vault_lock(owner_username, vault_id):
            metadata_files = self.repository.load_all(owner_username, vault_id)
            for path in set(snapshot) | set(metadata_files):
                if _meta_fields(snapshot.get(path)) == _meta_fields(metadata_files.get(path)):
                    continue
                fresh = metadata_files.get(path)
                if fresh is None or fresh.get("is_deleted"):
                    current_files.pop(path, None)  # the tombstone (or nothing) below stands
                else:
                    current_files[path] = _meta_fields(fresh)
            # The vault purged since the walk began (then maybe re-created by an upload -- writers
            # that all take this lock): the walk's new paths, known to neither the snapshot nor the
            # metadata now, are checked again, under the lock.
            if self._purge_generation.get((owner_username, vault_id), 0) != walked_generation:
                for path in [p for p in current_files if p not in snapshot and p not in metadata_files]:
                    if not os.path.exists(os.path.join(vault_path, path)):
                        del current_files[path]
            for entry in [e for e in first_scan if e[0] not in current_files]:
                try:
                    os.remove(entry[4])  # its backup, made by the walk
                except OSError:
                    pass
            first_scan[:] = [entry for entry in first_scan if entry[0] in current_files]
            self._record_first_scan_history(owner_username, vault_id, metadata_files, first_scan)
            if cursor is not None:
                cursor["before"] = self.repository.get_latest_change_id(owner_username, vault_id)
                if cursor["before"] == 0:
                    # A vault from before the journal: a baseline row, so a device that fully
                    # syncs now has a cursor to name (0 means "saw nothing").
                    self.repository.record_journal_baseline(owner_username, vault_id)
                    cursor["before"] = self.repository.get_latest_change_id(owner_username, vault_id)
            merged = self._merge_and_save(owner_username, vault_id, metadata_files, current_files, recorded)
            if cursor is not None:
                cursor["after"] = self.repository.get_latest_change_id(owner_username, vault_id)
            return merged

    def _walk_vault(self, vault_path: str, owner_username: str, vault_id: str, metadata_files: dict,
                    first_scan: list) -> dict:
        current_files = {}

        if os.path.exists(vault_path):
            # New files' backups are copied here (outside the lock); their history rows are
            # written in the locked save, in one commit. A folder that can't be listed is noted:
            # what's known under it isn't gone, only unreadable right now.
            unlisted: list = []
            entries: list = []
            for root, dirs, files in os.walk(vault_path, onerror=lambda err: unlisted.append(err.filename)):
                # Re-checked on entering: a fallback temp dir can have been unmarked (and empty)
                # when its parent was listed, and marked + written to since.
                if root != vault_path and is_server_temp_dir(root):
                    dirs[:] = []
                    continue
                # Filter out excluded folders
                rel_root = os.path.relpath(root, vault_path)
                if rel_root == ".":
                    rel_root = ""

                for d in list(dirs):
                    d_rel = _to_vault_key(os.path.normpath(os.path.join(rel_root, d)))
                    if is_server_temp_dir(os.path.join(root, d)):
                        # A temp dir the server made (at any depth, see vault_paths): skipped, and
                        # swept of old leftovers.
                        _sweep_temp_dir(os.path.join(root, d))
                        dirs.remove(d)
                        continue
                    if (d_rel == ".trash" or
                        d_rel == ".obsidian/cache" or
                        d_rel == ".obsidian/plugins/pumice" or
                        d == ".git"):
                        dirs.remove(d)

                for file in files:
                    file_rel = _to_vault_key(os.path.normpath(os.path.join(rel_root, file)))
                    if file == TEMP_DIR_MARKER:
                        continue  # never a vault file (see vault_paths)

                    # Filter out excluded files
                    if (file_rel == ".obsidian/workspace" or
                        file_rel == ".obsidian/workspace.json" or
                        file_rel == ".obsidian/workspace-mobile.json" or
                        file.startswith("._")):
                        continue
                    if not _storable_path(self.repository, file_rel):
                        _warn_once_unstorable(owner_username, vault_id, file_rel,
                                              unstorable_reason(self.repository, file_rel))
                        # Still there: what's known of it is kept -- never a tombstone for every device.
                        known = metadata_files.get(file_rel)
                        if known is not None:
                            current_files[file_rel] = _meta_fields(known)
                        continue
                    entries.append((file_rel, os.path.join(root, file)))

            for file_rel, full_path in entries:
                try:
                    stat = os.stat(full_path)
                    mtime_ms = int(stat.st_mtime * 1000)
                    size = stat.st_size

                    existing = metadata_files.get(file_rel)
                    if (existing and
                        not existing.get("is_deleted") and
                        existing.get("modified_at_ms") == mtime_ms and
                        existing.get("size_bytes") == size):
                        content_hash = existing["content_hash"]
                    else:
                        content_hash = calculate_sha256(full_path)

                    current_files[file_rel] = {
                        "path": file_rel,
                        "modified_at_ms": mtime_ms,
                        "size_bytes": size,
                        "content_hash": content_hash,
                        "is_deleted": False
                    }

                    if not existing and not is_history_excluded_path(file_rel):
                        try:
                            timestamp = int(time.time() * 1000)
                            backup_dir = os.path.join(self.data_dir, "history", owner_username, vault_id)
                            os.makedirs(backup_dir, exist_ok=True)
                            backup_file_path = os.path.join(backup_dir, f"{timestamp}_{secrets.token_hex(4)}.bak")

                            _backup_file(full_path, backup_file_path)

                            # Recorded in the locked save (see _scan_save), only if no
                            # writer recorded the path meanwhile.
                            first_scan.append((file_rel, mtime_ms, size, content_hash, backup_file_path))
                        except Exception as backup_err:
                            logger.error(f"First Scan: Failed to create backup version for {file_rel!r}: {backup_err}")
                except Exception as e:
                    # Not readable right now (permissions, a lock, a network blip): it isn't
                    # gone, so it keeps what was known -- never a tombstone for every device.
                    logger.warning(f"Error scanning file {full_path!r}: {e}")
                    known = metadata_files.get(file_rel)
                    if known is not None:
                        current_files[file_rel] = _meta_fields(known)
            for path, known in metadata_files.items():
                # Still a file on disk: kept as known. Gone (or now a folder): the ordinary
                # missing-file tombstone below.
                if (path not in current_files and _scan_excluded(path)
                        and _still_a_file(os.path.join(vault_path, path))):
                    current_files[path] = _meta_fields(known)
            for folder in unlisted:
                if not folder:
                    continue
                rel = _to_vault_key(os.path.relpath(folder, vault_path))
                logger.warning(f"Could not list {folder} during the scan; keeping what's known under it")
                prefix = "" if rel == "." else rel + "/"
                for path, known in metadata_files.items():
                    if path.startswith(prefix) and path not in current_files:
                        current_files[path] = _meta_fields(known)
        else:
            # No vault folder to list (a network mount that dropped, an unplugged disk): what's
            # known isn't gone, only out of sight -- never a tombstone for every device. (A purge
            # removes the rows with the folder; deletes go through the writers.)
            live = {p: m for p, m in metadata_files.items() if not m.get("is_deleted")}
            if live:
                logger.warning(f"Vault folder {vault_path} isn't there; keeping the {len(live)} known files")
                for path, known in live.items():
                    current_files[path] = _meta_fields(known)
        return current_files

    @staticmethod
    def _discard_first_scan(walk) -> None:
        # The walk's first-scan backups that no save consumed (the save failed, or the Delta was
        # cancelled waiting for it): removed, not left in history/ without a row.
        if walk is None:
            return
        first_scan = walk[2]
        for entry in first_scan:
            try:
                os.remove(entry[4])
            except OSError:
                pass
        first_scan.clear()

    def _record_first_scan_history(self, owner_username: str, vault_id: str, metadata_files: dict,
                                   first_scan: list) -> None:
        if not first_scan:
            return
        # Taken off the list before the commit: once it may have gone through (a connection lost
        # on its reply), the backups may have rows -- kept, never discarded; an orphan is a
        # purge's to remove.
        entries = list(first_scan)
        first_scan.clear()
        with self.repository.batch() as batch:
            for file_rel, mtime_ms, size, content_hash, backup_file_path in entries:
                if file_rel in metadata_files:
                    # Recorded by a writer (or another scan) since the walk: it has its version.
                    try:
                        os.remove(backup_file_path)
                    except OSError:
                        pass
                    continue
                batch.add_history(
                    owner_username=owner_username,
                    vault_id=vault_id,
                    path=file_rel,
                    modified_at_ms=mtime_ms,
                    size_bytes=size,
                    content_hash=content_hash,
                    backup_file_path=backup_file_path,
                    device_name="Server Scan",
                    user_name="System"
                )
                logger.info(f"First Scan: Backup version created for {file_rel!r} -> {backup_file_path}")

    def _merge_and_save(self, owner_username: str, vault_id: str, metadata_files: dict, current_files: dict,
                        recorded: Optional[list]) -> dict:
        # Merge (preserving tombstones)
        merged_files = {}
        for path, meta in current_files.items():
            merged_files[path] = meta

        for path, old_meta in metadata_files.items():
            if path not in current_files:
                if not old_meta.get("is_deleted"):
                    # Missing from the actual directory but not marked deleted in metadata -> treat as newly deleted
                    merged_files[path] = {
                        "path": path,
                        "modified_at_ms": int(time.time() * 1000),
                        "size_bytes": 0,
                        "content_hash": "",
                        "is_deleted": True
                    }
                else:
                    # Keep the existing deleted state -- normalized to the same 5-key shape as
                    # every other merged_files entry. old_meta came straight from
                    # repository.load_all(), which returns full DB rows (owner_username,
                    # vault_id, ...); reusing it verbatim let that extra shape leak into
                    # Delta()'s sync_pb2.FileMeta(**server_meta) for any tombstone a client
                    # hadn't caught up to yet ("Protocol message FileMeta has no
                    # "owner_username" field"). See did_metadata_change's docstring in
                    # change_notifier.py for the same shape mismatch biting a different caller.
                    merged_files[path] = {
                        "path": path,
                        "modified_at_ms": old_meta["modified_at_ms"],
                        "size_bytes": old_meta["size_bytes"],
                        "content_hash": old_meta["content_hash"],
                        "is_deleted": old_meta["is_deleted"],
                    }

        changed = diff_changed_files(metadata_files, merged_files)
        # Delta calls this on every sync/poll cycle regardless of whether anything actually
        # changed, so both the journal write and the live notify below must be gated on an
        # actual diff -- an unconditional notify would make a client's own no-op poll
        # re-notify itself (and every other watcher) every single cycle, and an unconditional
        # journal write would make every no-op poll bump every file's change_id forever. One
        # record_change()/notify_change() per actually-changed file (not one per whole scan) so
        # a push carries that file's own metadata, matching real Obsidian Sync -- see
        # diff_changed_files. record_change() always runs (even with no change_notifier
        # configured) since the journal is read by init's catch-up regardless of live-push
        # wiring; notify_change() stays conditional.
        # The metadata and its journal rows in one transaction (all or nothing: a change saved
        # without its journal row would look unchanged to the cursor check forever), and one commit
        # -- this runs under the vault lock, which every writer waits on.
        # Only the rows that differ from what's stored (any field: an mtime-only change too) --
        # rewriting every file of the vault on each no-op poll would hold the lock for nothing.
        stale = {path: meta for path, meta in merged_files.items()
                 if _stored_fields(metadata_files.get(path)) != _stored_fields(meta)}
        with self.repository.batch() as batch:
            if stale:
                batch.save_all(owner_username, vault_id, stale)
            for changed_path, changed_meta in changed.items():
                batch.record_change(owner_username, vault_id, changed_path, changed_meta)
        for changed_path, changed_meta in changed.items():
            if recorded is not None:
                recorded.append(changed_path)
            if self.change_notifier is not None:
                self.change_notifier.notify_change(owner_username, vault_id, changed_meta)
        return merged_files

    def _history_hashes(self, owner_username: str, vault_id: str, paths: list) -> dict:
        # Per path, the content hashes of its (non-deletion) versions in this vault's history.
        out = {}
        for p in paths:
            out[p] = {h["content_hash"] for h in self.repository.get_history(owner_username, vault_id, p)
                      if not h.get("deleted") and h.get("content_hash")}
        return out

    def _current_metas(self, owner_username: str, vault_id: str, paths: list) -> dict:
        # One read per path (all in one thread hop). No lock: each row is read whole, and a
        # writer saves its row only once its file is in place.
        return {p: self.repository.load_one(owner_username, vault_id, p) for p in paths}

    def _scan_with_cursor(self, vault_path: str, owner_username: str, vault_id: str, walk=None):
        scan_recorded: list = []
        cursor: dict = {}
        if walk is None:
            walk = self._scan_walk(vault_path, owner_username, vault_id)
        server_files = self._scan_save(vault_path, owner_username, vault_id, walk, scan_recorded, cursor)
        before_scan, after_scan = cursor["before"], cursor["after"]
        latest = before_scan
        if after_scan > before_scan and self.repository.count_changes_in_range(
                owner_username, vault_id, before_scan, after_scan) == len(scan_recorded):
            latest = after_scan
        return server_files, before_scan, after_scan, latest

    def _delete_on_server(self, vault_path: str, owner_username: str, vault_id: str, path: str,
                           old_meta: Optional[dict], c_time: int, s_time: int,
                           device_name: str, user_name: str, expected_hash: Optional[str] = None) -> dict:
        # Under the path's lock, shared with uploads (finalize_pushed_file/finalize_deduped_file):
        # the re-check, the remove and the tombstone happen without an upload in between.
        with self._merge_lock(owner_username, vault_id, path):
            meta = self._delete_on_server_locked(vault_path, owner_username, vault_id, path, old_meta, c_time, s_time,
                                                 device_name, user_name, expected_hash)
        # Like an upload (finalize_pushed_file): the devices connected to the vault learn of the
        # tombstone right away, not at their next Delta. (Not for a refused delete: nothing changed.)
        if self.change_notifier is not None and not meta.get("refused"):
            self.change_notifier.notify_change(owner_username, vault_id, meta)
        return meta

    def _delete_on_server_locked(self, vault_path: str, owner_username: str, vault_id: str, path: str,
                                 old_meta: Optional[dict], c_time: int, s_time: int,
                                 device_name: str, user_name: str, expected_hash: Optional[str]) -> dict:
        file_path = os.path.join(vault_path, path)
        try:
            os.stat(file_path)
            present = True
        except (FileNotFoundError, NotADirectoryError):
            present = False
        except OSError as e:
            # Can't tell (permissions, a network-mount blip): not deleted -- never a tombstone
            # without the check and the backup.
            logger.warning(f"Delete of {path!r}: could not stat the file ({e}); not deleted")
            return {"refused": True, "current": old_meta}
        # A conditional delete: only the version that was checked. Anything written since (another
        # device's upload) is left alone -- the refusal carries that version's metadata so the
        # caller can send the client what's actually there.
        if expected_hash is not None and present:
            try:
                # Not re-hashed when the file is exactly as last recorded (size and mtime) with that
                # hash -- this runs under the path lock, and a big file would hold the vault up.
                recorded = self.repository.load_one(owner_username, vault_id, path)
                st = os.stat(file_path)
                if (recorded and not recorded.get("is_deleted") and recorded.get("content_hash") == expected_hash
                        and recorded.get("size_bytes") == st.st_size
                        and abs((recorded.get("modified_at_ms") or 0) - int(st.st_mtime * 1000)) <= 1):  # float utime: ±1 ms
                    current_hash = expected_hash
                else:
                    current_hash = calculate_sha256(file_path)
            except OSError as e:
                # Can't verify it -> not deleted (reported to the client as a conflict, so its copy
                # comes back rather than the delete being silently lost).
                logger.warning(f"Conditional delete of {path!r}: could not re-read the file to verify it ({e}); not deleted")
                return {"refused": True, "current": old_meta}
            if current_hash != expected_hash:
                try:
                    stat = os.stat(file_path)
                except OSError:
                    # Gone or unreadable right after the re-check (an outside process): not this
                    # version, so still not deleted -- the client gets what the scan saw.
                    return {"refused": True, "current": old_meta}
                return {"refused": True, "current": {
                    "path": path, "modified_at_ms": int(stat.st_mtime * 1000), "size_bytes": stat.st_size,
                    "content_hash": current_hash, "is_deleted": False,
                }}
        if present:
            # Back up the last physical version right before deleting it. A backup that fails
            # (disk full, permissions, ...) refuses the delete (below): no copy would be left.
            # Its history rows are only written once the file is actually gone: a refused delete
            # leaves the history as it was.
            backup = None
            backup_file_path = None
            try:
                stat = os.stat(file_path)
                # The history row describes the file that is copied: the scan's record only when the
                # file still is that version (an unconditional delete from an older client doesn't
                # re-check it, so an upload since the scan could have replaced it).
                same_version = bool(old_meta) and old_meta.get("size_bytes") == stat.st_size and \
                    abs((old_meta.get("modified_at_ms") or 0) - int(stat.st_mtime * 1000)) <= 1
                old_mtime = old_meta.get("modified_at_ms") if same_version else int(stat.st_mtime * 1000)
                old_size = stat.st_size
                old_hash = old_meta.get("content_hash") if same_version and old_meta.get("content_hash") else calculate_sha256(file_path)
                timestamp = int(time.time() * 1000)
                backup_dir = os.path.join(self.data_dir, "history", owner_username, vault_id)
                os.makedirs(backup_dir, exist_ok=True)
                backup_file_path = os.path.join(backup_dir, f"{timestamp}_{secrets.token_hex(4)}.bak")
                _backup_file(file_path, backup_file_path)
                backup = (old_mtime, old_size, old_hash, timestamp, backup_file_path)
            except Exception as backup_err:
                # Without its backup the delete would leave no copy anywhere: refused, so the
                # client gets the file back (and can delete it again once the backup works).
                logger.error(f"Failed to create backup before deletion of {path!r}, delete refused: {backup_err}")
                # (A copy cut short was removed by _backup_file itself; a name already taken is
                # another version's backup -- left alone.)
                return {"refused": True, "current": old_meta}

            try:
                os.remove(file_path)
            except Exception as e:
                # Still on disk: no tombstone -- metadata saying "deleted" over a file that's there
                # would just be undone by the next scan. Refused, so the client gets it back.
                logger.error(f"Failed to delete file {file_path!r} on delta: {e}")
                if backup is not None:
                    try:
                        os.remove(backup[4])
                    except OSError:
                        pass
                return {"refused": True, "current": old_meta}

            if backup is not None:
                old_mtime, old_size, old_hash, timestamp, backup_file_path = backup
                try:
                    # Both history rows (the last version + the deletion marker) share one commit.
                    with self.repository.batch() as batch:
                        batch.add_history(
                            owner_username=owner_username,
                            vault_id=vault_id,
                            path=path,
                            modified_at_ms=old_mtime,
                            size_bytes=old_size,
                            content_hash=old_hash,
                            backup_file_path=backup_file_path,
                            device_name=device_name,
                            user_name=user_name
                        )
                        logger.info(f"Backup version created before deletion for {path!r} -> {backup_file_path}")
                        # Record the deletion itself as its own marker in history (same role as
                        # core Sync's "file deleted" entry)
                        batch.add_history(
                            owner_username=owner_username,
                            vault_id=vault_id,
                            path=path,
                            modified_at_ms=timestamp,
                            size_bytes=0,
                            content_hash="",
                            backup_file_path="",
                            device_name=device_name,
                            user_name=user_name,
                            deleted=True,
                        )
                except Exception as history_err:
                    # The file is already gone: its backup is the only copy left. Kept, and named
                    # here, so it can be recovered by hand.
                    logger.error(f"Failed to record the deletion of {path!r} in history: {history_err}; "
                                 f"its last version is kept at {backup_file_path}")

        # Record the server metadata as deleted too
        meta = {
            "path": path,
            "modified_at_ms": max(c_time, s_time) + 1,  # ensures the sync tombstone is always the newest
            "size_bytes": 0,
            "content_hash": "",
            "is_deleted": True
        }
        # The tombstone and its journal row together (see _merge_and_save).
        with self.repository.batch() as batch:
            batch.save_one(owner_username, vault_id, path, meta)
            batch.record_change(owner_username, vault_id, path, meta)
        return meta

    async def Delta(self, request, context):
        logger.info(f"gRPC Delta called: vault_id={request.vault_id!r}, local_files_count={len(request.local_files)}")
        try:
            owner_username = self._verify_vault_access(request.vault_id, context)
            vault_path = self._get_vault_path(owner_username, request.vault_id)
        except ValueError as e:
            await context.abort(StatusCode.INVALID_ARGUMENT, str(e))
            return

        # 1. Scan and merge the server's current metadata (offloaded to a worker thread —
        # this walks + hashes the whole vault and must not block the shared event loop)
        # The client's next synced_change_id once it has applied this sync: it must not cover a
        # change this response may not show. The scan runs under the vault's write lock, so no
        # other write of this vault is in flight (committed or not) while it does: this vault's
        # rows recorded meanwhile are the scan's own, which are in this response. Their count is
        # checked anyway; if it's off, the id from before the scan (erring low only makes a later
        # delete more conservative).
        # The walk (long: reads and hashes) outside the vault's thread slots; only the locked save in one.
        # Cancelled during the walk (whose thread runs on): its first-scan backups have no save.
        # Whoever comes second -- the walk finishing, or the request seeing the cancel -- removes
        # them; in the walk's own thread if it finishes later, whatever the event loop's state.
        walk_state = {"walk": None, "cancelled": False}
        walk_lock = threading.Lock()

        def walk_then_maybe_discard():
            result = self._scan_walk(vault_path, owner_username, request.vault_id)
            with walk_lock:
                walk_state["walk"] = result
                orphaned = walk_state["cancelled"]
            if orphaned:
                self._discard_first_scan(result)
            return result

        loop = asyncio.get_running_loop()
        walk_future = loop.run_in_executor(
            None, functools.partial(contextvars.copy_context().run, walk_then_maybe_discard))
        try:
            walk = await asyncio.shield(walk_future)
        except asyncio.CancelledError:
            with walk_lock:
                walk_state["cancelled"] = True
                finished = walk_state["walk"]
            if finished is not None:
                self._discard_first_scan(finished)
            raise
        # Who owns the walk's first-scan backups: the save thread (it consumes them, or removes
        # them if it fails) or, if this request ends before that thread starts (cancelled while
        # queued for its slot or for an executor thread), the request here -- and then the thread,
        # starting later, doesn't save at all. Decided once, under the lock.
        claim = {"by": None}
        claim_lock = threading.Lock()

        def save_with_cursor():
            with claim_lock:
                if claim["by"] is not None:
                    return None
                claim["by"] = "save"
            try:
                return self._scan_with_cursor(vault_path, owner_username, request.vault_id, walk)
            finally:
                self._discard_first_scan(walk)

        try:
            server_files, before_scan, after_scan, latest_change_id = await vault_slots.run_for_vault(
                owner_username, request.vault_id, save_with_cursor)
        finally:
            with claim_lock:
                ours = claim["by"] is None
                if ours:
                    claim["by"] = "request"
            if ours:
                self._discard_first_scan(walk)
        latest_change_stamp = (
            await asyncio.to_thread(self.repository.get_change_stamp, owner_username, request.vault_id, latest_change_id)
            if latest_change_id else None
        )

        # 2. Parse the client's metadata
        client_files = {}
        for f in request.local_files:
            client_files[f.path] = {
                "path": f.path,
                "modified_at_ms": f.modified_at_ms,
                "size_bytes": f.size_bytes,
                "content_hash": f.content_hash,
                "is_deleted": f.is_deleted,
                "base_hash": getattr(f, "base_hash", "") or "",
                "local_hash": getattr(f, "local_hash", "") or "",
            }
        synced_change_id = getattr(request, "synced_change_id", None)
        if synced_change_id:
            # Trusted only if this server's row for that id is the one the client was given: beyond
            # anything recorded, or a different row (a DB restored from a backup reissues ids;
            # another server has its own) -> as if the client had never fully synced.
            stamp = getattr(request, "synced_change_stamp", None)
            actual = (
                await asyncio.to_thread(self.repository.get_change_stamp, owner_username, request.vault_id, synced_change_id)
                if synced_change_id <= after_scan and stamp is not None else None
            )
            if actual is None or actual != stamp:
                synced_change_id = 0
        # One lookup for every tombstoned path the cursor may have to judge.
        path_change_ids = {}
        if synced_change_id:
            candidates = [p for p, m in client_files.items() if m["is_deleted"] and p in server_files and not server_files[p]["is_deleted"]]
            if candidates:
                path_change_ids = await asyncio.to_thread(
                    self.repository.get_paths_latest_change_ids, owner_username, request.vault_id, candidates
                )

        need_upload = []
        need_download = []
        conflicts = []
        denied: list = []  # tombstones refused by the checks below

        # Compare every file
        all_paths = set(client_files.keys()) | set(server_files.keys())

        for path in all_paths:
            client_meta = client_files.get(path)
            server_meta = server_files.get(path)

            if client_meta and not server_meta:
                # Exists only on the client
                if client_meta["is_deleted"]:
                    # Already deleted and also absent on the server -> ignore
                    continue
                # Needs upload
                need_upload.append(path)

            elif server_meta and not client_meta:
                # Exists only on the server
                if server_meta["is_deleted"]:
                    # Deleted and also absent on the client -> ignore
                    continue
                # Needs download
                need_download.append(wire_types.FileMeta(**server_meta))

            else:
                # Exists on both sides
                c_hash = client_meta["content_hash"]
                s_hash = server_meta["content_hash"]
                c_del = client_meta["is_deleted"]
                s_del = server_meta["is_deleted"]
                c_time = client_meta["modified_at_ms"]
                s_time = server_meta["modified_at_ms"]

                # 1. Handle the deleted (tombstone) comparison first, above all else
                if c_del and not s_del:
                    # Deleted on the client -> delete the server-side file, but only if it's the
                    # version the client had: its base_hash is the current hash, or this path
                    # hasn't changed since the client's last full sync (synced_change_id). Anything
                    # else is a version the client never saw (another device's edit, or another
                    # device's own note at this path) -- not deleted, sent back for the client to
                    # restore, and reported as a conflict. A tombstone carrying neither (an older
                    # client) is applied unconditionally, as before.
                    base_hash = client_meta["base_hash"]
                    # The deleted version itself, when the client knows it: the version it had
                    # just as surely as its merge base.
                    local_hash = client_meta["local_hash"]
                    conditional = bool(base_hash) or bool(local_hash) or synced_change_id is not None
                    if conditional:
                        allowed = s_hash in {h for h in (base_hash, local_hash) if h}
                        # (The key columns compare exactly -- the startup schema check guarantees
                        # it -- so a path's change rows are never filed under another spelling.)
                        if not allowed and synced_change_id:
                            # A device that never fully synced (0) has seen nothing -- including a
                            # path with no recorded change at all (e.g. one predating the journal).
                            allowed = path_change_ids.get(path, 0) <= synced_change_id
                        if not allowed:
                            # What's there now (an upload can have landed since the scan) is read
                            # after the loop, lock-free (see _current_metas) -- not the scan's view.
                            denied.append(path)
                            continue
                    # The check above used this Delta's scan; the delete re-checks the file itself,
                    # so a version written since (another device's upload) is never removed.
                    expected_hash = s_hash if conditional else None
                    # Offloaded to a worker thread (file I/O + DB writes) so this doesn't block
                    # other clients' RPCs while it runs.
                    client_metadata = dict(context.invocation_metadata())
                    device_name = unquote(client_metadata.get("x-device-name", "Unknown Device"))
                    user_name = unquote(client_metadata.get("x-user-name", "Unknown User"))
                    meta = await vault_slots.run_for_vault(
                        owner_username, request.vault_id, self._delete_on_server, vault_path, owner_username, request.vault_id, path,
                        server_meta, c_time, s_time, device_name, user_name, expected_hash
                    )
                    if meta.get("refused"):
                        current = meta.get("current") or server_meta
                        need_download.append(wire_types.FileMeta(**{k: current[k] for k in ("path", "modified_at_ms", "size_bytes", "content_hash", "is_deleted")}))
                        # Always a conflict here, unlike a denied tombstone (below), which needs a
                        # sent hash in the path's history: this delete had already been ALLOWED --
                        # the device had the scanned server version (its base/local hash matched,
                        # or its cursor covered it) -- and was refused only under the path lock,
                        # because the file changed since (another device's upload) or couldn't be
                        # verified/removed. Either way the device's delete of a version it had was
                        # undone, which is exactly what the conflict tells the user.
                        conflicts.append(path)
                        continue
                    server_files[path] = meta
                    continue

                elif s_del and not c_del:
                    # Deleted on the server -> propagate the tombstone to the client (a download
                    # instruction that prompts the client to remove its own file)
                    need_download.append(wire_types.FileMeta(**server_meta))
                    continue

                # 2. Regular files (both sides exist) — compare hashes
                if c_hash != s_hash:
                    # If the hashes differ, sync (upload or download) unconditionally!
                    if c_time > s_time:
                        # Client is newer -> needs upload
                        need_upload.append(path)
                    elif s_time > c_time:
                        # Server is newer -> needs download
                        need_download.append(wire_types.FileMeta(**server_meta))
                    else:
                        # Timestamps are exactly equal -> default to uploading the client's version
                        # (a safety pin against ending up out of sync)
                        need_upload.append(path)

        # The refused tombstones get what's there now (an upload can have landed since the scan),
        # read in one go -- not the scan's view of them.
        if denied:
            currents = await asyncio.to_thread(self._current_metas, owner_username, request.vault_id, denied)
            had = await asyncio.to_thread(self._history_hashes, owner_username, request.vault_id, denied)
            for path in denied:
                current = currents.get(path)
                if current is None:
                    continue  # gone altogether (a purge): nothing to send back
                need_download.append(wire_types.FileMeta(**_meta_fields(current)))
                # A conflict only where the device demonstrably had a server version (one of the
                # hashes it sent is in this path's history) that has since changed -- the client
                # tells the user its delete was undone. Otherwise (a version the server never had,
                # e.g. a never-synced note renamed away while another device has its own there)
                # refused silently: the server's file just comes down. Deleted meanwhile too: both
                # sides agree -- not a conflict.
                sent = {client_files[path]["base_hash"], client_files[path]["local_hash"]} - {""}
                if not current.get("is_deleted") and sent & had.get(path, set()):
                    conflicts.append(path)

        # Never asked for as an upload: a path any writer would refuse (not in normal form, inside a
        # server temp dir or the marker itself, or one the store can't hold) -- reported instead.
        # Once per path, and off the event loop (it stats the disk and may ask the store).
        def split_uploadable(paths):
            refused = {p for p in paths if _upload_refusal(self.repository, vault_path, p) is not None}
            return [p for p in paths if p not in refused], [p for p in paths if p in refused]

        need_upload, rejected_paths = await asyncio.to_thread(split_uploadable, need_upload)
        return wire_types.DeltaResponse(
            rejected_paths=rejected_paths,
            need_upload=need_upload,
            need_download=need_download,
            conflicts=conflicts,
            latest_change_id=latest_change_id,
            latest_change_stamp=latest_change_stamp,
        )

    # ── server-side merge of bookmarks.json / community-plugins.json ─────────────────────────────
    # A push for one of these files that names the version it was based on (`base_hash`) is merged
    # against whatever the server holds now instead of overwriting it -- see config_merge.py.

    @staticmethod
    def _merge_lock(owner_username: str, vault_id: str, rel_path: str):
        # The vault's shared write lock (see path_locks.py) -- also taken by the scan, history
        # restores and the MCP note tools, so nothing writes between a conditional delete's check
        # and its remove.
        return path_locks.path_lock(owner_username, vault_id, rel_path)

    def _merge_base_dir(self, owner_username: str, vault_id: str, rel_path: str) -> str:
        key = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.data_dir, "merge_bases", owner_username, vault_id, key)

    def _save_merge_base(self, owner_username: str, vault_id: str, rel_path: str,
                         data: bytes, content_hash: str) -> None:
        """Keeps a copy of every version written for a merged path, keyed by content hash, because
        bookmarks.json is excluded from history (history_policy) yet a 3-way merge needs the exact
        version a device last synced. Small files; the newest 50 versions are always kept, and older
        ones only after MERGE_BASE_RETENTION_SECONDS -- a device that was offline for a weekend (or
        a month) must still find its base, otherwise its deletions would be read as "never had it"
        and come back."""
        try:
            base_dir = self._merge_base_dir(owner_username, vault_id, rel_path)
            os.makedirs(base_dir, exist_ok=True)
            target = os.path.join(base_dir, content_hash)
            if os.path.exists(target):
                os.utime(target)  # written again just now: the newest, not pruned as old
            else:
                # Whole or not at all: a cut-short base would read as empty and bring back
                # every entry a device deleted.
                partial = f"{target}.{secrets.token_hex(4)}.part"
                try:
                    with open(partial, "wb") as f:
                        f.write(data)
                    os.replace(partial, target)
                finally:
                    if os.path.exists(partial):
                        os.remove(partial)
            # (A ".part" is no version: never one of the kept ones. One left by a crash -- over an
            # hour old, so no write in progress -- is removed.)
            for n in os.listdir(base_dir):
                if n.endswith(".part"):
                    part = os.path.join(base_dir, n)
                    try:
                        if time.time() - os.path.getmtime(part) > TEMP_MAX_AGE_SECONDS:
                            os.remove(part)
                    except OSError:
                        pass
            versions = sorted((os.path.join(base_dir, n) for n in os.listdir(base_dir) if not n.endswith(".part")),
                              key=os.path.getmtime)
            cutoff = time.time() - MERGE_BASE_RETENTION_SECONDS
            for old in versions[:-50]:
                if os.path.getmtime(old) < cutoff:
                    os.remove(old)
        except Exception as e:
            logger.error(f"Failed to save merge base for {rel_path!r}: {e}")

    def _load_merge_base(self, owner_username: str, vault_id: str, rel_path: str,
                         base_hash: str) -> Optional[bytes]:
        # A content hash (sha256 hex) and nothing else: never a path, or a ".part" being written.
        if not isinstance(base_hash, str) or not _SHA256_HEX.fullmatch(base_hash):
            return None
        try:
            with open(os.path.join(self._merge_base_dir(owner_username, vault_id, rel_path), base_hash), "rb") as f:
                return f.read()
        except OSError:
            return None

    def _merge_with_server_version(self, owner_username: str, vault_id: str, rel_path: str, data: bytes,
                                   calculated_hash: str, modified_at_ms: int, base_hash: str):
        """Returns (data, hash, modified_at_ms) to actually store. Unchanged when the push is a
        fast-forward (server still has the base), already identical, or can't be merged."""
        old_meta = self.repository.load_one(owner_username, vault_id, rel_path)
        if not old_meta or old_meta.get("is_deleted") or not old_meta.get("content_hash"):
            return data, calculated_hash, modified_at_ms
        try:
            with open(os.path.join(self._get_vault_path(owner_username, vault_id), rel_path), "rb") as f:
                theirs = f.read()
        except OSError:
            return data, calculated_hash, modified_at_ms
        # The version the server holds right now may predate merge-base recording (written before
        # this feature existed). Keep it before it is replaced, so devices that last synced it still
        # have a base later -- including on the fast-forward path below.
        self._save_merge_base(owner_username, vault_id, rel_path, theirs, old_meta["content_hash"])
        if old_meta["content_hash"] in (base_hash, calculated_hash):
            return data, calculated_hash, modified_at_ms
        base = self._load_merge_base(owner_username, vault_id, rel_path, base_hash)
        if base is None and base_hash != "0":
            logger.warning(
                f"Merge base {base_hash[:12]} for {rel_path} is gone; merging without deletion semantics"
            )
        merged = merge_config_bytes(base, data, theirs)
        if merged is None or merged == data:
            return data, calculated_hash, modified_at_ms
        # The uploading device records what it sent (not the merge) as its synced version until it
        # downloads the merge, so that exact upload must stay resolvable as a base too -- otherwise a
        # further edit made before that download would be merged without deletion semantics.
        self._save_merge_base(owner_username, vault_id, rel_path, data, calculated_hash)
        # Newer than both inputs, so the uploading device (whose copy is now behind) and every
        # other device pick the merged result up through the ordinary "server is newer" download.
        return merged, hashlib.sha256(merged).hexdigest(), max(modified_at_ms, old_meta["modified_at_ms"]) + 1

    def finalize_pushed_file(self, owner_username: str, vault_id: str, rel_path: str, data: bytes,
                              declared_size: int, modified_at_ms: int, declared_hash: str,
                              device_name: str, user_name: str, base_hash: str = ""):
        """PR6 of #14_옵시디언싱크_정렬_구현계획.md: finalizes one push_req's binary frame (the
        dedup-miss case -- see finalize_deduped_file for the hit case). Per-file, not batched --
        looks up just this one path via repository.load_one() rather than a pre-loaded
        whole-vault cache, since there's no longer a batch boundary to amortize that load
        against (the old UploadFiles/_finalize_uploaded_file batch flow this replaced is gone --
        see llm-wiki/'s PR6 writeup).

        `base_hash` (optional, only sent for bookmarks.json / community-plugins.json): the content
        hash the uploading device last synced ("0" = none). When the server's current version
        differs from it, the two are merged instead of the older one being overwritten."""
        # Refused, not rewritten, when not in normal form: stored under another key than the
        # client's, the file would upload and download again on every sync.
        try:
            vault_path = self._get_vault_path(owner_username, vault_id)
        except ValueError as e:  # an invalid vault id: refused like any other bad request
            return False, str(e)
        refusal = _upload_refusal(self.repository, vault_path, rel_path)
        if refusal:
            return False, refusal
        calculated_hash = hashlib.sha256(data).hexdigest()
        if declared_hash and calculated_hash != declared_hash:
            return False, "Header/eof content hash mismatch"
        if len(data) != declared_size:
            return False, f"Size mismatch: declared {declared_size}, got {len(data)}"

        merging = bool(base_hash) and is_server_merged_path(rel_path)
        # Always under the path's lock: a conditional delete of this path checks-then-removes under
        # the same lock, so an upload can't land between its check and its remove.
        with self._merge_lock(owner_username, vault_id, rel_path):
            if merging:
                data, calculated_hash, modified_at_ms = self._merge_with_server_version(
                    owner_username, vault_id, rel_path, data, calculated_hash, modified_at_ms, base_hash,
                )
            return self._write_pushed_file(
                owner_username, vault_id, rel_path, data, modified_at_ms, calculated_hash, device_name, user_name,
            )

    def _write_pushed_file(self, owner_username: str, vault_id: str, rel_path: str, data: bytes,
                           modified_at_ms: int, calculated_hash: str, device_name: str, user_name: str):
        vault_path = self._get_vault_path(owner_username, vault_id)
        current_file_path = os.path.join(vault_path, rel_path)
        try:
            # The destination folder first: the temp file's place depends on its filesystem.
            os.makedirs(os.path.dirname(current_file_path), exist_ok=True)

            is_new_file = not os.path.exists(current_file_path)
            should_backup = True
            if is_history_excluded_path(rel_path):
                should_backup = False
            elif not is_new_file:
                old_meta = self.repository.load_one(owner_username, vault_id, rel_path)
                old_hash = old_meta.get("content_hash") if old_meta else None
                if old_hash == calculated_hash:
                    history_rows = self.repository.get_history(owner_username, vault_id, rel_path)
                    should_backup = not history_rows

            # Replaced in one step via a temp file a scan never sees (see vault_paths.replace_into):
            # never removed first, so a failure leaves the old file as it was.
            def fill(temp_path):
                with open(temp_path, "wb") as f:
                    f.write(data)

            replace_into(vault_path, current_file_path, fill, "upload")
            mtime_sec = modified_at_ms / 1000.0
            os.utime(current_file_path, (mtime_sec, mtime_sec))
            if is_server_merged_path(rel_path):
                self._save_merge_base(owner_username, vault_id, rel_path, data, calculated_hash)

            meta = {
                "path": rel_path,
                "modified_at_ms": modified_at_ms,
                "size_bytes": len(data),
                "content_hash": calculated_hash,
                "is_deleted": False,
            }

            backup_file_path = None
            if should_backup:
                try:
                    timestamp = int(time.time() * 1000)
                    backup_dir = os.path.join(self.data_dir, "history", owner_username, vault_id)
                    os.makedirs(backup_dir, exist_ok=True)
                    backup_file_path = os.path.join(backup_dir, f"{timestamp}_{secrets.token_hex(4)}.bak")
                    _backup_file(current_file_path, backup_file_path)
                except Exception as backup_err:
                    logger.error(f"Failed to create backup version for {rel_path!r}: {backup_err}")
                    backup_file_path = None

            # A failed batch keeps the backup: the commit may have gone through (a connection
            # lost on its reply) and a row points at it; if not, a purge removes it with the vault.
            with self.repository.batch() as batch:
                batch.save_one(owner_username, vault_id, rel_path, meta)
                batch.record_change(owner_username, vault_id, rel_path, meta)
                if backup_file_path:
                    batch.add_history(
                        owner_username=owner_username, vault_id=vault_id, path=rel_path,
                        modified_at_ms=modified_at_ms, size_bytes=len(data),
                        content_hash=calculated_hash, backup_file_path=backup_file_path,
                        device_name=device_name, user_name=user_name,
                    )
            if self.change_notifier is not None:
                self.change_notifier.notify_change(owner_username, vault_id, meta)

            return True, ""
        except Exception as e:
            logger.error(f"push finalize failed for {rel_path!r}: {e}", exc_info=True)
            return False, "File move failed; see the server log"

    def finalize_deduped_file(self, owner_username: str, vault_id: str, rel_path: str,
                               source_meta: dict, modified_at_ms: int,
                               device_name: str, user_name: str) -> bool:
        """PR6: the server already has this exact content live at some other path in this vault
        (a content-hash dedup hit -- see ws_sync_resource.py's push_req handling), so no bytes
        were transferred. Copies the source file (a copy of its own, not a hard link: setting the new
        file's mtime would change the source's too) to a temp file and puts it in place with one
        os.replace, then records it exactly like a real upload would. False when the source can no
        longer be used."""
        # The source's lock too, and it's re-checked under it: an upload or delete of the source
        # since the lookup would give the new path other content than its recorded hash. False:
        # not deduplicated -- the caller asks for the bytes instead.
        try:
            vault_path = self._get_vault_path(owner_username, vault_id)
        except ValueError:  # an invalid vault id: not deduplicated
            return False
        if _upload_refusal(self.repository, vault_path, rel_path):
            return False
        with path_locks.path_lock(owner_username, vault_id, rel_path, source_meta["path"]):
            current = self.repository.load_one(owner_username, vault_id, source_meta["path"])
            source_path = os.path.join(self._get_vault_path(owner_username, vault_id), source_meta["path"])
            if (current is None or current.get("is_deleted") or current.get("content_hash") != source_meta["content_hash"]
                    or not os.path.exists(source_path)):
                return False
            # Another spelling of the same file on a case-insensitive *disk* (a case-only rename on
            # macOS/Windows): removing the destination would remove the source. (Path keys in the
            # database compare exactly; this is about the filesystem.)
            if source_meta["path"].casefold() == rel_path.casefold():
                return False
            # Edited outside sync since the last scan: its bytes aren't the recorded hash.
            try:
                st = os.stat(source_path)
            except OSError:
                return False  # gone since the check
            # (±1 ms: a float utime can read back truncated.)
            if st.st_size != current.get("size_bytes") or abs(int(st.st_mtime * 1000) - (current.get("modified_at_ms") or 0)) > 1:
                return False
            return self._finalize_deduped_file_locked(owner_username, vault_id, rel_path, source_meta, modified_at_ms, device_name, user_name)

    def _finalize_deduped_file_locked(self, owner_username: str, vault_id: str, rel_path: str,
                                      source_meta: dict, modified_at_ms: int,
                                      device_name: str, user_name: str) -> bool:
        vault_path = self._get_vault_path(owner_username, vault_id)
        source_path = os.path.join(vault_path, source_meta["path"])
        dest_path = os.path.join(vault_path, rel_path)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        # A copy of its own (not a hard link: setting this file's mtime would change the source's
        # too), put in place with one os.replace.
        try:
            replace_into(vault_path, dest_path, lambda temp_path: shutil.copyfile(source_path, temp_path), "dedup")
        except OSError:
            if not os.path.exists(source_path):
                return False  # the source went away: the caller asks for the bytes
            raise
        mtime_sec = modified_at_ms / 1000.0
        os.utime(dest_path, (mtime_sec, mtime_sec))
        if is_server_merged_path(rel_path):
            with open(dest_path, "rb") as f:
                self._save_merge_base(owner_username, vault_id, rel_path, f.read(), source_meta["content_hash"])

        meta = {
            "path": rel_path,
            "modified_at_ms": modified_at_ms,
            "size_bytes": source_meta["size_bytes"],
            "content_hash": source_meta["content_hash"],
            "is_deleted": False,
        }

        backup_file_path = None
        if not is_history_excluded_path(rel_path):
            try:
                timestamp = int(time.time() * 1000)
                backup_dir = os.path.join(self.data_dir, "history", owner_username, vault_id)
                os.makedirs(backup_dir, exist_ok=True)
                backup_file_path = os.path.join(backup_dir, f"{timestamp}_{secrets.token_hex(4)}.bak")
                _backup_file(dest_path, backup_file_path)
            except Exception as backup_err:
                logger.error(f"Failed to create backup version for deduped {rel_path!r}: {backup_err}")
                backup_file_path = None

        # A failed batch keeps the backup: the commit may have gone through (a connection
        # lost on its reply) and a row points at it; if not, a purge removes it with the vault.
        with self.repository.batch() as batch:
            batch.save_one(owner_username, vault_id, rel_path, meta)
            batch.record_change(owner_username, vault_id, rel_path, meta)
            if backup_file_path:
                batch.add_history(
                    owner_username=owner_username, vault_id=vault_id, path=rel_path,
                    modified_at_ms=modified_at_ms, size_bytes=meta["size_bytes"],
                    content_hash=meta["content_hash"], backup_file_path=backup_file_path,
                    device_name=device_name, user_name=user_name,
                )
        if self.change_notifier is not None:
            self.change_notifier.notify_change(owner_username, vault_id, meta)
        return True

    async def DownloadFiles(self, request, context):
        CHUNK_SIZE = 256 * 1024
        write_lock = asyncio.Lock()

        async def stream_file(vault_id: str, rel_path: str) -> None:
            if rel_path is None:
                return
            # Caps how many files are being streamed at once (see _download_semaphore) --
            # without this, a DownloadBatchRequest listing thousands of paths (a fresh vault's
            # first sync, for example) fanned out into that many concurrent tasks with no limit.
            async with self._download_semaphore:
                try:
                    await self._stream_download_file(vault_id, rel_path, context, write_lock, CHUNK_SIZE)
                except Exception as e:
                    # One file's failure (I/O error, or a write() that raises because the
                    # underlying connection hiccuped) must never take the rest of the batch
                    # down with it. It used to: an unguarded write() raising here propagated
                    # out of asyncio.gather() below and aborted the *entire* DownloadFiles
                    # call -- and since the client's retry loop only shrinks its retry list on
                    # a per-file ack, a whole-stream failure left every file in the batch
                    # (thousands, for a first sync) unaccounted for and therefore re-requested
                    # identically, and failing identically, on every retry.
                    logger.error(f"Failed to stream {rel_path!r} for download: {e}")

        tasks = []
        vault_id = request.vault_id
        for path in request.paths:
            # The one path rule uploads, the scan and Delta use: "/" only (a backslash is part of
            # a name on POSIX), and "..draft.md" is a name, not a way out.
            rel_path = _safe_rel_path(path)
            tasks.append(asyncio.create_task(stream_file(vault_id, rel_path)))

        if tasks:
            await asyncio.gather(*tasks)

    async def _stream_download_file(self, vault_id: str, rel_path: str, context, write_lock: asyncio.Lock,
                                     chunk_size: int) -> None:
        try:
            owner_username = self._verify_vault_access(vault_id, context)
            vault_path = self._get_vault_path(owner_username, vault_id)
        except Exception as e:
            logger.error(f"DownloadFiles ownership check failed for vault {vault_id!r}: {e}")
            return

        if (any(part.casefold().startswith(FALLBACK_TEMP_PREFIX) for part in rel_path.split("/")[:-1])
                and in_server_temp_dir(vault_path, rel_path)):
            return  # a file in a temp folder the server made (or its marker) is no vault file
        file_path = os.path.join(vault_path, rel_path)
        file_meta = self.repository.load_one(owner_username, vault_id, rel_path)

        if file_meta and file_meta.get("is_deleted"):
            return
        # Opened first, before any frame goes out: a file deleted or replaced meanwhile is either
        # not sent at all or sent whole as the one opened -- its header's size and mtime come from
        # this open file, never from an earlier stat of a path that has changed since.
        try:
            f = await asyncio.to_thread(open, file_path, 'rb')
        except OSError:
            return  # gone, or not a file
        try:
            await self._stream_open_file(f, vault_id, rel_path, file_meta, context, write_lock, chunk_size)
        finally:
            f.close()

    async def _stream_open_file(self, f, vault_id, rel_path, file_meta, context, write_lock, chunk_size):
        stat = os.fstat(f.fileno())
        mtime_ms = int(stat.st_mtime * 1000)
        total_bytes = stat.st_size
        if file_meta:
            content_hash = file_meta.get("content_hash")
        else:
            # Rare fallback path (no metadata row yet) — hashing can be slow for large
            # files, so keep it off the event loop.
            content_hash = await asyncio.to_thread(_sha256_of_open_file, f)

        # Held for this file's *entire* header-through-eof emission, not re-acquired per chunk --
        # concurrent tasks for other paths in the same DownloadFiles batch (see below) would
        # otherwise interleave their own header/data/eof writes with this file's on the wire.
        # gRPC-Web's FileChunk.ChunkData carried a path field that let the client demultiplex
        # interleaved chunks; the WS transport's raw binary data frames deliberately don't (see
        # #11_websocket_동기화_프로토콜_설계.md's "왜 JSON인가"), so the server has to guarantee
        # non-interleaving instead. Concurrent disk reads across files are unaffected -- only the
        # wire emission is serialized per file.
        async with write_lock:
            await context.write(wire_types.FileChunk(header=wire_types.ChunkHeader(
                vault_id=vault_id,
                path=rel_path,
                total_bytes=total_bytes,
                modified_at_ms=mtime_ms,
            )))

            sequence = 0
            # Blocking file I/O is offloaded to a worker thread so reading one file doesn't
            # stall the event loop (and therefore every other concurrent download/RPC).
            while True:
                data = await asyncio.to_thread(f.read, chunk_size)
                if not data:
                    break
                await context.write(wire_types.FileChunk(data=wire_types.ChunkData(
                    path=rel_path,
                    sequence=sequence,
                    data=data,
                )))
                sequence += 1

            await context.write(wire_types.FileChunk(eof=wire_types.ChunkEOF(
                path=rel_path,
                content_hash=content_hash,
            )))

    async def GetFileHistory(self, request, context):
        logger.info(f"gRPC GetFileHistory called: vault_id={request.vault_id!r}, path={request.path!r}")
        try:
            owner_username = self._verify_vault_access(request.vault_id, context)
            history_rows = self.repository.get_history(owner_username, request.vault_id, request.path)
            logger.info(f"Found {len(history_rows)} history rows for {request.path!r}")
            versions = []
            for row in history_rows:
                versions.append(wire_types.HistoryVersion(
                    history_id=row["history_id"],
                    modified_at_ms=row["modified_at_ms"],
                    size_bytes=row["size_bytes"],
                    content_hash=row["content_hash"],
                    device_name=row.get("device_name", "Unknown Device"),
                    user_name=row.get("user_name", "Unknown User"),
                    deleted=bool(row.get("deleted", False)),
                    related_path=row.get("related_path"),
                ))
            return wire_types.HistoryResponse(versions=versions)
        except Exception as e:
            logger.error(f"GetFileHistory failed for {request.path!r}: {e}")
            await context.abort(StatusCode.INTERNAL, str(e))

    async def DownloadHistoryVersion(self, request, context):
        logger.info(f"gRPC DownloadHistoryVersion called: vault_id={request.vault_id!r}, history_id={request.history_id}")
        CHUNK_SIZE = 256 * 1024
        try:
            owner_username = self._verify_vault_access(request.vault_id, context)
            row = self.repository.get_history_by_id(owner_username, request.history_id)
            # Another vault's entry is "not found" here, never copied into or served from this one.
            if row and row.get("vault_id") != request.vault_id:
                row = None
            if not row:
                await context.abort(StatusCode.NOT_FOUND, "History version not found")
                return

            backup_file_path = row["backup_file_path"]
            if not os.path.exists(backup_file_path):
                await context.abort(StatusCode.NOT_FOUND, "Backup file not found on disk")
                return

            target_path = request.path if request.path else row["path"]

            # 1. Send the header
            header = wire_types.ChunkHeader(
                vault_id=request.vault_id,
                path=target_path,
                total_bytes=row["size_bytes"],
                modified_at_ms=row["modified_at_ms"]
            )
            yield wire_types.FileChunk(header=header)

            # 2. Send the data
            sequence = 0
            with open(backup_file_path, 'rb') as f:
                while True:
                    data = f.read(CHUNK_SIZE)
                    if not data:
                        break
                    chunk_data = wire_types.ChunkData(
                        path=target_path,
                        sequence=sequence,
                        data=data
                    )
                    yield wire_types.FileChunk(data=chunk_data)
                    sequence += 1

            # 3. Send the EOF
            eof = wire_types.ChunkEOF(
                path=target_path,
                content_hash=row["content_hash"]
            )
            yield wire_types.FileChunk(eof=eof)
        except Exception as e:
            logger.error(f"DownloadHistoryVersion failed: {e}")
            await context.abort(StatusCode.INTERNAL, str(e))

    async def RestoreHistoryVersion(self, request, context):
        try:
            owner_username = self._verify_vault_access(request.vault_id, context)
            # 1. Look up the history entry in the DB
            row = self.repository.get_history_by_id(owner_username, request.history_id)
            # Another vault's entry is "not found" here, never copied into or served from this one.
            if row and row.get("vault_id") != request.vault_id:
                row = None
            if not row:
                return wire_types.RestoreHistoryResponse(ok=False, error="History version not found")

            backup_file_path = row["backup_file_path"]
            if not os.path.exists(backup_file_path):
                return wire_types.RestoreHistoryResponse(ok=False, error="Backup file not found on disk")

            # 2. Set the restore target path
            target_path = request.path if request.path else row["path"]
            # The metadata key is the normalized path ("./a.md", "dir//a.md" -> one file), by the rule
            # uploads use: "/" is the only separator (a backslash is part of a POSIX file name), and
            # an absolute path, "." or a ".." escape is refused.
            safe_target = _safe_rel_path(target_path)
            if safe_target is None:
                # Absolute, ".", or escaping with "..".
                return wire_types.RestoreHistoryResponse(ok=False, error="Invalid target path (escape attempt)")
            target_path = safe_target
            if (not writable_target(self._get_vault_path(owner_username, request.vault_id), target_path)
                    or not _storable_path(self.repository, target_path)):
                return wire_types.RestoreHistoryResponse(ok=False, error="Invalid target path")

            # 3. Locate the file on the server's physical storage
            vault_path = self._get_vault_path(owner_username, request.vault_id)
            # Resolved (os.path.abspath, not just joined) before the prefix check below -- a
            # relative ".." segment in target_path (e.g. "../escaped.md") otherwise still passes
            # a plain startswith(vault_path) check on the *unresolved* joined string (it's a
            # textual prefix match, so ".../vault1/../escaped.md" "starts with" ".../vault1"),
            # only to have os.makedirs/shutil.copy2 below resolve the ".." for real and write
            # outside the vault -- this was a live path-traversal bug, found via a coverage-drive
            # test (llm-wiki/10-*.md), fixed here.
            dest_file_path = os.path.abspath(os.path.join(vault_path, target_path))
            vault_path_abs = os.path.abspath(vault_path)

            # Security check: prevent escaping into a parent directory. The os.sep suffix on
            # vault_path_abs (rather than a bare startswith) also closes a narrower sibling-path
            # false positive -- without it, a vault_path_abs of ".../alice" would incorrectly
            # accept an escape into ".../alice2" too, since that string also "starts with"
            # ".../alice".
            if dest_file_path != vault_path_abs and not dest_file_path.startswith(vault_path_abs + os.sep):
                return wire_types.RestoreHistoryResponse(ok=False, error="Invalid target path (escape attempt)")

            # 4./5. Restore by overwriting, and record it -- under the path's write lock (shared with
            # uploads and conditional deletes), in a worker thread so waiting for it doesn't block
            # the event loop.
            def restore_locked():
                with path_locks.path_lock(owner_username, request.vault_id, target_path):
                    os.makedirs(os.path.dirname(dest_file_path), exist_ok=True)
                    # Overwrite with a copy, put in place with one os.replace (never removed first).
                    # copyfile, not copy2: a fresh mtime, so the temp-dir sweep (files over an hour
                    # old) can't take it before it lands -- the mtime is set below anyway.
                    replace_into(vault_path, dest_file_path,
                                 lambda temp_path: shutil.copyfile(backup_file_path, temp_path), "restore")
                    # A restore counts as a new change, so mtime has to be set to now — otherwise
                    # the client won't recognize it as newer and won't download it
                    mtime_ms = int(time.time() * 1000)
                    os.utime(dest_file_path, (mtime_ms / 1000.0, mtime_ms / 1000.0))
                    restored = {
                        "path": target_path,
                        "modified_at_ms": mtime_ms,
                        "size_bytes": row["size_bytes"],
                        "content_hash": row["content_hash"],
                        "is_deleted": False
                    }
                    with self.repository.batch() as batch:  # together (see _merge_and_save)
                        batch.save_one(owner_username, request.vault_id, target_path, restored)
                        batch.record_change(owner_username, request.vault_id, target_path, restored)
                    if is_server_merged_path(target_path):
                        # A device that gets this version merges against it later (see uploads).
                        with open(dest_file_path, "rb") as f:
                            self._save_merge_base(owner_username, request.vault_id, target_path,
                                                  f.read(), row["content_hash"])
                    return restored

            meta = await vault_slots.run_for_vault(owner_username, request.vault_id, restore_locked)
            current_mtime_ms = meta["modified_at_ms"]

            if self.change_notifier is not None:
                self.change_notifier.notify_change(owner_username, request.vault_id, meta)

            # Record the restored state itself as a new change version in history (reusing the
            # existing path for the physical backup)
            try:
                client_metadata = dict(context.invocation_metadata())
                device_name = unquote(client_metadata.get("x-device-name", "Unknown Device"))
                user_name = unquote(client_metadata.get("x-user-name", "Unknown User"))

                await asyncio.to_thread(
                    self.repository.add_history,
                    owner_username=owner_username,
                    vault_id=request.vault_id,
                    path=target_path,
                    modified_at_ms=current_mtime_ms,
                    size_bytes=row["size_bytes"],
                    content_hash=row["content_hash"],
                    backup_file_path=backup_file_path,
                    device_name=device_name,
                    user_name=user_name
                )
                logger.info(f"Restore version history added for {target_path!r} referencing {backup_file_path}")
            except Exception as backup_err:
                logger.error(f"Failed to record restore version history for {target_path!r}: {backup_err}")

            logger.info(f"Server-side restore completed: vault={request.vault_id!r}, path={target_path!r}, history_id={request.history_id}")
            return wire_types.RestoreHistoryResponse(ok=True)
        except Exception as e:
            logger.error(f"RestoreHistoryVersion failed: {e}")
            return wire_types.RestoreHistoryResponse(ok=False, error=str(e))

    async def GetSize(self, request, context):
        """Mirrors Obsidian core's own Sync client's size() -- see
        #11_websocket_동기화_프로토콜_설계.md's re-analysis. limit_bytes is always -1 (no
        limit): this project has no per-account storage quota system, unlike the hosted service
        core's own client talks to."""
        owner_username = self._verify_vault_access(request.vault_id, context)
        vault_size = await asyncio.to_thread(self.repository.get_vault_size_bytes, owner_username, request.vault_id)
        total_size = await asyncio.to_thread(self.repository.get_total_size_bytes, owner_username)
        return wire_types.SizeResponse(vault_size_bytes=vault_size, total_size_bytes=total_size, limit_bytes=-1)

    async def PurgeVault(self, request, context):
        """Mirrors Obsidian core's own Sync client's purge() (the settings screen's destructive
        "purge remote data" button) -- see #11_websocket_동기화_프로토콜_설계.md's re-analysis.
        Irreversible: deletes every metadata row, history row, and history backup file for this
        (owner, vault), then the vault's own file directory. Deliberately does not touch the
        client's local files or trigger a fresh Delta for other connected sessions of this vault
        -- that's for a caller to handle (see ws_sync_resource.py's wiring)."""
        try:
            owner_username, caller = self._verify_vault_access_and_caller(request.vault_id, context)
            if caller != owner_username:
                # A collaborator syncs a shared vault; only its owner can wipe it.
                return wire_types.PurgeResponse(ok=False, error="Only the vault's owner can purge it")
            vault_path = self._get_vault_path(owner_username, request.vault_id)

            def purge_locked():
                # Under the vault lock, like the scan's save: no upload, delete or restore lands
                # half way through (a live row for a file the rmtree removes).
                with path_locks.vault_lock(owner_username, request.vault_id):
                    # No same-folder check here: the server runs on Linux, whose disks tell names
                    # that differ in case or Unicode normalization apart, so two vaults never share
                    # a folder. (On a disk that folds them they would; see tests/test_round33.py.)
                    try:
                        backup_paths = self.repository.purge_vault(owner_username, request.vault_id)
                        for backup_path in backup_paths:
                            try:
                                if os.path.exists(backup_path):
                                    os.remove(backup_path)
                            except Exception as backup_err:
                                logger.error(f"Failed to remove history backup {backup_path!r} during purge: {backup_err}")

                        not_removed = []

                        def log_leftover(_func, path, exc):
                            if not isinstance(exc, FileNotFoundError):
                                not_removed.append(path)
                                logger.error(f"Purge of {owner_username}/{request.vault_id!r}: could not remove {path!r}: {exc}")

                        try:
                            if os.path.exists(vault_path):
                                shutil.rmtree(vault_path, onexc=log_leftover)
                        finally:
                            # Every bookmarks/community-plugins version kept as a merge base: the
                            # vault's data too, removed even if the folder above wasn't fully.
                            # And the vault's history folder whole: backups no row names (kept as a
                            # deleted file's only copy, or after a failed commit) are its data too.
                            for leftover in (os.path.join(self.data_dir, "merge_bases", owner_username, request.vault_id),
                                             os.path.join(self.data_dir, "history", owner_username, request.vault_id)):
                                if os.path.isdir(leftover):
                                    shutil.rmtree(leftover, onexc=log_leftover)
                        if not_removed:
                            # The rows are gone, but files stay (e.g. owned by another user): the
                            # next scan would sync them back as new, so the owner must be told.
                            raise OSError(f"{len(not_removed)} file(s) of the vault could not be removed; see the server log")
                    finally:
                        # Once it's done (or failed half way): a walk that began meanwhile saw the
                        # old count, so its save re-checks the files it found.
                        key = (owner_username, request.vault_id)
                        self._purge_generation[key] = self._purge_generation.get(key, 0) + 1

            await vault_slots.run_for_vault(owner_username, request.vault_id, purge_locked)
            logger.info(f"Vault purged: owner={owner_username}, vault={request.vault_id!r}")
            return wire_types.PurgeResponse(ok=True)
        except Exception as e:
            logger.error(f"PurgeVault failed: {e}")
            return wire_types.PurgeResponse(ok=False, error=str(e))

    async def GetUsernames(self, request, context):
        """Mirrors Obsidian core's own Sync client's getUsernames() (used there to attribute
        history entries to collaborators on a shared vault) -- see
        #11_websocket_동기화_프로토콜_설계.md's re-analysis and
        wire_types.UsernamesResponse's docstring. Lists the vault's owner plus every account
        with an accepted vault-sharing invite for it (14_vault_sharing_설계.md)."""
        owner_username = self._verify_vault_access(request.vault_id, context)
        collaborators = self.repository.get_accepted_share_usernames(owner_username, request.vault_id)
        usernames = [owner_username] + [u for u in collaborators if u != owner_username]
        return wire_types.UsernamesResponse(usernames=usernames)
