import errno
import threading
import time
import json
import logging
import re
import os
from stat import S_ISLNK, S_ISREG
import weakref
import shutil
import uuid
import html as html_module
from typing import Optional
from babel.messages.pofile import read_po
from babel.support import Translations
from urllib.parse import quote, unquote
from pyramid.config import Configurator
from pyramid.response import Response
from pyramid.view import view_config

from .repository import NAME_COLUMN_WIDTH, CustomDomainAlreadyClaimedError
from .vault_paths import is_plain_owner_name, is_plain_vault_id, unstorable_reason
from .plugin_registry import discover_plugins
from .plugin_loader import load_plugin_autofill_paths, load_plugin_config_fields, run_enabled_plugins, suggest_plugin_autofill
from .plugin_config_crypto import PluginConfigEncryptionError, decrypt_json, encrypt_json
from .plugin_resolve_disk_cache import make_disk_cache
from .metadata_cache import extract_metadata_cache_entry
from . import path_locks
from . import publish_paths
from .publish_paths import InvalidPublishPath
from .plugin_autofill import read_vault_files, sanitize_autofill_suggestions
from . import oauth_server

logger = logging.getLogger("pumice_server.web")

# ─── i18n ────────────────────────────────────────────────────────────────
# Locale is negotiated per-request from the browser's Accept-Language header --
# no client-side language detection needed. Translation text lives in gettext
# catalogs (locale/{lang}/LC_MESSAGES/messages.po, compiled to .mo) rather than
# hand-rolled JSON -- msgids are the same dotted keys the rest of this codebase
# (and the client-side JS I18N blob) already address strings by, e.g.
# "login.button_submit", not the English source text itself; that keeps every
# existing t('some.key', lang) call site and the client's dotted-path traversal
# of the I18N blob unchanged, while the underlying storage/lookup becomes the
# standard Python gettext/Babel toolchain (regenerate with
# scripts/compile_locale.py after editing a .po file by hand).
#
# babel.support.Translations wraps stdlib gettext -- a fresh instance is loaded
# per locale and cached, rather than mutating shared global state, since this
# server handles requests concurrently (Twisted + asyncio) and a global
# "current locale" would race across requests.
_LOCALE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "locale")
_DOMAIN = "messages"
_SUPPORTED_LOCALES = ["ko", "en"]
_FALLBACK_LOCALE = "en"
_I18N_PARAM_RE = re.compile(r"\{\{\s*([\w-]+)\s*\}\}")

_TRANSLATIONS_CACHE: dict = {}

# Vault ids one slug lookup may ask for (a user has a handful of vaults).
MAX_SLUG_LOOKUP_IDS = 1000

# Moving a stray regular file off a vault's published folder is a check followed by a move: serialized,
# so a concurrent upload can't move the folder the first one has just created in its place.
_STRAY_FOLDER_LOCK = threading.Lock()


# The path rules live in publish_paths.py; these names are what the rest of this module calls.
_canonical_publish_path = publish_paths.canonical


def _plain_folder_ids(request, owner, vault_id) -> bool:
    return publish_paths.plain_ids(getattr(request, "repository", None), owner, vault_id)


# Vaults found to hold no odd-spelling row, per repository: new uploads store only the canonical
# spelling, so such a vault never gets one again and later removals can skip the query.
_ODD_SPELLING_FREE: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
# ... for this long: an older worker (a rolling upgrade) or a restored backup can bring one back.
_ODD_SPELLING_FREE_SECONDS = 60.0
_ODD_SPELLING_FREE_MAX = 10000
_ODD_SPELLING_FREE_LOCK = threading.Lock()


