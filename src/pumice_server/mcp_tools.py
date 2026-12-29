"""Pure handler functions for the read-only MCP tools (5절 of MCP_STREAMABLE_HTTP_구현_계획.md,
plus get_recent_notes/search_notes added afterward as natural read-only extensions) --
deliberately free of the mcp SDK and of Twisted, wrapping
only `repository.py`'s existing methods, so they're directly unit-testable (see test_mcp_tools.py).
McpResource's on_call_tool dispatches tool-name -> one of these, then wraps the return dict into
the SDK's CallToolResult shape.

Every function takes `repository` first and `owner_username` (already resolved from the caller's
Bearer token by McpResource, never taken from tool arguments -- a tool argument for this would let
a caller impersonate any account) as the authorization boundary; repository.py's own methods already
scope every query to (owner_username, vault_id), so there is no cross-account leak risk here beyond
what repository.py itself already guards.
"""

import base64
import hashlib
import logging
import os
import time
from typing import Callable, Optional

from . import path_locks
from .config_merge import is_server_merged_path
from .history_store import read_backup
from .vault_paths import resolve_vault_dir, safe_rel_path, unstorable_reason
from .e2ee import DecryptionError, decrypt, derive_key, encrypt

logger = logging.getLogger(__name__)


def _notify_change(notify, owner_username: str, vault_id: str, meta: dict) -> None:
    """Tells the vault's connected devices about a change that is already saved (docs/specs/
    mcp-live-change-notify.md). A failure is logged and swallowed: the change is stored, and a
    device that misses the push gets it at its next sync."""
    if notify is None:
        return
    try:
        notify(owner_username, vault_id, meta)
    except Exception as e:
        logger.error(f"MCP: live change notification for {meta.get('path')!r} failed: {e}")


class ToolError(Exception):
    """Client-facing tool error (not found, decryption failed, wrong owner, ...) -- McpResource
    catches this and turns it into an MCP tool error result, never a raw traceback."""


def list_vaults(repository, owner_username: str) -> dict:
    return {"vaults": repository.get_vaults_by_owner(owner_username)}


def list_files(repository, owner_username: str, vault_id: str) -> dict:
    files = repository.load_all(owner_username, vault_id)
    return {
        "files": [
            {
                "path": meta["path"],
                "modified_at_ms": meta["modified_at_ms"],
                "size_bytes": meta["size_bytes"],
                "content_hash": meta["content_hash"],
            }
            for meta in files.values()
            if not meta.get("is_deleted")
        ]
    }


def get_file_history(repository, owner_username: str, vault_id: str, path: str) -> dict:
    entries = repository.get_history(owner_username, vault_id, path)
    return {
        "history": [
            {
                "history_id": e["history_id"],
                "modified_at_ms": e["modified_at_ms"],
                "size_bytes": e["size_bytes"],
                "content_hash": e["content_hash"],
                "device_name": e["device_name"],
                "user_name": e["user_name"],
                "deleted": bool(e["deleted"]),
                "related_path": e.get("related_path"),
            }
            for e in entries
        ]
    }


def list_published_files(repository, owner_username: str, vault_id: str) -> dict:
    return {"published_files": repository.get_published_files(owner_username, vault_id)}


def _decrypt_and_encode(raw: bytes, e2ee_password: Optional[str], vault_id: str) -> tuple[str, str]:
    """Shared by read_file_version and read_note: decrypts raw if e2ee_password is given, then
    decodes as UTF-8 text, falling back to base64 for binary content -- but only once a password
    was actually supplied. Binary content with no password more likely means "this vault is
    encrypted and you forgot the password" than "this is a real binary file", so that case gets a
    clear error instead of silently returning opaque base64."""
    if e2ee_password:
        key = derive_key(e2ee_password, vault_id)
        try:
            raw = decrypt(raw, key)
        except DecryptionError as e:
            raise ToolError(f"Decryption failed: {e}") from e

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        if not e2ee_password:
            raise ToolError(
                "Content is not valid UTF-8 text and no e2ee_password was provided -- if this "
                "vault has end-to-end encryption enabled, retry this tool call with the "
                "e2ee_password argument set."
            )
        return base64.b64encode(raw).decode("ascii"), "base64"


