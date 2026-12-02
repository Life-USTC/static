"""Open SQLite snapshot files with the settings required by the publisher."""

import sqlite3
from pathlib import Path
from typing import cast

from sqlalchemy import Connection, Engine, create_engine, event
from sqlalchemy.engine import URL


def open_engine(
    path: Path | str, *, read_only: bool = False, foreign_keys: bool = True
) -> Engine:
    if read_only:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        engine = create_engine(
            "sqlite://", creator=lambda: sqlite3.connect(uri, uri=True)
        )
    else:
        engine = create_engine(URL.create("sqlite", database=str(path)))

    @event.listens_for(engine, "connect")
    def configure(connection: sqlite3.Connection, _record: object) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute(
                "PRAGMA foreign_keys = ON"
                if foreign_keys
                else "PRAGMA foreign_keys = OFF"
            )
            if not read_only:
                cursor.execute("PRAGMA journal_mode = DELETE")
                cursor.execute("PRAGMA synchronous = FULL")
        finally:
            cursor.close()

    return engine


def sqlite_driver(connection: Connection) -> sqlite3.Connection:
    return cast(sqlite3.Connection, connection.connection.driver_connection)


def begin_sqlite_transaction(connection: Connection) -> None:
    # The sqlite3 legacy transaction mode does not begin on SELECT or SAVEPOINT.
    if not sqlite_driver(connection).in_transaction:
        connection.exec_driver_sql("BEGIN")