def _other_publish_spellings(request, base: str, owner: str, vault_id: str, canonical: str) -> list:
    """Other spellings of the same file that an older upload stored ("./b.md", "a/../b.md")."""
    try:
        free = _ODD_SPELLING_FREE.setdefault(request.repository, {})
    except TypeError:  # a repository that can't be weakly referenced: no caching
        free = {}
    if time.monotonic() - free.get((owner, vault_id), -_ODD_SPELLING_FREE_SECONDS) < _ODD_SPELLING_FREE_SECONDS:
        return []
    odd = request.repository.get_published_paths_with_odd_spelling(owner, vault_id)
    if all(_canonical_publish_path(base, p) in (None, p) for p in odd):
        # None is really odd (the LIKE patterns also match plain names such as "Dr./x.md"; a row
        # naming a path outside the vault can never be another spelling of a file in it): never again
        now = time.monotonic()
        with _ODD_SPELLING_FREE_LOCK:  # request threads share the memo
            if (owner, vault_id) not in free and len(free) >= _ODD_SPELLING_FREE_MAX:
                # anyone can ask about any id: forget what has expired, then the older half if that wasn't enough
                for key in [k for k, at in list(free.items()) if now - at >= _ODD_SPELLING_FREE_SECONDS]:
                    free.pop(key, None)
                if len(free) >= _ODD_SPELLING_FREE_MAX:  # still full: the older half goes, the recent entries stay
                    for key in sorted(free, key=free.get)[: _ODD_SPELLING_FREE_MAX // 2]:
                        free.pop(key, None)
            free[(owner, vault_id)] = now
    return [p for p in odd if p != canonical and _canonical_publish_path(base, p) == canonical]


def _publish_upload_fields_error(repository, path: str, content_hash: str, permalink, description, image, aliases: list) -> Optional[str]:
    """Why the database can't hold these upload fields (it would fail the insert after the file was
    written): the path and aliases by the rule every writer uses (vault_paths.unstorable_reason),
    the hash, permalink and image by their column lengths, and no field with a NUL (PostgreSQL
    rejects it). An alias is stored lowercased, which can be longer than what was sent."""
    reason = unstorable_reason(repository, path)
    if reason:
        return f"Path {reason}"
    if len(content_hash) > 64 or "\x00" in content_hash:
        return "Invalid hash"
    for alias in aliases:
        try:
            alias.encode("utf-8")  # a lone surrogate (JSON "\\ud800") can't be stored
        except UnicodeEncodeError:
            return "An alias is not valid text"
        reason = unstorable_reason(repository, alias.lower())
        if reason or "\x00" in alias:
            return "An alias " + (reason or "contains a NUL")
    for name, value, limit in (("permalink", permalink, 500), ("description", description, None), ("image", image, 1000)):
        if value is not None and ("\x00" in value or (limit is not None and len(value) > limit)):
            return f"Invalid {name}"
    if description is not None and len(description.encode("utf-8", "replace")) > 65535:
        return "Invalid description"  # a TEXT column (65,535 bytes on MariaDB)
    return None


def _stage_published_file(dest: str, data: bytes, temp_dir: str) -> tuple:
    """Writes `data` to a temporary file outside every served folder, and creates the folders of
    `dest`. Returns (temp file, folders created, deepest first). Nothing is published yet: the file
    is only put into place (_place_published_file) once its row is stored, so a failure at any step
    leaves the published tree as it was (no truncated file, no half-overwritten one)."""
    os.makedirs(temp_dir, exist_ok=True)
    _sweep_stale_uploads(temp_dir)
    temp = os.path.join(temp_dir, f"{publish_paths.STAGING_PREFIX}{uuid.uuid4().hex}")
    made = []
    try:
        with open(temp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())  # the row is stored before the rename: the bytes must be on disk first
        folder = os.path.dirname(dest)
        while not os.path.exists(folder):  # the folders this call creates, deepest first
            made.append(folder)
            folder = os.path.dirname(folder)
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
        except OSError:
            _remove_folders(made)
            raise
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise
    return temp, made


def _place_published_file(temp: str, dest: str) -> None:
    """Moves the staged file into place. A folder that a concurrent refused upload just removed again
    (it rolls back the folders it created) is created once more."""
    try:
        _rename_published_file(temp, dest)
    except FileNotFoundError:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        _rename_published_file(temp, dest)
    try:  # the rename itself survives a power loss
        fd = os.open(os.path.dirname(dest), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _rename_published_file(temp: str, dest: str) -> None:
    try:
        os.replace(temp, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        # published/ is a mount of its own: copy next to the target (the rename within one
        # filesystem is what makes the placing atomic), then rename.
        # (a leftover from a kill in between stays in the served tree, but is never listed or served: ".upload-*")
        beside = os.path.join(os.path.dirname(dest), f"{publish_paths.STAGING_PREFIX}{uuid.uuid4().hex}")
        try:
            shutil.copyfile(temp, beside)
            with open(beside, "rb") as copied:
                os.fsync(copied.fileno())  # the row is stored: the bytes must be on disk before the rename
            os.replace(beside, dest)
        except BaseException:
            try:
                os.remove(beside)
            except OSError:
                pass
            raise
        try:
            os.remove(temp)  # the file is in place; if this fails the age sweep removes the staged file
        except OSError:
            pass


def _remove_folders(folders: list) -> None:
    for folder in folders:
        try:
            os.rmdir(folder)
        except OSError:
            pass


_LAST_UPLOAD_SWEEP: dict = {}  # per staging folder


def _sweep_stale_uploads(temp_dir: str, max_age_seconds: int = 86400, every_seconds: int = 600) -> None:
    """Removes staged files a killed process left behind (older than a day), at most every ten minutes
    (listing the folder on every upload would cost each request, inside its lock)."""
    now = time.time()
    if now - _LAST_UPLOAD_SWEEP.get(temp_dir, 0.0) < every_seconds:
        return
    _LAST_UPLOAD_SWEEP[temp_dir] = now
    try:
        names = os.listdir(temp_dir)
    except OSError:
        return
    for name in names:
        full = os.path.join(temp_dir, name)
        try:
            if name.startswith(publish_paths.STAGING_PREFIX) and time.time() - os.path.getmtime(full) > max_age_seconds:
                os.remove(full)
        except OSError:
            pass  # gone already (another sweep), or not removable: the others still get their turn


def _publish_json_object(request) -> Optional[dict]:
    try:
        body = request.json_body
    except Exception:
        return None
    return body if isinstance(body, dict) else None


def _translations_for(lang: str) -> Translations:
    if lang not in _TRANSLATIONS_CACHE:
        # `locales` is a fallback chain, most-preferred first -- a msgid missing from `lang`'s
        # own catalog (shouldn't happen; every key is expected to exist in every locale) falls
        # through to the fallback locale instead of surfacing the raw key to a user.
        _TRANSLATIONS_CACHE[lang] = Translations.load(_LOCALE_DIR, [lang, _FALLBACK_LOCALE], domain=_DOMAIN)
    return _TRANSLATIONS_CACHE[lang]

def detect_lang(request) -> str:
    return request.accept_language.best_match(_SUPPORTED_LOCALES, default_match=_FALLBACK_LOCALE)

def t(key: str, lang: str, **params) -> str:
    text = _translations_for(lang).gettext(key)
    if params:
        text = _I18N_PARAM_RE.sub(lambda m: str(params.get(m.group(1), "")), text)
    return text

# The full set of msgids, read once from the fallback locale's own .po source (every key is
# expected to exist there, by construction) -- gettext catalogs are a flat msgid->msgstr
# mapping with no way to "list all keys" via the public Translations/gettext API, so this reads
# the human-edited .po directly instead of the compiled .mo.
def _all_keys() -> list:
    po_path = os.path.join(_LOCALE_DIR, _FALLBACK_LOCALE, "LC_MESSAGES", f"{_DOMAIN}.po")
    with open(po_path, "r", encoding="utf-8") as f:
        catalog = read_po(f, locale=_FALLBACK_LOCALE, domain=_DOMAIN)
    return [message.id for message in catalog if message.id]

_ALL_KEYS = None

# Raw locale dicts, loaded once and cached, for embedding a fully-resolved translation blob
# into a page's <script> for the handful of strings that JS generates at runtime (toasts,
# confirm dialogs, fetch-rendered table rows). Reconstructs the nested {"login": {"button_submit":
# ...}} shape the client's dotted-path traversal expects from the flat gettext catalog.
_LOCALE_DATA_CACHE: dict = {}

def get_locale_dict(lang: str) -> dict:
    global _ALL_KEYS
    if lang not in _LOCALE_DATA_CACHE:
        if _ALL_KEYS is None:
            _ALL_KEYS = _all_keys()
        nested: dict = {}
        for key in _ALL_KEYS:
            node = nested
            parts = key.split(".")
            for part in parts[:-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = t(key, lang)
        _LOCALE_DATA_CACHE[lang] = nested
    return _LOCALE_DATA_CACHE[lang]

# Pyramid tween that allows CORS
def cors_tween_factory(handler, registry):
    cors_headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Authorization, Content-Type, obs-token, obs-id, obs-path, obs-hash, X-Device-Name, X-User-Name, x-grpc-web, x-user-agent, grpc-timeout",
        "Access-Control-Expose-Headers": "grpc-status, grpc-message",
        "Access-Control-Max-Age": "86400",
    }
    def cors_tween(request):
        if request.method == "OPTIONS":
            response = Response(status=200)
            response.headers.update(cors_headers)
            return response
        response = handler(request)
        response.headers.update(cors_headers)
        return response
    return cors_tween

# Pyramid tween (middleware) that verifies the Authorization Bearer token
# There's exactly one kind of credential in the whole system: a device_tokens row (see
# repository.py). It authenticates gRPC sync calls (checked directly in service.py) *and* every
# HTTP request here -- the browser dashboard included, via a session cookie of the same token
# rather than a copy-pasted "web token" (which used to be a separate users.token column/concept;
# removed, since nothing but the dashboard itself ever consumed it and cookies are the natural
# fit for a browser session anyway).
SESSION_COOKIE_NAME = "session_token"

def extract_token(request) -> str:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    obs_token = request.headers.get("obs-token", "")
    if obs_token:
        return obs_token.strip()
    # A body token for APIs that take it in the JSON body (e.g. unpublish)
    try:
        if request.body:
            body_token = request.json_body.get("token")
            if body_token:
                return body_token.strip()
    except Exception:
        pass
    return request.cookies.get(SESSION_COOKIE_NAME, "")

def set_session_cookie(request, token: str) -> None:
    request.response.set_cookie(
        SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="Lax",
        secure=(request.scheme == "https"),
        path="/",
        max_age=60 * 60 * 24 * 365,  # individual sessions are revoked via device management, not expiry
    )

def clear_session_cookie(request) -> None:
    request.response.delete_cookie(SESSION_COOKIE_NAME, path="/")

# ─── Authorization (Pyramid ACL) ────────────────────────────────────────────
# Permission checking used to be ad hoc: every view called get_authenticated_user()/
# verify_vault_ownership() by hand and returned its own 401/403 Response. That's now
# centralized into a real Pyramid security policy + ACLs, so views just declare
# `permission='authenticated' | 'admin' | 'vault-access'` on @view_config and never see an
# unauthorized caller at all -- Pyramid raises HTTPForbidden before the view body runs, and
# forbidden_view_api()/forbidden_view_page() below split on path_info to reproduce the old
# 401 (no identity) / 403 (wrong identity) JSON shape for /api/* while redirecting browser
# page navigation to /login instead.
from pyramid.authorization import Allow, Authenticated, Everyone, ACLHelper
from pyramid.security import NO_PERMISSION_REQUIRED
from pyramid.view import forbidden_view_config
from pyramid.httpexceptions import HTTPForbidden, HTTPFound, HTTPMovedPermanently, HTTPNotFound

# repository -> {ADMIN_USER: the admin's spelling}: looked up once (main.py primes it at startup),
# not on every authenticated request. Weak keys: an id() could be reused by a later repository.
_ADMIN_SPELLING = weakref.WeakKeyDictionary()


def _admin_username(repository) -> Optional[str]:
    """The env-configured admin's owner spelling: the users row's when one matches ADMIN_USER (a
    case-insensitive users table can hold it as 'admin' for ADMIN_USER='Admin'), else ADMIN_USER
    itself. Tokens are issued, and the admin recognized, under this one spelling -- every admin
    comparison goes through here. Cached once a users row is found (before the row exists, e.g.
    the very first start, it's looked up again next time)."""
    admin_user = os.getenv("ADMIN_USER")
    if not admin_user:
        return None
    if repository is None:
        return admin_user
    try:
        cache = _ADMIN_SPELLING.setdefault(repository, {})
    except TypeError:  # not weak-referenceable: just look it up
        cache = {}
    cached = cache.get(admin_user)
    if cached is not None:
        return cached
    row = repository.get_user_by_username(admin_user)
    if not row:
        return admin_user
    cache[admin_user] = row["username"]
    return row["username"]


class DeviceTokenSecurityPolicy:
    def identity(self, request):
        token = extract_token(request)
        if not token or not request.repository:
            return None
        device = request.repository.get_device_token(token)
        if not device:
            return None
        is_admin = device["username"] == _admin_username(request.repository)
        return {"username": device["username"], "is_admin": is_admin}

    def authenticated_userid(self, request):
        identity = request.identity
        return identity["username"] if identity else None

    def forget(self, request, **kw):
        return []

    def remember(self, request, userid, **kw):
        return []

    def permits(self, request, context, permission):
        identity = request.identity
        principals = [Everyone]
        if identity is not None:
            principals.append(Authenticated)
            principals.append(f"user:{identity['username']}")
            if identity["is_admin"]:
                principals.append("role:admin")
        acl = getattr(context, "__acl__", [])
        return ACLHelper().permits(context, principals, permission)

class RootFactory:
    __acl__ = [
        (Allow, Authenticated, "authenticated"),
        (Allow, "role:admin", "admin"),
    ]
    def __init__(self, request):
        pass

def _extract_vault_id(request) -> str:
    if request.matchdict:
        vault_id = request.matchdict.get("vault_id")
        if vault_id:
            return vault_id
    vault_id = _routing_params(request).get("vault_id")
    if vault_id:
        return vault_id
    vault_id = request.headers.get("obs-id")
    if vault_id:
        return vault_id
    if request.headers.get("obs-path"):
        return ""  # an upload: its body is the published file, not routing information
    try:
        if request.body:
            body = request.json_body
            return body.get("vault_id") or body.get("id") or body.get("site_uid") or ""
    except Exception:
        pass
    return ""

def _canonical_rows(base: str, rows: list) -> list:
    """The rows with ONE entry per file, under its canonical spelling (an older upload stored "./b.md"):
    the row stored under the canonical spelling wins, and a row naming a path outside the vault is
    dropped. Everything the page route reads from the rows (what is published, permalinks, the
    description and image, the index file, the navigation) goes through this, so none of it
    compares a raw spelling with a canonical one."""
    kept = {}
    for f in rows:
        rel = _canonical_publish_path(base, f["path"])
        if rel is None or (rel in kept and f["path"] != rel):
            continue
        kept[rel] = {**f, "path": rel}
    return list(kept.values())


def _canonical_keys(base: str, mapping: dict) -> dict:
    kept = {}
    for key, value in mapping.items():
        rel = _canonical_publish_path(base, key) or key
        if rel not in kept or key == rel:  # the entry under the canonical spelling wins
            kept[rel] = value
    return kept


def _file_of_row(base: str, rel: str, check_links: bool = True, real_base: Optional[str] = None) -> Optional[str]:
    """The file a row's path names, if it is one inside the vault; None otherwise (through the gateway).
    `check_links=False` skips the resolution of symbolic links: for the public file list, which shows
    names only (a vault with thousands of files would otherwise do several `realpath` calls per row)."""
    try:
        target = publish_paths.resolve(base, rel, disk_limits=False, staging_names=False,
                                       check_links=check_links, real_base=real_base)
    except InvalidPublishPath:
        return None
    return target.abs if os.path.isfile(target.abs) else None


def _is_published(request, base: str, owner: str, vault_id: str, rel: str) -> bool:
    """Whether a file has a row (under its canonical spelling, or an older upload's spelling of it):
    the rows are what is published, a file on the disk without one is not."""
    if unstorable_reason(request.repository, rel):
        return False  # e.g. "x.md " on CUBRID, whose padded key would match the row of "x.md"
    if request.repository.get_published_file(owner, vault_id, rel) is not None:
        return True
    return bool(_other_publish_spellings(request, base, owner, vault_id, rel))


def _alias_holder(request, vault_id: str, alias: str):
    """The path that holds an alias in this vault now (the alias key is per vault), or None."""
    return request.repository.get_published_file_by_alias(request.context.owner, vault_id, alias)


def _routing_params(request):
    """The parameters that may name an owner or vault. WebOb's `params` also holds a form-encoded
    or multipart BODY: an upload (an `obs-path` header) is the published file, so for it only the
    query string counts."""
    if request.headers.get("obs-path"):
        query = getattr(request, "GET", None)
        return query if query is not None else request.params
    return request.params


def _extract_target_owner(request) -> Optional[str]:
    """Site collaboration (36_실제_아키텍처_전환_Site_collaboration.md) needs the caller to
    explicitly say whose vault they're acting on -- a plain "caller is always the owner"
    assumption (the only mode that existed before this) can never address anyone else's vault.
    Mirrors _extract_vault_id's own multi-source lookup precedence (params -> obs-owner header
    -> JSON body) so every existing calling convention gets the same new field for free. Returns
    None (not "") when absent, so VaultContext can cleanly distinguish "no override given"
    (preserve the exact old self-owned behavior) from an empty string."""
    owner = _routing_params(request).get("owner")
    if owner:
        return owner
    owner = request.headers.get("obs-owner")
    if owner:
        return owner
    if request.headers.get("obs-path"):
        return None  # an upload: its body is the published file, not routing information
    try:
        if request.body:
            body = request.json_body
            return body.get("owner") or None
    except Exception:
        pass
    return None

def _is_accepted_publish_collaborator(request, owner: str, vault_id: str, caller_username: str) -> bool:
    """Whether caller_username has been added and has accepted a Site collaboration invite
    (see 36_실제_아키텍처_전환_Site_collaboration.md) on (owner, vault_id)'s shares.json --
    accepted_by_username is set once, at accept time (see publish_share_accept_view), so this
    never needs to re-derive/re-compare email addresses on every request."""
    data_dir = request.registry.settings.get("data_dir")
    shares = load_publish_meta(data_dir, owner, vault_id, "shares.json", [])
    return any(s.get("accepted") and s.get("accepted_by_username") == caller_username for s in shares)

class VaultContext:
    """Route factory for every endpoint scoped to a single vault. Resolves the vault_id from
    whichever of matchdict/params/obs-id header/JSON body the calling convention uses (see
    _extract_vault_id). A vault's true identity is (owner_username, vault_id).

    Two ways to reach a vault's ACL:
    1. Self-owned (no explicit target owner, or target owner equals the caller): owner_username
       comes from the caller's own authenticated identity, exactly as before Site collaboration
       existed -- the caller gets both "vault-access" (full vault-scoped access: options,
       passwords, custom domain, managing collaborators, ...) and "publish-access" (a strict
       subset of that, see below).
    2. Collaborator-on-someone-else's-vault (an explicit target owner from _extract_target_owner,
       different from the caller): owner_username is the target owner, and the caller only gets
       "publish-access" -- and only if they're an accepted Site collaborator on that exact
       (owner, vault_id). Real Obsidian's own collaborator permission table (confirmed via the
       official docs, obsidianmd/obsidian-help's "Collaborate on a Publish site.md") grants
       collaborators publish/unpublish but explicitly NOT "Configure site options" or "Manage
       permissions" -- so only publish_list/publish_upload/publish_remove/publish_download
       (the only views using permission='publish-access') become reachable; every other
       VaultContext-scoped route (publish_options, publish_customurl, publish_password,
       publish_share_*, publish_slug, ...) still requires 'vault-access', which a collaborator
       is never granted. A caller impersonating an owner they're not an accepted collaborator
       for still gets self.owner set to that owner (for consistency), but __acl__ stays empty --
       no permission is ever granted, so no view body ever runs with that borrowed owner.

    (An earlier version of self-owned resolution checked vault_id against a global
    vault_id -> owner registry and let the first caller "claim" an unclaimed vault_id -- removed,
    because vault_id alone isn't globally unique: "Obsidian Vault" is Obsidian's own default vault
    name, so two different accounts' same-named vaults collided and whichever synced first
    permanently locked the other out.)"""

    def __init__(self, request):
        self.vault_id = _extract_vault_id(request)
        identity = request.identity
        caller_username = identity["username"] if identity else None
        target_owner = _extract_target_owner(request)

        self.__acl__ = []
        # The vault id (from a header, parameter or body) and the owner become folder names under
        # published/, publish_meta/ and so on: one that isn't a plain name ("../bob/v") would reach
        # another owner's folders. Nothing is looked up or granted for it (a 403), as for an
        # impersonated owner.
        if target_owner and caller_username and target_owner != caller_username:
            self.owner = target_owner
            if _plain_folder_ids(request, target_owner, self.vault_id) \
                    and _is_accepted_publish_collaborator(request, target_owner, self.vault_id, caller_username):
                self.__acl__.append((Allow, f"user:{caller_username}", "publish-access"))
        else:
            self.owner = caller_username
            # (an empty id too: every route behind this factory is vault-scoped, and with no id the
            # folders below would be the owner's own, e.g. publish_meta/<owner>/options.json)
            if caller_username and _plain_folder_ids(request, caller_username, self.vault_id):
                self.__acl__.append((Allow, f"user:{caller_username}", "vault-access"))
                self.__acl__.append((Allow, f"user:{caller_username}", "publish-access"))

@forbidden_view_config(path_info=r'^/(api/|publish/share/)', renderer="json")
def forbidden_view_api(request):
    # Same 401-vs-403 distinction the manual per-view checks used to make: no identity at all
    # is "you need to log in" (401), a real identity that just isn't allowed here is "you're
    # logged in as the wrong person" (403). Every /api/* caller (Obsidian plugin and the
    # dashboard's own fetch() calls alike) expects JSON here, never a redirect -- fetch()
    # follows redirects transparently and would hand the caller /login's HTML instead of an
    # error it can act on. /publish/share/* (Site collaboration, see 36_실제_아키텍처_전환_
    # Site_collaboration.md) is the same kind of fetch()-only JSON API despite living under
    # /publish/ rather than /api/ -- unlike /publish/{username}/{vault_id}/{path}, which is a
    # real browser-navigable page (and permission=NO_PERMISSION_REQUIRED there anyway, so it
    # never reaches this view). Site collaboration is what actually made this reachable: before
    # it, every /publish/share/* caller was always implicitly the vault's own owner, so a denied
    # request here literally couldn't happen.
    status = 401 if request.identity is None else 403
    request.response.status = status
    return {"error": "Unauthorized" if status == 401 else "Forbidden"}

@forbidden_view_config()
def forbidden_view_page(request):
    # Catch-all for everything outside /api/* -- real browser navigation, which can just be
    # redirected to the login page instead of being handed a JSON error body.
    return HTTPFound(location="/login")

def get_authenticated_user(request):
    token = extract_token(request)
    if not token:
        return None

    device = request.repository.get_device_token(token) if request.repository else None
    if device:
        is_admin = device["username"] == _admin_username(request.repository)
        return {"username": device["username"], "is_admin": is_admin}

    return None

# Helper that resolves a vault's absolute physical storage path. Nested under owner_username for
# the same reason the DB tables are keyed by (owner_username, vault_id) now -- vault_id alone
# ("Obsidian Vault" being Obsidian's own default name) isn't unique across accounts.
def get_vault_path(data_dir: str, owner_username: str, vault_id: str, repository=None) -> str:
    # The same rule as the sync service's (vault_paths.resolve_vault_dir): one plain folder under
    # the owner's -- a string-prefix check let "../alice2/v" through for owner "alice" -- and, where
    # the database compares owner/vault keys space-padded, no name ending in a space.
    from .vault_paths import resolve_vault_dir
    return resolve_vault_dir(os.path.join(data_dir, "vaults"), owner_username, vault_id,
                             refuse_trailing_space=getattr(repository, "pads_key_spaces", False) is True)

# Helper that resolves the publish metadata directory
def publish_meta_folder(data_dir: str, owner_username: str, vault_id: str) -> str:
    """data_dir/publish_meta/<owner>/<vault> (not created). The only place that builds it: an owner
    or vault id that isn't a plain folder name ("..", "a/b") raises InvalidPublishPath, so no caller
    can point it at another owner's folder. (Only that: a trailing space, which a database that pads
    keys can't tell apart, is refused where the vault is opened, by publish_paths.plain_ids; here it
    would only name a folder nothing writes.)"""
    if not (is_plain_owner_name(owner_username) and is_plain_vault_id(vault_id)):
        raise InvalidPublishPath(publish_paths.IDS)
    return os.path.join(data_dir, "publish_meta", owner_username, vault_id)


def get_publish_meta_dir(data_dir: str, owner_username: str, vault_id: str) -> str:
    d = publish_meta_folder(data_dir, owner_username, vault_id)
    os.makedirs(d, exist_ok=True)
    return d

# Files a damaged copy of which is not read as empty (the list and a deletion answer 500 until the
# owner sets a password again). Nothing checks them when a page is served (site passwords are
# only stored and listed).
_ACCESS_CONTROL_FILES = frozenset({"passwords.json"})
_LISTS_OF_OBJECTS = frozenset({"passwords.json", "shares.json"})  # every reader calls .get() on each item


def _well_formed(filename: str, loaded, fallback) -> bool:
    if not isinstance(loaded, type(fallback)):
        return False
    return not (filename in _LISTS_OF_OBJECTS and any(not isinstance(item, dict) for item in loaded))


def load_publish_meta(data_dir: str, owner_username: str, vault_id: str, filename: str, default=None):
    # A read: it must not create the vault's folder (a lookup of an id that was never published).
    path = os.path.join(publish_meta_folder(data_dir, owner_username, vault_id), filename)
    if os.path.exists(path):
        fallback = default if default is not None else {}
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            # `[]` or `null` in a file that holds an object (or the other way round) would crash
            # every reader: it reads as empty, as an unreadable file does.
            if _well_formed(filename, loaded, fallback):
                return loaded
            error = ValueError(f"{filename} holds the wrong kind of JSON")
        except Exception as e:
            error = e
        if filename in _ACCESS_CONTROL_FILES:
            # Not read as an empty list: the password list answers 500 until the owner sets a password again.
            raise ValueError(f"publish metadata {filename!r} of vault {vault_id!r} is unreadable: {error}")
    return default if default is not None else {}

_SET_ASIDE_LOCK = threading.Lock()


def _keep_a_copy(path: str) -> str:
    """A copy of a damaged file as `<name>.corrupt-<ms>` (raises OSError if it can't be made). The
    file itself stays where it is until the save that replaces it: a file that went missing in
    between would read as an empty list, and a reader would see the passwords as gone."""
    aside = f"{path}.corrupt-{int(time.time() * 1000)}"
    try:
        os.link(path, aside)  # the damaged file is replaced, never edited in place: the link keeps its content
    except FileExistsError:
        if os.path.samefile(path, aside):
            return aside  # the same damaged file, kept in this very millisecond already
        aside = f"{aside}-{uuid.uuid4().hex[:6]}"
        shutil.copy2(path, aside)
    except OSError:
        shutil.copy2(path, aside)
    return aside


def _parsed_as(path: str, default):
    """The file's content if it is JSON of the default's kind; raises ValueError (or UnicodeDecodeError) if not."""
    with open(path, "r", encoding="utf-8") as f:
        loaded = json.load(f)
    if not _well_formed(os.path.basename(path), loaded, default):
        raise ValueError("wrong kind of JSON")
    return loaded


def load_publish_meta_for_update(data_dir: str, owner_username: str, vault_id: str, filename: str, default):
    """What a read-modify-write view starts from. A file that can't be read, or holds the wrong
    kind of JSON, is kept aside as `<name>.corrupt-<ms>` and logged, and the view starts from the
    default: the owner can repair a damaged file through the API (a file in _ACCESS_CONTROL_FILES
    still fails to read, until a change replaces it), and nothing is replaced unseen. If the file can't be
    kept aside, this raises (the view answers 500) rather than let the save destroy the only copy."""
    path = os.path.join(publish_meta_folder(data_dir, owner_username, vault_id), filename)
    if not os.path.exists(path):
        return default
    try:
        return _parsed_as(path, default)
    except FileNotFoundError:
        return default  # another request handled it between the check and the open
    except (ValueError, UnicodeDecodeError, RecursionError):
        pass
    with _SET_ASIDE_LOCK:  # re-read under the lock: a request that repaired it first must not lose its file
        try:
            return _parsed_as(path, default)
        except FileNotFoundError:
            return default
        except (ValueError, UnicodeDecodeError, RecursionError) as e:
            try:
                aside = _keep_a_copy(path)
            except FileNotFoundError:
                return default  # replaced by another request in the meantime
            logger.error(f"publish metadata {filename!r} of vault={vault_id!r} can't be read ({e}); kept as {aside!r}, starting a new one")
            return default


def save_publish_meta(data_dir: str, owner_username: str, vault_id: str, filename: str, data):
    meta_dir = get_publish_meta_dir(data_dir, owner_username, vault_id)
    path = os.path.join(meta_dir, filename)
    # Written aside and renamed: a reader never sees a half-written file.
    temp = os.path.join(meta_dir, f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(temp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(temp, path)
    except BaseException:
        try:
            os.remove(temp)
        except OSError:
            pass
        raise

_METADATA_CACHE_FILENAME = "metadata_cache.json"
class _CacheLock:
    """A lock that can be weakly referenced (threading.Lock can't), so unused ones are dropped."""
    def __init__(self):
        self._lock = threading.Lock()

    def __enter__(self):
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()


_METADATA_CACHE_LOCKS: "weakref.WeakValueDictionary" = weakref.WeakValueDictionary()
_METADATA_CACHE_LOCKS_GUARD = threading.Lock()


def _metadata_cache_lock(owner_username: str, vault_id: str) -> _CacheLock:
    """The lock of one vault's cache file (per process): only writers of the same file wait. The
    caller's reference keeps it alive while in use; afterwards it is dropped."""
    with _METADATA_CACHE_LOCKS_GUARD:
        lock = _METADATA_CACHE_LOCKS.get((owner_username, vault_id))
        if lock is None:
            lock = _METADATA_CACHE_LOCKS[(owner_username, vault_id)] = _CacheLock()
        return lock


def _load_metadata_cache_for_update(data_dir: str, owner_username: str, vault_id: str, set_aside: bool = True) -> dict:
    """The cache to add to. A file that can't be parsed (cut short by a crash under the old
    non-atomic writes, edited by hand) is kept aside as `<name>.corrupt-<ms>` and logged, not
    silently replaced by a one-entry cache (`set_aside=False`, for a caller that writes only when it
    changes something: the file is left alone and read as empty)."""
    path = os.path.join(publish_meta_folder(data_dir, owner_username, vault_id), _METADATA_CACHE_FILENAME)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                return loaded
            raise ValueError("not an object")
        except (ValueError, UnicodeDecodeError, RecursionError) as e:  # not JSON, not UTF-8, not an object, nested too deep (an OSError is not "corrupt")
            if not set_aside:
                return {}
            try:
                aside = _keep_a_copy(path)  # raises when it can't: the damaged cache is not overwritten (the caller logs it)
            except FileNotFoundError:
                return {}  # replaced in the meantime
            logger.error(f"metadata cache of vault={vault_id!r} can't be read ({e}); kept as {aside!r}, starting a new one")
    return {}

def _update_metadata_cache_entry(data_dir: str, owner_username: str, vault_id: str, path: str, file_path: str) -> None:
    """Keeps `metadata_cache.json` (see 28_실제_아키텍처_전환_Phase1_노트본문.md, pumice repo)
    up to date incrementally on every upload -- mirrors _warm_plugin_resolve_cache's existing
    "compute once at upload time" pattern rather than re-parsing the whole vault on every page
    view. Non-markdown files (media, publish.css/js, ...) get a `null` entry, matching what real
    Obsidian's own /cache/{uid} payload does for non-note paths (confirmed via 27_...md)."""
    if not os.path.isfile(file_path):
        return  # removed in the meantime: no entry for a file that is gone
    entry = None
    if path.lower().endswith(".md"):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                raw_md = f.read()
            entry = extract_metadata_cache_entry(raw_md)
        except Exception as e:
            logger.error(f"Failed to update metadata cache entry for {path!r} in vault={vault_id!r}: {e}")
    with _metadata_cache_lock(owner_username, vault_id):  # uploads of different paths run at once: one file, one writer at a time
        cache = _load_metadata_cache_for_update(data_dir, owner_username, vault_id)
        if not os.path.isfile(file_path):
            return  # removed while the note was being read: its removal clears the entry under this lock
        get_publish_meta_dir(data_dir, owner_username, vault_id)  # creates the folder for the save below
        cache[path] = entry
        save_publish_meta(data_dir, owner_username, vault_id, _METADATA_CACHE_FILENAME, cache)

def _remove_metadata_cache_entry(data_dir: str, owner_username: str, vault_id: str, path: str) -> None:
    with _metadata_cache_lock(owner_username, vault_id):
        cache = _load_metadata_cache_for_update(data_dir, owner_username, vault_id, set_aside=False)
        if path in cache:
            del cache[path]
            save_publish_meta(data_dir, owner_username, vault_id, _METADATA_CACHE_FILENAME, cache)

@view_config(route_name='root', permission='authenticated')
def root_view(request):
    # Only ever reached with a real, valid identity -- an unauthenticated caller never gets
    # here at all, forbidden_view_page redirects them to /login before this view body runs.
    return HTTPFound(location="/dashboard")

@view_config(route_name='ping', renderer='json', permission=NO_PERMISSION_REQUIRED)
def ping_view(request):
    return {
        "status": "ok",
        "message": "Obsidian Sync HTTP Portal (Pyramid) is running on Twisted reactor",
        "timestamp_ms": int(time.time() * 1000)
    }

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

def _static_version(filename: str) -> str:
    # A static <script src> with no cache-busting means a browser that already cached an old
    # copy can keep using it indefinitely (Last-Modified alone doesn't force revalidation) --
    # this file's own mtime as a query param means the URL only changes when the file actually
    # does, so a real edit is always picked up on the next page load without needing a hard
    # refresh, while an unchanged file still gets cached normally.
    try:
        return str(int(os.path.getmtime(os.path.join(_STATIC_DIR, filename))))
    except OSError:
        return "0"

@view_config(route_name='login_page', permission=NO_PERMISSION_REQUIRED, renderer='templates/login.jinja2')
def login_page_view(request):
    lang = detect_lang(request)
    return {
        'lang': lang,
        't': lambda key, **params: t(key, lang, **params),
        # The '</' guard keeps a translation string from ever prematurely closing this inline
        # <script> tag (e.g. a value containing "</script>") -- there's no other untrusted input
        # here, translations are our own locale/*.json files, but this is free insurance.
        'i18n_json': json.dumps(get_locale_dict(lang), ensure_ascii=False).replace('</', '<\\/'),
        'login_js_version': _static_version('login.js'),
    }

@view_config(route_name='dashboard_page', permission=NO_PERMISSION_REQUIRED, renderer='templates/dashboard.jinja2')
def dashboard_page_view(request):
    lang = detect_lang(request)
    return {
        'lang': lang,
        't': lambda key, **params: t(key, lang, **params),
        # See login_page_view's identical comment -- same '</' guard, same reasoning.
        'i18n_json': json.dumps(get_locale_dict(lang), ensure_ascii=False).replace('</', '<\\/'),
        'dashboard_js_version': _static_version('dashboard.js'),
    }

@view_config(route_name='admin_vaults', renderer='json', permission='authenticated')
def admin_vaults_view(request):
    # No admin bypass, intentionally: even the existence/name of another user's vault isn't
    # admin's to see, only their own.
    vaults = request.repository.get_vaults_by_owner(request.identity["username"])
    return {"vaults": vaults}

@view_config(route_name='admin_vault_files', renderer='json', permission='vault-access')
def admin_vault_files_view(request):
    vault_id = request.context.vault_id
    files_meta = request.repository.load_all(request.context.owner, vault_id)
    files_list = []
    for path, meta in files_meta.items():
        files_list.append({
            "path": path,
            "modified_at_ms": meta.get("modified_at_ms", 0),
            "size_bytes": meta.get("size_bytes", 0),
            "is_deleted": meta.get("is_deleted", False),
            "content_hash": meta.get("content_hash", "")
        })
    return {"files": files_list}

@view_config(route_name='admin_published', renderer='json', permission='authenticated')
def admin_published_view(request):
    user_info = request.identity
    data_dir = request.registry.settings.get("data_dir")
    pub_dir = os.path.join(data_dir, "published")
    sites = []
    if os.path.exists(pub_dir):
        for user_dir in os.listdir(pub_dir):
            user_path = os.path.join(pub_dir, user_dir)
            if os.path.isdir(user_path):
                for item in os.listdir(user_path):
                    if os.path.isdir(os.path.join(user_path, item)):
                        # Admin sees every published site here -- unlike private vault content,
                        # published sites are already publicly viewable on the web, so there's
                        # nothing extra being exposed by this listing. The directory layout
                        # (published/{owner}/{vault_id}) already encodes ownership, so no extra
                        # lookup is needed for the non-admin case either.
                        if user_info["is_admin"] or user_dir == user_info["username"]:
                            sites.append({"id": item, "username": user_dir})
    return {"published_sites": sites}

import hashlib
import secrets

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100000)
    return salt.hex() + ":" + key.hex()

def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, key_hex = stored.split(":")
        salt = bytes.fromhex(salt_hex)
        key = bytes.fromhex(key_hex)
        new_key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100000)
        return key == new_key
    except Exception:
        return False

@view_config(route_name='user_login', renderer='json', permission=NO_PERMISSION_REQUIRED)
def user_login_view(request):
    try:
        body = request.json_body
        username = body.get("username") or body.get("email")
        password = body.get("password") or body.get("pw") or ""

        if not username:
            return Response(body=json.dumps({"error": "Missing username or email"}).encode("utf-8"), status=400, content_type="application/json")
            
        device_name = body.get("device_name") or "Unknown Device"

        # Check for the env-var-based admin account
        admin_user = os.getenv("ADMIN_USER")
        admin_password = os.getenv("ADMIN_PASSWORD")
        if admin_user and admin_password and username == admin_user:
            if password == admin_password:
                # One device_tokens row per login -- it's the only credential in the system now.
                # The browser gets it as an HttpOnly cookie; it's also returned in the JSON body
                # so the Obsidian "Log in" deep-link flow can hand it off via the
                # obsidian://pumice-auth redirect. Logging in again from another
                # device/browser doesn't invalidate earlier sessions -- each is its own row,
                # individually revocable from the device management UI.
                session_token = secrets.token_hex(32)
                # The users row's spelling when there is one, as for every other login (and as
                # the admin is recognized: _admin_username).
                admin_owner = _admin_username(request.repository) or admin_user
                request.repository.create_device_token(session_token, admin_owner, device_name, int(time.time() * 1000))
                set_session_cookie(request, session_token)
                logger.info(f"Successful admin login for user '{username}' via environment variables.")
                return {
                    "device_token": session_token,
                    "email": admin_owner,
                    "name": "Administrator",
                    "username": admin_owner,
                    "is_admin": True
                }
            else:
                logger.warning(f"Failed admin login attempt for user '{username}': password mismatch.")
                return Response(body=json.dumps({"error": "Invalid email or password"}).encode("utf-8"), status=401, content_type="application/json")

        # Look up the user in the DB -- accounts are provisioned by an admin only
        # (POST /api/admin/users/create), no self-service signup here.
        user = request.repository.get_user_by_username(username)

        if not user:
            logger.warning(f"Login attempt for unknown user '{username}'.")
            return Response(body=json.dumps({"error": "Invalid email or password"}).encode("utf-8"), status=401, content_type="application/json")

        pw_hash = user["password_hash"]
        if not verify_password(password, pw_hash):
            logger.warning(f"Failed login attempt for user '{username}': password mismatch.")
            return Response(body=json.dumps({"error": "Invalid email or password"}).encode("utf-8"), status=401, content_type="application/json")

        logger.info(f"Successful login for user '{username}'.")

        session_token = secrets.token_hex(32)
        # The account's own spelling (the users row), not what was typed: a users table that
        # matches case-insensitively must not create a second owner ("Alice" vs "alice").
        request.repository.create_device_token(session_token, user["username"], device_name, int(time.time() * 1000))
        set_session_cookie(request, session_token)

        return {
            "device_token": session_token,
            "username": user.get("username"),
            "email": user.get("email") or user.get("username"),
            "name": user.get("name") or user.get("username").split("@")[0],
            "is_admin": bool(user.get("is_admin", False))
        }
    except Exception as e:
        logger.error(f"User login process failed: {e}")
        # Not str(e): this view is public, and a database error names the host, user and statement.
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='get_token_info', renderer='json', permission=NO_PERMISSION_REQUIRED)
def get_token_info(request):
    # Deliberately public/tolerant of a missing or invalid token -- callers use this to probe
    # whether their current credential is still good (authorized: false is a normal response,
    # not an error). When it IS valid, the client builds the publish site URL
    # (/publish/{username}/{vault}/...) using the username the server actually recognizes, not
    # the userName setting (a free-text display label the user can type anything into), or the
    # path won't line up.
    user_info = request.identity
    return {
        "authorized": user_info is not None,
        "username": user_info["username"] if user_info else None,
        "database_connected": request.repository is not None,
        "server_time": int(time.time() * 1000)
    }

# ─── OAuth 2.1 authorization server for the MCP browser-auth flow ──────────────────────────
# Implements exactly the subset the MCP Authorization spec needs so an MCP client (Claude
# Code/Desktop, ...) can go from "just the server URL" to a working credential without the user
# ever manually creating/copying a device token: RFC 8414 authorization-server metadata, RFC
# 9728 protected-resource metadata, RFC 7591 dynamic client registration, and the
# authorization_code + PKCE grant. See oauth_server.py for the actual crypto/state logic; these
# views are thin HTTP glue over it. What comes out the other end of a successful flow is a
# perfectly ordinary device_token row (create_device_token -- the same thing the dashboard's
# "create a new device" button and a real username+password login both produce) -- OAuth here
# is only the browser-consent wrapper around minting one, not a parallel credential system, and
# nothing about /mcp's own auth check changes at all.

_authorization_codes = oauth_server.AuthorizationCodeStore()

def _oauth_issuer(request) -> str:
    return f"{request.scheme}://{request.host}"

@view_config(route_name='oauth_protected_resource_metadata', renderer='json', permission=NO_PERMISSION_REQUIRED)
def oauth_protected_resource_metadata_view(request):
    issuer = _oauth_issuer(request)
    return {
        "resource": f"{issuer}/mcp",
        "authorization_servers": [issuer],
    }

@view_config(route_name='oauth_authorization_server_metadata', renderer='json', permission=NO_PERMISSION_REQUIRED)
def oauth_authorization_server_metadata_view(request):
    issuer = _oauth_issuer(request)
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }

@view_config(route_name='oauth_register', renderer='json', request_method='POST', permission=NO_PERMISSION_REQUIRED)
def oauth_register_view(request):
    # Public clients only (PKCE, no client_secret) -- an MCP client self-registers here the
    # first time it sees this server, with no admin action and nothing secret handed back.
    try:
        body = request.json_body
    except Exception:
        body = {}

    redirect_uris = body.get("redirect_uris")
    if not redirect_uris or not isinstance(redirect_uris, list):
        return Response(status=400, body=json.dumps({"error": "invalid_client_metadata", "error_description": "redirect_uris is required"}).encode("utf-8"), content_type="application/json")

    client_id = oauth_server.generate_client_id()
    client_name = body.get("client_name") or "Unnamed MCP client"
    request.repository.create_oauth_client(client_id, client_name, redirect_uris, int(time.time() * 1000))
    logger.info(f"OAuth client registered: '{client_name}' ({client_id})")
    return {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
    }

def _validate_authorize_request(repository, client_id, redirect_uri, response_type, code_challenge, code_challenge_method):
    if response_type != "code":
        return "unsupported_response_type"
    if code_challenge_method != "S256":
        return "invalid_request: code_challenge_method must be S256"
    if not code_challenge:
        return "invalid_request: missing code_challenge"
    if not client_id:
        return "invalid_request: missing client_id"
    client = repository.get_oauth_client(client_id)
    if not client:
        return "invalid_client"
    if redirect_uri not in client["redirect_uris"]:
        return "invalid_request: redirect_uri not registered for this client"
    return None

@view_config(route_name='oauth_authorize', request_method='GET', renderer='templates/oauth_authorize.jinja2', permission=NO_PERMISSION_REQUIRED)
def oauth_authorize_view(request):
    # Not logged in yet: bounce through the ordinary login page, same session cookie as
    # everything else, then come straight back here with every original query param intact.
    if request.identity is None:
        return HTTPFound(location="/login?next=" + quote(request.url, safe=""))

    lang = detect_lang(request)
    client_id = request.params.get("client_id")
    redirect_uri = request.params.get("redirect_uri")
    response_type = request.params.get("response_type")
    code_challenge = request.params.get("code_challenge")
    code_challenge_method = request.params.get("code_challenge_method")
    state = request.params.get("state", "")

    error = _validate_authorize_request(request.repository, client_id, redirect_uri, response_type, code_challenge, code_challenge_method)
    if error:
        return Response(status=400, body=error, content_type="text/plain")

    client = request.repository.get_oauth_client(client_id)
    return {
        'lang': lang, 't': lambda key, **params: t(key, lang, **params),
        'client_name': client['client_name'],
        'username': request.identity['username'],
        'client_id': client_id, 'redirect_uri': redirect_uri,
        'code_challenge': code_challenge, 'state': state,
    }

@view_config(route_name='oauth_authorize', request_method='POST', permission='authenticated')
def oauth_authorize_submit_view(request):
    username = request.identity['username']
    client_id = request.POST.get("client_id")
    redirect_uri = request.POST.get("redirect_uri")
    code_challenge = request.POST.get("code_challenge")
    state = request.POST.get("state", "")
    approved = request.POST.get("approve") == "1"

    client = request.repository.get_oauth_client(client_id)
    if not client or redirect_uri not in client["redirect_uris"]:
        return Response(status=400, body="invalid_request")

    if not approved:
        location = f"{redirect_uri}?error=access_denied" + (f"&state={quote(state)}" if state else "")
        return HTTPFound(location=location)

    code = _authorization_codes.issue(username=username, client_id=client_id, redirect_uri=redirect_uri, code_challenge=code_challenge)
    logger.info(f"User '{username}' approved OAuth client '{client_id}'.")
    location = f"{redirect_uri}?code={quote(code)}" + (f"&state={quote(state)}" if state else "")
    return HTTPFound(location=location)

@view_config(route_name='oauth_token', renderer='json', request_method='POST', permission=NO_PERMISSION_REQUIRED)
def oauth_token_view(request):
    # RFC 6749: token requests are application/x-www-form-urlencoded, not JSON -- request.POST
    # (not json_body) is the correct read here.
    params = request.POST
    if params.get("grant_type") != "authorization_code":
        return Response(status=400, body=json.dumps({"error": "unsupported_grant_type"}).encode("utf-8"), content_type="application/json")

    # Validate everything against a read-only peek() first -- only a fully successful request
    # is allowed to actually burn the code (consume(), below). A wrong code_verifier or
    # mismatched client_id/redirect_uri must fail without invalidating the code, or a single
    # bad guess/retry would permanently lock the legitimate client out of its own valid exchange.
    code = params.get("code")
    entry = _authorization_codes.peek(code) if code else None
    if not entry:
        return Response(status=400, body=json.dumps({"error": "invalid_grant"}).encode("utf-8"), content_type="application/json")

    if entry["client_id"] != params.get("client_id") or entry["redirect_uri"] != params.get("redirect_uri"):
        return Response(status=400, body=json.dumps({"error": "invalid_grant"}).encode("utf-8"), content_type="application/json")

    if not oauth_server.verify_pkce(params.get("code_verifier") or "", entry["code_challenge"]):
        return Response(status=400, body=json.dumps({"error": "invalid_grant", "error_description": "PKCE verification failed"}).encode("utf-8"), content_type="application/json")

    _authorization_codes.consume(code)

    client = request.repository.get_oauth_client(entry["client_id"])
    device_name = (client["client_name"] if client else None) or "OAuth client"

    access_token = secrets.token_hex(32)
    request.repository.create_device_token(access_token, entry["username"], device_name, int(time.time() * 1000))
    logger.info(f"OAuth token issued for user '{entry['username']}' via client '{entry['client_id']}'.")

    return {
        "access_token": access_token,
        "token_type": "bearer",
    }

FRONTMATTER_RE = re.compile(r"^---\s*\n.*?\n---\s*\n?", re.DOTALL)

# YAML frontmatter holding the publish flag and similar fields isn't content meant for site visitors
# — it's metadata used only on our (client) side to decide what's eligible for publishing, so it
# gets stripped before rendering. The core markdown library doesn't understand frontmatter, so left
# alone the "---" would render as an <hr> with its contents exposed as an ordinary paragraph.
def strip_frontmatter(md_content: str) -> str:
    return FRONTMATTER_RE.sub("", md_content, count=1)

def _build_path_to_permalink(files: list) -> dict:
    """Builds a wikilink-target -> permalink lookup from get_published_files()'s result, so
    parse_wikilinks can resolve each link's pretty URL with plain dict lookups instead of a
    DB query per link (see 19_permalink_지원.md, pumice repo). Each stored path is registered
    under both its full form ("notes/a.md") and, for .md files, its extension-stripped form
    ("notes/a") -- wikilink targets are written either way."""
    lookup = {}
    for f in files:
        permalink = f.get("permalink")
        if not permalink:
            continue
        path = f["path"]
        lookup[path] = permalink
        if path.lower().endswith(".md"):
            lookup[path[:-3]] = permalink
    return lookup

def parse_wikilinks(text: str, url_prefix: str, path_to_permalink: Optional[dict] = None) -> str:
    path_to_permalink = path_to_permalink or {}

    # 1. Handle image wikilinks: ![[image.png|width]]
    def repl_img(match):
        target = match.group(1).strip()
        permalink = path_to_permalink.get(target)
        if permalink:
            src = f"{url_prefix}{quote(permalink, safe='/')}"
        else:
            safe_target = quote(target, safe='/')
            src = f"{url_prefix}{safe_target}"
        width_attr = ""
        if match.group(2):
            width = match.group(2).strip()
            if width.isdigit():
                width_attr = f' width="{width}"'
        return f'<img src="{src}" alt="{target}"{width_attr}>'

    text = re.sub(r'!\[\[([^\]|]+)(?:\|([^\]]+))?\]\]', repl_img, text)

    # 2. Handle regular document wikilinks: [[target|label]] or [[target]]
    def repl_link(match):
        target = match.group(1).strip()
        label = match.group(2).strip() if match.group(2) else target

        permalink = path_to_permalink.get(target)
        if permalink:
            href = f"{url_prefix}{quote(permalink, safe='/')}"
            return f'<a href="{href}" class="wiki-link">{label}</a>'

        base_target, ext = os.path.splitext(target)
        if ext.lower() == ".md":
            url_target = base_target
        else:
            url_target = target

        safe_target = quote(url_target, safe='/')
        href = f"{url_prefix}{safe_target}"
        return f'<a href="{href}" class="wiki-link">{label}</a>'

    text = re.sub(r'\[\[([^\]|]+)(?:\|([^\]]+))?\]\]', repl_link, text)
    return text

_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")

def _auto_generate_description(rendered_html: str, limit: int = 200) -> str:
    """Real Obsidian Publish auto-generates a description from note content when the
    `description` frontmatter override isn't set (see 20_description_image_지원.md, pumice
    repo) -- the exact truncation length isn't reverse-engineerable (that logic lives in
    Publish's site-side renderer, not the desktop app this session otherwise reverses), so 200
    chars is this implementation's own reasonable default, not a confirmed match. Cuts at the
    last word boundary before the limit rather than mid-word."""
    plain = html_module.unescape(_TAG_RE.sub(" ", rendered_html))
    plain = _WHITESPACE_RE.sub(" ", plain).strip()
    if len(plain) <= limit:
        return plain
    truncated = plain[:limit]
    last_space = truncated.rfind(" ")
    if last_space > 0:
        truncated = truncated[:last_space]
    return truncated.rstrip() + "..."

def _resolve_og_image_url(image_value: Optional[str], request, url_prefix: str) -> Optional[str]:
    """An `image`/`cover` frontmatter value is either an external absolute URL (used as-is) or a
    vault-relative path to a file that must itself be published (resolved into this server's own
    /publish/... URL) -- see 20_description_image_지원.md.

    `url_prefix` is already absolute (`https://customdomain/`) when the vault has a custom
    domain configured (see 26_커스텀_도메인_지원.md), in which case it's used as-is -- appending
    `request.scheme`/`request.host` in that case would be wrong whenever the *request* came in
    via the old /publish/{user}/{vault}/ path while the vault's canonical URL is now the custom
    domain (request.host is this server's own host, not the vault's real origin)."""
    if not image_value:
        return None
    if image_value.startswith("http://") or image_value.startswith("https://"):
        return image_value
    if url_prefix.startswith("http://") or url_prefix.startswith("https://"):
        return f"{url_prefix}{quote(image_value, safe='/')}"
    return f"{request.scheme}://{request.host}{url_prefix}{quote(image_value, safe='/')}"

_FAVICON_SIZED_RE = re.compile(r"^favicon-([0-9]+)(x[0-9]+)?\.png$", re.IGNORECASE)

def _build_favicon_links(files: list, url_prefix: str) -> list:
    """Real Obsidian Publish auto-detects any published favicon.ico or favicon-NN(xNN).png file
    and adds a <link rel="icon"> tag for each -- confirmed via obsidian.asar's own
    `Q$ = /^favicon-([0-9]+)(x[0-9]+)?.png$/i` pattern and Customize your site.md's documented
    size list (see 22_aliases_리다이렉트_및_파비콘_자동감지.md). A bare `favicon-32.png` (no `x32`
    part) is treated as square, same as the real formula: `G[1] + (G[2] || "x" + G[1])`."""
    icons = []
    for f in files:
        basename = os.path.basename(f["path"])
        href = f"{url_prefix}{quote(f['path'], safe='/')}"
        if basename.lower() == "favicon.ico":
            icons.append({"href": href, "sizes": None})
            continue
        m = _FAVICON_SIZED_RE.match(basename)
        if m:
            size, dim = m.group(1), m.group(2)
            sizes = f"{size}x{dim[1:]}" if dim else f"{size}x{size}"
            icons.append({"href": href, "sizes": sizes})
    return icons

def _find_root_asset_href(files: list, filename: str, url_prefix: str) -> Optional[str]:
    """publish.css/publish.js must sit at the vault root (see Customize your site.md) --
    a same-named file in a subfolder doesn't count."""
    if not any(f["path"] == filename for f in files):
        return None
    return f"{url_prefix}{quote(filename, safe='')}"

@view_config(route_name='publish_list', renderer='json', permission='publish-access')
def publish_list_view(request):
    try:
        vault_id = request.context.vault_id
        if not vault_id:  # it would name the owner's whole published/ folder
            return Response(body=json.dumps({"error": "Missing vault id"}).encode("utf-8"), status=400, content_type="application/json")
        files = request.repository.get_published_files(request.context.owner, vault_id)

        data_dir = request.registry.settings.get("data_dir")
        published_base = publish_paths.vault_base(data_dir, request.repository, request.context.owner, vault_id)
        real_published_base = publish_paths.link_free_base(published_base)  # once, not once per row

        # One entry per file, under its canonical spelling: rows an older upload stored as "./b.md"
        # next to "b.md" would otherwise look like a second file (and a client removing it would
        # remove the real one).
        collapsed = {}
        for f in files:
            canonical = _canonical_publish_path(published_base, f["path"])
            key = f["path"] if canonical is None else canonical
            if key in collapsed and f["path"] != key:
                continue
            collapsed[key] = {**f, "path": key}

        enriched_files = []
        for f in collapsed.values():
            file_path = _file_of_row(published_base, f["path"], real_base=real_published_base)
            ctime_ms = 0
            mtime_ms = 0
            size = 0
            try:
                if file_path is None:
                    raise ValueError("a stale row naming a path outside the vault, or a folder: report no file")
                stat = os.stat(file_path)
                ctime_ms = int(stat.st_ctime * 1000)
                mtime_ms = int(stat.st_mtime * 1000)
                size = stat.st_size
            except Exception:
                pass
            enriched_files.append({
                "path": f["path"],
                "hash": f.get("hash", ""),
                "ctime": ctime_ms,
                "mtime": mtime_ms,
                "size": size,
            })

        return {"files": enriched_files, "owner": True}
    except Exception as e:
        logger.error(f"HTTP publish_list failed: {e}")
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_upload', renderer='json', permission='publish-access')
def publish_upload_view(request):
    try:
        vault_id = request.context.vault_id
        obs_path_enc = request.headers.get("obs-path")
        obs_hash = request.headers.get("obs-hash")
        obs_permalink_enc = request.headers.get("obs-permalink")
        obs_description_enc = request.headers.get("obs-description")
        obs_image_enc = request.headers.get("obs-image")
        obs_aliases_enc = request.headers.get("obs-aliases")

        # (an empty vault id never gets here: VaultContext grants nothing for it; checked again as defence in depth)
        if not vault_id or not obs_path_enc or not obs_hash:
            return Response(body=json.dumps({"error": "Missing obs-id, obs-path or obs-hash header"}).encode("utf-8"), status=400, content_type="application/json")

        path = unquote(obs_path_enc)
        permalink = unquote(obs_permalink_enc) if obs_permalink_enc else None
        description = unquote(obs_description_enc) if obs_description_enc else None
        image = unquote(obs_image_enc) if obs_image_enc else None
        aliases = []
        if obs_aliases_enc:
            try:
                parsed = json.loads(unquote(obs_aliases_enc))
                if isinstance(parsed, list):
                    aliases = [a for a in parsed if isinstance(a, str) and a]
            except Exception as e:
                logger.warning(f"Ignoring malformed obs-aliases header for path={path!r}: {e}")

        # File storage location: data_dir/published/username/vault_id/path, from publish_paths only.
        # One spelling per file ("./b.md", "a/../b.md" and "b.md" are the same file on disk), so the
        # rows, aliases and caches below never hold two entries for it.
        data_dir = request.registry.settings.get("data_dir")
        username = request.context.owner
        try:
            published_base = publish_paths.vault_base(data_dir, request.repository, username, vault_id)
            target = publish_paths.resolve(published_base, path)
        except InvalidPublishPath as e:
            return Response(body=json.dumps({"error": e.message}).encode("utf-8"), status=400, content_type="application/json")
        path, dest_file_path = target.rel, target.abs
        if os.path.isdir(dest_file_path):
            return Response(body=json.dumps({"error": "Path is a folder, not a file"}).encode("utf-8"), status=400, content_type="application/json")
        field_error = _publish_upload_fields_error(request.repository, path, obs_hash, permalink, description, image, aliases)
        if field_error:
            return Response(body=json.dumps({"error": field_error}).encode("utf-8"), status=400, content_type="application/json")

        if os.path.isfile(published_base):
            # An older version let an upload of "." create a regular file where the vault's folder
            # belongs, which would fail every upload here. Moved aside (not deleted), the vault
            # publishes again.
            with _STRAY_FOLDER_LOCK:
                if os.path.isfile(published_base):  # not moved by a concurrent upload meanwhile
                    aside = f"{published_base}.not-a-folder-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
                    try:
                        mode = os.lstat(published_base).st_mode
                        if not (S_ISREG(mode) or S_ISLNK(mode)):  # a link to a file counts: it isn't a folder either
                            raise FileNotFoundError  # a folder by now: another process was first
                        os.replace(published_base, aside)
                        logger.warning(f"publish_upload: {published_base!r} was a regular file, not the vault's folder; moved to {aside!r}")
                    except OSError:
                        if os.path.isfile(published_base):
                            raise  # still there and couldn't be moved: a real failure
                        # else another server process moved it first (the lock is per process, so
                        # the lstat above narrows that race, it can't close it)
        # One upload of a path at a time, from staging to placing the file. Its own lock namespace
        # ("publish/<vault>": a plain vault id has no "/"), so it excludes only other publish uploads,
        # not the sync service's work on a synced file of the same path or a purge of the vault.
        temp_dir = os.path.join(data_dir, "publish_uploads")
        body_data = request.body  # read before the lock: a slow client must not hold the path
        with path_locks.path_lock(request.context.owner, f"publish/{vault_id}", path):
            staged, made_dirs, committed, previous = None, [], False, None
            try:
                staged, made_dirs = _stage_published_file(dest_file_path, body_data, temp_dir)
                # Other spellings of this file that an older upload stored ("./b.md"): looked up now (a
                # vault with none is remembered, so this costs one query per vault), removed once the
                # new row is committed -- a failed upload leaves them as they were. Looked up before the
                # permalink check, so another spelling of this very file isn't reported as a collision.
                others = _other_publish_spellings(request, published_base, request.context.owner, vault_id, path)

                if permalink:
                    existing = request.repository.get_published_file_by_permalink(request.context.owner, vault_id, permalink)
                    if existing and existing["path"] != path and existing["path"] not in others:
                        logger.warning(
                            f"permalink collision: {permalink!r} now points to {path!r} "
                            f"(was {existing['path']!r}) in vault={vault_id!r}"
                        )

                # Row and aliases in one transaction, then the file: a failed insert leaves the old file
                # and row alone; the file is never published without its row. The previous row is kept
                # for the rare failure of the final rename.
                previous = request.repository.get_published_file(request.context.owner, vault_id, path)
                taken_over = []  # (alias, the other file it belonged to): the alias key is per vault
                for alias in aliases:
                    holder = request.repository.get_published_file_by_alias(request.context.owner, vault_id, alias.lower())
                    if holder and holder != path:
                        taken_over.append((alias.lower(), holder))
                request.repository.add_published_file(
                    request.context.owner, vault_id, path, obs_hash,
                    permalink=permalink, description=description, image=image, aliases=aliases,
                )
                committed = True
                _place_published_file(staged, dest_file_path)
            except BaseException as e:
                if staged:
                    try:
                        os.remove(staged)
                    except OSError:
                        pass
                _remove_folders(made_dirs)
                if committed:  # the file couldn't be placed: the row goes back to what it was
                    try:
                        if previous is None:
                            request.repository.remove_published_file(request.context.owner, vault_id, path)
                            request.repository.set_published_file_aliases(request.context.owner, vault_id, path, [])
                        else:
                            request.repository.add_published_file(
                                request.context.owner, vault_id, path, previous["hash"],
                                permalink=previous["permalink"], updated_at_ms=previous["updated_at_ms"],
                                description=previous["description"], image=previous["image"],
                                aliases=[a for a in previous["aliases"] if _alias_holder(request, vault_id, a) in (None, path)])
                        for alias, holder in taken_over:
                            kept = request.repository.get_published_file(request.context.owner, vault_id, holder)
                            if kept is not None and alias not in kept["aliases"] and _alias_holder(request, vault_id, alias) is None:
                                request.repository.set_published_file_aliases(
                                    request.context.owner, vault_id, holder, kept["aliases"] + [alias])
                    except Exception as undo_error:
                        logger.error(f"publish_upload: couldn't undo the row of {path!r} in vault={vault_id!r}: {undo_error}")
                if isinstance(e, OSError) and e.errno in (errno.ENOTDIR, errno.EEXIST, errno.EISDIR, errno.ENAMETOOLONG, errno.ELOOP):
                    logger.warning(f"publish_upload: {path!r} in vault={vault_id!r} refused by the file system: {e}")
                    # A file already sits where a folder of this path would go (`a.md/b.md`), or a name
                    # is too long for the disk.
                    return Response(body=json.dumps({"error": "Invalid path"}).encode("utf-8"), status=400, content_type="application/json")
                raise
            # Inside the path lock: another upload of this path can't refresh the cache from other bytes.
            try:
                _update_metadata_cache_entry(data_dir, username, vault_id, path, dest_file_path)
            except Exception as e:  # the file is published and its row stored: this only refreshes a derived cache
                logger.error(f"Failed to update the metadata cache for {path!r} in vault={vault_id!r}: {e}")
        logger.info(f"Published file saved: vault={vault_id!r}, path={path!r}, hash={obs_hash!r}")

        # The legacy spellings go last: the file never lags behind its committed row because of this
        # step, and a failure here (they are only stale rows) is logged, not an error for the upload.
        for other in others:
            try:
                request.repository.remove_published_file(request.context.owner, vault_id, other)
                request.repository.set_published_file_aliases(request.context.owner, vault_id, other, [])
                _remove_metadata_cache_entry(data_dir, username, vault_id, other)
            except Exception as e:
                logger.error(f"publish_upload: couldn't clear the old spelling {other!r} in vault={vault_id!r}: {e}")

        _warm_plugin_resolve_cache(request, username, vault_id, dest_file_path, data_dir)

        return {"ok": True}
    except Exception as e:
        logger.error(f"HTTP publish_upload failed: {e}")
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

def _warm_plugin_resolve_cache(request, owner: str, vault_id: str, file_path: str, data_dir: str) -> None:
    """Eagerly resolves this note's enabled plugins right after upload and persists the result
    to the disk cache (see publish_view/plugin_resolve_disk_cache.py), so a freshly-published
    note's first real visitor doesn't have to wait on -- or risk a slow/down -- external
    dependency a plugin calls out to (e.g. pumice-plugin-immich fetching a photo from Immich).
    Purely a latency optimization: the same cache already gets populated lazily at view time on
    a miss, so anything going wrong here (plugin down, disk error, whatever) must never fail the
    upload itself -- worst case, the first view just resolves it live instead, same as if this
    warming step didn't run at all.
    """
    try:
        if os.path.splitext(file_path)[1].lower() in _PUBLISH_MEDIA_MIME_TYPES:
            return

        enabled_plugin_ids = [p["plugin_id"] for p in request.repository.list_enabled_plugins(owner, vault_id)]
        if not enabled_plugin_ids:
            return

        with open(file_path, "r", encoding="utf-8") as f:
            md_content = f.read()
        url_prefix, _, _ = _resolve_publish_url_prefix(request.repository, owner, vault_id)
        path_to_permalink = _build_path_to_permalink(request.repository.get_published_files(owner, vault_id))
        processed_md = parse_wikilinks(strip_frontmatter(md_content), url_prefix, path_to_permalink)
        plugin_configs = _load_decrypted_plugin_configs(request, owner, vault_id, enabled_plugin_ids)
        cache_get, cache_set = make_disk_cache(data_dir)
        run_enabled_plugins(
            processed_md, enabled_plugin_ids, owner_username=owner, vault_id=vault_id, plugin_configs=plugin_configs,
            cache_get=cache_get, cache_set=cache_set,
        )
    except Exception as e:
        logger.error(f"Failed to eagerly warm plugin resolve cache for vault {vault_id!r}: {e}")

@view_config(route_name='publish_remove', renderer='json', permission='publish-access')
def publish_remove_view(request):
    try:
        # Obsidian Publish format: JSON body {path, id, token}
        body = _publish_json_object(request)
        if body is None:
            return Response(body=json.dumps({"error": "Invalid JSON body"}).encode("utf-8"), status=400, content_type="application/json")
        path = body.get("path")
        vault_id = request.context.vault_id
        if not vault_id:  # defence in depth, as in the upload: VaultContext already grants nothing for it
            return Response(body=json.dumps({"error": "Missing vault id"}).encode("utf-8"), status=400, content_type="application/json")
        if not path:
            return Response(body=json.dumps({"error": "Missing path in body"}).encode("utf-8"), status=400, content_type="application/json")

        data_dir = request.registry.settings.get("data_dir")
        username = request.context.owner
        try:
            published_base = publish_paths.vault_base(data_dir, request.repository, username, vault_id)
        except InvalidPublishPath as e:
            return Response(body=json.dumps({"error": e.message}).encode("utf-8"), status=400, content_type="application/json")
        # A name like `.upload-x` is refused for a new upload, but an older published row of that name
        # can still be removed (staging_names=False).
        target, path_error = None, None
        try:
            target = publish_paths.resolve(published_base, path, staging_names=False)
        except InvalidPublishPath as e:
            if e.reason == publish_paths.TEXT:
                return Response(body=json.dumps({"error": e.message}).encode("utf-8"), status=400, content_type="application/json")
            path_error = e.message  # outside the vault, or the vault's own folder: no file can be named
        dest_file_path = target.abs if target else None

        # The string whose rows are cleared: the canonical path, or the sent one when it names no file.
        reason = unstorable_reason(request.repository, path if path_error else target.rel)
        if reason:  # e.g. "b.md " on CUBRID, where it would clear the row of "b.md"
            return Response(body=json.dumps({"error": f"Path {reason}"}).encode("utf-8"), status=400, content_type="application/json")
        if path_error:
            # No file is touched. The rows, aliases and cache entry stored under this exact string
            # (this vault's own; an older upload may have left one) are still cleared below.
            logger.warning(f"publish_remove: {path!r} is not a path under vault {vault_id!r} ({path_error}); no file touched")
        elif os.path.isdir(dest_file_path):
            # A folder isn't a published file; a stale row stored under this very string
            # (the path was a file once) is still cleared below.
            path_error = "Path is a folder"
            logger.warning(f"publish_remove: {path!r} is a folder in vault {vault_id!r}; no file touched")

        # Removal and upload of one path take the same lock: neither can interleave with the other's
        # file, rows and cache. (The sent spelling and the canonical one, in ONE call.)
        lock_paths = [path] + ([target.rel] if target and target.rel != path else [])
        with path_locks.path_lock(request.context.owner, f"publish/{vault_id}", *lock_paths):
            if not path_error and os.path.exists(dest_file_path):
                try:
                    os.remove(dest_file_path)
                except FileNotFoundError:
                    pass  # a concurrent removal (a retried request) was first: the rows below still get cleared
                try:
                    parent = os.path.dirname(dest_file_path)
                    while parent != published_base:
                        if not os.listdir(parent):
                            os.rmdir(parent)
                            parent = os.path.dirname(parent)
                        else:
                            break
                except Exception:
                    pass

            # The sent spelling, the normalized one an upload stores, and any other spelling of the same
            # file an older upload stored ("./b.md" and "a/../b.md" for "b.md").
            spellings = [path]
            if target is not None and target.rel != path and not unstorable_reason(request.repository, target.rel):
                spellings.append(target.rel)  # also for a folder: a row of the file it replaced ("sub/" clears "sub")
            if not path_error:
                for stored in [target.rel] + _other_publish_spellings(request, published_base, request.context.owner, vault_id, target.rel):
                    if stored not in spellings:
                        spellings.append(stored)
            for spelling in spellings:
                request.repository.remove_published_file(request.context.owner, vault_id, spelling)
                # A removed file's old-URL redirects must go with it -- otherwise they'd point at
                # content that no longer exists (see 22_aliases_리다이렉트_및_파비콘_자동감지.md).
                request.repository.set_published_file_aliases(request.context.owner, vault_id, spelling, [])
                try:
                    _remove_metadata_cache_entry(data_dir, username, vault_id, spelling)
                except Exception as e:  # a derived cache: the file and rows are gone, finish the removal
                    logger.error(f"publish_remove: couldn't update the metadata cache for {spelling!r} in vault={vault_id!r}: {e}")
        if not path_error:
            logger.info(f"Published file removed: vault={vault_id!r}, path={path!r}")

        return {"ok": True}
    except Exception as e:
        logger.error(f"HTTP publish_remove failed: {e}")
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_download', permission='publish-access')
def publish_download_view(request):
    try:
        body = _publish_json_object(request)
        if body is None:
            return Response("Invalid JSON body", status=400)
        vault_id = request.context.vault_id
        file_path = body.get("path")
        if not vault_id or not file_path:  # (an empty vault id: defence in depth, see the upload)
            return Response("Missing id or path", status=400)

        data_dir = request.registry.settings.get("data_dir")
        username = request.context.owner
        try:
            published_base = publish_paths.vault_base(data_dir, request.repository, username, vault_id)
            target = publish_paths.resolve(published_base, file_path, staging_names=False)  # row-gated below
        except InvalidPublishPath as e:
            if e.reason in (publish_paths.TEXT, publish_paths.IDS):
                return Response("Invalid path", status=400)
            return Response("Forbidden", status=403)

        # Only a file with a row is published: a file on the disk without one (a leftover of an old
        # failure) is not served, however its path is spelled.
        if not _is_published(request, published_base, username, vault_id, target.rel) or not os.path.isfile(target.abs):
            return Response("Not found", status=404)

        with open(target.abs, "rb") as f:
            data = f.read()

        return Response(body=data, content_type="application/octet-stream")
    except Exception as e:
        logger.error(f"HTTP publish_download failed: {e}")
        return Response("Internal server error", status=500)

_PUBLISH_MEDIA_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".pdf": "application/pdf",
    ".mp4": "video/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
}

