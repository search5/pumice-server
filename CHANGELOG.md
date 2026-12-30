# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

## [Unreleased]

## [0.3.1] - 2026-12-30

### Fixed

- A file made again at a path the server holds a deletion record for is uploaded instead of
  deleted. The Delta used to answer "deleted" whenever the server had a tombstone and the device
  had a live file there, whatever the file's time was, so a new note that reused a deleted name
  (an editor's lowest free "Untitled 9") was trashed on the device before it reached the server
  and its open tab closed. Now the file is uploaded when the device had already seen the
  deletion (its `synced_change_id` is at or past the path's latest change) or when the file is
  not older than the deletion (a tie keeps the file); only an old copy the deletion never
  reached is still removed. Spec: `docs/specs/recreate-after-delete.md`.

## [0.3.0] - 2026-12-30

### Fixed

- Two share invites (or two password or option changes) for one vault sent at the
  same moment could lose one of them: the views that change `shares.json`,
  `passwords.json`, `options.json` and `site.json` now take a per-vault lock around
  their read-modify-write. A WebSocket message (or its payload) that isn't a JSON
  object now gets an `INVALID_ARGUMENT` error frame instead of an exception out of
  the protocol callback. Paths in the sync service's log lines are quoted, so a
  file name with a line break can't forge log lines. Accepting a site
  collaboration invite takes the same lock, so it can't undo a concurrent invite or
  removal. A WebSocket `init` whose `lastKnownChangeId` is null or not a number is
  treated as none instead of tearing the connection down, and the MCP `delete_note`
  history entry describes the file it really backed up (size, time, hash), not the
  stored record when the file on the disk has changed since the last scan. The public login view
  no longer returns the exception text (a database error names its host, user and
  statement) in its 500 body, and a live change that was queued just before a
  WebSocket closed is dropped instead of logging an error. Deleting an account now also
  deletes its device tokens (they used to keep signing in, and would have passed to
  a later account of the same name); the remaining client-controlled paths and
  vault ids in the sync service's log lines are quoted too. An open WebSocket sync
  session now re-checks its device token and (for a shared vault) its share before
  each operation: a revoked token, a deleted account or a removed collaborator is
  refused and the connection is closed (code 4003, which also ends its live change
  subscription), instead of keeping access for as long as the connection stays open.
  A successful check holds for 15 seconds (a burst of pushes is not a burst of
  queries), a device that only pings is checked too, and a database error during the
  check answers an `INTERNAL` frame without dropping the connection. A `push_req` with
  `vaultId: null` means the session's vault like every other operation, and a
  connection closing for lost access takes no further `init`. A file the database
  can't store is logged once per path and vault instead of on every sync cycle. A WebSocket client that
  sends `null` or text for `deviceName`, `userName`, `modifiedAtMs` or `sizeBytes` is
  read with an empty name or 0 instead of failing every later operation (a time that
  arrives with a fraction keeps its value). Unexpected errors on the WebSocket and
  a failed push's file move answer with a fixed message (the cause is in the server
  log) instead of the exception text, which can hold server paths or database details.

- A file name that isn't valid text (an unpaired surrogate, e.g. half an emoji in a
  Windows file name) made `unstorable_reason` raise on MySQL/MariaDB, so the Delta
  RPC failed every cycle and the vault's sync stayed stuck. Such a path is now
  refused like any other path the database can't hold (listed in
  `rejected_paths`, skipped by the scan).

