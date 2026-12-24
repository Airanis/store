"""Migrations: changes to existing data or schema, applied once per database, in order.

New tables come from the models by themselves. A migration is for the rest: a column added to an existing table,
data renamed or moved. Register one with @migration("2027-01-15-what-it-does"); it receives a SQLAlchemy connection
inside a transaction and is recorded in applied_migrations once it succeeds. Deployments can register their own
from an extension module (see app.create_app, `extensions`).
"""
from __future__ import annotations

import logging
import time
from typing import Callable

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger("airanis.store.migrations")
MIGRATIONS: list[tuple[str, Callable[[Connection], None]]] = []


def migration(migration_id: str):
    def register(fn: Callable[[Connection], None]):
        if any(mid == migration_id for mid, _ in MIGRATIONS):
            raise ValueError(f"migration {migration_id!r} registered twice")
        MIGRATIONS.append((migration_id, fn))
        return fn
    return register


def add_missing_columns(connection: Connection, table: str, columns: dict[str, str]) -> None:
    """ALTER TABLE … ADD COLUMN for each column the table lacks (columns: name -> SQL type and default)."""
    present = {c["name"] for c in inspect(connection).get_columns(table)}
    for name, ddl in columns.items():
        if name not in present:
            connection.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")


def run(engine: Engine) -> list[str]:
    applied = []
    with engine.begin() as connection:
        done = {row[0] for row in connection.execute(text("SELECT id FROM applied_migrations"))}
    for migration_id, fn in MIGRATIONS:
        if migration_id in done:
            continue
        with engine.begin() as connection:
            fn(connection)
            connection.execute(text("INSERT INTO applied_migrations (id, applied_at) VALUES (:id, :at)"),
                               {"id": migration_id, "at": time.time()})
        logger.info("migration applied: %s", migration_id)
        applied.append(migration_id)
    return applied


@migration("2026-12-10-miniapp-access-columns")
def _miniapp_access_columns(connection: Connection) -> None:
    """Databases created before allowed_profiles/allowed_users existed."""
    add_missing_columns(connection, "miniapp_catalog", {
        "visibilite_json": "TEXT NOT NULL DEFAULT ''",
        "allowed_profiles_json": "TEXT NOT NULL DEFAULT ''",
        "allowed_users_json": "TEXT NOT NULL DEFAULT ''",
    })


@migration("2026-12-11-known-user-profile")
def _known_user_profile(connection: Connection) -> None:
    """Profile of each known user, for work done without a request (scheduled tasks)."""
    add_missing_columns(connection, "known_users", {"profile": "TEXT NOT NULL DEFAULT ''"})


@migration("2026-12-24-known-user-cut")
def _known_user_cut(connection: Connection) -> None:
    """People whose access an administrator cut."""
    add_missing_columns(connection, "known_users", {"cut": "BOOLEAN NOT NULL DEFAULT 0"})