def _published_file_hrefs(url_prefix: str, files: list) -> dict:
    return {f: f'{url_prefix}{quote(f, safe="/")}' for f in files}

def _load_decrypted_plugin_configs(request, owner: str, vault_id: str, enabled_plugin_ids: list) -> dict:
    """{plugin_id: {entry_id: decrypted_config_dict}} for every plugin in enabled_plugin_ids --
    the shape run_enabled_plugins()'s plugin_configs expects. Shared between publish_view (live
    render) and publish_upload_view (eager cache warm on upload) so there's one place that knows
    how a plugin's stored config gets decrypted."""
    plugin_configs = {}
    for plugin_id in enabled_plugin_ids:
        entries = {}
        for entry_id, row in request.repository.get_plugin_config_entries(owner, vault_id, plugin_id).items():
            try:
                entries[entry_id] = decrypt_json(row["config_blob_b64"])
            except PluginConfigEncryptionError as e:
                logger.error(f"Failed to decrypt config entry '{entry_id}' for plugin '{plugin_id}' on vault '{vault_id}': {e}")
        plugin_configs[plugin_id] = entries
    return plugin_configs

def _resolve_publish_url_prefix(repository, owner_username: str, vault_id: str):
    """(url_prefix, is_custom_domain, domain) -- matches real Obsidian's own `isCustomDomain()`
    exactly (confirmed via obsidian.asar: `!!this.customurl`, which only checks whether the site
    *has* a custom domain configured, not which URL the current request came in on). So a vault
    with a custom domain gets its custom-domain url_prefix and is_custom_domain=True regardless
    of whether this particular request arrived via the old /publish/{user}/{vault}/ path or the
    custom domain itself -- see 26_커스텀_도메인_지원.md."""
    domain = repository.get_custom_domain(owner_username, vault_id)
    if domain:
        return f"https://{domain['hostname']}/", True, domain
    return f"/publish/{quote(owner_username, safe='')}/{quote(vault_id, safe='')}/", False, None

