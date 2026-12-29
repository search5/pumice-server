"""Startup decisions that don't need the reactor (kept apart from main.py, which installs it on
import): argument parsing, the schema-only mode, and seeding the first admin account."""

import argparse
import hashlib
import logging
import os
import sys

logger = logging.getLogger("pumice_server.main")


def parse_args(argv=None):
    env_http_port = int(os.getenv("HTTP_PORT", "8080"))
    env_data_dir = os.path.expanduser(os.getenv("DATA_DIR", "~/.obsidian-sync-server"))
    env_db_type = os.getenv("DB_TYPE", "sqlite")
    parser = argparse.ArgumentParser(description="Obsidian gRPC Sync Server")
    parser.add_argument("--http-port", type=int, default=env_http_port, help="HTTP/Pyramid server port")
    parser.add_argument("--data-dir", type=str, default=env_data_dir, help="Data directory")
    parser.add_argument("--db-type", type=str, default=env_db_type,
                        choices=["sqlite", "mysql", "mariadb", "postgresql", "cubrid"],
                        help="Database backend type")
    parser.add_argument("--init-schema-only", action="store_true",
                        help="Create this version's schema in an empty database and exit -- seeds nothing "
                             "(no admin row), so a data-only dump of an older version can be loaded into it")
    parser.add_argument("--migrate-history-to-db", action="store_true",
                        help="Move the notes' (.md) history versions that an older release kept as .bak files "
                             "into the database, then exit. The .bak files are left in place (delete them once "
                             "the history is checked); other files' old versions stay readable from their files")
    return parser.parse_args(argv)


def prepare(args, repository) -> bool:
    """After the repository (and its schema) exists: whether to go on serving. The schema-only mode
    stops here without seeding anything. A normal start makes sure the admin account exists."""
    if args.init_schema_only:
        logger.info("Schema created (--init-schema-only): nothing seeded, not serving.")
        return False
    if args.migrate_history_to_db:
        from .history_store import migrate_history_to_db
        counts = migrate_history_to_db(repository)
        logger.info("History migration finished: %(moved)d moved, %(missing)d without a file, "
                    "%(too_big)d too big, %(other)d not notes, %(already)d already in the database, "
                    "%(failed)d failed", counts)
        return False
    # An admin account must exist from the moment the server is deployed -- there's no
    # self-service signup (accounts are only ever created by an admin, via
    # POST /api/admin/users/create), so without this there would be no way to log in at all.
    admin_user = os.getenv("ADMIN_USER")
    admin_password = os.getenv("ADMIN_PASSWORD")
    if not admin_user or not admin_password:
        logger.error(
            "ADMIN_USER and ADMIN_PASSWORD must both be set before the server can start -- "
            "there is no other way to provision the first account. Set them in .env and restart."
        )
        sys.exit(1)
    if not repository.get_user_by_username(admin_user):
        salt = os.urandom(16)
        key = hashlib.pbkdf2_hmac('sha256', admin_password.encode('utf-8'), salt, 100000)
        created = repository.create_user(
            username=admin_user,
            password_hash=salt.hex() + ":" + key.hex(),
            name="System Admin",
            email=admin_user,
            is_admin=True,
        )
        if not created:
            logger.error(
                f"Could not create the admin user '{admin_user}': ADMIN_USER must be a plain name "
                "(not '.' or '..', no path separator or NUL, not a reserved name; on CUBRID also no "
                "trailing space). Fix it in .env and restart."
            )
            sys.exit(1)
        logger.info(f"Initialized admin user '{admin_user}' in database.")
    return True
