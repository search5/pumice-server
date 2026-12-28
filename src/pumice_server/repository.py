from abc import ABC, abstractmethod
from contextlib import contextmanager
import os
import json
import logging
import re
import time
import uuid
from typing import Callable, Dict, Any, Optional

from sqlalchemy import (
    create_engine, MetaData, Table, Column, Index, inspect,
    BigInteger, Integer, String, Boolean, Text,
    select, insert, update, delete, func, true, false, text,
)
from sqlalchemy.dialects import postgresql as pg_types
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import VARBINARY, VARCHAR, TypeDecorator

from .vault_paths import is_reserved_owner_name

# The server runs as exactly one process per database (and data_dir): the startup schema upgrades
# below need no cross-instance coordination, and nothing here guards against a second server
# process writing the same tables.


# Key columns compare exactly -- byte for byte, as on disk and in Python -- on every database:
# MySQL/MariaDB store them as VARBINARY holding UTF-8 (Utf8Bytes: no collation, no PAD SPACE, no
# charset at all); PostgreSQL uses COLLATE "C", CUBRID utf8_bin, SQLite its BINARY default. An
# existing database is converted at startup (_upgrade_path_collations). Nothing then has to guess
# how a collation folds two spellings together. Where the exact collation available still compares
# space-padded (CUBRID's VARCHAR: 'a.md' = 'a.md '), paths ending in a space are refused
# (pads_trailing_spaces).
PATH_LENGTH = 500
OWNER_LENGTH = 100
VAULT_ID_LENGTH = 255
PATH_COLUMNS = (
    ("file_metadata", "path"),
    ("file_history", "path"),
    ("file_history", "related_path"),
    ("vault_change_log", "path"),
    ("published_files", "path"),
    ("published_file_aliases", "alias_path"),
    ("published_file_aliases", "path"),
)
_VAULT_KEY_TABLES = ("file_metadata", "file_history", "vault_change_log", "published_files",
                     "plugin_enablement", "plugin_config", "vault_shares", "published_file_aliases",
                     "custom_domains")
# (table, column, length): every key column that must compare exactly.
KEY_COLUMNS = tuple((t, c, PATH_LENGTH) for t, c in PATH_COLUMNS) + tuple(
    (t, c, n) for t in _VAULT_KEY_TABLES for c, n in (("owner_username", OWNER_LENGTH), ("vault_id", VAULT_ID_LENGTH)))
# How long a startup ALTER may wait for a lock (another client holding the table) before it gives
# up on that column; a session setting, put back afterwards.
_LOCK_WAIT_SECONDS = 10
_COLLATION_NAME = re.compile(r"^[A-Za-z0-9_]+$")
_CUBRID_EXACT_COLLATION = "utf8_bin"

# MySQL/MariaDB: the byte widths of the VARBINARY key columns. Every primary key and index has to
# stay within InnoDB's 3072 bytes -- as utf8mb4 VARCHAR (4 bytes a character) file_metadata's PK
# alone was 100+255+500 chars = 3420 bytes. Widest: (owner, vault, path, change_id) =
# 400 + 1020 + 1600 + 4 = 3024. A path longer than PATH_BYTES (in UTF-8) is refused, never
# truncated (max_path_bytes). owner/vault fit their character lengths at 4 bytes each.
MYSQL_INDEX_LIMIT_BYTES = 3072
# Characters of permalink in idx_published_files_permalink on MySQL/MariaDB (utf8mb4: 1600 bytes).
PERMALINK_INDEX_PREFIX = 400
PATH_BYTES = 1600
OWNER_BYTES = 4 * OWNER_LENGTH  # 400
VAULT_ID_BYTES = 4 * VAULT_ID_LENGTH  # 1020
_MYSQL_BYTES_FOR_LENGTH = {PATH_LENGTH: PATH_BYTES, OWNER_LENGTH: OWNER_BYTES, VAULT_ID_LENGTH: VAULT_ID_BYTES}
# Other MySQL index members, VARBINARY too so their indexes fit (on other databases they stay as they
# were): (table, column, characters elsewhere, bytes on MySQL). Not key columns of the sync rules,
# so not part of the exactness verdict. Plugin and config-entry ids come from plugin manifests and
# are case-sensitive anyway. (permalink is typed by users and looked up as before -- a VARCHAR
# with a prefix index instead, see PERMALINK_INDEX_PREFIX.)
MYSQL_EXTRA_BINARY_COLUMNS = (
    ("plugin_enablement", "plugin_id", 255, 255),
    ("plugin_config", "plugin_id", 255, 255),
    ("plugin_config", "entry_id", 255, 255),
)


class Utf8Bytes(TypeDecorator):
    """A str column. On MySQL/MariaDB: VARBINARY(byte_length) holding the UTF-8 bytes -- compared
    byte for byte (no collation, trailing spaces significant), encoded on the way in and decoded on
    the way out, so the rest of the code only ever sees str. Elsewhere: VARCHAR(length) with the
    dialect's exact collation (exact=True: PostgreSQL "C", CUBRID utf8_bin) or as declared before
    (exact=False)."""

    impl = String
    cache_ok = True
    BINARY_DIALECTS = frozenset({"mysql", "mariadb"})

    def __init__(self, length: int, byte_length: int, exact: bool = True):
        super().__init__(length)
        self.char_length = length
        self.byte_length = byte_length
        self.exact = exact

    def load_dialect_impl(self, dialect):
        if dialect.name in self.BINARY_DIALECTS:
            return dialect.type_descriptor(VARBINARY(self.byte_length))
        if self.exact and dialect.name == "postgresql":
            return dialect.type_descriptor(pg_types.VARCHAR(self.char_length, collation="C"))
        if self.exact and dialect.name == "cubrid":
            return dialect.type_descriptor(_CubridExactVarchar(self.char_length))
        return dialect.type_descriptor(String(self.char_length))

    def process_bind_param(self, value, dialect):
        if isinstance(value, str) and dialect.name in self.BINARY_DIALECTS:
            return value.encode("utf-8")
        return value

    def process_result_value(self, value, dialect):
        if isinstance(value, (bytes, bytearray, memoryview)):
            return bytes(value).decode("utf-8")
        return value


class _CubridExactVarchar(VARCHAR):
    """VARCHAR with CUBRID's binary collation (the generic compiler would quote the name)."""


@compiles(_CubridExactVarchar, "cubrid")
def _compile_cubrid_exact_varchar(type_, compiler, **kw):
    return f"VARCHAR({type_.length}) COLLATE {_CUBRID_EXACT_COLLATION}"


@compiles(_CubridExactVarchar)
def _compile_cubrid_exact_varchar_default(type_, compiler, **kw):
    return f"VARCHAR({type_.length})"


logger = logging.getLogger(__name__)

# Every vault-scoped method below takes owner_username as its first argument. Vault identity is
# (owner_username, vault_id), not vault_id alone -- vault_id is just whatever the Obsidian client's
# vault is locally named (vault.getName()), which is not globally unique (a great many vaults are
# literally named "Obsidian Vault", the default). Keying storage on vault_id alone meant two
# different accounts syncing a vault with the same name would collide: whichever synced first
# permanently claimed that name and the second was locked out. Scoping by owner from the moment a
# vault's data is first written makes that collision structurally impossible -- two accounts'
# "Obsidian Vault" are simply different rows/paths from the start, no "claim" step needed. This
# also closes a related bug: get_history_by_id() used to look up a history row by its bare
# (global, cross-vault) history_id with no check that it belonged to the vault the caller was
# authorized for, so owning any one vault let you enumerate history_ids and pull file content from
# other people's vaults. It now requires the caller's owner_username to match too.


class VaultAccessDenied(Exception):
    """Raised by resolve_vault_owner() when the caller has no right to act as the requested
    owner for this vault -- they're not that owner themselves, and no vault_shares row matches
    their account's own email for (requested_owner_username, vault_id). See
    pumice's 14_vault_sharing_설계.md for the full design."""


class CustomDomainAlreadyClaimedError(Exception):
    """Raised by set_custom_domain() when the requested hostname is already claimed by a
    different (owner, vault) pair -- see pumice's 26_커스텀_도메인_지원.md. A hostname is a
    DNS asset someone already pointed at this server; silently letting a second vault take it
    over would break the original owner's site without warning."""