_SEARCH_RESULT_LIMIT = 20
_SEARCH_SNIPPET_CONTEXT_CHARS = 40


def _extract_snippet(text: str, query: str, context_chars: int = _SEARCH_SNIPPET_CONTEXT_CHARS) -> str:
    """Ports publish_render.js's own (now-removed) client-side extractSnippet -- moved server-side
    once search itself moved server-side (see 38_실제_아키텍처_전환_검색_그래프_실제화.md, pumice
    repo). Same behavior, just in Python: a window of `context_chars` on each side of the first
    match, with an ellipsis where the window doesn't reach the start/end of the text."""
    lower_text = text.lower()
    idx = lower_text.find(query.lower())
    if idx == -1:
        return text[: context_chars * 2]
    start = max(0, idx - context_chars)
    end = min(len(text), idx + len(query) + context_chars)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _search_note_bodies(cache: dict, query: str, limit: int = _SEARCH_RESULT_LIMIT) -> list:
    """Full-text search over a vault's already-cached `searchText` (metadata_cache.py's
    _plain_text_for_search, computed once at upload time) -- moved server-side after reading real
    Obsidian's own app.js (client-only reversing, same methodology as this project's obsidian.asar
    reversing) confirmed it does the same split: instant client-side title/filename matching (see
    publish_render.js's buildSearchIndex/searchNotes) plus a debounced `POST {host}/search` call
    for actual body-text matches -- real Obsidian's own client never receives full note bodies at
    all; pumice previously baked `searchText` into every `_cache.json` entry for client-side
    matching, which this endpoint now replaces (see the `_cache.json` handler below, which no
    longer includes `searchText`). Case-insensitive substring match, ranked by how many times the
    query occurs (most first, ties broken by path for determinism), capped at `limit`."""
    trimmed = query.strip()
    if not trimmed:
        return []
    lower_query = trimmed.lower()
    scored = []
    for entry_path, entry in cache.items():
        if not entry or not entry_path.lower().endswith(".md"):
            continue
        text = entry.get("searchText") or ""
        count = text.lower().count(lower_query)
        if count == 0:
            continue
        scored.append((count, entry_path, text))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [
        {"path": entry_path, "snippet": _extract_snippet(text, trimmed)}
        for _, entry_path, text in scored[:limit]
    ]