- A note deleted through a Delta (a device's tombstone) is now pushed live to the
  other devices connected to the vault, like an upload; they used to learn of it
  only at their next Delta or reconnect.

- A first start with SQLite (the default) crashed with `unable to open database
  file` when the data directory didn't exist yet; the server now creates it
  before opening the database (also for `--init-schema-only`).

- Publish upload, remove, download, raw and page requests checked that a path
  stayed inside the vault's published folder with a plain prefix comparison, so
  `../vault10/...` from vault `vault1` reached a sibling vault whose folder name
  starts with the same text (read, overwrite or delete). The comparison now uses
  whole path segments.
- A publish request naming the vault's own folder (`.`, `a/..`), a sub-folder,
  or a path through an existing file (`a.md/b.md`) no longer ends in a 500 (or,
  for `.`, a regular file named like the vault that broke every later
  publish). Upload answers 400; download and page requests answer 403 for the
  vault's own folder and 404 for a sub-folder. A removal whose path can't name
  a file (outside the vault, the vault's own folder, a sub-folder) touches no
  file and only clears the rows, aliases and cache entry stored under that
  exact path (for a sub-folder, also under the folder's canonical spelling: `sub/`
  clears a stale `sub` row), so stale ones left by older uploads can be removed.
- Publish errors no longer echo the operating system's error text (it included
  the server's data directory) or the requested path: a page that can't be
  read, an unknown page, and a failed listing, site lookup, upload, remove or
  download answer a fixed message.
- An upload or removal stores and clears one spelling per file: `./b.md`,
  `a/../b.md` and `b.md` are the same file, and used to leave a row, aliases
  and a cache entry per spelling behind.
- A removal and every upload also clear the other spellings an older upload
  stored for the same file (`./b.md`, `a/../b.md`, with their old permalink and
  aliases), found with a query that returns only such rows rather than by
  reading every row of the vault (a vault found to have none is remembered
  for a minute, and asked again only after that or while such rows are left; an
  upload removes them only once its own row is stored).
  A removal whose path can't name a file no longer logs a "removed" line. Requested paths are logged quoted everywhere in the
  publish endpoints, so a path with a line break can't forge log lines.
- A stale row naming a path outside the vault no longer makes the file list
  report the size and times of a file in another vault (it reports none). The
  list shows one entry per file under its canonical spelling, so rows an older
  upload stored as `./b.md` next to `b.md` don't look like a second file (whose
  removal would remove the real one).
- An upload whose path, alias (lowercased, as stored), hash, permalink, description
  (over 65,535 bytes) or image
  the database can't store (too long, a NUL, a lone surrogate, or on CUBRID a
  trailing space) answers 400 before the file is
  written, as every other writer does; it used to write the file, fail the
  insert with a 500 and leave a file that was still served. A removal of a
  path ending in a space on CUBRID answers 400 too (it would have cleared the
  row of the path without the space). A refused upload no longer moves a stray
  file aside.
- An upload's own body (a published `.json` or `.canvas` file with an `owner`
  or `id` key) was read as routing information when the request had no `obs-id`
  or `obs-owner` header: it could aim the upload at another owner and answer
  403. An upload takes both only from the headers, parameters and URL. If the
  final step of an upload (putting the file in place) fails, the row and its
  aliases go back to what they were (an alias taken over from another file
  returns to it). The staged file is synced to disk before its row is stored, so
  a power loss can't leave a row for an empty file; the rename into place and
  its folder are synced right after the row, so a power loss in between can
  leave a row without a file (a re-upload repairs it).
- A request without a vault id (no `obs-id`, parameter or body id) made the
  vault-scoped endpoints work on the owner's own folders: the publish file
  endpoints on the whole `published/<owner>` folder (an upload with
  `other-vault/x.md` wrote into another vault of the owner under no vault's row,
  a remove deleted such a file), the options, slug and password endpoints on
  `publish_meta/<owner>` itself. They now answer 403. (The publish file views
  also answer 400 if they are ever called without one.)