def read_file_version(
    repository,
    owner_username: str,
    history_id: int,
    e2ee_password: Optional[str] = None,
    read_bytes: Optional[Callable[[str], bytes]] = None,
) -> dict:
    entry = repository.get_history_by_id(owner_username, history_id)
    if entry is None:
        raise ToolError(f"No history entry with id {history_id} found for this account")
    if entry.get("deleted"):
        raise ToolError(f"History entry {history_id} is a deletion tombstone -- there is no content to read")

    if read_bytes is not None:
        raw = read_bytes(entry["backup_file_path"])
    else:
        raw = read_backup(repository, owner_username, entry)
        if raw is None:
            raise ToolError(f"The stored content of history entry {history_id} is not there any more")
    content, encoding = _decrypt_and_encode(raw, e2ee_password, entry["vault_id"])
    return {"path": entry["path"], "content": content, "encoding": encoding}


def read_note(
    repository,
    owner_username: str,
    vault_id: str,
    path: str,
    read_file: Callable[[str, str, str], bytes],
    e2ee_password: Optional[str] = None,
) -> dict:
    """Reads a note's current (live) content by path -- the one-call equivalent of
    get_file_history + read_file_version(latest history_id), for the common case of just wanting
    what's there right now."""
    meta = repository.load_one(owner_username, vault_id, path)
    if meta is None or meta.get("is_deleted"):
        raise ToolError(f"No note found at '{path}' in this vault")

    try:
        raw = read_file(owner_username, vault_id, path)
    except OSError as e:
        raise ToolError(f"Could not read '{path}': {e}") from e

    content, encoding = _decrypt_and_encode(raw, e2ee_password, vault_id)
    return {"path": path, "content": content, "encoding": encoding}


def get_recent_notes(repository, owner_username: str, vault_id: str, limit: int = 20) -> dict:
    files = repository.load_all(owner_username, vault_id)
    active = [meta for meta in files.values() if not meta.get("is_deleted")]
    active.sort(key=lambda meta: meta.get("modified_at_ms", 0), reverse=True)
    return {
        "files": [
            {
                "path": meta["path"],
                "modified_at_ms": meta["modified_at_ms"],
                "size_bytes": meta["size_bytes"],
                "content_hash": meta["content_hash"],
            }
            for meta in active[:limit]
        ]
    }


def resolve_vault_file_path(data_dir: str, owner_username: str, vault_id: str, relative_path: str,
                            must_exist: bool = True, refuse_trailing_space: bool = False,
                            changing: bool = False) -> str:
    """Resolves a note's live on-disk path under data_dir/vaults/<owner>/<vault_id>/ (the tree
    service.py's _scan_save treats as a vault's current content -- distinct from history's
    per-version backup files). Rejects any relative_path that would escape that directory, via a
    real path-component comparison (os.path.commonpath) rather than a string-prefix check, since
    e.g. ".../vault1" is not a prefix-safe boundary against ".../vault1x"."""
    # The one vault-folder rule service and web use (plain names; on a padding database, no
    # trailing space -- 'notes ' would be a second folder for the 'notes' rows).
    try:
        vault_dir = resolve_vault_dir(os.path.join(data_dir, "vaults"), owner_username, vault_id,
                                      refuse_trailing_space=refuse_trailing_space)
    except ValueError:
        raise ToolError(f"Invalid vault_id: '{vault_id}'")
    if changing and relative_path.startswith(".") and is_server_merged_path(relative_path):
        # Settings the server merges (bookmarks, community plugins, in the config folder -- a
        # dot folder, .obsidian by default): read freely, but changed through sync only, which
        # keeps their merge bases. research/bookmarks.json is an ordinary file.
        raise ToolError(f"'{relative_path}' is a settings file, not a note")
    # Reading: one of the owner's own vaults (its folder under vaults/<owner>/). A write may be the
    # vault's first file (a new or just-purged vault) and creates the folder -- the plain-id and
    # commonpath checks keep it inside the owner's vaults.
    if must_exist and not os.path.isdir(vault_dir):
        raise ToolError(f"No vault '{vault_id}' for this account")
    full_path = os.path.abspath(os.path.join(vault_dir, relative_path))
    if os.path.commonpath([vault_dir, full_path]) != vault_dir:
        raise ToolError(f"Invalid path: '{relative_path}' escapes the vault directory")
    return full_path