def _render_publish_page(request, username: str, vault_id: str, path: str, via_custom_domain_route: bool):
    if publish_paths.text_error(path, disk_limits=False, staging_names=False) or not _plain_folder_ids(request, username, vault_id):
        # e.g. "%00" in the path, or ".." as the owner or vault in the URL: no lookup can take it,
        # and the folders below are built from these.
        return Response("Page not found", status=404)
    lang = detect_lang(request)
    url_prefix, is_custom_domain, domain = _resolve_publish_url_prefix(request.repository, username, vault_id)

    # "Redirect to your custom domain" (see Custom domains.md) -- only fires when visiting the
    # *old* URL while the vault has both a custom domain and the redirect toggle configured.
    # Unlike permalink/alias redirects (client-side history.replaceState, see
    # 19_permalink_지원.md/22_aliases_리다이렉트_및_파비콘_자동감지.md), this is a genuine
    # cross-origin move -- there's no way to fake that with same-origin JS -- so a real HTTP 301
    # is the only option (and the semantically correct one: the user configuring this is
    # explicitly saying "I've permanently moved").
    if is_custom_domain and not via_custom_domain_route and domain["redirect_to_custom_domain"]:
        target = f"{url_prefix}{quote(path, safe='/')}"
        if request.query_string:
            target += f"?{request.query_string}"
        return HTTPMovedPermanently(location=target)

    data_dir = request.registry.settings.get("data_dir")
    published_base = publish_paths.vault_base(data_dir, request.repository, username, vault_id)

    # Real Obsidian Publish's client-side renderer (see 27_실제_퍼블리시_사이트_아키텍처_조사.md/
    # 28_실제_아키텍처_전환_Phase1_노트본문.md, pumice repo) fetches a whole-vault metadata cache
    # and each note's raw markdown separately, then renders client-side -- these three reserved
    # sub-paths (_cache.json/_raw/_search) mirror that (adapted to this server's username/
    # vault_id URL scheme instead of real Obsidian's opaque site uid). Handled here, before the
    # normal path-lookup/permalink/alias logic below, so a real published file can never collide
    # with them -- an actual vault file literally named "_cache.json"/"_search" (or under a
    # "_raw/" folder) is assumed not to occur in practice; if it ever does, the reserved path
    # wins.
    # What is published is what has a row. `_raw/` asks for its one row; the other branches below
    # share the vault's rows, in their canonical spelling (see _canonical_rows).
    if path.startswith("_raw/"):
        try:
            raw = publish_paths.resolve(published_base, path[len("_raw/"):], disk_limits=False, staging_names=False)
        except InvalidPublishPath:
            return Response("Not found", status=404)
        if not _is_published(request, published_base, username, vault_id, raw.rel) or not os.path.isfile(raw.abs):
            return Response("Not found", status=404)
        with open(raw.abs, "rb") as f:
            raw_bytes = f.read()
        return Response(body=raw_bytes, content_type="text/markdown; charset=utf-8")

    published_files = _canonical_rows(published_base, request.repository.get_published_files(username, vault_id))
    published_paths = {f["path"] for f in published_files}

    if path == "_cache.json":
        cache = load_publish_meta(data_dir, username, vault_id, "metadata_cache.json", {})
        cache = {key: entry for key, entry in _canonical_keys(published_base, cache).items() if key in published_paths}
        # Permalinks live in the DB (get_published_files), not the markdown-derived cache file,
        # so they're merged in here rather than baked into metadata_cache.json -- a permalink can
        # change independently of a note's content, and this way there's nothing to go stale.
        # The client renderer needs this to turn a `[[wikilink]]` target into the same pretty URL
        # parse_wikilinks already produces server-side (see 19_permalink_지원.md).
        permalink_by_path = {f["path"]: f["permalink"] for f in published_files if f.get("permalink")}
        enriched = {}
        for file_path_key, entry in cache.items():
            if entry is None:
                enriched[file_path_key] = None
                continue
            enriched_entry = dict(entry)
            # Real Obsidian's own client never receives full note bodies (confirmed via app.js)
            # -- searchText only exists so this server's own _search handler (below) can do
            # full-text matching; the client's job is now just the instant title/filename
            # prefilter.
            enriched_entry.pop("searchText", None)
            permalink = permalink_by_path.get(file_path_key)
            if permalink:
                enriched_entry["permalink"] = permalink
            enriched[file_path_key] = enriched_entry
        return Response(body=json.dumps(enriched, ensure_ascii=False).encode("utf-8"), content_type="application/json")

    # Full-text search (see 38_실제_아키텍처_전환_검색_그래프_실제화.md, pumice repo) -- a third
    # reserved sub-path alongside _cache.json/_raw/ above. Real Obsidian Publish's own client
    # calls `POST {host}/search` with `{id, query}`; this server's route scheme is already
    # per-vault (`/publish/{username}/{vault_id}/...`), so `{query}` alone is enough. The three
    # publish routes (publish_view/custom_domain_view/publish_serve_proxy) don't restrict
    # request_method, so POST already reaches this same view -- no new route needed.
    if path == "_search":
        if request.method != "POST":
            return Response(body=json.dumps({"error": "POST required"}).encode("utf-8"), status=405, content_type="application/json")
        try:
            query = (request.json_body or {}).get("query", "")
        except Exception:
            query = ""
        cache = load_publish_meta(data_dir, username, vault_id, _METADATA_CACHE_FILENAME, {})
        results = _search_note_bodies({key: entry for key, entry in _canonical_keys(published_base, cache).items() if key in published_paths}, query)
        return Response(body=json.dumps({"results": results}, ensure_ascii=False).encode("utf-8"), content_type="application/json")

    # `published_files` (above) is shared by both branches below -- used for permalink/description/image
    # lookups on a note page, and for favicon/static-asset detection (both site-wide concerns)
    # on both.
    favicon_links = _build_favicon_links(published_files, url_prefix)
    publish_css_href = _find_root_asset_href(published_files, "publish.css", url_prefix)
    publish_js_href = _find_root_asset_href(published_files, "publish.js", url_prefix) if is_custom_domain else None

    # First batch of the "Change site options" dialog (see
    # 25_사이트_옵션_1차_구현.md, pumice repo) -- shared by both branches below since siteName/
    # logo/noindex are header/meta concerns that apply to every page, not just note pages.
    options = _load_site_options(data_dir, username, vault_id)
    site_name = options["siteName"] or vault_id
    logo_href = _resolve_og_image_url(options["logo"], request, url_prefix)
    common_option_fields = {
        "site_name": site_name, "logo_href": logo_href, "noindex": options["noindex"],
        "hide_title": options["hideTitle"], "readable_line_length": options["readableLineLength"],
        # Real Obsidian only activates Google Analytics on a custom domain too (confirmed via
        # obsidian.asar: the gtag setup is gated behind the same isCustomDomain() check as
        # publish.js) -- see 26_커스텀_도메인_지원.md.
        "google_analytics": options["googleAnalytics"] if is_custom_domain else None,
        "url_prefix": url_prefix, "username": username, "vault_id": vault_id,
        "show_search": options["showSearch"],
        "show_navigation": options["showNavigation"],
        "navigation_tree": _build_navigation_tree(
            published_files, options["navigationOrdering"], options["navigationHiddenItems"], url_prefix,
        ),
        "theme_attr": _resolve_theme_attr(options["defaultTheme"]),
        "show_theme_toggle": options["showThemeToggle"],
    }

    # Root: show the list of published files, UNLESS an indexFile is configured and actually
    # published, in which case it's served here instead (matches real Obsidian's `indexFile`
    # site option) -- falls through to the normal note-rendering code below rather than
    # returning, so it gets the exact same permalink/alias/plugin handling as any other note.
    if not path:
        index_file = options["indexFile"]
        if isinstance(index_file, str) and index_file:
            index_file = _canonical_publish_path(published_base, index_file) or index_file
        has_index_file = index_file and any(f["path"] == index_file for f in published_files)
        if has_index_file:
            path = index_file
        else:
            files = sorted(rel for rel in published_paths if _file_of_row(published_base, rel, check_links=False))
            # The file-listing page never runs plugins (it has no note content of its own), so
            # search (see 28_실제_아키텍처_전환_Phase1_노트본문.md's Phase 3) can always load its
            # preload script here regardless of whether this vault has plugins enabled -- unlike
            # the note-rendering branch below, where client_rendered is conditional on that.
            return {
                "lang": lang, "t": lambda key, **params: t(key, lang, **params),
                "title": "",
                "files": files, "file_hrefs": _published_file_hrefs(url_prefix, files),
                "content": None, "description": None, "image": None, "favicons": favicon_links,
                "publish_css_href": publish_css_href, "publish_js_href": publish_js_href,
                "client_rendered": False, "path": None,
                "preload_json": json.dumps({"url_prefix": url_prefix, "path": None}, ensure_ascii=False),
                **common_option_fields,
            }

    # permalink routing takes priority over the literal path lookup below, matching real
    # Obsidian's Site router (see 19_permalink_지원.md, pumice repo) -- a miss just falls
    # through to the unchanged literal-path handling, so the original path URL stays valid
    # even for a file that also has a permalink set.
    resolved = request.repository.get_published_file_by_permalink(username, vault_id, path)
    if resolved:
        path = resolved["path"]

    try:
        target = publish_paths.resolve(published_base, path, disk_limits=False, staging_names=False)
    except InvalidPublishPath:
        return Response("Forbidden", status=403)
    path, file_path = target.rel, target.abs

    if path not in published_paths or not os.path.isfile(file_path):
        resolved_via_ext_fallback = False
        if not os.path.splitext(file_path)[1] and path + ".md" in published_paths:
            md_file = _file_of_row(published_base, path + ".md")
            if md_file:
                path, file_path = path + ".md", md_file
                resolved_via_ext_fallback = True

        if not resolved_via_ext_fallback:
            # Last-resort fallback: an old/removed note's URL, redirected via `aliases` (see
            # 22_aliases_리다이렉트_및_파비콘_자동감지.md) -- matches real Obsidian's own routing
            # precedence: permalink -> literal path (+.md) -> aliases -> 404.
            alias_target = request.repository.get_published_file_by_alias(username, vault_id, path)
            try:
                alias = publish_paths.resolve(published_base, alias_target, disk_limits=False, staging_names=False) if alias_target else None
            except InvalidPublishPath:
                alias = None
            if alias and alias.rel in published_paths and os.path.isfile(alias.abs):
                path, file_path = alias.rel, alias.abs
            else:
                return Response("Page not found", status=404)

    _, ext = os.path.splitext(file_path)
    ext = ext.lower()

    if ext in _PUBLISH_MEDIA_MIME_TYPES:
        content_type = _PUBLISH_MEDIA_MIME_TYPES.get(ext, "application/octet-stream")
        with open(file_path, "rb") as f:
            return Response(body=f.read(), content_type=content_type)

    try:
        with open(file_path, "r", encoding="utf-8") as f:
            md_content = f.read()
    except Exception as e:
        logger.error(f"Failed to read published file {path!r} of vault {vault_id!r}: {e}")
        return Response("Failed to read file", status=500)

    path_to_permalink = _build_path_to_permalink(published_files)
    processed_md = parse_wikilinks(strip_frontmatter(md_content), url_prefix, path_to_permalink)
    own = next((f for f in published_files if f["path"] == path), {})

    enabled_plugin_ids = [p["plugin_id"] for p in request.repository.list_enabled_plugins(username, vault_id)]
    if enabled_plugin_ids:
        plugin_configs = _load_decrypted_plugin_configs(request, username, vault_id, enabled_plugin_ids)
        cache_get, cache_set = make_disk_cache(data_dir)
        processed_md = run_enabled_plugins(
            processed_md, enabled_plugin_ids, owner_username=username, vault_id=vault_id, plugin_configs=plugin_configs,
            cache_get=cache_get, cache_set=cache_set,
        )

    import markdown
    md_extensions = ['extra', 'codehilite', 'toc']
    if options["strictLineBreaks"]:
        md_extensions.append('nl2br')
    html_content = markdown.markdown(processed_md, extensions=md_extensions)

    title = os.path.basename(path)
    if title.endswith(".md"):
        title = title[:-3]

    description = own.get("description") or _auto_generate_description(html_content)
    image = _resolve_og_image_url(own.get("image"), request, url_prefix)

    # 28_실제_아키텍처_전환_Phase1_노트본문.md: notes render client-side (raw markdown + the
    # metadata cache built above, fetched by static/publish_render.js) to match real Obsidian
    # Publish's actual architecture -- EXCEPT when this vault has enabled plugins. Plugins
    # transform `processed_md` (already wikilink-resolved by parse_wikilinks) before it reaches
    # Python-Markdown; moving wikilink resolution client-side would hand plugins a different
    # input shape than they're written to expect, so plugin-enabled vaults keep the old
    # fully-server-rendered path unchanged for now (see Phase 1's explicitly-out-of-scope list).
    # `html_content`/`description` are computed unconditionally either way -- description/
    # og:description must stay server-rendered regardless, since crawlers read <meta> tags
    # without executing JS.
    client_rendered = not enabled_plugin_ids
    preload_json = json.dumps({
        "url_prefix": url_prefix, "path": path, "sliding_window_mode": options["slidingWindowMode"],
    }, ensure_ascii=False) if client_rendered else None

    return {
        "lang": lang, "t": lambda key, **params: t(key, lang, **params),
        "title": title,
        "files": None, "file_hrefs": {}, "content": html_content,
        "description": description, "image": image, "favicons": favicon_links,
        "publish_css_href": publish_css_href, "publish_js_href": publish_js_href,
        "client_rendered": client_rendered, "path": path, "preload_json": preload_json,
        **common_option_fields,
    }