class MetadataRepository(ABC):
    @abstractmethod
    def init_db(self) -> None:
        pass

    @abstractmethod
    def load_all(self, owner_username: str, vault_id: str) -> Dict[str, Dict[str, Any]]:
        pass

    @abstractmethod
    def load_one(self, owner_username: str, vault_id: str, path: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def save_all(self, owner_username: str, vault_id: str, files_meta: Dict[str, Dict[str, Any]]) -> None:
        pass

    @abstractmethod
    def save_one(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        pass

    @abstractmethod
    def add_history(self, owner_username: str, vault_id: str, path: str, modified_at_ms: int,
                    size_bytes: int, content_hash: str, backup_file_path: str,
                    device_name: str, user_name: str,
                    deleted: bool = False, related_path: Optional[str] = None) -> None:
        pass

    @abstractmethod
    def record_change(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        """Appends one row to the vault-wide change journal (`vault_change_log`) -- every call
        site that mutates file_metadata must also call this with the same 5-key meta dict
        (path/modified_at_ms/size_bytes/content_hash/is_deleted) passed to save_one/save_all, so
        a client with a lastKnownChangeId baseline can later ask "what changed since then"
        without a full-vault Delta scan. See #14_옵시디언싱크_정렬_구현계획.md (pumice repo)."""
        pass

    @abstractmethod
    def batch(self):
        """Context manager yielding an object with save_one/add_history that share a
        single commit, instead of each call committing (and fsyncing) on its own."""
        pass

    @abstractmethod
    def get_changes_since(self, owner_username: str, vault_id: str, since_change_id: int) -> list:
        """Returns one FileMeta-shaped dict (path/modified_at_ms/size_bytes/content_hash/
        is_deleted) per path whose vault_change_log entry has change_id > since_change_id,
        folded to each path's latest recorded state -- PR2's `init` handshake catch-up burst
        (see #14_옵시디언싱크_정렬_구현계획.md, pumice repo). Nothing calls this with
        since_change_id=0 in practice (that case skips catch-up entirely client-side), but it's
        valid and just returns every recorded change for the vault."""
        pass

    @abstractmethod
    def get_change_stamp(self, owner_username: str, vault_id: str, change_id: int) -> Optional[int]:
        """The recorded_at_ms of one change row of this vault, or None if there's no such row --
        identifies a change id beyond its number (a restored DB reissues numbers)."""
        pass

    @abstractmethod
    def count_changes_in_range(self, owner_username: str, vault_id: str, after_change_id: int, upto_change_id: int) -> int:
        """How many change rows this vault has with after < change_id <= upto."""
        pass

    @abstractmethod
    def get_paths_latest_change_ids(self, owner_username: str, vault_id: str, paths: list) -> Dict[str, int]:
        """The highest change_id recorded for each of several paths, in one query; paths with no
        change are absent -- Delta's conditional delete compares them with the client's
        synced_change_id."""
        pass

    # A row marking where a vault's journal starts: not a change to any file. "/" -- never a
    # vault-relative path (absolute), and not "" (CUBRID with Oracle-style empty strings stores ''
    # as NULL; a PAD SPACE collation equals '' to '   ').
    JOURNAL_BASELINE_PATH = "/"

    # Whether the database's exact path collation still compares space-padded ('a.md' = 'a.md '):
    # then a path ending in a space is refused by every writer (see service._storable_path).
    pads_trailing_spaces = False
    # The owner/vault key columns compare space-padded: a username or vault id ending in a space is
    # refused (it would share rows with the one without it).
    pads_key_spaces = False
    # Whether every key column (path, vault_id, owner_username) compares exactly. When not (an
    # ALTER failed, a column in another charset), Delta runs degraded: a tombstone no longer
    # deletes by cursor alone, only by a matching base_hash/local_hash.
    exact_paths = True
    # The longest path (in UTF-8 bytes) the path columns hold, or None for no byte limit: a longer
    # one is refused by every writer, never truncated (see service._storable_path).
    max_path_bytes: Optional[int] = None
    # The longest path in characters the path columns hold (VARCHAR(n)), or None for no such limit.
    max_path_chars: Optional[int] = None

    @abstractmethod
    def record_journal_baseline(self, owner_username: str, vault_id: str) -> None:
        """For a vault with no journal row yet: a row whose id a fully synced device can name as
        its cursor. Never returned by get_changes_since."""
        pass

    @abstractmethod
    def get_latest_change_id(self, owner_username: str, vault_id: str) -> int:
        """The highest change_id recorded for (owner, vault), or 0 if none yet -- sent back in
        the `ready` op's payload so the client can set its new lastKnownChangeId baseline."""
        pass

    @abstractmethod
    def find_live_file_by_content_hash(self, owner_username: str, vault_id: str, content_hash: str) -> Optional[Dict[str, Any]]:
        """PR6 of #14_옵시디언싱크_정렬_구현계획.md: content-addressed upload dedup. Returns one
        live (is_deleted=False) file_metadata row whose content_hash matches, or None -- scoped
        to (owner, vault), never cross-vault/cross-owner (see the caller for why). Always None
        for content_hash="" (the tombstone/placeholder sentinel elsewhere in this codebase, not
        a real hash)."""
        pass

    @abstractmethod
    def get_history(self, owner_username: str, vault_id: str, path: str) -> list:
        pass

    @abstractmethod
    def get_history_by_id(self, owner_username: str, history_id: int) -> Optional[dict]:
        pass

    @abstractmethod
    def add_published_file(self, owner_username: str, vault_id: str, path: str, content_hash: str,
                            permalink: Optional[str] = None, updated_at_ms: Optional[int] = None,
                            description: Optional[str] = None, image: Optional[str] = None) -> None:
        pass

    @abstractmethod
    def migrate_history_on_rename(self, owner_username: str, vault_id: str, old_path: str, new_path: str) -> None:
        pass

    @abstractmethod
    def remove_published_file(self, owner_username: str, vault_id: str, path: str) -> None:
        pass

    @abstractmethod
    def get_published_files(self, owner_username: str, vault_id: str) -> list:
        pass

    @abstractmethod
    def get_published_file_by_permalink(self, owner_username: str, vault_id: str, permalink: str) -> Optional[dict]:
        pass

    @abstractmethod
    def set_published_file_aliases(self, owner_username: str, vault_id: str, path: str, aliases: list) -> None:
        pass

    @abstractmethod
    def get_published_file_by_alias(self, owner_username: str, vault_id: str, alias_path: str) -> Optional[str]:
        pass

    @abstractmethod
    def set_custom_domain(self, owner_username: str, vault_id: str, hostname: str,
                           redirect: bool = False) -> None:
        pass

    @abstractmethod
    def get_vault_by_custom_domain(self, hostname: str) -> Optional[dict]:
        pass

    @abstractmethod
    def get_custom_domain(self, owner_username: str, vault_id: str) -> Optional[dict]:
        pass

    @abstractmethod
    def enable_plugin(self, owner_username: str, vault_id: str, plugin_id: str, enabled_at_ms: int) -> None:
        pass

    @abstractmethod
    def disable_plugin(self, owner_username: str, vault_id: str, plugin_id: str) -> None:
        pass

    @abstractmethod
    def list_enabled_plugins(self, owner_username: str, vault_id: str) -> list:
        pass

    @abstractmethod
    def list_all_enabled_plugins(self) -> list:
        pass

    @abstractmethod
    def create_user(self, username: str, password_hash: str) -> bool:
        pass

    @abstractmethod
    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def create_device_token(self, token: str, username: str, device_name: str, created_at_ms: int) -> None:
        pass

    @abstractmethod
    def get_device_token(self, token: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def list_device_tokens(self, username: str) -> list:
        pass

    @abstractmethod
    def delete_device_token(self, token: str) -> None:
        pass

    @abstractmethod
    def create_oauth_client(self, client_id: str, client_name: str, redirect_uris: list, created_at_ms: int) -> None:
        pass

    @abstractmethod
    def get_oauth_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        pass

    @abstractmethod
    def set_plugin_config_entry(self, owner_username: str, vault_id: str, plugin_id: str, entry_id: str, config_blob_b64: str, updated_at_ms: int) -> None:
        pass

    @abstractmethod
    def get_plugin_config_entries(self, owner_username: str, vault_id: str, plugin_id: str) -> dict:
        pass

    @abstractmethod
    def delete_plugin_config_entry(self, owner_username: str, vault_id: str, plugin_id: str, entry_id: str) -> None:
        pass

    @abstractmethod
    def get_vaults_by_owner(self, owner_username: str) -> list:
        pass

    @abstractmethod
    def get_vault_size_bytes(self, owner_username: str, vault_id: str) -> int:
        pass

    @abstractmethod
    def get_total_size_bytes(self, owner_username: str) -> int:
        pass

    @abstractmethod
    def purge_vault(self, owner_username: str, vault_id: str) -> list:
        pass

    @abstractmethod
    def get_all_users(self) -> list:
        pass

    @abstractmethod
    def delete_user(self, username: str) -> None:
        pass

    @abstractmethod
    def update_user_password(self, username: str, password_hash: str) -> None:
        pass

    @abstractmethod
    def update_user_profile(self, username: str, name: str, email: str) -> None:
        pass

    @abstractmethod
    def add_vault_share(self, owner_username: str, vault_id: str, email: str) -> str:
        pass

    @abstractmethod
    def list_vault_shares(self, owner_username: str, vault_id: str) -> list:
        pass

    @abstractmethod
    def remove_vault_share(self, owner_username: str, vault_id: str, share_uid: str) -> bool:
        pass

    @abstractmethod
    def remove_vault_share_by_invited_user(self, caller_username: str, owner_username: str, vault_id: str) -> bool:
        pass

    @abstractmethod
    def list_shared_vaults_for_user(self, username: str) -> list:
        pass

    @abstractmethod
    def get_accepted_share_usernames(self, owner_username: str, vault_id: str) -> list:
        pass

    @abstractmethod
    def resolve_vault_owner(self, caller_username: str, requested_owner_username: str, vault_id: str,
                             mark_accepted: bool = False) -> str:
        pass


def _as_text(value):
    # A raw read (exec_driver_sql) of a VARBINARY column returns bytes.
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8")
    return value


class SqlAlchemyMetadataRepository(MetadataRepository):
    def __init__(self, connection_url: str):
        dialect = connection_url.split("://")[0].split("+")[0]

        if dialect == "sqlite":
            self.engine = create_engine(
                connection_url,
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        else:
            self.engine = create_engine(
                connection_url,
                pool_size=5,
                max_overflow=10,
                pool_pre_ping=True,
            )

        self._dialect_name = self.engine.dialect.name
        # CUBRID (oracle_style_empty_string=yes) stores '' as NULL, which a NOT NULL column refuses:
        # there an empty string is written as this sentinel and read back as '' (see _enc/_dec).
        self._empty_sentinel = self._empty_sentinel_for(self._dialect_name)
        # Until the columns themselves are checked (_run_path_collation_upgrade).
        self.pads_trailing_spaces = self._pads_for(self._dialect_name)
        self.pads_key_spaces = self._pads_for(self._dialect_name)
        self.exact_paths = True
        binary = self._dialect_name in Utf8Bytes.BINARY_DIALECTS
        self.max_path_bytes = PATH_BYTES if binary else None
        # SQLite doesn't enforce a VARCHAR length: no limit there. PostgreSQL / CUBRID VARCHAR(n) do.
        self.max_path_chars = None if binary or self._dialect_name == "sqlite" else PATH_LENGTH
        # (bytes, chars) found by the startup upgrade from the actual path columns.
        self._path_limits = (self.max_path_bytes, self.max_path_chars)
        # Spelling -> users row spelling, merged at startup (MySQL/MariaDB only): the caller
        # renames the owners' folders to match (vault_paths.rename_owner_folders).
        self.owner_spelling_changes: Dict[str, str] = {}
        self._meta = MetaData()
        self._define_tables()
        self.init_db()

    @staticmethod
    def _pads_for(dialect_name: str) -> bool:
        # MySQL/MariaDB VARBINARY, PostgreSQL "C" and SQLite's BINARY compare trailing spaces like
        # any character. CUBRID's utf8_bin compares VARCHAR space-padded (trailing spaces ignored),
        # as its CHAR does.
        return dialect_name == "cubrid"

    def _run_path_collation_upgrade(self) -> None:
        if self._dialect_name not in ("mysql", "mariadb", "postgresql", "cubrid"):
            return  # SQLite compares exactly (BINARY) already
        target = _CUBRID_EXACT_COLLATION if self._dialect_name == "cubrid" else None
        try:
            if self._dialect_name in Utf8Bytes.BINARY_DIALECTS:
                self._rebuild_non_utf8_mysql_tables()
            with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                states = self._upgrade_path_collations(conn, self._dialect_name, target)
            self.exact_paths, self.pads_trailing_spaces, self.pads_key_spaces = self._verdict(states)
            self.max_path_bytes, self.max_path_chars = self._path_limits
        except Exception as e:  # unknown counts as not exact -- and the strictest path limits
            self.exact_paths = False
            if self._dialect_name in Utf8Bytes.BINARY_DIALECTS:
                self.max_path_bytes, self.max_path_chars = PATH_BYTES, PATH_LENGTH
                # The columns may still be PAD SPACE VARCHARs: 'a.md ' would share 'a.md''s row.
                self.pads_trailing_spaces = self.pads_key_spaces = True
            logger.error(f"Could not check the key columns' collation ({e}); "
                         "conditional deletes no longer trust the cursor alone")
            return
        if not self.exact_paths:
            inexact = sorted(f"{t}.{c}" for (t, c), (exact, _) in states.items() if not exact)
            logger.error(f"Key columns don't compare exactly ({', '.join(inexact)}); "
                         "conditional deletes no longer trust the cursor alone")

    @staticmethod
    def _verdict(states: Dict[tuple, tuple]):
        """(all key columns exact, any path column pads, any owner/vault key column pads) from the
        columns' actual behavior."""
        exact = bool(states) and all(e for e, _ in states.values())
        path_cols = set(PATH_COLUMNS)
        pads_paths = any(p for (t, c), (_, p) in states.items() if (t, c) in path_cols)
        pads_keys = any(p for (t, c), (_, p) in states.items() if (t, c) not in path_cols)
        return exact, pads_paths, pads_keys

    def _upgrade_path_collations(self, conn, dialect_name: str, target: Optional[str]) -> Dict[tuple, tuple]:
        """Converts each key column of an existing database to exact comparison, one column at a
        time, and returns every key column's resulting behavior: (table, column) -> (exact, pads).

        MySQL/MariaDB: VARCHAR -> VARBINARY of the UTF-8 bytes, only where the stored bytes already
        are UTF-8 (charset utf8mb4 / utf8mb3) and every value fits the byte width -- a latin1 (or
        other) column, or one with a longer value, is left as it is with a warning/error and counts
        as not exact; nothing is ever re-encoded or truncated. PostgreSQL: a nondeterministic
        collation -> "C". CUBRID: -> utf8_bin (target). Under a case-insensitive (or otherwise
        folding) collation no two rows can have keys that differ only in spelling -- the database
        treated them as one -- so moving to exact comparison can't make two rows collide on a key.

        Also records the path columns' actual limits in self._path_limits: (max UTF-8 bytes, max
        characters), each None when no column imposes one. Lock waits are bounded by a session
        setting that is put back before the connection returns to the pool."""
        if dialect_name in ("mysql", "mariadb"):
            return self._upgrade_mysql(conn)
        if dialect_name == "postgresql":
            return self._upgrade_postgres(conn)
        return self._upgrade_cubrid(conn, target)

    def _alter(self, conn, table: str, column: str, ddl: str) -> bool:
        started = time.monotonic()
        logger.info(f"Converting {table}.{column} to the exact key collation")
        try:
            conn.execute(text(ddl))
        except Exception as e:  # the other columns still go; startup goes on
            logger.error(f"Could not convert {table}.{column} to the exact key collation: {e}")
            return False
        logger.info(f"Converted {table}.{column} in {time.monotonic() - started:.1f}s")
        return True

    def _upgrade_mysql(self, conn) -> Dict[tuple, tuple]:
        states: Dict[tuple, tuple] = {}
        byte_limits, char_limits = [], []
        saved = conn.execute(text("SELECT @@SESSION.lock_wait_timeout")).first()
        conn.execute(text(f"SET SESSION lock_wait_timeout = {_LOCK_WAIT_SECONDS}"))
        columns = [(t, c, _MYSQL_BYTES_FOR_LENGTH[n], True) for t, c, n in KEY_COLUMNS]
        columns += [(t, c, nbytes, False) for t, c, _, nbytes in MYSQL_EXTRA_BINARY_COLUMNS]
        path_cols = set(PATH_COLUMNS)
        try:
            self._restore_mysql_permalink(conn)
            for table, column, nbytes, is_key in columns:
                row = conn.execute(text(
                    "SELECT DATA_TYPE, CHARACTER_SET_NAME, IS_NULLABLE, CHARACTER_MAXIMUM_LENGTH "
                    "FROM information_schema.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
                ), {"t": table, "c": column}).first()
                if row is None:
                    continue
                data_type, charset, nullable = str(row[0]).lower(), row[1], row[2]
                width = int(row[3]) if len(row) > 3 and row[3] is not None else None
                exact = data_type == "varbinary"
                if not exact:
                    exact = self._convert_mysql_column(conn, table, column, nbytes, charset, nullable == "YES")
                    if exact:
                        width = nbytes
                if (table, column) in path_cols:
                    # VARBINARY holds bytes; a column left as VARCHAR holds characters.
                    if exact:
                        byte_limits.append(width or nbytes)
                    else:
                        char_limits.append(width or PATH_LENGTH)
                if is_key:
                    # VARBINARY never pads; a column left as VARCHAR is judged unknown -- not exact,
                    # and padding assumed (paths ending in a space refused).
                    states[(table, column)] = (True, False) if exact else (False, True)
        finally:
            # A session setting: the pooled connection would keep it for every later statement.
            restore = int(saved[0]) if saved is not None and saved[0] is not None else None
            conn.execute(text(f"SET SESSION lock_wait_timeout = {restore}" if restore is not None
                              else "SET SESSION lock_wait_timeout = DEFAULT"))
        self._path_limits = (min(byte_limits) if byte_limits else None, min(char_limits) if char_limits else None)
        return states

    def _rebuild_non_utf8_mysql_tables(self) -> None:
        """MySQL/MariaDB: a table whose key columns aren't UTF-8 (latin1, the default of older
        servers) can't just be ALTERed to VARBINARY -- the stored bytes aren't UTF-8 -- nor left
        as VARCHAR (the key binds are UTF-8 bytes). It's rebuilt instead: renamed aside, created
        anew with VARBINARY keys, and its rows copied over read as text (the driver decodes
        latin1 correctly) and written through the new types. The old table goes only once the new
        one is filled; on any failure it's restored (and the columns count as not exact)."""
        wanted = {(t, c) for t, c, _ in KEY_COLUMNS} | {(t, c) for t, c, _, _ in MYSQL_EXTRA_BINARY_COLUMNS}
        with self.engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, CHARACTER_SET_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE()"
            )).fetchall()
        to_rebuild = sorted({
            _as_text(t) for t, c, dtype, charset in rows
            if (_as_text(t), _as_text(c)) in wanted and str(dtype).lower() != "varbinary"
            and (_as_text(charset) or "").lower() not in ("utf8mb4", "utf8mb3", "utf8")
        })
        for name in to_rebuild:
            table = self._meta.tables.get(name)
            if table is None:
                continue
            backup = f"{name}__migration_backup"
            started = time.monotonic()
            logger.info(f"Rebuilding {name}: its key columns aren't UTF-8")
            self._restore_table_backup(name)
            try:
                with self.engine.begin() as conn:
                    def populate(c, table=table, backup=backup) -> None:
                        present = {_as_text(r[0]) for r in c.exec_driver_sql(f"SHOW COLUMNS FROM `{backup}`").fetchall()}
                        names = [col.name for col in table.columns if col.name in present]
                        old = c.exec_driver_sql(
                            f"SELECT {', '.join(f'`{n}`' for n in names)} FROM `{backup}`").fetchall()
                        if old:
                            c.execute(insert(table), [dict(zip(names, r)) for r in old])

                    self._replace_table_safely(conn, name, table, populate)
                logger.info(f"Rebuilt {name} in {time.monotonic() - started:.1f}s")
            except Exception as e:
                logger.error(f"Could not rebuild {name} with UTF-8 keys ({e}): left as it is, not exact")
                self._restore_table_backup(name)

    def _restore_mysql_permalink(self, conn) -> None:
        """published_files.permalink as a case-insensitive VARCHAR with a prefix index: an
        earlier build of this server stored it as VARBINARY (UTF-8 bytes), which made permalink
        lookups case-sensitive. The bytes are UTF-8, so converting them to utf8mb4 keeps the text."""
        row = conn.execute(text(
            "SELECT DATA_TYPE, CHARACTER_SET_NAME, IS_NULLABLE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
        ), {"t": "published_files", "c": "permalink"}).first()
        if row is None or str(row[0]).lower() != "varbinary":
            return
        null = "NULL" if row[2] == "YES" else "NOT NULL"
        has_index = conn.execute(text(
            "SELECT 1 FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = DATABASE() "
            "AND TABLE_NAME = 'published_files' AND INDEX_NAME = 'idx_published_files_permalink' LIMIT 1"
        )).first() is not None
        drop = "DROP INDEX idx_published_files_permalink, " if has_index else ""
        self._alter(conn, "published_files", "permalink",
                    f"ALTER TABLE published_files {drop}"
                    f"MODIFY permalink VARCHAR(500) CHARACTER SET utf8mb4 {null}, "
                    f"ADD INDEX idx_published_files_permalink (owner_username, vault_id, permalink({PERMALINK_INDEX_PREFIX}))")

    def _convert_mysql_column(self, conn, table: str, column: str, nbytes: int, charset: Optional[str],
                              nullable: bool) -> bool:
        if (charset or "").lower() not in ("utf8mb4", "utf8mb3", "utf8"):
            logger.warning(f"{table}.{column} is {charset}, not UTF-8: left as it is "
                           "(its stored bytes aren't UTF-8, converting could re-encode them)")
            return False
        longest = conn.execute(text(f"SELECT COALESCE(MAX(LENGTH(`{column}`)), 0) FROM `{table}`")).first()
        if longest is not None and int(longest[0] or 0) > nbytes:
            logger.error(f"{table}.{column} holds a value of {int(longest[0])} bytes, more than {nbytes}: "
                         "not converted (nothing is truncated)")
            return False
        null = "NULL" if nullable else "NOT NULL"
        return self._alter(conn, table, column, f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` VARBINARY({nbytes}) {null}")

    def _upgrade_postgres(self, conn) -> Dict[tuple, tuple]:
        states: Dict[tuple, tuple] = {}
        self._path_limits = (None, PATH_LENGTH)  # VARCHAR(500): characters
        # Nondeterministic collations (and pg_collation.collisdeterministic) came with PostgreSQL 12:
        # before it every collation compares exactly.
        version = conn.execute(text("SHOW server_version_num")).first()
        if version is not None and int(version[0]) < 120000:
            for table, column, _ in KEY_COLUMNS:
                states[(table, column)] = (True, False)
            return states
        conn.execute(text(f"SET lock_timeout = '{_LOCK_WAIT_SECONDS}s'"))
        try:
            for table, column, length in KEY_COLUMNS:
                # A deterministic collation (every built-in or libc one) already compares exactly:
                # equal means byte-equal. Only a nondeterministic ICU collation folds. PostgreSQL
                # never compares VARCHAR space-padded.
                row = conn.execute(text(
                    "SELECT co.collisdeterministic FROM pg_attribute a "
                    "JOIN pg_collation co ON co.oid = a.attcollation "
                    "WHERE a.attrelid = to_regclass(:t) AND a.attname = :c"
                ), {"t": table, "c": column}).first()
                if row is None:
                    continue
                exact = bool(row[0])
                if not exact:
                    exact = self._alter(conn, table, column,
                                        f'ALTER TABLE "{table}" ALTER COLUMN "{column}" TYPE VARCHAR({length}) COLLATE "C"')
                states[(table, column)] = (exact, False)
        finally:
            # A session setting: the pooled connection would keep it for every later statement.
            conn.execute(text("RESET lock_timeout"))
        return states

    def _upgrade_cubrid(self, conn, target: Optional[str]) -> Dict[tuple, tuple]:
        # No lock-wait bound here: CUBRID sets lock_timeout with SET SYSTEM PARAMETERS, which can't
        # be read back to restore it (its scope and unit differ between versions) -- startup changes
        # no server parameter. One server process: nothing of ours holds these tables meanwhile.
        states: Dict[tuple, tuple] = {}
        self._path_limits = (None, PATH_LENGTH)  # VARCHAR(500): characters

        def read(table):
            rows = conn.execute(text(f'SHOW FULL COLUMNS FROM "{table}"')).fetchall()
            return {r[0]: (r[2], r[3]) for r in rows}  # Field, Type, Collation, Null, ...

        for table, column, length in KEY_COLUMNS:
            info = read(table).get(column)
            if info is None:
                continue
            current = self._cubrid_behavior(conn, info[0])
            if not current[0] and target:
                null = "" if info[1] == "YES" else " NOT NULL"
                if self._alter(conn, table, column,
                               f'ALTER TABLE "{table}" MODIFY "{column}" VARCHAR({length}) COLLATE {target}{null}'):
                    current = self._cubrid_behavior(conn, target)
            states[(table, column)] = current
        return states

    @staticmethod
    def _cubrid_behavior(conn, collation: Optional[str]) -> tuple:
        """(exact, pads) under a CUBRID collation, asked of the database where it answers; else by
        the collation family (*_bin is exact and, for VARCHAR, compares space-padded)."""
        if collation and _COLLATION_NAME.match(collation):
            try:
                row = conn.execute(text(
                    f"SELECT CASE WHEN 'A' = 'a' COLLATE {collation} THEN 1 ELSE 0 END AS ci, "
                    f"CASE WHEN 'a' = 'a ' COLLATE {collation} THEN 1 ELSE 0 END AS pad, "
                    f"CASE WHEN 'e' = '\u00e9' COLLATE {collation} THEN 1 ELSE 0 END AS ai FROM db_root"
                )).first()
                if row is not None:
                    return (not row[0] and not row[2]), bool(row[1])
            except Exception:
                pass
        exact = bool(collation) and collation.endswith("_bin")
        return exact, True

    def _path_type(self, length: int = PATH_LENGTH):
        return self._key_type(length)

    @staticmethod
    def _key_type(length: int):
        return Utf8Bytes(length, _MYSQL_BYTES_FOR_LENGTH[length])

    @staticmethod
    def _mysql_binary_type(length: int, nbytes: int):
        # VARBINARY on MySQL/MariaDB only (for its indexes' width); as before everywhere else.
        return Utf8Bytes(length, nbytes, exact=False)

    @staticmethod
    def _empty_sentinel_for(dialect_name: str) -> Optional[str]:
        # A control character (unit separator): never in a content hash, a path, a device or user
        # name -- unlike "-", which a device name can be.
        return "\x1f" if dialect_name == "cubrid" else None

    def _enc(self, value):
        return self._empty_sentinel if (self._empty_sentinel is not None and value == "") else value

    def _dec(self, value):
        return "" if (self._empty_sentinel is not None and value == self._empty_sentinel) else value

    _HISTORY_TEXT_COLUMNS = ("content_hash", "backup_file_path", "device_name", "user_name")

    def _dec_history(self, row: Dict[str, Any]) -> Dict[str, Any]:
        for col in self._HISTORY_TEXT_COLUMNS:
            if col in row:
                row[col] = self._dec(row[col])
        return row

    def _meta_record(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "owner_username": owner_username,
            "vault_id": vault_id,
            "path": path,
            "modified_at_ms": meta["modified_at_ms"],
            "size_bytes": meta["size_bytes"],
            "content_hash": self._enc(meta["content_hash"]),
            "is_deleted": bool(meta["is_deleted"]),
        }

    def _history_record(self, owner_username, vault_id, path, modified_at_ms, size_bytes, content_hash,
                        backup_file_path, device_name, user_name, deleted, related_path) -> Dict[str, Any]:
        return dict(
            owner_username=owner_username,
            vault_id=vault_id,
            path=path,
            modified_at_ms=modified_at_ms,
            size_bytes=size_bytes,
            content_hash=self._enc(content_hash),
            backup_file_path=self._enc(backup_file_path),
            device_name=self._enc(device_name),
            user_name=self._enc(user_name),
            deleted=deleted,
            related_path=related_path,
        )

    def _change_record(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any],
                       recorded_at_ms: Optional[int] = None) -> Dict[str, Any]:
        return dict(
            owner_username=owner_username,
            vault_id=vault_id,
            path=path,
            content_hash=self._enc(meta["content_hash"]),
            size_bytes=meta["size_bytes"],
            modified_at_ms=meta["modified_at_ms"],
            is_deleted=bool(meta["is_deleted"]),
            recorded_at_ms=recorded_at_ms if recorded_at_ms is not None else int(time.time() * 1000),
        )

    def _define_tables(self):
        self._file_metadata = Table("file_metadata", self._meta,
            Column("owner_username", self._key_type(OWNER_LENGTH), primary_key=True),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), primary_key=True),
            Column("path", self._path_type(), primary_key=True),
            Column("modified_at_ms", BigInteger, nullable=False),
            Column("size_bytes", BigInteger, nullable=False),
            Column("content_hash", String(64), nullable=False),
            Column("is_deleted", Boolean, nullable=False, default=False),
        )

        self._file_history = Table("file_history", self._meta,
            Column("history_id", Integer, primary_key=True, autoincrement=True),
            Column("owner_username", self._key_type(OWNER_LENGTH), nullable=False, default=""),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), nullable=False),
            Column("path", self._path_type(), nullable=False),
            Column("modified_at_ms", BigInteger, nullable=False),
            Column("size_bytes", BigInteger, nullable=False),
            Column("content_hash", String(64), nullable=False),
            Column("backup_file_path", String(1024), nullable=False),
            Column("device_name", String(100), nullable=False, default=""),
            Column("user_name", String(100), nullable=False, default=""),
            Column("deleted", Boolean, nullable=False, default=False),
            Column("related_path", self._path_type(), nullable=True),
        )
        Index("idx_history_owner_vault_path", self._file_history.c.owner_username,
              self._file_history.c.vault_id, self._file_history.c.path)

        # Append-only vault-wide change journal (PR1 of #14_옵시디언싱크_정렬_구현계획.md, pumice
        # repo) -- unlike file_history above, this is never rewritten (no rename path-mutation)
        # and never carries a physical backup, purely a metadata event log. change_id is a
        # global (cross-vault) autoincrement, same pattern as file_history.history_id -- queries
        # always filter by (owner_username, vault_id) so this is fine, and it's already proven
        # safe across all 4 supported dialects (see idx_history_owner_vault_path above). Nothing
        # reads this table yet (that's PR2, the `init` handshake catch-up) -- this PR only wires
        # up writing to it.
        self._vault_change_log = Table("vault_change_log", self._meta,
            Column("change_id", Integer, primary_key=True, autoincrement=True),
            Column("owner_username", self._key_type(OWNER_LENGTH), nullable=False),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), nullable=False),
            Column("path", self._path_type(), nullable=False),
            Column("content_hash", String(64), nullable=False),
            Column("size_bytes", BigInteger, nullable=False),
            Column("modified_at_ms", BigInteger, nullable=False),
            Column("is_deleted", Boolean, nullable=False, default=False),
            Column("recorded_at_ms", BigInteger, nullable=False),
        )
        Index("idx_change_log_owner_vault_change_id", self._vault_change_log.c.owner_username,
              self._vault_change_log.c.vault_id, self._vault_change_log.c.change_id)
        # Delta's conditional delete looks up a path's latest change_id.
        self._idx_change_log_path = Index("idx_change_log_owner_vault_path", self._vault_change_log.c.owner_username,
                                          self._vault_change_log.c.vault_id, self._vault_change_log.c.path,
                                          self._vault_change_log.c.change_id)

        self._published_files = Table("published_files", self._meta,
            Column("owner_username", self._key_type(OWNER_LENGTH), primary_key=True),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), primary_key=True),
            Column("path", self._path_type(), primary_key=True),
            Column("content_hash", String(64), nullable=False),
            # permalink: mirrors real Obsidian Publish's frontmatter `permalink` override (see
            # 19_permalink_지원.md, pumice repo). Nullable -- most files don't set one.
            # updated_at_ms: which of two files sharing the same permalink wins on lookup (real
            # Obsidian has no defined tie-break here; we define ours as "most recently published").
            # A user-typed URL key: case-insensitive where the database's default collation is
            # (MySQL/MariaDB, as before) -- unlike the sync keys, it stays a VARCHAR.
            Column("permalink", String(500), nullable=True),
            Column("updated_at_ms", BigInteger, nullable=True),
            # description/image: frontmatter overrides for this note's social-media preview meta
            # tags (see 20_description_image_지원.md, pumice repo). image holds either a
            # vault-relative path or an external absolute URL, as-is -- resolved at render time.
            Column("description", Text, nullable=True),
            Column("image", String(1000), nullable=True),
        )
        # MySQL/MariaDB: a prefix of permalink keeps the index within InnoDB's 3072 bytes
        # (owner 400 + vault 1020 + 400 utf8mb4 characters = 3020).
        Index("idx_published_files_permalink", self._published_files.c.owner_username,
              self._published_files.c.vault_id, self._published_files.c.permalink,
              mysql_length={"permalink": PERMALINK_INDEX_PREFIX}, mariadb_length={"permalink": PERMALINK_INDEX_PREFIX})

        self._users = Table("users", self._meta,
            Column("username", String(100), primary_key=True),
            Column("password_hash", String(255), nullable=False),
            Column("token", String(255), nullable=True),
            Column("name", String(100), nullable=True),
            Column("email", String(255), nullable=True),
            Column("is_admin", Boolean, nullable=False, default=False),
        )

        self._device_tokens = Table("device_tokens", self._meta,
            Column("token", String(255), primary_key=True),
            Column("username", String(100), nullable=False),
            Column("device_name", String(100), nullable=False, default=""),
            Column("created_at_ms", BigInteger, nullable=False),
        )
        Index("idx_device_tokens_username", self._device_tokens.c.username)

        # OAuth 2.1 dynamic client registration (RFC 7591) for the MCP browser-auth flow -- an
        # MCP client (Claude Code/Desktop, ...) self-registers here before ever asking a user to
        # approve anything, so "just paste the server URL" works without anyone manually handing
        # out a client_id out of band. Public clients only (PKCE, no client_secret), so there's
        # nothing sensitive in this table. redirect_uris is stored JSON-encoded since a client
        # can register more than one (e.g. several loopback ports it might bind its local
        # callback server to).
        self._oauth_clients = Table("oauth_clients", self._meta,
            Column("client_id", String(64), primary_key=True),
            Column("client_name", String(200), nullable=True),
            Column("redirect_uris", Text, nullable=False),
            Column("created_at_ms", BigInteger, nullable=False),
        )

        # Which server-side publish plugins (plugin_registry.py) are turned on for a given
        # vault -- a plugin can be baked into the server image (declared as a build-time
        # pumice-server dependency, discoverable via discover_plugins()) without being enabled
        # anywhere; a row here is what actually lets it run when that vault gets published.
        # Scoped by (owner_username, vault_id, plugin_id), mirroring how Obsidian itself scopes
        # plugins per vault, not per account -- a user might have pumice-plugin-immich enabled in one
        # vault (where they actually embed Immich photos) but not in an unrelated vault they
        # also own, and publishing that second vault must never run pumice-plugin-immich's syntax
        # resolution over it just because the account has the plugin on elsewhere. This was
        # originally scoped by owner_username alone; reverted after realizing that reasoning
        # only holds for *installation* (a server-wide, account-independent concept -- the code
        # either exists in the image or it doesn't), not *enablement*, which is a genuine
        # per-vault choice with no way to derive "should this vault run this plugin at all"
        # from request context the way a resolver's actual target vault can be.
        self._plugin_enablement = Table("plugin_enablement", self._meta,
            Column("owner_username", self._key_type(OWNER_LENGTH), primary_key=True),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), primary_key=True),
            Column("plugin_id", self._mysql_binary_type(255, 255), primary_key=True),
            Column("enabled_at_ms", BigInteger, nullable=False),
        )

        # Generic, opaque-to-the-repository config storage for whatever a plugin needs to
        # persist -- e.g. pumice-plugin-immich's own Immich server_url/token, entered
        # once server-side and read back on every publish render (see plugin_config_crypto.py).
        # The repository never sees plaintext or knows the shape of what's stored; config_blob
        # is already-encrypted, base64-encoded text by the time it gets here. Stored as TEXT
        # rather than a binary column since this codebase supports several DB backends
        # (sqlite/mysql/mariadb/postgresql/cubrid) and binary-column handling isn't uniformly
        # reliable across all of their drivers -- base64's size overhead is irrelevant for a
        # blob this small. Scoped by (owner_username, vault_id, plugin_id, entry_id): entry_id
        # lets one plugin store more than one named config (pumice-plugin-immich's multiple
        # "profiles"), and the rest mirrors plugin_enablement's per-vault scope for the same
        # reason -- a plugin's config for one vault has nothing to do with a different vault the
        # same owner happens to have.
        self._plugin_config = Table("plugin_config", self._meta,
            Column("owner_username", self._key_type(OWNER_LENGTH), primary_key=True),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), primary_key=True),
            Column("plugin_id", self._mysql_binary_type(255, 255), primary_key=True),
            Column("entry_id", self._mysql_binary_type(255, 255), primary_key=True),
            Column("config_blob", Text, nullable=False),
            Column("updated_at_ms", BigInteger, nullable=False),
        )

        # Vault sync sharing (see pumice's 14_vault_sharing_설계.md) -- an owner invites another
        # account, by email, to get full read/write sync access to one of their vaults. Deliberately
        # a real indexed table rather than the JSON-file-per-vault pattern web.py's existing
        # /publish/share/* uses for Publish's own (unrelated) site-viewer sharing: this table is
        # read on every WS connect (resolve_vault_owner below), not just an occasional REST call.
        # email is stored lowercased; matching against users.email is always done case-insensitively
        # too, so an invite survives the invited account's email being entered with different casing.
        # No unique DB constraint on (owner_username, vault_id, email) -- add_vault_share() enforces
        # "no duplicate pending invite" in Python instead, same style create_user() already uses for
        # its own existence check.
        self._vault_shares = Table("vault_shares", self._meta,
            Column("id", Integer, primary_key=True, autoincrement=True),
            Column("uid", String(36), nullable=False),
            Column("owner_username", self._key_type(OWNER_LENGTH), nullable=False),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), nullable=False),
            Column("email", String(255), nullable=False),
            Column("accepted", Boolean, nullable=False, default=False),
            Column("created_at_ms", BigInteger, nullable=False),
            Column("accepted_at_ms", BigInteger, nullable=True),
        )
        Index("idx_vault_shares_owner_vault", self._vault_shares.c.owner_username,
              self._vault_shares.c.vault_id)
        Index("idx_vault_shares_email", self._vault_shares.c.email)
        Index("idx_vault_shares_uid", self._vault_shares.c.uid, unique=True)

        # Old-URL redirects for published notes (see 22_aliases_리다이렉트_및_파비콘_자동감지.md,
        # pumice repo): mirrors real Obsidian Publish's aliases-based redirect -- a note's
        # `aliases` frontmatter can list the vault-relative paths it used to live at, so visitors
        # following a stale link still land on the current file. One row per (owner, vault, alias)
        # -- alias_path is stored lowercased since real Obsidian's own aliases lookup is
        # case-insensitive. A brand-new table (unlike published_files' bolted-on columns), so no
        # ALTER-TABLE backfill is needed -- create_all() below handles it.
        self._published_file_aliases = Table("published_file_aliases", self._meta,
            Column("owner_username", self._key_type(OWNER_LENGTH), primary_key=True),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), primary_key=True),
            Column("alias_path", self._path_type(), primary_key=True),
            Column("path", self._path_type(), nullable=False),
        )

        # Custom domains (see 26_커스텀_도메인_지원.md, pumice repo) -- hostname is the PK
        # since the hot path (a Pyramid route predicate, evaluated on every incoming request) is
        # exactly "which vault does this Host header belong to", a PK lookup. Stored lowercased
        # for case-insensitive matching, same reasoning as published_file_aliases. The
        # (owner_username, vault_id) unique index enforces "at most one custom domain per vault"
        # at the DB level too -- set_custom_domain()'s delete-then-upsert is the primary
        # enforcement, this is a safety net. New table, no ALTER-TABLE backfill needed.
        self._custom_domains = Table("custom_domains", self._meta,
            Column("hostname", String(255), primary_key=True),
            Column("owner_username", self._key_type(OWNER_LENGTH), nullable=False),
            Column("vault_id", self._key_type(VAULT_ID_LENGTH), nullable=False),
            Column("redirect_to_custom_domain", Boolean, nullable=False, default=False),
            Column("updated_at_ms", BigInteger, nullable=False),
        )
        Index("idx_custom_domains_owner_vault", self._custom_domains.c.owner_username,
              self._custom_domains.c.vault_id, unique=True)

    def init_db(self) -> None:
        # Runs before the owner-scoping migration below: file_metadata/published_files may still
        # need to be dropped and recreated (their primary key changed shape), so create_all() has
        # to happen first to guarantee file_history and the other untouched tables exist, and the
        # migration step below handles file_metadata/published_files on its own.
        self._meta.create_all(self.engine)
        # Safely backfill new columns (deleted, related_path) onto a pre-existing file_history table.
        # The column type name isn't hardcoded — it's obtained from SQLAlchemy's type compiler per
        # dialect (e.g. CUBRID compiles Boolean to SMALLINT; using "BOOLEAN" literally in ALTER TABLE
        # would be a syntax error on CUBRID). Each column is run in its own transaction so a failure
        # on one doesn't affect the other.
        for col in (self._file_history.c.deleted, self._file_history.c.related_path, self._file_history.c.owner_username):
            col_type = col.type.compile(dialect=self.engine.dialect)
            stmt = f"ALTER TABLE file_history ADD COLUMN {col.name} {col_type}"
            try:
                with self.engine.begin() as conn:
                    conn.exec_driver_sql(stmt)
            except Exception:
                pass  # the column already exists

        # Same idempotent backfill for published_files' permalink support (see
        # 19_permalink_지원.md, pumice repo).
        for col in (
            self._published_files.c.permalink, self._published_files.c.updated_at_ms,
            self._published_files.c.description, self._published_files.c.image,
        ):
            col_type = col.type.compile(dialect=self.engine.dialect)
            stmt = f"ALTER TABLE published_files ADD COLUMN {col.name} {col_type}"
            try:
                with self.engine.begin() as conn:
                    conn.exec_driver_sql(stmt)
            except Exception:
                pass  # the column already exists

        self._migrate_to_owner_scoped_schema()
        self._migrate_plugin_enablement_to_vault_scoped_schema()
        self._merge_owner_spellings_mysql()
        # Last: the migrations above read and rewrite rows of the old schema with plain string
        # keys, before those columns change storage (MySQL/MariaDB: VARCHAR -> VARBINARY, whose
        # raw reads return bytes) or collation; create_all() doesn't change an existing table,
        # so an older database's key columns get their exact comparison here.
        self._run_path_collation_upgrade()
        # create_all() doesn't add an index to a table that already exists.
        try:
            # On a fresh install create_all() above already built it (an empty table). On an
            # upgrade the table can be big: on Postgres it's built CONCURRENTLY (writes go on
            # meanwhile), which can't run inside a transaction block.
            if self._dialect_name == "postgresql":
                with self.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    self._upgrade_change_log_path_index_pg(conn)
            else:
                self._ensure_change_log_path_index()
        except Exception as e:  # startup goes on (it's a lookup speed-up), but visibly
            logger.error(f"Could not create idx_change_log_owner_vault_path: {e}")


    def _merge_owner_spellings_mysql(self) -> None:
        """MySQL/MariaDB, once: while the owner key columns still compare case-insensitively (an
        existing deployment before their VARBINARY conversion), 'Alice' and 'alice' were one owner
        -- rows, tokens and the users row may spell it differently. Before the conversion makes
        them different owners, every spelling the database itself treats as equal to a users row's
        is set to that row's spelling, in device_tokens and every owner-keyed table. Under the
        case-insensitive comparison no two rows differ only in that spelling, so this can't make
        two rows collide on a key. The spellings changed are kept in owner_spelling_changes for
        the owners' folders (renamed by the caller, which knows data_dir). Never on a database
        that compares exactly: there 'Bob' and 'bob' are different accounts."""
        if self._dialect_name not in Utf8Bytes.BINARY_DIALECTS:
            return
        owner_columns = [(t, "owner_username") for t in _VAULT_KEY_TABLES] + [("device_tokens", "username")]
        try:
            changes: Dict[str, str] = {}
            with self.engine.begin() as conn:
                folding = []
                for table, column in owner_columns:
                    row = conn.execute(text(
                        "SELECT DATA_TYPE FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = :t AND COLUMN_NAME = :c"
                    ), {"t": table, "c": column}).first()
                    if row is not None and str(row[0]).lower() != "varbinary":
                        folding.append((table, column))
                # Converted already (or a fresh install): the owner keys compare exactly -- the
                # merge belongs to the one startup before the conversion.
                if not any(t != "device_tokens" for t, _ in folding):
                    return
                users = [_as_text(r[0]) for r in conn.exec_driver_sql("SELECT username FROM users").fetchall()]
                for table, column in folding:
                    for user in users:
                        # The database's own equality (case-insensitive at this point) finds the
                        # spellings; the byte comparison picks the ones that differ.
                        spellings = conn.execute(text(
                            f"SELECT DISTINCT `{column}` FROM `{table}` WHERE `{column}` = :u"), {"u": user}).fetchall()
                        for (spelling,) in spellings:
                            spelling = _as_text(spelling)
                            if spelling == user:
                                continue
                            conn.execute(text(
                                f"UPDATE `{table}` SET `{column}` = :u "
                                f"WHERE CAST(CONVERT(`{column}` USING utf8mb4) AS BINARY) = CAST(:s AS BINARY)"),
                                {"u": user, "s": spelling})
                            changes[spelling] = user
            if changes:
                logger.info(f"Merged owner spellings into the users rows' ({len(changes)}): "
                            + ", ".join(f"{a!r} -> {b!r}" for a, b in sorted(changes.items())))
            self.owner_spelling_changes = changes
        except Exception as e:
            logger.error(f"Could not merge owner spellings: {e}")

    def _replace_table_safely(self, conn, name: str, new_table: Table, populate: Callable[[Any], None]) -> None:
        """Swaps `name`'s table for `new_table` (same name, new schema) without ever risking data
        loss or a missing table if `populate` fails: the current table is renamed aside first and
        only dropped after `new_table` has been created and populated successfully. Must be
        called from within an already-open transaction (`conn`); the caller's except block is
        responsible for calling `_restore_table_backup(name)` to recover if this raises.

        Fixes two real incidents found via a coverage-driven test pass (see llm-wiki/11-*.md):
        the previous DROP-then-recreate approach permanently lost the old rows if the reinsert
        failed after the DROP (SQLite's DDL here isn't rolled back by the enclosing transaction,
        contrary to what the code's own comment used to claim), and left the table entirely
        missing if table.create() itself failed after the DROP."""
        backup_name = f"{name}__migration_backup"
        conn.exec_driver_sql(f"DROP TABLE IF EXISTS {backup_name}")
        conn.exec_driver_sql(f"ALTER TABLE {name} RENAME TO {backup_name}")
        new_table.create(conn)
        populate(conn)
        conn.exec_driver_sql(f"DROP TABLE {backup_name}")

    def _restore_table_backup(self, name: str) -> None:
        """Recovery counterpart to _replace_table_safely: if that raised (or the process crashed
        mid-migration, before a previous run's except block could even attempt this), this
        restores the pre-migration table from its rename-aside backup -- dropping whatever
        partial new table may have been left behind -- so a failed/interrupted migration never
        leaves `name` missing or its old data unrecoverable; the migration simply retries on the
        next startup. A no-op if there's no backup to restore from."""
        backup_name = f"{name}__migration_backup"
        try:
            with self.engine.begin() as conn:
                insp = inspect(conn)
                if not insp.has_table(backup_name):
                    return
                if insp.has_table(name):
                    conn.exec_driver_sql(f"DROP TABLE {name}")
                conn.exec_driver_sql(f"ALTER TABLE {backup_name} RENAME TO {name}")
                logger.info(f"Restored {name} from its pre-migration backup after a failed/interrupted migration.")
        except Exception as restore_err:
            logger.error(f"Failed to restore {name} from its migration backup -- manual recovery needed: {restore_err}")

    def _migrate_to_owner_scoped_schema(self) -> None:
        """One-time, idempotent migration from the old vault_id-only schema to the
        (owner_username, vault_id) one. Safe to run on every startup: each step first checks
        whether it's already done. Reads the old vault_owner table (if present) to know who owned
        each vault_id, since under the old schema that mapping was unambiguous (vault_id really was
        globally unique so far, which is exactly the bug being fixed)."""
        inspector = inspect(self.engine)

        # Read once, up front, on its own connection: a failing read (a malformed legacy table)
        # inside a migration's transaction would abort that transaction on PostgreSQL ("current
        # transaction is aborted"), failing every step after it.
        legacy_owners: Optional[Dict[str, str]] = None

        def vault_owner_map(conn=None) -> Dict[str, str]:
            nonlocal legacy_owners
            if legacy_owners is not None:
                return legacy_owners
            legacy_owners = {}
            if not inspector.has_table("vault_owner"):
                return legacy_owners
            try:
                with self.engine.connect() as own:
                    rows = own.exec_driver_sql("SELECT vault_id, owner_username FROM vault_owner").fetchall()
                legacy_owners = {_as_text(r[0]): _as_text(r[1]) for r in rows}
            except Exception as e:
                logger.error(f"Could not read legacy vault_owner table during migration: {e}")
            return legacy_owners

        vault_owner_map()

        # file_history: owner_username was added as a plain nullable column above (its primary
        # key -- history_id -- never changed), so this only needs a backfill UPDATE, not a
        # drop/recreate.
        try:
            with self.engine.begin() as conn:
                needs_backfill = conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM file_history WHERE owner_username IS NULL OR owner_username = ''"
                ).scalar()
                if needs_backfill:
                    owners = vault_owner_map(conn)
                    for vault_id, owner in owners.items():
                        conn.execute(
                            update(self._file_history)
                            .where(self._file_history.c.vault_id == vault_id)
                            .values(owner_username=owner)
                        )
                    logger.info(f"Backfilled owner_username on file_history for {len(owners)} legacy vault(s).")
        except Exception as e:
            logger.error(f"file_history owner_username backfill failed (non-fatal): {e}")

        # file_metadata / published_files: owner_username joined the primary key, which most
        # dialects can't add to an existing table via a plain ALTER TABLE -- so these are read out
        # in full, then _replace_table_safely swaps in a freshly-created table (current schema)
        # populated with the transformed rows, without ever dropping the original until the
        # replacement is fully built (see that method's docstring for the incidents this avoids).
        for table, cols in (
            (self._file_metadata, ["vault_id", "path", "modified_at_ms", "size_bytes", "content_hash", "is_deleted"]),
            (self._published_files, ["vault_id", "path", "content_hash", "permalink", "updated_at_ms", "description", "image"]),
        ):
            name = table.name
            # Recovers from a hard crash between a previous attempt's rename-aside and its final
            # drop-the-backup step (the except block below can't run if the process died, not
            # just raised) -- a no-op if there's nothing to restore.
            self._restore_table_backup(name)
            inspector = inspect(self.engine)
            if "owner_username" in [c["name"] for c in inspector.get_columns(name)]:
                continue  # already migrated
            try:
                with self.engine.begin() as conn:
                    old_rows = conn.exec_driver_sql(f"SELECT {', '.join(cols)} FROM {name}").fetchall()
                    owners = vault_owner_map(conn)
                    transformed = []
                    for row in old_rows:
                        record = {c: _as_text(v) for c, v in zip(cols, row)}
                        record["owner_username"] = owners.get(record["vault_id"], "")
                        transformed.append(record)

                    def populate(c, table=table, transformed=transformed) -> None:
                        if transformed:
                            c.execute(insert(table), transformed)

                    self._replace_table_safely(conn, name, table, populate)
                    logger.info(f"Migrated {name} to the owner-scoped schema ({len(transformed)} row(s)).")
            except Exception as e:
                logger.error(f"Owner-scoping migration for {name} failed: {e}")
                self._restore_table_backup(name)

    def _migrate_plugin_enablement_to_vault_scoped_schema(self) -> None:
        """One-time, idempotent migration from the old (owner_username, plugin_id) primary key to
        the current (owner_username, vault_id, plugin_id) one. vault_id joined the primary key,
        so like file_metadata/published_files above, this can't be a plain ALTER TABLE -- but
        unlike those, there's no sibling table (vault_owner) that says which vault_id an old
        owner-scoped-only row was meant for: under the old schema, enabling a plugin for an owner
        applied to every vault that owner had, so there's no single correct vault_id to backfill
        with. Rather than guess, the (unrecoverable) old rows are dropped -- every vault that had
        a plugin enabled under the old schema just needs to re-enable it, this time genuinely
        scoped to the vault(s) that actually use it.
        """
        name = "plugin_enablement"
        # Recovers from a hard crash mid-migration on a previous startup -- a no-op otherwise.
        self._restore_table_backup(name)
        inspector = inspect(self.engine)
        if "vault_id" in [c["name"] for c in inspector.get_columns(name)]:
            return  # already migrated
        try:
            with self.engine.begin() as conn:
                # Old rows are intentionally discarded on a *successful* migration (see docstring
                # above) -- _replace_table_safely's rename-aside-then-drop only protects the
                # failure path (table.create() itself failing used to leave plugin_enablement
                # missing entirely; see llm-wiki/11-*.md), not the normal no-data-carried-over case.
                self._replace_table_safely(conn, name, self._plugin_enablement, lambda c: None)
                logger.info("Migrated plugin_enablement to the vault-scoped schema (old rows dropped -- re-enable per vault).")
        except Exception as e:
            logger.error(f"plugin_enablement vault-scoping migration failed: {e}")
            self._restore_table_backup(name)

    def _upsert(self, conn, table: Table, record: dict, pk_cols: list) -> None:
        pk_filter = [table.c[col] == record[col] for col in pk_cols]
        non_pk = {k: v for k, v in record.items() if k not in pk_cols}
        result = conn.execute(update(table).where(*pk_filter).values(**non_pk))
        if result.rowcount == 0:
            conn.execute(insert(table).values(**record))

    def _row_to_meta(self, row) -> Dict[str, Any]:
        m = dict(row._mapping)
        m["is_deleted"] = bool(m["is_deleted"])
        m["content_hash"] = self._dec(m["content_hash"])
        return m

    def load_all(self, owner_username: str, vault_id: str) -> Dict[str, Dict[str, Any]]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._file_metadata).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.vault_id == vault_id,
                )
            ).fetchall()
            return {r.path: self._row_to_meta(r) for r in rows}

    def load_one(self, owner_username: str, vault_id: str, path: str) -> Optional[Dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._file_metadata).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.vault_id == vault_id,
                    self._file_metadata.c.path == path,
                )
            ).fetchone()
            return self._row_to_meta(row) if row else None

    def save_all(self, owner_username: str, vault_id: str, files_meta: Dict[str, Dict[str, Any]]) -> None:
        with self.engine.begin() as conn:
            self._save_all(conn, owner_username, vault_id, files_meta)

    def _save_all(self, conn, owner_username: str, vault_id: str, files_meta: Dict[str, Dict[str, Any]]) -> None:
        for path, meta in files_meta.items():
            self._upsert(conn, self._file_metadata, self._meta_record(owner_username, vault_id, path, meta),
                         ["owner_username", "vault_id", "path"])

    def save_one(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            self._upsert(conn, self._file_metadata, self._meta_record(owner_username, vault_id, path, meta),
                         ["owner_username", "vault_id", "path"])

    def add_history(self, owner_username: str, vault_id: str, path: str, modified_at_ms: int,
                    size_bytes: int, content_hash: str, backup_file_path: str,
                    device_name: str, user_name: str,
                    deleted: bool = False, related_path: Optional[str] = None) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(self._file_history).values(**self._history_record(
                owner_username, vault_id, path, modified_at_ms, size_bytes, content_hash,
                backup_file_path, device_name, user_name, deleted, related_path)))

    def record_change(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(self._vault_change_log).values(**self._change_record(owner_username, vault_id, path, meta)))

    def get_changes_since(self, owner_username: str, vault_id: str, since_change_id: int) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._vault_change_log).where(
                    self._vault_change_log.c.owner_username == owner_username,
                    self._vault_change_log.c.vault_id == vault_id,
                    self._vault_change_log.c.change_id > since_change_id,
                    self._vault_change_log.c.path != self.JOURNAL_BASELINE_PATH,
                ).order_by(self._vault_change_log.c.change_id)
            ).fetchall()
            # Folds to each path's LATEST row -- rows are read in ascending change_id order, so
            # a later dict assignment for the same path naturally clobbers an earlier one.
            folded: Dict[str, Dict[str, Any]] = {}
            for r in rows:
                folded[r.path] = {
                    "path": r.path,
                    "modified_at_ms": r.modified_at_ms,
                    "size_bytes": r.size_bytes,
                    "content_hash": self._dec(r.content_hash),
                    "is_deleted": bool(r.is_deleted),
                }
            return list(folded.values())

    def get_change_stamp(self, owner_username: str, vault_id: str, change_id: int) -> Optional[int]:
        with self.engine.connect() as conn:
            result = conn.execute(
                select(self._vault_change_log.c.recorded_at_ms).where(
                    self._vault_change_log.c.owner_username == owner_username,
                    self._vault_change_log.c.vault_id == vault_id,
                    self._vault_change_log.c.change_id == change_id,
                )
            ).scalar()
            return int(result) if result is not None else None

    def count_changes_in_range(self, owner_username: str, vault_id: str, after_change_id: int, upto_change_id: int) -> int:
        with self.engine.connect() as conn:
            result = conn.execute(
                select(func.count()).select_from(self._vault_change_log).where(
                    self._vault_change_log.c.owner_username == owner_username,
                    self._vault_change_log.c.vault_id == vault_id,
                    self._vault_change_log.c.change_id > after_change_id,
                    self._vault_change_log.c.change_id <= upto_change_id,
                )
            ).scalar()
            return int(result or 0)

    def get_paths_latest_change_ids(self, owner_username: str, vault_id: str, paths: list) -> Dict[str, int]:
        # Keyed by the spelling asked for; one grouped query per chunk. Path keys compare exactly
        # on every database (see PATH_COLUMNS), so a row comes back under the very spelling asked for.
        if not paths:
            return {}
        wanted = list(dict.fromkeys(paths))
        out: Dict[str, int] = {}
        with self.engine.connect() as conn:
            for i in range(0, len(wanted), 500):
                chunk = wanted[i:i + 500]
                rows = self._grouped_latest_rows(conn, owner_username, vault_id, chunk)
                for p in chunk:
                    if p in rows:
                        out[p] = rows[p]
        return out

    def _grouped_latest_rows(self, conn, owner_username: str, vault_id: str, paths: list) -> Dict[str, int]:
        rows = conn.execute(
            select(self._vault_change_log.c.path, func.max(self._vault_change_log.c.change_id)).where(
                self._vault_change_log.c.owner_username == owner_username,
                self._vault_change_log.c.vault_id == vault_id,
                self._vault_change_log.c.path.in_(paths),
            ).group_by(self._vault_change_log.c.path)
        ).fetchall()
        return {path: int(change_id) for path, change_id in rows}

    # A row marking where a vault's journal starts (see record_journal_baseline): not a change to
    # any file, never sent to a client catching up. See MetadataRepository for why "/".
    JOURNAL_BASELINE_PATH = MetadataRepository.JOURNAL_BASELINE_PATH

    def record_journal_baseline(self, owner_username: str, vault_id: str) -> None:
        """For a vault with no journal row yet (one from before the journal): a row whose id a
        fully synced device can name as its cursor."""
        self.record_change(owner_username, vault_id, self.JOURNAL_BASELINE_PATH, {
            "content_hash": "", "size_bytes": 0, "modified_at_ms": int(time.time() * 1000), "is_deleted": False,
        })

    def get_latest_change_id(self, owner_username: str, vault_id: str) -> int:
        with self.engine.connect() as conn:
            result = conn.execute(
                select(func.max(self._vault_change_log.c.change_id)).where(
                    self._vault_change_log.c.owner_username == owner_username,
                    self._vault_change_log.c.vault_id == vault_id,
                )
            ).scalar()
            return int(result) if result is not None else 0

    def find_live_file_by_content_hash(self, owner_username: str, vault_id: str, content_hash: str) -> Optional[Dict[str, Any]]:
        if not content_hash:
            return None
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._file_metadata).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.vault_id == vault_id,
                    self._file_metadata.c.content_hash == content_hash,
                    self._file_metadata.c.is_deleted == false(),
                )
            ).fetchone()
            return self._row_to_meta(row) if row else None

    @contextmanager
    def batch(self):
        with self.engine.begin() as conn:
            yield _SqlAlchemyBatch(self, conn)

    def _ensure_change_log_path_index(self) -> None:
        # Not checkfirst: that needs the dialect's has_index/get_indexes, which a third-party
        # dialect may lack. CUBRID asks its own catalog first; otherwise created, and an "already
        # exists" error taken as done.
        if self._dialect_name == "cubrid" and self._cubrid_index_exists():
            return
        try:
            self._idx_change_log_path.create(self.engine)
        except Exception as e:
            if self._change_log_path_index_exists(e):
                return
            raise

    def _change_log_path_index_exists(self, error: Exception) -> bool:
        msg = str(error).lower()
        # PostgreSQL/SQLite "already exists", CUBRID "... already exist ...", MySQL "Duplicate key
        # name", others "duplicate index".
        if "already exist" in msg or "duplicate key name" in msg or "duplicate index" in msg:
            return True
        try:
            return any(ix.get("name") == "idx_change_log_owner_vault_path"
                       for ix in inspect(self.engine).get_indexes("vault_change_log"))
        except Exception:
            return False

    def _cubrid_index_exists(self) -> bool:
        with self.engine.connect() as conn:
            count = conn.execute(text(
                "SELECT COUNT(*) FROM db_index "
                "WHERE class_name = 'vault_change_log' AND index_name = 'idx_change_log_owner_vault_path'"
            )).scalar()
        return bool(count)

    @staticmethod
    def _upgrade_change_log_path_index_pg(conn) -> None:
        # A CONCURRENTLY build that failed part way leaves an INVALID index under the name, which
        # IF NOT EXISTS would then skip for good: dropped and rebuilt. (One server process: an
        # INVALID index is always a failed build, never one in progress elsewhere.)
        # to_regclass resolves the name through search_path: this schema's index, not another's.
        row = conn.execute(text(
            "SELECT i.indisvalid FROM pg_index i "
            "WHERE i.indexrelid = to_regclass('idx_change_log_owner_vault_path')"
        )).first()
        # CONCURRENTLY waits for every transaction that can see the table: a long one (another
        # client's) mustn't hang the startup.
        conn.execute(text("SET lock_timeout = '10s'"))
        try:
            if row is not None and not row[0]:
                conn.execute(text("DROP INDEX CONCURRENTLY IF EXISTS idx_change_log_owner_vault_path"))
            conn.execute(text(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_change_log_owner_vault_path "
                "ON vault_change_log (owner_username, vault_id, path, change_id)"
            ))
        finally:
            # A session setting: the pooled connection would keep it for every later statement.
            conn.execute(text("RESET lock_timeout"))

    def migrate_history_on_rename(self, owner_username: str, vault_id: str, old_path: str, new_path: str) -> None:
        with self.engine.begin() as conn:
            self._migrate_history_on_rename(conn, owner_username, vault_id, old_path, new_path)

    def _migrate_history_on_rename(self, conn, owner_username: str, vault_id: str, old_path: str, new_path: str) -> None:
        # A tombstone row at new_path (the file there was deleted earlier) would clash with
        # the relabeled row's key; the moved file replaces it.
        conn.execute(
            delete(self._file_metadata)
            .where(
                self._file_metadata.c.owner_username == owner_username,
                self._file_metadata.c.vault_id == vault_id,
                self._file_metadata.c.path == new_path,
                self._file_metadata.c.is_deleted == True,  # noqa: E712
            )
        )
        conn.execute(
            update(self._file_history)
            .where(
                self._file_history.c.owner_username == owner_username,
                self._file_history.c.vault_id == vault_id,
                self._file_history.c.path == old_path
            )
            .values(path=new_path)
        )
        conn.execute(
            update(self._file_metadata)
            .where(
                self._file_metadata.c.owner_username == owner_username,
                self._file_metadata.c.vault_id == vault_id,
                self._file_metadata.c.path == old_path
            )
            .values(path=new_path)
        )

    def get_history(self, owner_username: str, vault_id: str, path: str) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._file_history)
                .where(
                    self._file_history.c.owner_username == owner_username,
                    self._file_history.c.vault_id == vault_id,
                    self._file_history.c.path == path,
                )
                .order_by(self._file_history.c.history_id.desc())
            ).fetchall()
            return [self._dec_history(dict(r._mapping)) for r in rows]

    def get_history_by_id(self, owner_username: str, history_id: int) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._file_history).where(
                    self._file_history.c.history_id == history_id,
                    self._file_history.c.owner_username == owner_username,
                )
            ).fetchone()
            return self._dec_history(dict(row._mapping)) if row else None

    def add_published_file(self, owner_username: str, vault_id: str, path: str, content_hash: str,
                            permalink: Optional[str] = None, updated_at_ms: Optional[int] = None,
                            description: Optional[str] = None, image: Optional[str] = None) -> None:
        with self.engine.begin() as conn:
            self._upsert(conn, self._published_files, {
                "owner_username": owner_username,
                "vault_id": vault_id,
                "path": path,
                "content_hash": content_hash,
                "permalink": permalink,
                "updated_at_ms": updated_at_ms if updated_at_ms is not None else int(time.time() * 1000),
                "description": description,
                "image": image,
            }, ["owner_username", "vault_id", "path"])

    def remove_published_file(self, owner_username: str, vault_id: str, path: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                delete(self._published_files).where(
                    self._published_files.c.owner_username == owner_username,
                    self._published_files.c.vault_id == vault_id,
                    self._published_files.c.path == path,
                )
            )

    def get_published_files(self, owner_username: str, vault_id: str) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._published_files).where(
                    self._published_files.c.owner_username == owner_username,
                    self._published_files.c.vault_id == vault_id,
                )
            ).fetchall()
            return [
                {"path": r.path, "hash": r.content_hash, "permalink": r.permalink,
                 "description": r.description, "image": r.image}
                for r in rows
            ]

    def get_published_file_by_permalink(self, owner_username: str, vault_id: str, permalink: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._published_files).where(
                    self._published_files.c.owner_username == owner_username,
                    self._published_files.c.vault_id == vault_id,
                    self._published_files.c.permalink == permalink,
                )
                # Collision tie-break (see 19_permalink_지원.md): the most recently published file
                # wins when two files share a permalink -- deterministic, unlike real Obsidian's own
                # unspecified iteration-order behavior.
                .order_by(self._published_files.c.updated_at_ms.desc())
                .limit(1)
            ).fetchone()
            return {"path": row.path, "hash": row.content_hash} if row else None

    def set_published_file_aliases(self, owner_username: str, vault_id: str, path: str, aliases: list) -> None:
        # Full replace, not incremental upsert: a republish's alias list is the complete current
        # truth for this file, so any alias no longer present (removed from frontmatter, or the
        # list shrank) must stop redirecting -- same reasoning as add_published_file's
        # permalink=None clearing a previously-set permalink.
        with self.engine.begin() as conn:
            conn.execute(
                delete(self._published_file_aliases).where(
                    self._published_file_aliases.c.owner_username == owner_username,
                    self._published_file_aliases.c.vault_id == vault_id,
                    self._published_file_aliases.c.path == path,
                )
            )
            for alias in aliases:
                self._upsert(conn, self._published_file_aliases, {
                    "owner_username": owner_username,
                    "vault_id": vault_id,
                    # Stored lowercased: real Obsidian's own aliases lookup is case-insensitive
                    # (confirmed via obsidian.asar -- see 22_aliases_리다이렉트_및_파비콘_자동감지.md).
                    "alias_path": alias.lower(),
                    "path": path,
                }, ["owner_username", "vault_id", "alias_path"])

    def get_published_file_by_alias(self, owner_username: str, vault_id: str, alias_path: str) -> Optional[str]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._published_file_aliases.c.path).where(
                    self._published_file_aliases.c.owner_username == owner_username,
                    self._published_file_aliases.c.vault_id == vault_id,
                    self._published_file_aliases.c.alias_path == alias_path.lower(),
                )
            ).fetchone()
            return row.path if row else None

    def set_custom_domain(self, owner_username: str, vault_id: str, hostname: str,
                           redirect: bool = False) -> None:
        hostname = (hostname or "").strip().lower()
        with self.engine.begin() as conn:
            if hostname:
                existing = conn.execute(
                    select(self._custom_domains.c.owner_username, self._custom_domains.c.vault_id)
                    .where(self._custom_domains.c.hostname == hostname)
                ).fetchone()
                if existing and (existing.owner_username, existing.vault_id) != (owner_username, vault_id):
                    raise CustomDomainAlreadyClaimedError(hostname)
            # A vault has at most one custom domain -- full replace, same pattern as
            # set_published_file_aliases (delete this vault's row, then re-add if a hostname
            # was given). hostname="" just releases it.
            conn.execute(delete(self._custom_domains).where(
                self._custom_domains.c.owner_username == owner_username,
                self._custom_domains.c.vault_id == vault_id,
            ))
            if hostname:
                self._upsert(conn, self._custom_domains, {
                    "hostname": hostname,
                    "owner_username": owner_username,
                    "vault_id": vault_id,
                    "redirect_to_custom_domain": redirect,
                    "updated_at_ms": int(time.time() * 1000),
                }, ["hostname"])

    def get_vault_by_custom_domain(self, hostname: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._custom_domains).where(
                    self._custom_domains.c.hostname == (hostname or "").strip().lower()
                )
            ).fetchone()
            return {
                "owner_username": row.owner_username, "vault_id": row.vault_id,
                "redirect_to_custom_domain": bool(row.redirect_to_custom_domain),
            } if row else None

    def get_custom_domain(self, owner_username: str, vault_id: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._custom_domains).where(
                    self._custom_domains.c.owner_username == owner_username,
                    self._custom_domains.c.vault_id == vault_id,
                )
            ).fetchone()
            return {
                "hostname": row.hostname, "redirect_to_custom_domain": bool(row.redirect_to_custom_domain),
            } if row else None

    def enable_plugin(self, owner_username: str, vault_id: str, plugin_id: str, enabled_at_ms: int) -> None:
        with self.engine.begin() as conn:
            self._upsert(conn, self._plugin_enablement, {
                "owner_username": owner_username,
                "vault_id": vault_id,
                "plugin_id": plugin_id,
                "enabled_at_ms": enabled_at_ms,
            }, ["owner_username", "vault_id", "plugin_id"])

    def disable_plugin(self, owner_username: str, vault_id: str, plugin_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                delete(self._plugin_enablement).where(
                    self._plugin_enablement.c.owner_username == owner_username,
                    self._plugin_enablement.c.vault_id == vault_id,
                    self._plugin_enablement.c.plugin_id == plugin_id,
                )
            )

    def list_enabled_plugins(self, owner_username: str, vault_id: str) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._plugin_enablement).where(
                    self._plugin_enablement.c.owner_username == owner_username,
                    self._plugin_enablement.c.vault_id == vault_id,
                )
            ).fetchall()
            return [{"plugin_id": r.plugin_id, "enabled_at_ms": r.enabled_at_ms} for r in rows]

    def list_all_enabled_plugins(self) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(select(self._plugin_enablement)).fetchall()
            return [
                {
                    "owner_username": r.owner_username,
                    "vault_id": r.vault_id,
                    "plugin_id": r.plugin_id,
                    "enabled_at_ms": r.enabled_at_ms,
                }
                for r in rows
            ]

    def create_user(self, username: str, password_hash: str, name: Optional[str] = None, email: Optional[str] = None, is_admin: bool = False) -> bool:
        # The shared temp folder's name under vaults/ (see vault_paths): never an owner's folder.
        if is_reserved_owner_name(username):
            return False
        if self.pads_key_spaces and username.endswith(" "):
            return False  # would share every vault row with the name without the space
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(self._users).where(self._users.c.username == username)
            ).fetchone()
            if existing:
                return False
            conn.execute(insert(self._users).values(
                username=username,
                password_hash=password_hash,
                name=name,
                email=email,
                is_admin=is_admin
            ))
            return True

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._users).where(self._users.c.username == username)
            ).fetchone()
            return dict(row._mapping) if row else None

    def create_device_token(self, token: str, username: str, device_name: str, created_at_ms: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(self._device_tokens).values(
                token=token,
                username=username,
                device_name=device_name,
                created_at_ms=created_at_ms,
            ))

    def get_device_token(self, token: str) -> Optional[Dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._device_tokens).where(self._device_tokens.c.token == token)
            ).fetchone()
            if not row:
                return None
            # As stored: a token names exactly one owner. (On MySQL/MariaDB the spellings a
            # case-insensitive database used to treat as one are merged once, at startup -- see
            # _merge_owner_spellings_mysql; anywhere else 'Bob' and 'bob' are different accounts.)
            return dict(row._mapping)

    def list_device_tokens(self, username: str) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._device_tokens).where(self._device_tokens.c.username == username)
            ).fetchall()
            return [dict(r._mapping) for r in rows]

    def delete_device_token(self, token: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(self._device_tokens).where(self._device_tokens.c.token == token))

    def create_oauth_client(self, client_id: str, client_name: str, redirect_uris: list, created_at_ms: int) -> None:
        with self.engine.begin() as conn:
            conn.execute(insert(self._oauth_clients).values(
                client_id=client_id,
                client_name=client_name,
                redirect_uris=json.dumps(redirect_uris),
                created_at_ms=created_at_ms,
            ))

    def get_oauth_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        with self.engine.connect() as conn:
            row = conn.execute(
                select(self._oauth_clients).where(self._oauth_clients.c.client_id == client_id)
            ).fetchone()
            if not row:
                return None
            data = dict(row._mapping)
            data["redirect_uris"] = json.loads(data["redirect_uris"])
            return data

    def set_plugin_config_entry(self, owner_username: str, vault_id: str, plugin_id: str, entry_id: str, config_blob_b64: str, updated_at_ms: int) -> None:
        with self.engine.begin() as conn:
            self._upsert(conn, self._plugin_config, {
                "owner_username": owner_username,
                "vault_id": vault_id,
                "plugin_id": plugin_id,
                "entry_id": entry_id,
                "config_blob": config_blob_b64,
                "updated_at_ms": updated_at_ms,
            }, ["owner_username", "vault_id", "plugin_id", "entry_id"])

    def get_plugin_config_entries(self, owner_username: str, vault_id: str, plugin_id: str) -> dict:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._plugin_config).where(
                    self._plugin_config.c.owner_username == owner_username,
                    self._plugin_config.c.vault_id == vault_id,
                    self._plugin_config.c.plugin_id == plugin_id,
                )
            ).fetchall()
            return {
                r.entry_id: {"config_blob_b64": r.config_blob, "updated_at_ms": r.updated_at_ms}
                for r in rows
            }

    def delete_plugin_config_entry(self, owner_username: str, vault_id: str, plugin_id: str, entry_id: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                delete(self._plugin_config).where(
                    self._plugin_config.c.owner_username == owner_username,
                    self._plugin_config.c.vault_id == vault_id,
                    self._plugin_config.c.plugin_id == plugin_id,
                    self._plugin_config.c.entry_id == entry_id,
                )
            )

    def get_vaults_by_owner(self, owner_username: str) -> list:
        with self.engine.connect() as conn:
            meta_ids = {r.vault_id for r in conn.execute(
                select(self._file_metadata.c.vault_id).distinct().where(
                    self._file_metadata.c.owner_username == owner_username
                )
            ).fetchall()}
            pub_ids = {r.vault_id for r in conn.execute(
                select(self._published_files.c.vault_id).distinct().where(
                    self._published_files.c.owner_username == owner_username
                )
            ).fetchall()}
            return sorted(meta_ids | pub_ids)

    def get_vault_size_bytes(self, owner_username: str, vault_id: str) -> int:
        with self.engine.connect() as conn:
            total = conn.execute(
                select(func.sum(self._file_metadata.c.size_bytes)).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.vault_id == vault_id,
                    self._file_metadata.c.is_deleted == false(),
                )
            ).scalar()
            return int(total) if total is not None else 0

    def get_total_size_bytes(self, owner_username: str) -> int:
        with self.engine.connect() as conn:
            total = conn.execute(
                select(func.sum(self._file_metadata.c.size_bytes)).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.is_deleted == false(),
                )
            ).scalar()
            return int(total) if total is not None else 0

    def purge_vault(self, owner_username: str, vault_id: str) -> list:
        """Deletes every file_metadata/file_history row for (owner, vault) and returns the
        removed history rows' backup_file_path list -- this class never touches the filesystem
        itself (see the rest of this file), so the caller (service.py, which already owns
        _backup_file/finalize_pushed_file's disk I/O) is responsible for actually deleting
        those backup files and the vault's own directory.

        Also records a tombstone in vault_change_log for every currently-live path before
        wiping file_metadata (#14_옵시디언싱크_정렬_구현계획.md's "PurgeVault와의 상호작용"): a
        client resuming from an old lastKnownChangeId must still learn every one of its known
        files is gone, not just find "nothing changed since then" because the rows it would have
        compared against no longer exist at all."""
        with self.engine.begin() as conn:
            backup_paths = [
                self._dec(r.backup_file_path) for r in conn.execute(
                    select(self._file_history.c.backup_file_path).where(
                        self._file_history.c.owner_username == owner_username,
                        self._file_history.c.vault_id == vault_id,
                    )
                ).fetchall()
            ]

            live_paths = conn.execute(
                select(self._file_metadata.c.path).where(
                    self._file_metadata.c.owner_username == owner_username,
                    self._file_metadata.c.vault_id == vault_id,
                    self._file_metadata.c.is_deleted == false(),
                )
            ).fetchall()
            now_ms = int(time.time() * 1000)
            for row in live_paths:
                conn.execute(insert(self._vault_change_log).values(**self._change_record(
                    owner_username, vault_id, row.path,
                    {"content_hash": "", "size_bytes": 0, "modified_at_ms": now_ms, "is_deleted": True}, now_ms)))

            conn.execute(delete(self._file_history).where(
                self._file_history.c.owner_username == owner_username,
                self._file_history.c.vault_id == vault_id,
            ))
            conn.execute(delete(self._file_metadata).where(
                self._file_metadata.c.owner_username == owner_username,
                self._file_metadata.c.vault_id == vault_id,
            ))
            return backup_paths

    def get_all_users(self) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(select(self._users)).fetchall()
            return [
                {
                    "username": row.username,
                    "name": getattr(row, "name", None),
                    "email": getattr(row, "email", None),
                    "is_admin": bool(getattr(row, "is_admin", False))
                }
                for row in rows
            ]

    def delete_user(self, username: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(delete(self._users).where(self._users.c.username == username))

    def update_user_password(self, username: str, password_hash: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(self._users).where(self._users.c.username == username).values(password_hash=password_hash)
            )

    def update_user_profile(self, username: str, name: str, email: str) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                update(self._users).where(self._users.c.username == username).values(name=name, email=email)
            )

    def add_vault_share(self, owner_username: str, vault_id: str, email: str) -> str:
        email = email.strip().lower()
        with self.engine.begin() as conn:
            existing = conn.execute(
                select(self._vault_shares).where(
                    self._vault_shares.c.owner_username == owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                    self._vault_shares.c.email == email,
                )
            ).fetchone()
            if existing:
                return existing.uid

            share_uid = str(uuid.uuid4())
            conn.execute(insert(self._vault_shares).values(
                uid=share_uid,
                owner_username=owner_username,
                vault_id=vault_id,
                email=email,
                accepted=False,
                created_at_ms=int(time.time() * 1000),
            ))
            return share_uid

    def list_vault_shares(self, owner_username: str, vault_id: str) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(self._vault_shares).where(
                    self._vault_shares.c.owner_username == owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                ).order_by(self._vault_shares.c.created_at_ms)
            ).fetchall()
            return [dict(r._mapping) for r in rows]

    def remove_vault_share(self, owner_username: str, vault_id: str, share_uid: str) -> bool:
        with self.engine.begin() as conn:
            result = conn.execute(
                delete(self._vault_shares).where(
                    self._vault_shares.c.owner_username == owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                    self._vault_shares.c.uid == share_uid,
                )
            )
            return result.rowcount > 0

    def remove_vault_share_by_invited_user(self, caller_username: str, owner_username: str, vault_id: str) -> bool:
        with self.engine.begin() as conn:
            caller = conn.execute(
                select(self._users.c.email).where(self._users.c.username == caller_username)
            ).fetchone()
            if not caller or not caller.email:
                return False

            result = conn.execute(
                delete(self._vault_shares).where(
                    self._vault_shares.c.owner_username == owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                    self._vault_shares.c.email == caller.email.strip().lower(),
                )
            )
            return result.rowcount > 0

    def list_shared_vaults_for_user(self, username: str) -> list:
        with self.engine.connect() as conn:
            user_row = conn.execute(
                select(self._users.c.email).where(self._users.c.username == username)
            ).fetchone()
            if not user_row or not user_row.email:
                return []

            rows = conn.execute(
                select(self._vault_shares).where(
                    self._vault_shares.c.email == user_row.email.strip().lower(),
                ).order_by(self._vault_shares.c.created_at_ms)
            ).fetchall()
            return [dict(r._mapping) for r in rows]

    def get_accepted_share_usernames(self, owner_username: str, vault_id: str) -> list:
        with self.engine.connect() as conn:
            share_emails = conn.execute(
                select(self._vault_shares.c.email).where(
                    self._vault_shares.c.owner_username == owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                    self._vault_shares.c.accepted == true(),
                )
            ).fetchall()
            usernames = []
            for row in share_emails:
                user_row = conn.execute(
                    select(self._users.c.username).where(func.lower(self._users.c.email) == row.email)
                ).fetchone()
                if user_row:
                    usernames.append(user_row.username)
            return usernames

    def resolve_vault_owner(self, caller_username: str, requested_owner_username: str, vault_id: str,
                             mark_accepted: bool = False) -> str:
        # Self-owned short circuit: today's exact behavior, zero extra queries. Every existing
        # (non-shared) call site keeps working byte-for-byte identically through this branch.
        if not requested_owner_username or requested_owner_username == caller_username:
            return caller_username

        with self.engine.begin() as conn:
            caller = conn.execute(
                select(self._users.c.email).where(self._users.c.username == caller_username)
            ).fetchone()
            if not caller or not caller.email:
                raise VaultAccessDenied(f"{caller_username} has no email on file")

            caller_email = caller.email.strip().lower()
            share = conn.execute(
                select(self._vault_shares).where(
                    self._vault_shares.c.owner_username == requested_owner_username,
                    self._vault_shares.c.vault_id == vault_id,
                    self._vault_shares.c.email == caller_email,
                )
            ).fetchone()
            if not share:
                raise VaultAccessDenied(
                    f"{caller_username} has no share for {requested_owner_username}/{vault_id}"
                )

            # Binary access, no role gate: a still-pending share already grants full access
            # (matches real Obsidian Sync -- accepted is just an owner-facing status label, not
            # a permission check). mark_accepted=True flips it exactly once, from the one call
            # site (SyncWsSession._handle_init) where a live sync connection is the strongest
            # signal of genuine access-taking.
            if mark_accepted and not share.accepted:
                conn.execute(
                    update(self._vault_shares).where(self._vault_shares.c.id == share.id).values(
                        accepted=True, accepted_at_ms=int(time.time() * 1000),
                    )
                )

        return requested_owner_username


class _SqlAlchemyBatch:
    """Groups save_one/save_all/add_history/record_change (and a rename's relabel) onto one
    already-open connection/transaction: a single commit, and -- what file metadata and its
    journal row need -- all or nothing."""

    def __init__(self, repo: "SqlAlchemyMetadataRepository", conn):
        self._repo = repo
        self._conn = conn

    def save_all(self, owner_username: str, vault_id: str, files_meta: Dict[str, Dict[str, Any]]) -> None:
        self._repo._save_all(self._conn, owner_username, vault_id, files_meta)

    def migrate_history_on_rename(self, owner_username: str, vault_id: str, old_path: str, new_path: str) -> None:
        self._repo._migrate_history_on_rename(self._conn, owner_username, vault_id, old_path, new_path)

    def load_one(self, owner_username: str, vault_id: str, path: str) -> Optional[Dict[str, Any]]:
        # Read on the batch's own connection: sees its uncommitted writes.
        row = self._conn.execute(
            select(self._repo._file_metadata).where(
                self._repo._file_metadata.c.owner_username == owner_username,
                self._repo._file_metadata.c.vault_id == vault_id,
                self._repo._file_metadata.c.path == path,
            )
        ).fetchone()
        return self._repo._row_to_meta(row) if row else None

    def save_one(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        self._repo._upsert(self._conn, self._repo._file_metadata,
                           self._repo._meta_record(owner_username, vault_id, path, meta),
                           ["owner_username", "vault_id", "path"])

    def add_history(self, owner_username: str, vault_id: str, path: str, modified_at_ms: int,
                    size_bytes: int, content_hash: str, backup_file_path: str,
                    device_name: str, user_name: str,
                    deleted: bool = False, related_path: Optional[str] = None) -> None:
        self._conn.execute(insert(self._repo._file_history).values(**self._repo._history_record(
            owner_username, vault_id, path, modified_at_ms, size_bytes, content_hash,
            backup_file_path, device_name, user_name, deleted, related_path)))

    def record_change(self, owner_username: str, vault_id: str, path: str, meta: Dict[str, Any]) -> None:
        self._conn.execute(insert(self._repo._vault_change_log).values(
            **self._repo._change_record(owner_username, vault_id, path, meta)))