def _try_decrypt_and_decode_for_scan(raw: bytes, key: Optional[bytes]) -> Optional[str]:
    """Shared by search_notes and search_by_frontmatter: best-effort decrypt+decode for a
    whole-vault scan. Unlike _decrypt_and_encode (used for a single targeted read), this returns
    None instead of raising on any failure -- a handful of unreadable/undecryptable/binary files
    is the normal case across a whole vault, not an error worth aborting the scan over."""
    if key is not None:
        try:
            raw = decrypt(raw, key)
        except DecryptionError:
            return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _scan_vault_text_files(repository, owner_username: str, vault_id: str, read_file, key: Optional[bytes]):
    """Shared iteration for search_notes/search_by_frontmatter: yields (path, text) for every
    active file that can be read, (optionally) decrypted, and decoded as UTF-8 -- everything else
    is silently skipped (see _try_decrypt_and_decode_for_scan)."""
    files = repository.load_all(owner_username, vault_id)
    for path, meta in sorted(files.items()):
        if meta.get("is_deleted"):
            continue
        try:
            raw = read_file(owner_username, vault_id, path)
        except OSError:
            continue
        text = _try_decrypt_and_decode_for_scan(raw, key)
        if text is None:
            continue
        yield path, text


def search_notes(
    repository,
    owner_username: str,
    vault_id: str,
    query: str,
    read_file: Callable[[str, str, str], bytes],
    e2ee_password: Optional[str] = None,
    max_results: int = 50,
) -> dict:
    """Full-text search across a vault's current (non-deleted) files."""
    key = derive_key(e2ee_password, vault_id) if e2ee_password else None
    query_lower = query.lower()
    matches = []
    truncated = False

    for path, text in _scan_vault_text_files(repository, owner_username, vault_id, read_file, key):
        idx = text.lower().find(query_lower)
        if idx == -1:
            continue

        if len(matches) >= max_results:
            truncated = True
            break

        start = max(0, idx - 60)
        end = min(len(text), idx + len(query) + 60)
        snippet = text[start:end].replace("\n", " ")
        matches.append({"path": path, "snippet": snippet})

    return {"matches": matches, "truncated": truncated}