@view_config(route_name='publish_view', permission=NO_PERMISSION_REQUIRED, renderer='templates/publish_page.jinja2')
def publish_view(request):
    username = request.matchdict.get("username")
    vault_id = request.matchdict.get("vault_id")
    path = request.matchdict.get("path", "")
    return _render_publish_page(request, username, vault_id, path, via_custom_domain_route=False)

def _parse_custom_domain_url_param(value: str) -> tuple:
    """Splits a `?url=`/`x-obsidian-custom-domain` value (real Obsidian's own reverse-proxy
    mechanism for hosts that can't forward the original Host header -- confirmed via the
    official docs, obsidianmd/obsidian-help's "Custom domains.md", "Set up using a proxy"
    section) into (hostname, path). Only the hostname portion is used for the vault lookup here
    -- see get_vault_by_custom_domain's own docstring in repository.py for why pumice-server
    only ever stores/matches a bare hostname, never a custom-domain-as-subpath-of-an-existing-
    site (`mysite.com/my-notes`, also documented but out of scope -- see
    35_실제_아키텍처_전환_리버스_프록시_커스텀_도메인.md)."""
    value = (value or "").strip()
    hostname, _, path = value.partition("/")
    return hostname.strip().lower(), path

def _resolve_custom_domain_hostname(request) -> str:
    """The hostname to look up for this request's custom domain -- the `x-obsidian-custom-
    domain` header (real Obsidian's proxy fallback for services that can't pass a query string,
    see _parse_custom_domain_url_param) takes priority when present, since a request carrying it
    is explicitly telling us the true Host was rewritten and can't be trusted; otherwise falls
    back to the actual request Host (request.domain), the normal non-proxied case."""
    header_value = request.headers.get("x-obsidian-custom-domain")
    if header_value:
        hostname, _ = _parse_custom_domain_url_param(header_value)
        return hostname
    return request.domain

def custom_domain_route_predicate(info, request):
    """Route predicate for custom_domain_view -- registered as the very first route (see
    create_pyramid_app below) so it gets first refusal on every request. Returning False falls
    through to the next-registered route as normal (Pyramid's standard predicate behavior), so
    no explicit "is this actually a custom domain" guard is needed anywhere else. A plain
    (info, request) function rather than a predicate-factory class so it's directly unit
    testable with a minimal fake request (see tests/test_custom_domain_predicate.py) -- see
    26_커스텀_도메인_지원.md."""
    return request.repository.get_vault_by_custom_domain(_resolve_custom_domain_hostname(request)) is not None

@view_config(route_name='custom_domain_view', permission=NO_PERMISSION_REQUIRED, renderer='templates/publish_page.jinja2')
def custom_domain_view(request):
    mapping = request.repository.get_vault_by_custom_domain(_resolve_custom_domain_hostname(request))
    if not mapping:
        return HTTPNotFound()  # predicate already guarantees this; re-checked for a race (the domain got released between predicate and view)
    path = request.matchdict.get("path", "")
    return _render_publish_page(request, mapping["owner_username"], mapping["vault_id"], path, via_custom_domain_route=True)

@view_config(route_name='publish_serve_proxy', permission=NO_PERMISSION_REQUIRED, renderer='templates/publish_page.jinja2')
def publish_serve_proxy_view(request):
    """`GET /serve?url=<hostname>[/<path>]` -- the other half of real Obsidian's documented
    reverse-proxy setup (35_실제_아키텍처_전환_리버스_프록시_커스텀_도메인.md), for proxies that
    rewrite both the Host header AND the request path (nginx/Apache/Netlify/Vercel examples in
    the official docs all `proxy_pass`/rewrite to this exact `/serve?url=...` shape) -- unlike
    custom_domain_view, the note path comes from the `url` param's own contents, not from
    Pyramid's own path matching, since the visited path never reaches this route as a real path
    segment."""
    hostname, path = _parse_custom_domain_url_param(request.params.get("url", ""))
    mapping = request.repository.get_vault_by_custom_domain(hostname)
    if not mapping:
        return HTTPNotFound()
    return _render_publish_page(request, mapping["owner_username"], mapping["vault_id"], path, via_custom_domain_route=True)


