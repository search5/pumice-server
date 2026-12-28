"""Path rules shared by every writer of vault files (uploads, dedup, restores, MCP note tools).

Half-written files go to SHARED_TEMP_DIR: one folder directly under data_dir/vaults/, outside
every vault's tree (so no user folder can be mistaken for it, nor it for one), and on the vaults'
filesystem in the usual layout -- a file there lands in a vault with one atomic os.replace. Owner
names can't be that folder's name (see is_reserved_owner_name). When a destination folder is on
another device (a mounted subfolder), the temp file goes into a fresh marked folder inside it
instead (fallback_temp_dir), removed again right after (release_temp_path). Only marked folders are
reserved: skipped (and swept) by the scan, refused as write targets. Leftovers in SHARED_TEMP_DIR
are swept by temp_gc.clean_temp_files.
"""

import errno
import logging
import os
import posixpath
import secrets
import tempfile
from typing import Dict, Optional

logger = logging.getLogger(__name__)

SHARED_TEMP_DIR = ".pumice-tmp"
# Name prefix of a fallback temp folder inside a destination on another device.
FALLBACK_TEMP_PREFIX = ".pumice-tmp-"
# Put in every fallback temp folder before anything else: a concurrent scan only ever sees an
# empty folder or a marked one.
TEMP_DIR_MARKER = ".pumice-owned"


def is_plain_vault_id(vault_id: str) -> bool:
    """A vault id names one folder under vaults/<owner>/: not empty, ".", ".." or containing a
    path separator of this OS (which would reach another owner's vaults). On POSIX a backslash
    is an ordinary name character (as in file paths, see safe_rel_path); on Windows it's the
    separator."""
    if not isinstance(vault_id, str) or vault_id in ("", ".", ".."):
        return False
    separators = {"/", os.sep} | ({os.altsep} if os.altsep else set())
    return not any(sep in vault_id for sep in separators)


def is_reserved_owner_name(name: str) -> bool:
    return name.casefold() == SHARED_TEMP_DIR


def resolve_vault_dir(vaults_root: str, owner_username: str, vault_id: str,
                      refuse_trailing_space: bool = False) -> str:
    """The absolute folder of one owner's vault under vaults_root (data_dir/vaults). ValueError
    for a reserved owner name, a vault id that isn't one plain folder name, or a result that isn't
    a proper subfolder of the owner's folder -- a path-component check, not a string prefix
    (".../alice" is a prefix of ".../alice2"). The one rule every vault-path helper uses."""
    if is_reserved_owner_name(owner_username):
        raise ValueError("Invalid owner")
    if not is_plain_vault_id(vault_id):
        raise ValueError("Invalid vault ID")
    # Where the database compares the owner/vault key columns space-padded ('v' = 'v '), a name
    # ending in a space would share rows with the one without it.
    if refuse_trailing_space and (owner_username.endswith(" ") or vault_id.endswith(" ")):
        raise ValueError("Invalid vault ID: ends in a space, which this server's database can't tell apart")
    owner_dir = os.path.abspath(os.path.join(vaults_root, owner_username))
    vault_path = os.path.abspath(os.path.join(owner_dir, vault_id))
    if vault_path == owner_dir or os.path.commonpath([owner_dir, vault_path]) != owner_dir:
        raise ValueError("Invalid vault ID")
    return vault_path


def safe_rel_path(path: str) -> Optional[str]:
    """The normalized vault-relative file path, or None for one that's empty, absolute, the vault
    root itself, or escapes it with ".." (see writable_target for the temp folders). "/" is the
    only separator: a backslash is an ordinary filename character on POSIX."""
    if not path:
        return None
    p = posixpath.normpath(path)
    if p in (".", "..") or p.startswith("/") or p.startswith("../"):
        return None
    return p


def is_server_temp_dir(dir_path: str) -> bool:
    # Named by the server AND marked: a user folder that merely holds a file of the marker's name
    # (copied in from outside sync, say) is an ordinary folder.
    return os.path.basename(dir_path).startswith(FALLBACK_TEMP_PREFIX) and os.path.isfile(os.path.join(dir_path, TEMP_DIR_MARKER))


def in_server_temp_dir(vault_path: str, rel_path: str) -> bool:
    """Whether rel_path lies in a temp folder the server made (any ancestor folder with the marker)."""
    current = vault_path
    for part in rel_path.split("/")[:-1]:
        current = os.path.join(current, part)
        if is_server_temp_dir(current):
            return True
    return False


def writable_target(vault_path: str, rel_path: str) -> bool:
    """Whether a writer (upload, dedup, restore, MCP write/rename) may put a file at rel_path:
    never the marker itself (it would turn its folder into a temp folder) nor inside a temp folder."""
    return posixpath.basename(rel_path) != TEMP_DIR_MARKER and not in_server_temp_dir(vault_path, rel_path)


def _same_device(a: str, b: str) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def shared_temp_dir(vault_path: str) -> str:
    # vault_path is data_dir/vaults/<owner>/<vault>.
    vaults_root = os.path.dirname(os.path.dirname(os.path.abspath(vault_path)))
    temp_dir = os.path.join(vaults_root, SHARED_TEMP_DIR)
    os.makedirs(temp_dir, exist_ok=True)
    return temp_dir