def _parse_frontmatter(text: str) -> dict:
    """Minimal 'key: value' YAML frontmatter parser (leading '---' ... '---' block). Doesn't
    handle nested structures or real YAML lists -- good enough for simple tag/status-style
    lookups; this server has no YAML dependency to reach for otherwise."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    frontmatter = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line:
            key, value = line.split(":", 1)
            frontmatter[key.strip().lower()] = value.strip().strip('"').strip("'").lower()
    return frontmatter


def search_by_frontmatter(
    repository,
    owner_username: str,
    vault_id: str,
    key: str,
    value: str,
    read_file: Callable[[str, str, str], bytes],
    e2ee_password: Optional[str] = None,
    max_results: int = 50,
) -> dict:
    """Finds notes whose YAML frontmatter has `key` containing `value` (substring, case
    insensitive -- e.g. key="tags", value="urgent" matches `tags: [project, urgent]`)."""
    encryption_key = derive_key(e2ee_password, vault_id) if e2ee_password else None
    key_lower = key.lower()
    value_lower = value.lower()
    matches = []
    truncated = False

    for path, text in _scan_vault_text_files(repository, owner_username, vault_id, read_file, encryption_key):
        frontmatter = _parse_frontmatter(text)
        if key_lower not in frontmatter or value_lower not in frontmatter[key_lower]:
            continue

        if len(matches) >= max_results:
            truncated = True
            break
        matches.append(path)

    return {"paths": matches, "truncated": truncated}


def _vault_looks_encrypted(
    repository, owner_username: str, vault_id: str, read_file: Callable[[str, str, str], bytes], sample_size: int
) -> bool:
    """Heuristic for write_note when no e2ee_password was given: sample a few of the vault's
    existing active files and see if they fail to decode as UTF-8 text. The server has no actual
    record of whether E2EE is on (it's a client-local setting, never transmitted -- see #5-1), so
    this is the same kind of best-effort inference read_note/read_file_version already use, just
    applied before a write instead of after a read.

    Requires the ENTIRE sample to fail decoding, not just one file -- E2EE encrypts every file
    uniformly, so a genuinely encrypted vault's sample should fail unanimously. A vault with
    ordinary binary attachments (images, PDFs, ...) mixed in with plaintext notes is the normal
    case, not a signal of encryption; treating any single binary file in the sample as "looks
    encrypted" produces false positives whenever such a file happens to sort early among the
    vault's paths (confirmed in production: a .jpg attachment alone triggered this on an
    unencrypted vault). A vault with no existing files (or none readable) is treated as
    unencrypted -- there's nothing to infer from, and the first write establishes the convention.
    """
    files = repository.load_all(owner_username, vault_id)
    active_paths = sorted(path for path, meta in files.items() if not meta.get("is_deleted"))

    checked = 0
    failed = 0
    for sample_path in active_paths[:sample_size]:
        try:
            raw = read_file(owner_username, vault_id, sample_path)
        except OSError:
            continue
        checked += 1
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            failed += 1

    return checked > 0 and failed == checked


def _encode_note(repository, owner_username: str, vault_id: str, content: str,
                 read_file: Callable[[str, str, str], bytes], e2ee_password: Optional[str], sample_size: int):
    # Reads only (the KDF, the encrypted-vault sampling): no lock needed.
    plaintext_bytes = content.encode("utf-8")

    if e2ee_password:
        key = derive_key(e2ee_password, vault_id)
        raw = encrypt(plaintext_bytes, key)
        encrypted = True
    else:
        if _vault_looks_encrypted(repository, owner_username, vault_id, read_file, sample_size):
            raise ToolError(
                "This vault appears to have end-to-end encryption enabled (existing notes aren't "
                "plain text) -- retry with the e2ee_password argument set. Writing plain text here "
                "would break decryption for every other device syncing this vault."
            )
        raw = plaintext_bytes
        encrypted = False
    return raw, encrypted


def _store_note(repository, owner_username: str, vault_id: str, path: str, raw: bytes, encrypted: bool,
                write_file: Callable[[str, str, str, bytes], dict], notify=None) -> dict:
    write_result = write_file(owner_username, vault_id, path, raw)
    content_hash = hashlib.sha256(raw).hexdigest()

    meta = {
        "path": path,
        "modified_at_ms": write_result["modified_at_ms"],
        "size_bytes": write_result["size_bytes"],
        "content_hash": content_hash,
        "is_deleted": False,
    }
    # The metadata and its journal row together (all or nothing).
    with repository.batch() as batch:
        batch.save_one(owner_username, vault_id, path, meta)
        batch.record_change(owner_username, vault_id, path, meta)
    _notify_change(notify, owner_username, vault_id, meta)
    if write_result.get("backup_content") is not None:  # none for a file with no history (see the writer)
        repository.add_history(
            owner_username=owner_username,
            vault_id=vault_id,
            path=path,
            modified_at_ms=write_result["modified_at_ms"],
            size_bytes=write_result["size_bytes"],
            content_hash=content_hash,
            backup_file_path="",
            content=write_result["backup_content"],
            device_name="MCP",
            user_name=owner_username,
        )

    return {"path": path, "size_bytes": write_result["size_bytes"], "encrypted": encrypted}


def _delete_note_unlocked(
    repository,
    owner_username: str,
    vault_id: str,
    path: str,
    delete_file: Callable[[str, str, str], dict],
    notify=None,
) -> dict:
    """Soft-deletes a note -- mirrors service.py's own _delete_on_server exactly: a history entry
    backing up the last version (if the file still exists on disk), then a separate tombstone
    history entry (deleted=True, no content), then the metadata row itself marked is_deleted.
    Recoverable via history, not a hard delete. No E2EE handling needed -- deleting doesn't touch
    file content at all."""
    meta = repository.load_one(owner_username, vault_id, path)
    if meta is None or meta.get("is_deleted"):
        raise ToolError(f"No note found at '{path}' in this vault")

    delete_result = delete_file(owner_username, vault_id, path)
    deleted_at_ms = delete_result["deleted_at_ms"]
    backup_content = delete_result.get("backup_content")

    if backup_content is not None:
        # The history row describes the bytes that were read: the stored record's time only while
        # the file still is that version (it can have changed on the disk since the last scan).
        on_disk_mtime = delete_result.get("modified_at_ms")
        same_version = len(backup_content) == meta["size_bytes"] and \
            (on_disk_mtime is None or abs(on_disk_mtime - meta["modified_at_ms"]) <= 1)
        repository.add_history(
            owner_username=owner_username,
            vault_id=vault_id,
            path=path,
            modified_at_ms=meta["modified_at_ms"] if same_version else on_disk_mtime,
            size_bytes=len(backup_content),
            content_hash=hashlib.sha256(backup_content).hexdigest(),
            backup_file_path="",
            content=backup_content,
            device_name="MCP",
            user_name=owner_username,
        )

    repository.add_history(
        owner_username=owner_username,
        vault_id=vault_id,
        path=path,
        modified_at_ms=deleted_at_ms,
        size_bytes=0,
        content_hash="",
        backup_file_path="",
        device_name="MCP",
        user_name=owner_username,
        deleted=True,
    )

    tombstone_meta = {
        "path": path,
        "modified_at_ms": deleted_at_ms,
        "size_bytes": 0,
        "content_hash": "",
        "is_deleted": True,
    }
    with repository.batch() as batch:  # together (all or nothing)
        batch.save_one(owner_username, vault_id, path, tombstone_meta)
        batch.record_change(owner_username, vault_id, path, tombstone_meta)
    _notify_change(notify, owner_username, vault_id, tombstone_meta)

    return {"path": path, "deleted": True}


def _rename_note_unlocked(
    repository,
    owner_username: str,
    vault_id: str,
    old_path: str,
    new_path: str,
    move_file: Callable[[str, str, str, str], dict],
    notify=None,
) -> dict:
    """Moves/renames a note. repository.migrate_history_on_rename() relabels the metadata row and
    every history row from old_path to new_path in place (not a tombstone-then-recreate), so
    content_hash/size/modified_at_ms are preserved exactly -- nothing about the note's content
    changed, only its path. A fresh history entry is still recorded at new_path (related_path=
    old_path), matching how a real client-driven rename gets one too (service.py's
    finalize_pushed_file always backs up the just-placed file, even when content is unchanged --
    the version is the file's own bytes). No E2EE handling needed -- moving a
    file doesn't touch its bytes."""
    old_meta = repository.load_one(owner_username, vault_id, old_path)
    if old_meta is None or old_meta.get("is_deleted"):
        raise ToolError(f"No note found at '{old_path}' in this vault")

    existing_at_new_path = repository.load_one(owner_username, vault_id, new_path)
    if existing_at_new_path is not None and not existing_at_new_path.get("is_deleted"):
        raise ToolError(f"'{new_path}' already exists in this vault -- rename_note refuses to overwrite it")

    move_result = move_file(owner_username, vault_id, old_path, new_path)

    # The relabel, the old path's tombstone and both journal rows in one transaction (all or
    # nothing: a moved row without its journal rows would be invisible to clients catching up).
    with repository.batch() as batch:
        batch.migrate_history_on_rename(owner_username, vault_id, old_path, new_path)
        now_ms = int(time.time() * 1000)
        # One dict for the stored tombstone and its journal row.
        old_tombstone = {"path": old_path, "modified_at_ms": now_ms, "size_bytes": 0, "content_hash": "", "is_deleted": True}
        # The relabel leaves no row at old_path: without a tombstone there, a device still holding
        # the old file would be asked to upload it (a duplicate next to new_path) -- a case-only
        # rename too, on a case-sensitive device. A case-insensitive one applies the delete before
        # the download (and the client never deletes a non-indexed note path through the adapter).
        # The journal: delete(old_path) + create(new_path), matching
        # #14_옵시디언싱크_정렬_구현계획.md's journal design for renames.
        # (Path keys compare exactly in the database, so the old spelling is its own row.)
        batch.save_one(owner_username, vault_id, old_path, old_tombstone)
        batch.record_change(owner_username, vault_id, old_path, old_tombstone)
        new_meta = {
            "path": new_path,
            "modified_at_ms": old_meta["modified_at_ms"],
            "size_bytes": old_meta["size_bytes"],
            "content_hash": old_meta["content_hash"],
            "is_deleted": False,
        }
        batch.record_change(owner_username, vault_id, new_path, new_meta)
    # The same two changes the journal got, in the same order.
    _notify_change(notify, owner_username, vault_id, old_tombstone)
    _notify_change(notify, owner_username, vault_id, new_meta)

    backup_content = move_result.get("backup_content")
    if backup_content is not None:
        repository.add_history(
            owner_username=owner_username,
            vault_id=vault_id,
            path=new_path,
            modified_at_ms=old_meta["modified_at_ms"],
            size_bytes=old_meta["size_bytes"],
            content_hash=old_meta["content_hash"],
            backup_file_path="",
            content=backup_content,
            device_name="MCP",
            user_name=owner_username,
            related_path=old_path,
        )

    return {"old_path": old_path, "new_path": new_path}


def _check_storable(repository, path: str) -> None:
    # The rule every writer uses (vault_paths.unstorable_reason).
    reason = unstorable_reason(repository, path)
    if reason:
        raise ToolError(f"Invalid path: '{path}' {reason}")


def _checked_path(path: str) -> str:
    # The metadata key every other writer uses (normalized), and never outside the vault or in its
    # temp dir.
    safe = safe_rel_path(path)
    if safe is None:
        raise ToolError(f"Invalid path: '{path}'")
    return safe


# The note-writing tools take the same path write lock as uploads, history restores and
# Delta's conditional deletes (see path_locks.py), so none of them lands between a conditional
# delete's check and its remove.
def write_note(repository, owner_username: str, vault_id: str, path: str, content: str,
               read_file: Callable[[str, str, str], bytes], write_file: Callable[[str, str, str, bytes], dict],
               e2ee_password: Optional[str] = None, sample_size: int = 3, notify=None) -> dict:
    """Creates or overwrites a note's current content. Unlike the read tools, a write can't afford
    to guess wrong and let the caller retry -- a plaintext write into an E2EE vault immediately
    syncs out and corrupts that file for every other device. So: if e2ee_password is given, it's
    trusted outright and always used (explicit signal wins, same convention as the read tools). If
    not given, existing files in the vault are sampled first (_vault_looks_encrypted) and the
    write is refused, rather than silently writing plaintext, if the vault looks encrypted.

    write_file does the actual disk write plus history backup-file creation (mirroring what a
    normal client sync does via service.py's own scan-and-backup logic) and reports back the real
    on-disk modified_at_ms/size_bytes/backup_file_path, which are then recorded via
    repository.save_one/add_history so this shows up exactly like any other synced version --
    visible to list_files/get_recent_notes and any other device's next sync."""
    prepared = prepare_note_write(repository, owner_username, vault_id, path, content, read_file, e2ee_password, sample_size)
    return store_prepared_note(repository, owner_username, vault_id, prepared, write_file, notify)


def prepare_note_write(repository, owner_username: str, vault_id: str, path: str, content: str,
                       read_file: Callable[[str, str, str], bytes], e2ee_password: Optional[str] = None,
                       sample_size: int = 3) -> dict:
    """write_note's first phase: checks the path and encodes the content (the KDF, the
    encrypted-vault sampling) -- reads only, no lock (and, from mcp_resource, no vault slot)."""
    path = _checked_path(path)
    _check_storable(repository, path)
    raw, encrypted = _encode_note(repository, owner_username, vault_id, content, read_file, e2ee_password, sample_size)
    return {"path": path, "raw": raw, "encrypted": encrypted}


def store_prepared_note(repository, owner_username: str, vault_id: str, prepared: dict,
                        write_file: Callable[[str, str, str, bytes], dict], notify=None) -> dict:
    """write_note's second phase: the write, under the path's lock."""
    with path_locks.path_lock(owner_username, vault_id, prepared["path"]):
        return _store_note(repository, owner_username, vault_id, prepared["path"], prepared["raw"], prepared["encrypted"],
                           write_file, notify)


def delete_note(repository, owner_username: str, vault_id: str, path: str, *args, **kwargs) -> dict:
    path = _checked_path(path)
    with path_locks.path_lock(owner_username, vault_id, path):
        return _delete_note_unlocked(repository, owner_username, vault_id, path, *args, **kwargs)


def rename_note(repository, owner_username: str, vault_id: str, old_path: str, new_path: str, *args, **kwargs) -> dict:
    old_path, new_path = _checked_path(old_path), _checked_path(new_path)
    _check_storable(repository, new_path)
    with path_locks.path_lock(owner_username, vault_id, old_path, new_path):
        return _rename_note_unlocked(repository, owner_username, vault_id, old_path, new_path, *args, **kwargs)
