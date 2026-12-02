from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Connection

from src.sqlite_backend import open_engine


@contextmanager
def snapshot_connection(
    path: Path, *, read_only: bool = False, foreign_keys: bool = True
) -> Generator[Connection]:
    engine = open_engine(path, read_only=read_only, foreign_keys=foreign_keys)
    try:
        with engine.connect() as db:
            yield db
    finally:
        engine.dispose()


def attach_snapshot(db: Connection, source: Path) -> None:
    db.exec_driver_sql("ATTACH DATABASE ? AS incoming", (str(source),))


def check_foreign_keys(db: Connection, message: str) -> None:
    if db.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
        raise ValueError(message)


def check_snapshot_integrity(db: Connection) -> None:
    if db.exec_driver_sql("PRAGMA quick_check").first() != ("ok",):
        raise ValueError("Invalid SQLite snapshot")


def vacuum_snapshot(db: Connection) -> None:
    db.commit()
    db.exec_driver_sql("VACUUM")
