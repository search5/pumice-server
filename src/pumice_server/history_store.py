"""Where a history version's bytes live. A version made by this release is a row in the
`history_contents` table, named by `backup_file_path` = "db:<token>". A version made by an older
release is a `.bak` file under data_dir/history/, named by its absolute path in the same column;
both are read here, so old history keeps working (`--migrate-history-to-db` moves the notes in)."""

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)

DB_PREFIX = "db:"


def is_db_backup(backup_file_path: str) -> bool:
    return isinstance(backup_file_path, str) and backup_file_path.startswith(DB_PREFIX)


def read_backup(repository, owner_username: str, row: dict) -> Optional[bytes]:
    """The bytes of the version a history row describes, or None when they are gone (a legacy
    file that was removed, a row without content)."""
    backup_file_path = row.get("backup_file_path") or ""
    if not backup_file_path:
        return None
    if is_db_backup(backup_file_path):
        return repository.get_history_content(owner_username, backup_file_path)
    try:
        with open(backup_file_path, "rb") as f:
            return f.read()
    except OSError:
        return None


def migrate_history_to_db(repository, batch_size: int = 200) -> dict:
    """The one-time move of notes' older-release versions (.bak files) into the database. A row
    is changed only after its file was read whole; the file stays. Safe to run again: rows already
    in the database are skipped. Returns the counts."""
    from .history_policy import HISTORY_MAX_BYTES, is_history_kept_path

    counts = {"moved": 0, "missing": 0, "too_big": 0, "other": 0, "already": 0, "failed": 0}
    last_id = 0
    while True:
        rows = repository.legacy_history_rows(last_id, batch_size)
        if not rows:
            return counts
        for row in rows:
            last_id = row["history_id"]
            backup_file_path = row.get("backup_file_path") or ""
            if not backup_file_path:
                continue  # a deletion marker: no content
            if is_db_backup(backup_file_path):
                counts["already"] += 1
                continue
            if not is_history_kept_path(row["path"]):
                counts["other"] += 1
                continue
            try:
                if os.path.getsize(backup_file_path) > HISTORY_MAX_BYTES:
                    counts["too_big"] += 1
                    continue
                with open(backup_file_path, "rb") as f:
                    data = f.read()
            except OSError:
                counts["missing"] += 1
                continue
            try:
                repository.move_history_content_to_db(row["owner_username"], row["vault_id"], row["history_id"], data)
                counts["moved"] += 1
            except Exception as e:
                counts["failed"] += 1
                logger.error(f"History {row['history_id']} not moved: {e}")