- An upload is written to a temporary file (`publish_uploads/.upload-*` in the
  data directory, outside every served folder; ones a killed process left are
  swept after a day), the row and its aliases are stored in one transaction,
  and only then is the file renamed into place. A disk that fills up midway, or
  a failed insert, leaves the published tree as it was: no truncated new file
  (which the page route served), no half-overwritten or unrecorded published
  one, no new empty folders. Uploads of one path run one at a time (in their
  own lock namespace, so they don't wait for the sync service or a purge).
  `metadata_cache.json` and the other publish metadata files are written
  atomically, and the cache's read-modify-write is serialized per vault, so
  uploads of different paths at once no longer drop each other's entries. A
  cache that can't be parsed is kept as `metadata_cache.json.corrupt-<ms>` (never
  cleaned up: delete it by hand once checked; likewise a `.<hex>.tmp` that a
  kill during a save left in the folder, and, where `published/` is a mount of
  its own, a `.upload-<hex>` in the vault's folder, which is never listed,
  served or downloaded, and a file of that name can't be uploaded) instead of being replaced by a
  one-entry cache; a cache that can't be updated is logged and no longer fails
  an upload that is already published (it is refreshed inside the path lock,
  and never brings back the entry of a file a concurrent removal just deleted),
  nor is a removal that already deleted
  the file. The old spellings of a file are cleared after the file is in place,
  and a failure there is logged only. Removing a file
  that a concurrent removal already deleted still clears its rows (it answered
  500 and left them).
- A vault id or owner that wasn't a plain folder name reached other owners'
  folders. On the authenticated publish endpoints the id came from the
  `obs-id` header, a parameter or the body (an id like `../bob/v` listed,
  uploaded to, removed from or downloaded from another owner's vault); on the
  public page route the owner and vault came from the URL (`..` as either let
  anyone read any file under the data directory). Such ids (and, on CUBRID, ones ending in a space) are now refused
  before any lookup: 403 on the authenticated endpoints, 404 on the public page.
- The slug lookup (`publish_slugs`) took each vault id from the request body
  as a path: an id like `../bob/v` read another owner's `site.json`, and every
  id, however unknown, created a folder under `publish_meta`. It now accepts
  at most 1000 ids (400 for more, or for a non-list) and creates nothing; an id
  that isn't a plain folder name is answered as itself without a lookup, and the
  other ids are still served. A publish metadata file holding the wrong JSON type
  (`[]` for `site.json`) reads as empty instead of crashing its readers, except
  `passwords.json`: an unreadable or wrong-typed one makes the password list
  answer 500 instead of reading as empty. The
  views that change `passwords.json`, `shares.json`, `site.json` or
  `options.json` keep a damaged file aside as `<name>.corrupt-<ms>` and start
  from an empty one, so the owner can set the passwords again through the API (a
  password deletion on a damaged file answers 500, as the list does, so it can't
  silently empty the list). Note that the server does not check site
  passwords when it serves a page: `passwords.json` is only stored and listed
  (the same as before this release).
- A path that isn't text, contains a NUL or a lone surrogate or a name too long
  for the disk, or a body that isn't a JSON object, answers 400 on upload,
  remove and download instead of a 500 (the public site lookup reads such a
  body as empty and uses its `slug` parameter, answering 400 only without
  one); a page
  request with such a path answers 404. A refused upload leaves no empty
  folders behind.
- If an older version's upload of `.` left a regular file where the vault's
  published folder belongs, the next upload moves it aside (to
  `<vault>.not-a-folder-<ms>-<id>`) and publishes normally, also when several
  uploads arrive at once; it used to fail every upload of the vault. The moved
  file is kept, never cleaned up: remove it by hand once checked.

### Changed

- **The profile email can't be changed.** `POST /api/user/profile/update` now keeps the
  email set when the account was created (a request that repeats it or leaves it out still
  updates the name and the password; a different one is a 400 that changes nothing). Vault
  shares and site invitations match the caller's email, which a user could change to someone
  else's invited address without proof. There is no admin screen that changes it either, for
  now; the dashboard's email field is read-only, and an account without an email can again
  save its name. Spec: `docs/specs/profile-email-locked.md`.
- **A note changed by an MCP tool is pushed live.** `write_note`, `delete_note` and
  `rename_note` now call the same `ChangeNotifier` the sync service uses once the change is
  saved (a rename sends the old path's deletion, then the new path), so devices connected to
  the vault see it at once instead of at their next sync. A failing notification is logged and
  never changes the tool's result. Spec: `docs/specs/mcp-live-change-notify.md`.
- **A note's version history is kept in the database.** The bytes of each history version
  of a note (`.md`) are a row of the new `history_contents` table (created at startup,
  nothing existing is altered); `file_history.backup_file_path` of such a row is
  `db:<token>`. The old design hard-linked a `.bak` file per version, which changed with
  the live file when something outside the server edited it in place, and made the
  database and the `history/` folder two things to keep in step. Only notes are
  versioned now (attachments, images and PDFs have no history), and only up to 8 MiB
  (the MariaDB packet limit): a bigger note syncs as usual without a history version.
  Writers (sync upload and dedup, the first scan, deletes, the MCP tools) put the version
  in the same commit as the metadata, so a failed commit leaves neither a row nor an
  orphan file; a delete whose history row can't be written after the file is gone saves
  the bytes to `data_dir/history/` and logs the name. History from older releases stays
  readable from its files; `uv run server --migrate-history-to-db` moves the notes'
  into the database once (it leaves the `.bak` files). CUBRID stores the bytes as base64
  in a `VARCHAR` (its BLOB hangs on a plain insert); MariaDB uses `LONGBLOB`, PostgreSQL
  `BYTEA`.

- **Upgrade note: the server never converts an existing database in place.** At
  startup it only checks that the key and path columns compare exactly
  (PostgreSQL `COLLATE "C"`, CUBRID `utf8_bin`, MySQL/MariaDB `VARBINARY`) and,
  if one doesn't, refuses to start (`SchemaUpgradeRequired`) and names the
  columns. Upgrade by a one-time backup and reload: create the new schema in an
  empty database with `server --init-schema-only` (it seeds nothing), load the
  data, then start as usual (see the README).
- Paths compare exactly on every database, and MySQL/MariaDB store key and path
  columns as `VARBINARY`. A conditional delete in the sync service (a delete
  applies only to the version the client saw) and a backup before every delete
  (a delete without a backup is refused) protect against lost files; emptying a
  vault is for its owner only. SQLite opens a connection per use with WAL, and
  writers queue on the busy timeout; it is meant for personal and test use, and a
  multi-user server should use PostgreSQL or MariaDB.
- What is published is what has a row. The public page (note, permalink, alias,
  `_raw/`, `_cache.json`, `_search`), the file listing and the download serve a
  file only when the vault has a row for it; a file on the disk without one
  (what an older failed upload could leave) is no longer served, listed or
  searchable, and a row whose file is gone is listed no more than before. A file
  published by an older upload under another spelling of its path (`./b.md`) is
  still served. Re-upload a note that was only ever on the disk.
- Every publish endpoint takes its paths from one module
  (`pumice_server/publish_paths.py`): the vault's folder from an owner and a
  vault id that are plain folder names, the file from a path that is text,
  within the disk's limits, not a staged upload name and inside the folder
  (also after resolving symbolic links). A test reads `web.py` and fails when a
  publish view joins a path under the published folder on its own again. A
  removal and an upload of one path take the same lock.

## [0.2.11] - 2026-11-06

### Changed

- `bookmarks.json` and `community-plugins.json` are now merged on the server
  (3-way, using the `baseHash` the client sends with `push_req`) instead of the
  later upload overwriting the earlier one. The merged version is broadcast to
  every connected device, including the uploader. Deletions are preserved
  (merge bases are kept for 180 days); a device without a known base merges as
  a union. Clients that do not send `baseHash` keep the old overwrite behavior.

## [0.2.10] - 2026-10-07

### Fixed

- Queries that compared boolean columns with `IS 0` / `IS 1` (`is_(False)`,
  `is_(True)`) failed on CUBRID with a syntax error, which made every upload
  that needed a content-hash lookup fail. They now use `== false()` /
  `== true()`.

## [0.2.9] - 2026-08-15

### Added

- A single persistent WebSocket sync connection (`/ws`) modeled on Obsidian
  core Sync's own protocol (reverse-engineered from the shipped app for
  design/behavior reference only, never copied) replaces gRPC-Web, SSE, and
  protobuf entirely. JSON text frames for control messages, raw binary
  frames for file content.
- Upload/download/history-version-download binary streaming over WS, with an
  explicit `stream_end` signal so the client always knows when a streaming
  request is fully done, including when the server silently skips a
  requested path that doesn't exist.
- Per-connection requests are serialized one at a time (dropped the earlier
  `requestId` multiplexing) to match Obsidian core's own client exactly.
  Reconnects resume via a `lastKnownChangeId` baseline: the server streams
  just the intervening changes instead of a full rescan, backed by a new
  append-only `vault_change_log` journal wired into every file-metadata
  mutation site (including MCP's `write_note`/`delete_note`/`rename_note`).
- File pushes go through a single `push_req` op with content-hash dedup: if
  the exact content already lives elsewhere in the vault, the server
  hard-links/copies it onto the new path without asking for any bytes,
  matching Obsidian core's own `push` op.
- `size`/`purge`/`usernames` WS ops (no REST equivalent existed for the
  first two); `PurgeVault` now leaves a tombstone per live path so a stale
  client isn't told nothing changed.
- Per-file metadata (not just a bare "something changed" flag) carried in
  change-push notifications, and a per-file upload size cap
  (`maxFileSizeBytes`, default 2 GiB) enforced before any disk work.
- `pytest-cov`, with core `repository.py`/`service.py`/`ws_sync_resource.py`
  coverage driven from 71-85% to 99-100% (109 new tests).
- Server-side publish plugins: a discover/enable/run lifecycle for extending
  what a published page can render. A plugin is a normal Python package
  declared as a build-time dependency (no runtime install, no admin upload
  flow) that resolves its own embed syntax on the processed markdown, without
  the core ever needing to know what that syntax is. See
  `docs/PLUGIN_DEVELOPMENT.md` for the full guide.
- Plugin enablement is scoped per vault, not per account — the same way
  Obsidian itself scopes plugins per vault. Managed self-service from the
  vault owner's Publish tab.
- A generic, per-vault `plugin_config` store: a plugin can optionally declare
  a `CONFIG_FIELDS` schema so the Publish tab renders a real labeled settings
  form (text/password fields) instead of a raw JSON textarea, without the
  core knowing what any of the fields mean. Stored encrypted at rest
  (`PLUGIN_CONFIG_ENCRYPTION_KEY`); password-typed values are never sent back
  to the browser once saved.
- Plugin resolve results are cached to disk, keyed by (owner, vault, plugin,
  content, config) — survives restarts, is warmed eagerly right after a note
  is published (so the first real visitor never waits on a plugin's own
  external dependency), and is skipped whenever a plugin's output is
  identical to its input, so a transient failure self-heals on the next
  view/upload instead of being permanently cached as if it were a real
  result.
- Optional plugin autofill: a plugin can declare which of its own
  vault-relative files it wants read (e.g. another plugin's already-synced,
  non-secret settings file) and a function to turn their contents into
  suggested config values, so the vault owner isn't stuck hand-copying data
  that's already sitting in their own vault. Password-typed fields are always
  stripped from suggestions server-side, regardless of what a plugin returns.
- `docs/PLUGIN_DEVELOPMENT.md` (and `.ko.md`): the canonical guide for
  building a server plugin — the `resolve()` contract, config, autofill,
  caching behavior and what it means for how you write a plugin, testing,
  and a pre-ship checklist.
- MCP OAuth 2.1 browser-auth flow, so an MCP client (Claude Code/Desktop)
  can connect with just the server URL — the flow is a thin browser-consent
  wrapper around minting an ordinary, already-existing device token, not a
  parallel credential system.
- Static assets (`dashboard.js`, `login.js`) are now served with a
  cache-busting version query string derived from the file's own mtime, so
  an edit is always picked up on next page load without needing a hard
  refresh.

### Changed

- Every `SyncServiceServicer` RPC method (`Delta`/`Upload`/`Download`/
  `DownloadHistoryVersion`/`GetFileHistory`/`RestoreHistoryVersion`) now
  speaks plain `wire_types` dataclasses instead of protobuf `sync_pb2`
  messages, so it can run unmodified over both the (now removed) gRPC-Web
  path and the new WS path during the migration.
- `GetFileHistory`/`DownloadHistoryVersion`/`RestoreHistoryVersion` fully
  migrated off REST onto WS.
- All HTML moved out of `web.py` into Jinja2 templates.
- Server-side i18n migrated from a custom JSON-based system to Babel/gettext.
  Message ids are unchanged (the existing dotted keys), so no call site had
  to change; the fallback locale is now English instead of Korean.

### Removed

- The now-dead gRPC-Web/SSE/protobuf stack (`grpc_web_resource.py`,
  `streaming_upload_resource.py`, `watch_resource.py`, `streaming.py`,
  `sync_pb2*.py`) and the `grpcio`/`protobuf` dependencies, now that every
  RPC path runs over WS.
- The duplicate REST history endpoints and the admin streaming-stats
  endpoint (its counters were only ever incremented by the just-removed
  streaming-upload code).
- The old batch-oriented `upload_begin`/`file_chunk_header`/`file_chunk_eof`/
  `upload_ack` upload path (`UploadFiles`/`_finalize_uploaded_file` and
  ~700 lines of dedicated tests), superseded by the unified `push_req` op.

### Fixed

- A path-traversal vulnerability in `RestoreHistoryVersion`: a relative
  `..` in the restore target path could escape the vault directory because
  the escape check compared against the unresolved joined path instead of
  its `os.path.abspath()`'d form.
- Data loss / missing-table bugs in the owner-scoped and plugin-enablement
  schema migrations: both used to `DROP` the old table before recreating
  it, so a failure partway through could permanently lose rows or leave the
  table missing entirely. Fixed via a rename-aside pattern that never drops
  the original until its replacement is fully built and populated.
- `Delta` crashing on a tombstone the client hasn't caught up to yet (a
  dict-shape mismatch between a raw DB row and the 5-key shape every other
  merged-files entry uses).
- `GetFileHistory` was missing the `deleted`/`related_path` fields even
  though the DB columns existed, which would have broken the client's
  deletion/rename markers once it moved off REST.
- MCP's `write_note`/`delete_note`/`rename_note` mutated `file_metadata`
  outside the normal service path with no journal entry — `rename_note` in
  particular relabeled a row's path via an in-place `UPDATE`, so an
  MCP-driven rename was completely invisible to reconnect catch-up.
- A regression introduced while unifying the upload path: the per-file
  `maxFileSizeBytes` rejection was dropped, letting a client push an
  arbitrarily large file without any server-side size check.
- A server upgrading past the introduction of vault-scoped plugin enablement
  would crash on startup (and on every subsequent plugin-list request) with
  `no such column: plugin_enablement.vault_id` — the table's schema changed
  but nothing migrated a pre-existing database. Now migrated automatically on
  startup; old (unrecoverable, since the old schema had no vault information
  at all) enablement rows are dropped rather than guessed at.
- The plugin config settings modal was missing the `common.button_save`
  translation key entirely (showing the literal key name instead of
  "Save"/"저장"), and its save button lived inside the scrollable content
  area, requiring a scroll to reach once a plugin had enough fields or
  autofill suggestions to overflow the fixed-height panel. Save now lives in
  the modal's fixed footer next to Close, and the modal's content area sizes
  to the viewport (`70vh`) instead of a fixed `420px`.