@view_config(route_name='publish_slugs', renderer='json', permission='authenticated')
def publish_slugs_view(request):
    try:
        body = _publish_json_object(request)
        ids = body.get("ids", []) if body is not None else None
        if not isinstance(ids, list) or len(ids) > MAX_SLUG_LOOKUP_IDS:
            return Response(body=json.dumps({"error": "Invalid ids"}).encode("utf-8"), status=400, content_type="application/json")
        owner = request.identity["username"]
        data_dir = request.registry.settings.get("data_dir")
        result = {}
        for vault_id in ids:
            # One plain folder name each: an id like "../bob/v" would read another owner's site.json.
            # Any other entry (not text, "a/b", "") is answered as itself, with no lookup, and the
            # rest of the list is still served.
            if not is_plain_vault_id(vault_id):
                if isinstance(vault_id, str):
                    result[vault_id] = vault_id
                continue
            site = load_publish_meta(data_dir, owner, vault_id, "site.json", {})
            result[vault_id] = site.get("slug", vault_id)
        return result
    except Exception as e:
        logger.error(f"HTTP publish_slugs failed: {e}")
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_site', renderer='json', permission=NO_PERMISSION_REQUIRED)
def publish_site_view(request):
    try:
        body = _publish_json_object(request) or {}
        slug = body.get("slug") or request.params.get("slug")
        if not slug:
            return Response(body=json.dumps({"error": "Missing slug"}).encode("utf-8"), status=400, content_type="application/json")

        data_dir = request.registry.settings.get("data_dir")
        meta_root = os.path.join(data_dir, "publish_meta")
        # A public lookup by slug, with no owner known in advance -- has to walk both levels of
        # publish_meta/{owner}/{vault_id}/.
        if os.path.isdir(meta_root):
            for owner in os.listdir(meta_root):
                owner_meta_dir = os.path.join(meta_root, owner)
                if not os.path.isdir(owner_meta_dir):
                    continue
                for vault_id in os.listdir(owner_meta_dir):
                    vault_meta_dir = os.path.join(owner_meta_dir, vault_id)
                    if not os.path.isdir(vault_meta_dir):
                        continue
                    site = load_publish_meta(data_dir, owner, vault_id, "site.json", {})
                    if site.get("slug") == slug:
                        return {"id": vault_id, "slug": slug, "host": site.get("host", "")}

        return Response(body=json.dumps({"error": "Not found"}).encode("utf-8"), status=404, content_type="application/json")
    except Exception as e:
        logger.error(f"HTTP publish_site failed: {e}")
        return Response(body=json.dumps({"error": "Internal server error"}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_customurl', renderer='json', permission='vault-access')
def publish_customurl_view(request):
    # real Obsidian's apiCustomUrl(url, redirect) posts {token, id, host, url, redirect} to this
    # same endpoint for both fetching (called with no args) and saving (see 26_커스텀_도메인_
    # 지원.md) -- "host" is the caller's own pumice-server instance host:port (same convention
    # as /api/slug's "host" field), received but never stored/used here, just like /api/slug.
    try:
        vault_id = request.context.vault_id
        owner = request.context.owner
        url = request.json_body.get("url")
        if url is not None:
            try:
                request.repository.set_custom_domain(owner, vault_id, url, bool(request.json_body.get("redirect", False)))
            except CustomDomainAlreadyClaimedError:
                return Response(
                    body=json.dumps({"error": "This domain is already in use by a different site."}).encode("utf-8"),
                    status=409, content_type="application/json")
        domain = request.repository.get_custom_domain(owner, vault_id)
        return {
            "url": domain["hostname"] if domain else "",
            "redirect": domain["redirect_to_custom_domain"] if domain else False,
        }
    except Exception as e:
        logger.error(f"HTTP publish_customurl failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

# First batch of real Obsidian Publish's "Change site options" dialog (~20 settings total, see
# 24_사이트_옵션_다이얼로그_실제_옵시디언과_비교.md) -- the ones that only need a stored value
# plus a template conditional, no new site feature (graph/search/outline/backlinks/sliding
# window/navigation sidebar/custom domain/collaboration are deferred, see that doc). Defaults are
# real Obsidian's own (confirmed via obsidian.asar's XQ defaults table -- see
# 25_사이트_옵션_1차_구현.md), notably readableLineLength defaulting to True (readable by
# default, not full-width) and googleAnalytics being stored but never rendered here (real
# Obsidian itself only activates it on a custom domain -- same reasoning as publish.js in
# 23_사이트_커스터마이징_정적_에셋.md, and pumice-server has no such isolation yet).
_SITE_OPTIONS_DEFAULTS = {
    "siteName": "",
    "indexFile": "",
    "logo": "",
    "noindex": False,
    "hideTitle": False,
    "readableLineLength": True,
    "strictLineBreaks": False,
    "googleAnalytics": "",
    # Gates the search box added in 28_실제_아키텍처_전환_Phase1_노트본문.md's Phase 3 (client-
    # side search over the metadata cache, see static/publish_render.js). True matches the one
    # real site's live /options/{uid} payload captured in 27_실제_퍼블리시_사이트_아키텍처_조사.md
    # -- that confirms the field name, not necessarily that True is real Obsidian's actual
    # factory default (only one real site was sampled), so treat this default the same way as
    # googleAnalytics's gtag snippet: a reasonable own choice, not a confirmed match.
    "showSearch": True,
    # Navigation sidebar + sliding-window note navigation (28_실제_아키텍처_전환_Phase1_
    # 노트본문.md's Phase 5). Field names confirmed via the same real /options/{uid} payload as
    # showSearch (27_...md) -- that capture had showNavigation=false and slidingWindowMode=true,
    # but that's one site's own customization, not necessarily Obsidian's factory defaults, so
    # both default to False here (the more conservative "off unless the owner turns it on"
    # choice -- same "reasonable own choice, not confirmed" category as showSearch's default).
    "showNavigation": False,
    "slidingWindowMode": False,
    # Real Obsidian's own navigationOrdering/navigationHiddenItems only ever order/hide
    # *top-level* vault entries (folder names and top-level filenames mixed in one flat list --
    # confirmed via the real captured sample in 27_...md), not a full recursive tree -- see
    # _build_navigation_tree.
    "navigationOrdering": [],
    "navigationHiddenItems": [],
    # Theme switching (별도 대형 기능 — see 33_실제_아키텍처_전환_테마_전환.md, pumice repo).
    # Field names confirmed via the real captured /options/{uid} sample (27_...md, which had
    # defaultTheme="light"/showThemeToggle=true), but -- unlike the Phase 3/5 fields above --
    # this default deliberately does NOT match that sample: pumice-server's Publish page has
    # always shipped with a single hardcoded dark look, and picking "dark" here preserves that
    # exact look for every already-deployed site the moment this ships, with zero visual change
    # unless the owner explicitly opts into "light"/"system" or turns the toggle on. "system"
    # (not "light"/"dark") falls back to the visitor's OS `prefers-color-scheme`.
    "defaultTheme": "dark",
    "showThemeToggle": False,
}

def _load_site_options(data_dir: str, owner: str, vault_id: str) -> dict:
    stored = load_publish_meta(data_dir, owner, vault_id, "options.json", {})
    return {**_SITE_OPTIONS_DEFAULTS, **{k: v for k, v in stored.items() if k in _SITE_OPTIONS_DEFAULTS}}

def _resolve_theme_attr(default_theme: str) -> Optional[str]:
    """`<html data-theme="...">`'s value -- "light"/"dark" render that theme unconditionally,
    everything else (including "system", the third real dropdown option) resolves to None so no
    attribute is emitted and the page's `@media (prefers-color-scheme: dark)` rule decides
    instead. Any unrecognized stored value degrades the same way "system" does, rather than
    erroring -- see 33_실제_아키텍처_전환_테마_전환.md."""
    return default_theme if default_theme in ("light", "dark") else None

def _strip_md_suffix(name: str) -> str:
    return name[:-3] if name.lower().endswith(".md") else name

def _build_navigation_tree(published_files: list, ordering: list, hidden: list, url_prefix: str) -> list:
    """Navigation sidebar tree (see 28_실제_아키텍처_전환_Phase1_노트본문.md's Phase 5). Real
    Obsidian's own navigationOrdering/navigationHiddenItems only ever contain *top-level* vault
    entries -- folder names and top-level filenames mixed into one flat list (confirmed via the
    real captured sample in 27_실제_퍼블리시_사이트_아키텍처_조사.md) -- so that's the only level
    this reorders/hides too; a folder's own contents are just listed underneath it in path order,
    since real Obsidian's confirmed data doesn't cover recursive subfolder ordering and inventing
    one here would be guessing past the evidence.

    Returns a list of {"type": "file", "display", "href"} or {"type": "folder", "display",
    "children": [{"display", "href"}, ...]} entries, in final display order.
    """
    top_level = {}
    order_seen = []
    for f in published_files:
        path = f["path"]
        if "/" in path:
            name = path.split("/", 1)[0]
            if name not in top_level:
                top_level[name] = {"type": "folder", "children": []}
                order_seen.append(name)
            top_level[name]["children"].append(path)
        else:
            top_level[path] = {"type": "file"}
            order_seen.append(path)

    hidden_set = set(hidden)
    visible_names = [n for n in order_seen if n not in hidden_set]
    ordered_names = [n for n in ordering if n in top_level and n not in hidden_set]
    remaining_names = sorted(n for n in visible_names if n not in ordered_names)
    final_order = ordered_names + remaining_names

    entries = []
    for name in final_order:
        item = top_level[name]
        if item["type"] == "file":
            entries.append({
                "type": "file", "display": _strip_md_suffix(name),
                "href": f"{url_prefix}{quote(name, safe='/')}",
            })
        else:
            children = [
                {
                    "display": _strip_md_suffix(child_path[len(name) + 1:]),
                    "href": f"{url_prefix}{quote(child_path, safe='/')}",
                }
                for child_path in sorted(item["children"])
            ]
            entries.append({"type": "folder", "display": name, "children": children})
    return entries

@view_config(route_name='publish_options', renderer='json', permission='vault-access')
def publish_options_view(request):
    try:
        vault_id = request.context.vault_id
        owner = request.context.owner
        data_dir = request.registry.settings.get("data_dir")
        incoming = request.json_body.get("options")
        if isinstance(incoming, dict):
            with _metadata_cache_lock(owner, vault_id):  # two saves at once would lose one's changes
                current = load_publish_meta_for_update(data_dir, owner, vault_id, "options.json", {})
                current.update({k: v for k, v in incoming.items() if k in _SITE_OPTIONS_DEFAULTS})
                save_publish_meta(data_dir, owner, vault_id, "options.json", current)
        return {"options": _load_site_options(data_dir, owner, vault_id)}
    except Exception as e:
        logger.error(f"HTTP publish_options failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_slug', renderer='json', permission='vault-access')
def publish_slug_view(request):
    try:
        body = request.json_body
        vault_id = request.context.vault_id
        host = body.get("host", "")
        slug = body.get("slug", "")

        data_dir = request.registry.settings.get("data_dir")
        owner = request.context.owner
        with _metadata_cache_lock(owner, vault_id):
            site = load_publish_meta_for_update(data_dir, owner, vault_id, "site.json", {})
            site["slug"] = slug
            site["host"] = host
            save_publish_meta(data_dir, owner, vault_id, "site.json", site)
        return {"ok": True}
    except Exception as e:
        logger.error(f"HTTP publish_slug failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_password', renderer='json', permission='vault-access')
def publish_password_view(request):
    try:
        body = request.json_body
        vault_id = request.context.vault_id
        owner = request.context.owner

        data_dir = request.registry.settings.get("data_dir")
        name = body.get("name")
        pw = body.get("pw")
        del_name = body.get("del")
        # A damaged file is a 500 for the list and for a deletion (a deletion that started from an empty
        # list would silently drop every password and hide the damage); adding a password keeps the
        # damaged file aside and starts a list with that password in it.
        with _metadata_cache_lock(owner, vault_id):  # a change is read-modify-write: two at once would lose one
            if name and pw and not del_name:
                passwords = load_publish_meta_for_update(data_dir, owner, vault_id, "passwords.json", [])
            else:
                passwords = load_publish_meta(data_dir, owner, vault_id, "passwords.json", [])

            if del_name:
                passwords = [p for p in passwords if p.get("name") != del_name]
                save_publish_meta(data_dir, owner, vault_id, "passwords.json", passwords)
                return {"ok": True}
            elif name and pw:
                passwords = [p for p in passwords if p.get("name") != name]
                passwords.append({"name": name, "pw": pw})
                save_publish_meta(data_dir, owner, vault_id, "passwords.json", passwords)
                return {"ok": True}
            else:
                # GET: return list without pw values
                return {"pass": [{"name": p["name"]} for p in passwords]}
    except Exception as e:
        logger.error(f"HTTP publish_password failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")


@view_config(route_name='publish_share_list', renderer='json', permission='vault-access')
def publish_share_list_view(request):
    try:
        vault_id = request.context.vault_id
        data_dir = request.registry.settings.get("data_dir")
        shares = load_publish_meta(data_dir, request.context.owner, vault_id, "shares.json", [])
        # Don't expose invite_code externally
        public_shares = [
            {"uid": s["uid"], "email": s["email"], "name": s.get("name", ""), "accepted": s.get("accepted", False)}
            for s in shares
        ]
        return {"shares": public_shares}
    except Exception as e:
        logger.error(f"HTTP publish_share_list failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_share_invite', renderer='json', permission='vault-access')
def publish_share_invite_view(request):
    try:
        body = request.json_body
        vault_id = request.context.vault_id
        email = body.get("email")
        if not email:
            return Response(body=json.dumps({"error": "Missing site_uid or email"}).encode("utf-8"), status=400, content_type="application/json")

        data_dir = request.registry.settings.get("data_dir")
        owner = request.context.owner
        new_share = {
            "uid": str(uuid.uuid4()),
            "email": email,
            "name": "",
            "accepted": False,
            "invite_code": str(uuid.uuid4()),
        }
        with _metadata_cache_lock(owner, vault_id):  # two invites at once must both be kept
            shares = load_publish_meta_for_update(data_dir, owner, vault_id, "shares.json", [])
            shares.append(new_share)
            save_publish_meta(data_dir, owner, vault_id, "shares.json", shares)
        return {"ok": True}
    except Exception as e:
        logger.error(f"HTTP publish_share_invite failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_share_remove', renderer='json', permission='vault-access')
def publish_share_remove_view(request):
    try:
        body = request.json_body
        vault_id = request.context.vault_id
        share_uid = body.get("share_uid")
        if not share_uid:
            return Response(body=json.dumps({"error": "Missing site_uid or share_uid"}).encode("utf-8"), status=400, content_type="application/json")

        data_dir = request.registry.settings.get("data_dir")
        owner = request.context.owner
        with _metadata_cache_lock(owner, vault_id):
            shares = load_publish_meta_for_update(data_dir, owner, vault_id, "shares.json", [])
            shares = [s for s in shares if s.get("uid") != share_uid]
            save_publish_meta(data_dir, owner, vault_id, "shares.json", shares)
        return {"ok": True}
    except Exception as e:
        logger.error(f"HTTP publish_share_remove failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_share_accept', renderer='json', permission='authenticated')
def publish_share_accept_view(request):
    try:
        body = request.json_body
        code = body.get("code")
        if not code:
            return Response(body=json.dumps({"error": "Missing code"}).encode("utf-8"), status=400, content_type="application/json")

        caller_username = request.identity["username"]
        caller = request.repository.get_user_by_username(caller_username)
        caller_email = (caller.get("email") or "").strip().lower() if caller else ""

        data_dir = request.registry.settings.get("data_dir")
        meta_root = os.path.join(data_dir, "publish_meta")
        # A public lookup by invite code, with no owner known in advance -- has to walk both
        # levels of publish_meta/{owner}/{vault_id}/.
        if os.path.isdir(meta_root):
            for owner in os.listdir(meta_root):
                owner_meta_dir = os.path.join(meta_root, owner)
                if not os.path.isdir(owner_meta_dir):
                    continue
                for vault_id in os.listdir(owner_meta_dir):
                    vault_meta_dir = os.path.join(owner_meta_dir, vault_id)
                    if not os.path.isdir(vault_meta_dir):
                        continue
                    shares = load_publish_meta(data_dir, owner, vault_id, "shares.json", [])
                    for s in shares:
                        if s.get("invite_code") != code:
                            continue
                        # This grants real publish-access from here on (see VaultContext/
                        # _is_accepted_publish_collaborator, 36_실제_아키텍처_전환_
                        # Site_collaboration.md) -- unlike before, when "accepted" had no actual
                        # consequence, the accepting account's own email must now match the
                        # invite's, so a leaked/guessed invite_code alone can't grant access to
                        # someone the owner didn't actually invite.
                        invite_email = (s.get("email") or "").strip().lower()
                        if not caller_email or invite_email != caller_email:
                            return Response(
                                body=json.dumps({"error": "This invite is for a different email address."}).encode("utf-8"),
                                status=403, content_type="application/json")
                        with _metadata_cache_lock(owner, vault_id):
                            # Read again under the lock: an invite or a removal may have been saved since the walk.
                            shares = load_publish_meta_for_update(data_dir, owner, vault_id, "shares.json", [])
                            current = next((x for x in shares if x.get("invite_code") == code), None)
                            if current is None:
                                continue  # removed in the meantime
                            current["accepted"] = True
                            current["accepted_by_username"] = caller_username
                            save_publish_meta(data_dir, owner, vault_id, "shares.json", shares)
                        return {"ok": True}

        return Response(body=json.dumps({"error": "Invalid code"}).encode("utf-8"), status=404, content_type="application/json")
    except Exception as e:
        logger.error(f"HTTP publish_share_accept failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='publish_share_mine', renderer='json', permission='authenticated')
def publish_share_mine_view(request):
    """The Publish sites this authenticated user has been added as an accepted Site
    collaborator on, across every owner/vault -- see 36_실제_아키텍처_전환_Site_collaboration.md.
    Same "no factory, permission='authenticated', walk the whole publish_meta tree" pattern as
    vault_shared_with_me_view (the vault-sync-sharing equivalent) and
    publish_share_accept_view above."""
    try:
        caller_username = request.identity["username"]
        data_dir = request.registry.settings.get("data_dir")
        meta_root = os.path.join(data_dir, "publish_meta")
        sites = []
        if os.path.isdir(meta_root):
            for owner in os.listdir(meta_root):
                owner_meta_dir = os.path.join(meta_root, owner)
                if not os.path.isdir(owner_meta_dir):
                    continue
                for vault_id in os.listdir(owner_meta_dir):
                    vault_meta_dir = os.path.join(owner_meta_dir, vault_id)
                    if not os.path.isdir(vault_meta_dir):
                        continue
                    shares = load_publish_meta(data_dir, owner, vault_id, "shares.json", [])
                    if not any(s.get("accepted") and s.get("accepted_by_username") == caller_username for s in shares):
                        continue
                    options = _load_site_options(data_dir, owner, vault_id)
                    sites.append({
                        "owner": owner, "vault_id": vault_id,
                        "site_name": options["siteName"] or vault_id,
                    })
        return {"sites": sites}
    except Exception as e:
        logger.error(f"HTTP publish_share_mine failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")


# ─── Vault sync sharing (see pumice's 14_vault_sharing_설계.md) ────────────────────────────────
# Distinct from the /publish/share/* views above: those grant write access (publish new pages,
# publish changes, unpublish -- confirmed via the official docs, obsidianmd/obsidian-help's
# "Collaborate on a Publish site.md" permission table; see 36_실제_아키텍처_전환_
# Site_collaboration.md) to a published site's own content, enforced via VaultContext's
# "publish-access" permission -- not read access (a published site is already public, or
# separately password-protected, so "read access" isn't even a meaningful grant here). These
# vault-sync-sharing views below grant full read/write SYNC access to the vault itself, backed by
# the vault_shares DB table (repository.py) rather than the JSON-file-per-vault pattern publish
# sharing uses -- sync access is checked on every WS connect (SyncWsSession._handle_init), not
# just an occasional REST call, so an indexed table is the right fit here.

@view_config(route_name='vault_share_invite', renderer='json', permission='vault-access')
def vault_share_invite_view(request):
    try:
        body = request.json_body
        email = (body.get("email") or "").strip()
        if not email:
            return Response(body=json.dumps({"error": "Missing email"}).encode("utf-8"), status=400, content_type="application/json")

        share_uid = request.repository.add_vault_share(request.context.owner, request.context.vault_id, email)
        return {"ok": True, "uid": share_uid}
    except Exception as e:
        logger.error(f"HTTP vault_share_invite failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='vault_share_list', renderer='json', permission='vault-access')
def vault_share_list_view(request):
    try:
        shares = request.repository.list_vault_shares(request.context.owner, request.context.vault_id)
        public_shares = [
            {"uid": s["uid"], "email": s["email"], "accepted": s["accepted"], "createdAtMs": s["created_at_ms"]}
            for s in shares
        ]
        return {"shares": public_shares}
    except Exception as e:
        logger.error(f"HTTP vault_share_list failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='vault_share_remove', renderer='json', permission='vault-access')
def vault_share_remove_view(request):
    try:
        body = request.json_body
        share_uid = body.get("share_uid")
        if not share_uid:
            return Response(body=json.dumps({"error": "Missing share_uid"}).encode("utf-8"), status=400, content_type="application/json")

        ok = request.repository.remove_vault_share(request.context.owner, request.context.vault_id, share_uid)
        return {"ok": ok}
    except Exception as e:
        logger.error(f"HTTP vault_share_remove failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='vault_share_leave', renderer='json', permission='authenticated')
def vault_share_leave_view(request):
    # Not VaultContext-scoped: the caller here is the invited collaborator, not the vault's
    # owner, so VaultContext.owner (always the caller's own identity) would resolve to the
    # wrong account -- ownerUsername/vaultId are read directly from the body instead.
    try:
        body = request.json_body
        owner_username = body.get("ownerUsername")
        vault_id = body.get("vaultId")
        if not owner_username or not vault_id:
            return Response(body=json.dumps({"error": "Missing ownerUsername or vaultId"}).encode("utf-8"), status=400, content_type="application/json")

        caller = request.identity["username"]
        ok = request.repository.remove_vault_share_by_invited_user(caller, owner_username, vault_id)
        return {"ok": ok}
    except Exception as e:
        logger.error(f"HTTP vault_share_leave failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")

@view_config(route_name='vault_shared_with_me', renderer='json', permission='authenticated')
def vault_shared_with_me_view(request):
    try:
        caller = request.identity["username"]
        shared = request.repository.list_shared_vaults_for_user(caller)
        vaults = [
            {"ownerUsername": s["owner_username"], "vaultId": s["vault_id"], "accepted": s["accepted"], "createdAtMs": s["created_at_ms"]}
            for s in shared
        ]
        return {"vaults": vaults}
    except Exception as e:
        logger.error(f"HTTP vault_shared_with_me failed: {e}")
        return Response(body=json.dumps({"error": str(e)}).encode("utf-8"), status=500, content_type="application/json")


@view_config(route_name='user_logout', renderer='json', permission=NO_PERMISSION_REQUIRED)
def user_logout_view(request):
    token = extract_token(request)
    if token:
        request.repository.delete_device_token(token)
        logger.info("Session logged out.")
    clear_session_cookie(request)
    return {"ok": True}

@view_config(route_name='admin_users', renderer='json', permission='admin')
def admin_users_view(request):
    try:
        page = int(request.params.get("page", 1))
        limit = int(request.params.get("limit", 10))
    except ValueError:
        page = 1
        limit = 10

    if page < 1:
        page = 1
    if limit < 1:
        limit = 10

    users = request.repository.get_all_users()
    total = len(users)

    start = (page - 1) * limit
    end = start + limit
    sliced_users = users[start:end]

    return {
        "users": sliced_users,
        "total": total,
        "page": page,
        "limit": limit
    }

@view_config(route_name='admin_user_delete', renderer='json', permission='admin')
def admin_user_delete_view(request):
    user_info = request.identity
    try:
        body = request.json_body
        username_to_delete = body.get("username")
        if not username_to_delete:
            return Response(status=400, body=json.dumps({"error": "Missing username"}).encode("utf-8"), content_type="application/json")

        if username_to_delete == user_info["username"]:
            return Response(status=400, body=json.dumps({"error": "Cannot delete currently logged in admin user"}).encode("utf-8"), content_type="application/json")
            
        request.repository.delete_user(username_to_delete)
        logger.info(f"Admin '{user_info['username']}' deleted user '{username_to_delete}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to delete user: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='admin_user_reset_password', renderer='json', permission='admin')
def admin_user_reset_password_view(request):
    user_info = request.identity
    try:
        body = request.json_body
        username = body.get("username")
        new_password = body.get("password")
        if not username or not new_password:
            return Response(status=400, body=json.dumps({"error": "Missing username or password"}).encode("utf-8"), content_type="application/json")

        pw_hash = hash_password(new_password)
        request.repository.update_user_password(username, pw_hash)
        logger.info(f"Admin '{user_info['username']}' changed password for user '{username}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to reset user password: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='admin_user_create', renderer='json', permission='admin')
def admin_user_create_view(request):
    user_info = request.identity
    try:
        body = request.json_body
        username = body.get("username")
        password = body.get("password")
        name = body.get("name")
        email = body.get("email")
        if not username or not password:
            return Response(status=400, body=json.dumps({"error": "Missing username or password"}).encode("utf-8"), content_type="application/json")
        # The username is a folder directly under vaults/: one plain name (see vault_paths).
        if not is_plain_owner_name(username):
            return Response(status=400, body=json.dumps({"error": "Invalid username: it must be one plain folder name"}).encode("utf-8"), content_type="application/json")

        if getattr(request.repository, "pads_key_spaces", False) is True and username.endswith(" "):
            return Response(status=400, body=json.dumps({"error": "Invalid username: it must not end in a space on this database"}).encode("utf-8"), content_type="application/json")

        pw_hash = hash_password(password)
        success = request.repository.create_user(
            username=username,
            password_hash=pw_hash,
            name=name,
            email=email,
            is_admin=False
        )
        if not success:
            return Response(status=400, body=json.dumps({"error": "User already exists"}).encode("utf-8"), content_type="application/json")
        logger.info(f"Admin '{user_info['username']}' created user '{username}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to create user: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

# ─── Server-side publish plugins (skeleton) ─────────────────────────────────
# Discovery logic lives in plugin_registry.py (no Twisted/Pyramid dependency, see its own
# module docstring). There's no admin "install" action here at all -- a plugin is baked into
# the server's Docker image at build time, as a regular pumice-server dependency, so whatever
# discover_plugins() finds is simply whatever the running image was built with. *Enabling* a
# discovered plugin is the only runtime action, and it's self-service: each logged-in account
# turns plugins on/off for itself (see the user_plugin_* views further down,
# permission='authenticated'), same as any other per-account setting on this server. No plugin
# actually runs anything yet -- there's no publish-renderer integration in this pass, just
# discovery + enable/disable bookkeeping.

@view_config(route_name='admin_plugins', renderer='json', permission='admin')
def admin_plugins_view(request):
    manifests = discover_plugins()
    return {
        "installed": [
            {
                "id": m.plugin_id,
                "name": m.plugin_id,
                "version": m.version,
                "description": m.description,
            }
            for m in manifests
        ],
        "enabled": request.repository.list_all_enabled_plugins(),
    }

def _plugin_config_entries_for_display(request, owner, vault_id, plugin_id, config_fields):
    # Password-type fields are never sent back to the browser once saved -- the settings form
    # shows them blank (see publish_plugin_config_save_view's merge-on-blank rule), so a
    # decrypted password is never round-tripped back out over the wire after the moment it was
    # first entered.
    if not config_fields:
        return {}
    password_keys = {f["key"] for f in config_fields if f.get("type") == "password"}
    raw_entries = request.repository.get_plugin_config_entries(owner, vault_id, plugin_id)
    result = {}
    for entry_id, row in raw_entries.items():
        try:
            values = decrypt_json(row["config_blob_b64"])
        except PluginConfigEncryptionError as e:
            logger.error(f"Failed to decrypt plugin config entry '{entry_id}' for plugin '{plugin_id}': {e}")
            continue
        result[entry_id] = {k: v for k, v in values.items() if k not in password_keys}
    return result

@view_config(route_name='publish_plugins', renderer='json', permission='vault-access')
def publish_plugins_view(request):
    # Vault-scoped, not account-scoped -- lives in the publish tab next to the vault's other
    # publish settings (slug, password, ...), not in My Page, because "should this plugin's
    # syntax get resolved when THIS vault is published" is a per-vault choice, the same way
    # installing/enabling a plugin in Obsidian itself is scoped per vault, not per account.
    vault_id = request.context.vault_id
    owner = request.context.owner
    manifests = discover_plugins()
    enabled_ids = {p["plugin_id"] for p in request.repository.list_enabled_plugins(owner, vault_id)}
    installed = []
    for m in manifests:
        config_fields = load_plugin_config_fields(m.plugin_id)
        installed.append({
            "id": m.plugin_id,
            "name": m.plugin_id,
            "version": m.version,
            "description": m.description,
            "enabled": m.plugin_id in enabled_ids,
            "config_fields": config_fields,
            "config_entries": _plugin_config_entries_for_display(request, owner, vault_id, m.plugin_id, config_fields),
        })
    return {"installed": installed}

@view_config(route_name='publish_plugin_enable', renderer='json', permission='vault-access')
def publish_plugin_enable_view(request):
    vault_id = request.context.vault_id
    owner = request.context.owner
    try:
        body = request.json_body
        plugin_id = body.get("plugin_id")
        if not plugin_id:
            return Response(status=400, body=json.dumps({"error": "Missing plugin_id"}).encode("utf-8"), content_type="application/json")

        manifests = discover_plugins()
        if plugin_id not in {m.plugin_id for m in manifests}:
            return Response(status=400, body=json.dumps({"error": f"Plugin '{plugin_id}' is not installed"}).encode("utf-8"), content_type="application/json")

        request.repository.enable_plugin(owner, vault_id, plugin_id, int(time.time() * 1000))
        logger.info(f"User '{owner}' enabled plugin '{plugin_id}' for vault '{vault_id}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to enable plugin: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='publish_plugin_disable', renderer='json', permission='vault-access')
def publish_plugin_disable_view(request):
    vault_id = request.context.vault_id
    owner = request.context.owner
    try:
        body = request.json_body
        plugin_id = body.get("plugin_id")
        if not plugin_id:
            return Response(status=400, body=json.dumps({"error": "Missing plugin_id"}).encode("utf-8"), content_type="application/json")

        request.repository.disable_plugin(owner, vault_id, plugin_id)
        logger.info(f"User '{owner}' disabled plugin '{plugin_id}' for vault '{vault_id}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to disable plugin: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='publish_plugin_config_save', renderer='json', permission='vault-access')
def publish_plugin_config_save_view(request):
    vault_id = request.context.vault_id
    owner = request.context.owner
    try:
        body = request.json_body
        plugin_id = body.get("plugin_id")
        entry_id = (body.get("entry_id") or "").strip()
        values = body.get("values") or {}
        if not plugin_id or not entry_id:
            return Response(status=400, body=json.dumps({"error": "Missing plugin_id or entry_id"}).encode("utf-8"), content_type="application/json")

        config_fields = load_plugin_config_fields(plugin_id)
        if not config_fields:
            return Response(status=400, body=json.dumps({"error": f"Plugin '{plugin_id}' does not declare any config fields"}).encode("utf-8"), content_type="application/json")

        # A blank password field means "keep whatever's already stored" -- the form never shows
        # a saved password back to the browser (see _plugin_config_entries_for_display), so
        # there's no other value it could resubmit for a field the vault owner didn't touch.
        existing_raw = request.repository.get_plugin_config_entries(owner, vault_id, plugin_id).get(entry_id)
        existing_values = {}
        if existing_raw:
            try:
                existing_values = decrypt_json(existing_raw["config_blob_b64"])
            except PluginConfigEncryptionError:
                existing_values = {}

        merged = dict(existing_values)
        for field in config_fields:
            key = field["key"]
            if key not in values:
                continue
            new_value = values[key]
            if field.get("type") == "password" and not new_value:
                continue
            merged[key] = new_value

        blob = encrypt_json(merged)
        request.repository.set_plugin_config_entry(owner, vault_id, plugin_id, entry_id, blob, int(time.time() * 1000))
        logger.info(f"User '{owner}' saved config entry '{entry_id}' for plugin '{plugin_id}' on vault '{vault_id}'")
        return {"ok": True}
    except PluginConfigEncryptionError as e:
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")
    except Exception as e:
        logger.error(f"Failed to save plugin config: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='publish_plugin_config_delete', renderer='json', permission='vault-access')
def publish_plugin_config_delete_view(request):
    vault_id = request.context.vault_id
    owner = request.context.owner
    try:
        body = request.json_body
        plugin_id = body.get("plugin_id")
        entry_id = body.get("entry_id")
        if not plugin_id or not entry_id:
            return Response(status=400, body=json.dumps({"error": "Missing plugin_id or entry_id"}).encode("utf-8"), content_type="application/json")

        request.repository.delete_plugin_config_entry(owner, vault_id, plugin_id, entry_id)
        logger.info(f"User '{owner}' deleted config entry '{entry_id}' for plugin '{plugin_id}' on vault '{vault_id}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to delete plugin config entry: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='publish_plugin_autofill', renderer='json', permission='vault-access')
def publish_plugin_autofill_view(request):
    # Best-effort, always 200 with (possibly empty) suggestions -- autofill is a convenience on
    # top of manually filling in the settings form, never something the modal opening should be
    # blocked on. See plugin_registry.py's docstring and docs/PLUGIN_DEVELOPMENT.md for the
    # mechanism: a plugin declares which of its OWN vault-relative files it wants read (e.g.
    # another plugin's already-synced, non-secret data.json) and a function to turn their
    # contents into suggested config entries.
    vault_id = request.context.vault_id
    owner = request.context.owner
    try:
        body = request.json_body
        plugin_id = body.get("plugin_id")
        if not plugin_id:
            return Response(status=400, body=json.dumps({"error": "Missing plugin_id"}).encode("utf-8"), content_type="application/json")

        paths = load_plugin_autofill_paths(plugin_id)
        if not paths:
            return {"suggestions": []}

        data_dir = request.registry.settings.get("data_dir")
        vault_path = get_vault_path(data_dir, owner, vault_id, repository=request.repository)
        vault_files = read_vault_files(vault_path, paths)

        suggestions = suggest_plugin_autofill(plugin_id, vault_files)
        config_fields = load_plugin_config_fields(plugin_id) or []
        return {"suggestions": sanitize_autofill_suggestions(suggestions, config_fields)}
    except Exception as e:
        logger.error(f"Failed to compute plugin autofill suggestions: {e}")
        return {"suggestions": []}

@view_config(route_name='admin_user_devices', renderer='json', permission='admin')
def admin_user_devices_view(request):
    target_username = request.matchdict.get("username")
    devices = request.repository.list_device_tokens(target_username)
    return {"devices": devices}

@view_config(route_name='admin_user_device_delete', renderer='json', permission='admin')
def admin_user_device_delete_view(request):
    user_info = request.identity
    target_username = request.matchdict.get("username")
    try:
        body = request.json_body
        token = body.get("token")
        if not token:
            return Response(status=400, body=json.dumps({"error": "Missing token"}).encode("utf-8"), content_type="application/json")

        device = request.repository.get_device_token(token)
        if not device or device["username"] != target_username:
            return Response(status=404, body=json.dumps({"error": "Device token not found"}).encode("utf-8"), content_type="application/json")

        request.repository.delete_device_token(token)
        logger.info(f"Admin '{user_info['username']}' revoked a device token for user '{target_username}'")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to revoke device token: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='user_devices', renderer='json', permission='authenticated')
def user_devices_view(request):
    user_info = request.identity
    devices = request.repository.list_device_tokens(user_info["username"])
    return {"devices": devices}

@view_config(route_name='user_device_create', renderer='json', permission='authenticated')
def user_device_create_view(request):
    # Nextcloud-style "app password" flow: a device token minted from an already-logged-in
    # session, for pasting into a client that isn't going to do an interactive username+password
    # login itself (the Obsidian plugin, a script, ...) -- same device_tokens row/shape
    # user_login_view creates, just not gated behind re-entering the account password.
    user_info = request.identity
    try:
        body = request.json_body
        raw_name = body.get("device_name")
        device_name = raw_name.strip() if isinstance(raw_name, str) else ""
        if not device_name:
            return Response(status=400, body=json.dumps({"error": "Missing device_name"}).encode("utf-8"), content_type="application/json")

        session_token = secrets.token_hex(32)
        device_name = device_name[:NAME_COLUMN_WIDTH]  # as stored
        request.repository.create_device_token(session_token, user_info["username"], device_name, int(time.time() * 1000))
        logger.info(f"User '{user_info['username']}' created a new device token for '{device_name}'.")
        return {"ok": True, "device_token": session_token, "device_name": device_name}
    except Exception as e:
        logger.error(f"Failed to create device token: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='user_device_delete', renderer='json', permission='authenticated')
def user_device_delete_view(request):
    user_info = request.identity
    try:
        body = request.json_body
        token = body.get("token")
        if not token:
            return Response(status=400, body=json.dumps({"error": "Missing token"}).encode("utf-8"), content_type="application/json")

        device = request.repository.get_device_token(token)
        if not device or device["username"] != user_info["username"]:
            return Response(status=404, body=json.dumps({"error": "Device token not found"}).encode("utf-8"), content_type="application/json")

        request.repository.delete_device_token(token)
        logger.info(f"User '{user_info['username']}' revoked their own device token.")
        return {"ok": True}
    except Exception as e:
        logger.error(f"Failed to revoke own device token: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

@view_config(route_name='user_profile', renderer='json', permission='authenticated')
def user_profile_view(request):
    username = request.identity["username"]

    # Look up the user in the DB (the env-var admin account has a real DB row too, created at
    # startup -- see main.py)
    user = request.repository.get_user_by_username(username)
    if not user:
        return Response(status=404, body=json.dumps({"error": "User not found"}).encode("utf-8"), content_type="application/json")
        
    return {
        "username": user["username"],
        "name": user.get("name") or "",
        "email": user.get("email") or "",
        "is_admin": bool(user.get("is_admin", False))
    }

@view_config(route_name='user_profile_update', renderer='json', permission='authenticated')
def user_profile_update_view(request):
    username = request.identity["username"]
    
    # Block the env-var admin from editing their profile directly
    admin_user = _admin_username(request.repository) or "admin"
    if username == admin_user:
        return Response(status=400, body=json.dumps({"error": "Cannot update default system administrator profiles from the UI."}).encode("utf-8"), content_type="application/json")
        
    try:
        body = request.json_body
        name = body.get("name")
        requested_email = body.get("email")
        new_password = body.get("password")

        if not name:
            return Response(status=400, body=json.dumps({"error": "Name is required"}).encode("utf-8"), content_type="application/json")

        # The email is set when an admin creates the account and can't be changed here (docs/specs/
        # profile-email-locked.md): vault shares and site invitations are matched by it, so a
        # self-service change would let anyone take over an invitation addressed to someone else.
        # The request may repeat the current value (the dashboard form does) or leave it out; a
        # different value changes nothing at all, not even the name or the password.
        user = request.repository.get_user_by_username(username)
        if not user:
            return Response(status=404, body=json.dumps({"error": "User not found"}).encode("utf-8"), content_type="application/json")
        email = user.get("email") or ""
        if requested_email is not None and str(requested_email).strip().lower() != email.strip().lower():
            return Response(status=400, body=json.dumps({"error": "The email address can't be changed"}).encode("utf-8"), content_type="application/json")

        # Update the profile (the name; the email is passed through as it is)
        request.repository.update_user_profile(username, name, email)

        # If a password change was requested
        if new_password and new_password.strip():
            pw_hash = hash_password(new_password)
            request.repository.update_user_password(username, pw_hash)
            logger.info(f"User '{username}' updated their own password.")
            
        logger.info(f"User '{username}' updated their profile info (Name: {name}, Email: {email}).")
        return {"ok": True, "name": name, "email": email}
    except Exception as e:
        logger.error(f"Failed to update profile: {e}")
        return Response(status=500, body=json.dumps({"error": str(e)}).encode("utf-8"), content_type="application/json")

def create_pyramid_app(repository, data_dir):
    settings = {
        "repository": repository,
        "data_dir": data_dir,
    }
    # Initialize the Pyramid Configurator
    config = Configurator(settings=settings)
    config.include('pyramid_jinja2')
    config.add_static_view(name='static', path='pumice_server:static')

    # Register a helper attribute so views can reach the DB repository via request.repository
    config.add_request_method(lambda r: r.registry.settings["repository"], "repository", reify=True)

    # Add tweens: a tween added later runs on the outermost layer
    config.add_tween("pumice_server.web.cors_tween_factory")

    # Authorization (see the "Authorization (Pyramid ACL)" section above): every route requires
    # at least a valid identity unless its view explicitly opts out with
    # permission=NO_PERMISSION_REQUIRED -- secure by default, instead of the old tween's
    # manually-maintained bypass list (easy to forget to update, and it silently defaulted to
    # *open* rather than *closed*).
    config.set_security_policy(DeviceTokenSecurityPolicy())
    config.set_root_factory(RootFactory)
    config.set_default_permission("authenticated")

    # custom_domain_view MUST be the very first add_route call: its pattern (`/{path:.*}`)
    # matches literally every path, so if any more specific route were registered before it,
    # that route would win the match first and custom_domain_route_predicate would never even
    # run for that path. The predicate itself (checking request.domain against a registered
    # custom domain) is what keeps this from swallowing normal traffic -- a non-matching
    # predicate just falls through to try the next-registered route, same as any Pyramid
    # predicate (see 26_커스텀_도메인_지원.md). add_static_view above is unaffected since static
    # assets are dispatched before route matching.
    # custom_predicates (rather than the newer add_route_predicate) is what actually accepts a
    # plain (context, request) -> bool function directly -- add_route_predicate instead expects
    # a *factory* called at config-commit time as (value, config) that must itself return the
    # per-request predicate callable, which is a different shape (confirmed the hard way: it
    # blew up make_wsgi_app() at commit time). custom_predicates is deprecated since Pyramid 1.5
    # but still fully functional (just a DeprecationWarning) -- simplicity here wins over
    # chasing the newer API's extra indirection for a single predicate.
    config.add_route('custom_domain_view', '/{path:.*}', custom_predicates=[custom_domain_route_predicate])

    # Real Obsidian's other documented reverse-proxy custom-domain mechanism (see
    # 35_실제_아키텍처_전환_리버스_프록시_커스텀_도메인.md) -- a fixed, non-wildcard path, so no
    # ordering concern with custom_domain_view above (that predicate already excludes any
    # request whose Host doesn't match a registered custom domain, and this server's own base
    # domain is never expected to double as someone's custom domain).
    config.add_route('publish_serve_proxy', '/serve')

    # Add routes. Endpoints scoped to a single vault get VaultContext as their route factory,
    # which resolves vault_id (from matchdict/params/obs-id header/JSON body, whichever that
    # endpoint uses) and builds its ACL from ownership -- paired with permission='vault-access'
    # on the view itself.
    config.add_route('root', '/')
    config.add_route('ping', '/api/ping')
    config.add_route('login_page', '/login')
    config.add_route('dashboard_page', '/dashboard')
    config.add_route('user_login', '/user/login')
    config.add_route('user_logout', '/user/logout')
    config.add_route('user_profile', '/api/user/profile')
    config.add_route('user_profile_update', '/api/user/profile/update')
    config.add_route('user_devices', '/api/user/devices')
    config.add_route('user_device_create', '/api/user/devices/create')
    config.add_route('user_device_delete', '/api/user/devices/delete')
    # Vault sync sharing (see pumice's 14_vault_sharing_설계.md) -- distinct from the
    # /publish/share/* routes above, which grant read access to a published static site, not
    # to a vault's own sync data. invite/list/remove are owner-only (VaultContext); leave/
    # shared-with-me act on the caller's own account instead, so they use the default
    # RootFactory (permission='authenticated' is all they need -- see RootFactory.__acl__).
    config.add_route('vault_share_invite', '/api/vault/share/invite', factory=VaultContext)
    config.add_route('vault_share_list', '/api/vault/share/list', factory=VaultContext)
    config.add_route('vault_share_remove', '/api/vault/share/remove', factory=VaultContext)
    config.add_route('vault_share_leave', '/api/vault/share/leave')
    config.add_route('vault_shared_with_me', '/api/vault/shared-with-me')
    config.add_route('admin_users', '/api/admin/users')
    config.add_route('admin_user_create', '/api/admin/users/create')
    config.add_route('admin_user_delete', '/api/admin/users/delete')
    config.add_route('admin_user_reset_password', '/api/admin/users/reset-password')
    config.add_route('admin_user_devices', '/api/admin/users/{username}/devices')
    config.add_route('admin_user_device_delete', '/api/admin/users/{username}/devices/delete')
    config.add_route('admin_vaults', '/api/admin/vaults')
    config.add_route('admin_vault_files', '/api/admin/vaults/{vault_id}', factory=VaultContext)
    config.add_route('admin_published', '/api/admin/published')
    config.add_route('admin_plugins', '/api/admin/plugins')
    config.add_route('get_token_info', '/api/token/info')
    config.add_route('oauth_protected_resource_metadata', '/.well-known/oauth-protected-resource')
    config.add_route('oauth_authorization_server_metadata', '/.well-known/oauth-authorization-server')
    config.add_route('oauth_register', '/oauth/register')
    config.add_route('oauth_authorize', '/oauth/authorize')
    config.add_route('oauth_token', '/oauth/token')
    config.add_route('publish_list', '/api/list', factory=VaultContext)
    config.add_route('publish_upload', '/api/upload', factory=VaultContext)
    config.add_route('publish_remove', '/api/remove', factory=VaultContext)
    config.add_route('publish_download', '/api/download', factory=VaultContext)
    config.add_route('publish_slugs', '/api/slugs')
    config.add_route('publish_site', '/api/site')
    config.add_route('publish_customurl', '/api/customurl', factory=VaultContext)
    config.add_route('publish_options', '/api/options', factory=VaultContext)
    config.add_route('publish_slug', '/api/slug', factory=VaultContext)
    config.add_route('publish_password', '/api/password', factory=VaultContext)
    config.add_route('publish_plugins', '/api/publish/plugins', factory=VaultContext)
    config.add_route('publish_plugin_enable', '/api/publish/plugins/enable', factory=VaultContext)
    config.add_route('publish_plugin_disable', '/api/publish/plugins/disable', factory=VaultContext)
    config.add_route('publish_plugin_config_save', '/api/publish/plugins/config/save', factory=VaultContext)
    config.add_route('publish_plugin_config_delete', '/api/publish/plugins/config/delete', factory=VaultContext)
    config.add_route('publish_plugin_autofill', '/api/publish/plugins/autofill', factory=VaultContext)
    # Register the specific /publish/share/* routes before the wildcard /publish/{vault_id}/{path:.*}
    config.add_route('publish_share_list', '/publish/share/list', factory=VaultContext)
    config.add_route('publish_share_invite', '/publish/share/invite', factory=VaultContext)
    config.add_route('publish_share_remove', '/publish/share/remove', factory=VaultContext)
    config.add_route('publish_share_accept', '/publish/share/accept')
    config.add_route('publish_share_mine', '/publish/share/mine')
    config.add_route('publish_view', '/publish/{username}/{vault_id}/{path:.*}')

    # Scan for decorators (@view_config, etc.)
    config.scan(__name__)
    
    logger.info("Pyramid Web Application successfully created and configured.")
    return config.make_wsgi_app()