def vault_temp_path(vault_path: str, prefix: str, dest_dir: Optional[str] = None) -> str:
    """A fresh temp file path on the same filesystem as dest_dir (so os.replace onto it is one
    atomic rename): in SHARED_TEMP_DIR, or -- dest_dir on another device -- in a fresh marked
    folder inside dest_dir. Pass the path to release_temp_path once done with it."""
    temp_dir = shared_temp_dir(vault_path)
    if dest_dir is not None and not _same_device(temp_dir, dest_dir):
        return _fallback_temp_path(dest_dir, prefix)
    return os.path.join(temp_dir, f"{prefix}-{secrets.token_hex(8)}")


def _fallback_temp_path(dest_dir: str, prefix: str) -> str:
    temp_dir = tempfile.mkdtemp(prefix=FALLBACK_TEMP_PREFIX, dir=dest_dir)
    open(os.path.join(temp_dir, TEMP_DIR_MARKER), "a").close()
    return os.path.join(temp_dir, f"{prefix}-{secrets.token_hex(8)}")


def replace_into(vault_path: str, dest_path: str, fill, prefix: str) -> None:
    """Puts a new file at dest_path in one step: fill(temp_path) writes it to a temp path (see
    vault_temp_path), then one os.replace -- never removed first, so a failure leaves the old file as
    it was. A rename can fail with EXDEV even on one st_dev (two mount points of one filesystem, e.g.
    a bind-mounted vault): then it's written again into a fallback temp folder inside the
    destination folder, and replaced from there. Temp files and fallback folders are released
    either way."""
    dest_dir = os.path.dirname(dest_path)
    temp_path = vault_temp_path(vault_path, prefix, dest_dir)
    try:
        fill(temp_path)
        try:
            os.replace(temp_path, dest_path)
            return
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
        release_temp_path(temp_path)
        temp_path = _fallback_temp_path(dest_dir, prefix)
        fill(temp_path)
        os.replace(temp_path, dest_path)
    finally:
        release_temp_path(temp_path)


def release_temp_path(temp_path: Optional[str]) -> None:
    """After a write: removes the temp file if it's still there, and a fallback folder with it."""
    if not temp_path:
        return
    try:
        if os.path.exists(temp_path):
            os.remove(temp_path)
    except OSError:
        pass
    folder = os.path.dirname(temp_path)
    if os.path.basename(folder).startswith(FALLBACK_TEMP_PREFIX) and is_server_temp_dir(folder):
        try:
            os.remove(os.path.join(folder, TEMP_DIR_MARKER))
            os.rmdir(folder)
        except OSError:
            pass


def unstorable_reason(repository, rel_path: str) -> Optional[str]:
    """Why the database can't hold rel_path as a key, or None: one rule for the scan, Delta,
    uploads, dedup, restores and the MCP tools. Space-padded comparison ('a.md' = 'a.md ') makes a
    path ending in a space share a key with the one without it; a path longer than the path
    columns hold (UTF-8 bytes, or characters for a VARCHAR column) is refused, never truncated."""
    if getattr(repository, "pads_trailing_spaces", False) is True and rel_path.endswith(" "):
        return "ends in a space, which this server's database can't tell apart"
    limit = getattr(repository, "max_path_bytes", None)
    if isinstance(limit, int) and len(rel_path.encode("utf-8")) > limit:
        return f"is longer than this server's database can hold ({limit} bytes in UTF-8)"
    chars = getattr(repository, "max_path_chars", None)
    if isinstance(chars, int) and len(rel_path) > chars:
        return f"is longer than this server's database can hold ({chars} characters)"
    return None


# The data_dir subfolders keyed by owner (data_dir/<top>/<owner>/...).
OWNER_FOLDER_TOPS = ("vaults", "history", "merge_bases", "publish_meta", "published", "quartz_out")


def _same_folder(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def rename_owner_folders(data_dir: str, changes: Dict[str, str]) -> None:
    """After the database merged owner spellings ('Alice' -> 'alice', see the repository's
    _merge_owner_spellings_mysql): each owner folder under data_dir follows. Where the target
    spelling already exists too (a case-sensitive disk holding both), nothing is moved -- that
    needs a person -- and the pair is logged as an error."""
    for old, new in changes.items():
        for top in OWNER_FOLDER_TOPS:
            src = os.path.join(data_dir, top, old)
            dst = os.path.join(data_dir, top, new)
            if not os.path.isdir(src):
                continue
            if _same_folder(src, dst):
                # A case-insensitive disk: one folder; only its spelling changes.
                tmp = os.path.join(data_dir, top, f".rename-{secrets.token_hex(4)}")
                os.rename(src, tmp)
                os.rename(tmp, dst)
                continue
            if os.path.exists(dst):
                logger.error(f"Both {src} and {dst} exist: not merged -- move the contents by hand")
                continue
            os.rename(src, dst)
            logger.info(f"Renamed {src} to {dst} (owner spelling merged)")
