"""The one place that turns request input into a path under a vault's published folder.

Every publish endpoint (list, upload, remove, download, the public page and its `_raw/` route)
gets its file path from here and nowhere else: `vault_base()` builds the vault's folder from an owner
and a vault id, `resolve()` turns a client-supplied relative path into a `PublishTarget`. Neither
returns anything that was not checked, and both raise `InvalidPublishPath` for input that cannot
name a file there:

- an owner or vault id that is not one plain folder name ("..", "a/b", "", a trailing space where
  the database pads keys);
- a path that is not text, holds a NUL or a lone surrogate, is longer than a disk takes (PATH_MAX,
  NAME_MAX; the public page leaves that out, its URL may be a permalink), or names a file the
  server uses for an upload in progress (`.upload-<hex>`);
- a path that leaves the vault's folder (`..`, a sibling vault whose name starts the same, a
  symbolic link out of it) or is the folder itself.

`tests/test_publish_paths_gateway.py` is a tripwire for a publish view that builds such a path by
itself (it sees `os.path.join` and the like, not a path built through a variable or `pathlib`).
"""

import os
from dataclasses import dataclass
from typing import Optional

from .vault_paths import is_plain_owner_name, is_plain_vault_id

STAGING_PREFIX = ".upload-"

# Why a path was refused: callers answer differently (400 for bad input, 403 or 404 for an escape).
TEXT, STAGING, TRAVERSAL, BASE, IDS = "text", "staging", "traversal", "base", "ids"

_MESSAGES = {
    TEXT: "Invalid path", STAGING: "Invalid path", BASE: "Invalid path",
    TRAVERSAL: "Path traversal detected", IDS: "Invalid vault",
}


class InvalidPublishPath(ValueError):
    def __init__(self, reason: str):
        super().__init__(_MESSAGES[reason])
        self.reason = reason
        self.message = _MESSAGES[reason]


@dataclass(frozen=True)
class PublishTarget:
    base: str  # the vault's published folder (absolute)
    rel: str   # the one canonical spelling of the path, "/"-separated ("./b.md" and "a/../b.md" are "b.md")
    abs: str   # base/rel, absolute


def is_inside(base: str, path: str) -> bool:
    """True when `path` lies under `base` (not `base` itself). Compares whole path segments: a
    plain startswith(base) also accepts a sibling folder whose name merely begins with base's
    (vault `a` and vault `a2`), which is a path traversal."""
    return path.startswith(base + os.sep)


def canonical(base: str, path: str) -> Optional[str]:
    """The one spelling a published file is stored under, or None when `path` doesn't name a file
    under `base`."""
    full = os.path.abspath(os.path.join(base, path))
    return os.path.relpath(full, base).replace(os.sep, "/") if is_inside(base, full) else None


def is_staging_name(path: str) -> bool:
    """A file name the server uses for an upload in progress: never a published file."""
    return os.path.basename(os.path.normpath(path)).startswith(STAGING_PREFIX)  # "x/.upload-1/" is the same file


def plain_ids(repository, owner, vault_id) -> bool:
    """Whether an owner and a vault id can be folder names under published/, publish_meta/ and so
    on: each one plain folder name, and not ending in a space where the database compares keys
    space-padded (two ids would then share one row)."""
    if not (is_plain_owner_name(owner) and is_plain_vault_id(vault_id)):
        return False
    pads = getattr(repository, "pads_key_spaces", False) is True
    return not (pads and (owner.endswith(" ") or vault_id.endswith(" ")))


def vault_base(data_dir: str, repository, owner, vault_id) -> str:
    """The vault's published folder. Raises InvalidPublishPath(IDS) for an owner or vault id that
    is not a plain folder name."""
    if not plain_ids(repository, owner, vault_id):
        raise InvalidPublishPath(IDS)
    return os.path.abspath(os.path.join(data_dir, "published", owner, vault_id))


def text_error(path, disk_limits: bool = True, staging_names: bool = True) -> Optional[str]:
    """The reason (TEXT or STAGING) a client-supplied path can't be a path at all, or None."""
    if not isinstance(path, str) or "\x00" in path:
        return TEXT
    try:
        encoded = path.encode("utf-8")  # a lone surrogate (JSON "\\ud800") can't be stored or put on disk
    except UnicodeEncodeError:
        return TEXT
    if staging_names and is_staging_name(path):
        return STAGING
    if disk_limits and (len(encoded) > 4096 or any(len(part) > 255 for part in encoded.split(b"/"))):
        return TEXT  # beyond what any disk takes (PATH_MAX, NAME_MAX)
    return None


def link_free_base(base: str) -> str:
    """`base` with its symbolic links resolved, for `resolve(..., real_base=...)`."""
    return os.path.realpath(base)


def resolve(base: str, rel, disk_limits: bool = True, staging_names: bool = True,
            check_links: bool = True, real_base: Optional[str] = None) -> PublishTarget:
    """The file `rel` names under `base`, or InvalidPublishPath. `check_links=False` leaves out the
    symbolic-link check, for a caller that only lists names and opens nothing. A caller that resolves
    many paths under one base passes `real_base=link_free_base(base)` once."""
    reason = text_error(rel, disk_limits, staging_names)
    if reason:
        raise InvalidPublishPath(reason)
    full = os.path.abspath(os.path.join(base, rel))
    if full == base:
        raise InvalidPublishPath(BASE)
    if not is_inside(base, full):
        raise InvalidPublishPath(TRAVERSAL)
    # A symbolic link inside the vault's folder that points out of it is no file of the vault.
    if check_links and not is_inside(real_base or os.path.realpath(base), os.path.realpath(full)):
        raise InvalidPublishPath(TRAVERSAL)
    return PublishTarget(base=base, rel=os.path.relpath(full, base).replace(os.sep, "/"), abs=full)
