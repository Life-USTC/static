from __future__ import annotations

from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Any, TypeIs, Union, cast, get_args, get_origin

from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import BaseModel, RootModel
from sqlalchemy import (
    REAL,
    Column,
    Float,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    Table,
    Text,
    delete,
    event,
    func,
    inspect,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, registry
from sqlalchemy.types import TypeEngine, UserDefinedType

from .models.api.base import UpstreamSnapshotModel
from .sqlite_backend import begin_sqlite_transaction, open_engine, sqlite_driver

if TYPE_CHECKING:
    import sqlite3

SCHEMA_VERSION = 6
SNAPSHOT_FILENAME = "life-ustc-static.sqlite"
GUESSES_FILENAME = "life-ustc-static-guesses.sqlite"

Scalar = str | int | float | bool
JsonScalar = str | int | float | bool | None
JsonValue = Mapping[str, object] | list[object] | JsonScalar


class SQLiteNumeric(UserDefinedType[int | float]):
    """Keep SQLite's numeric affinity, including exact integer binding."""

    cache_ok = True

    def get_col_spec(self, **_kwargs: Any) -> str:
        return "NUMERIC"


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    type_: type[TypeEngine[Any]]
    nullable: bool = True

    def column(self, name: str) -> Column[Any]:
        return Column(name, self.type_(), nullable=self.nullable)


INT = ColumnSpec(Integer)
REQUIRED_INT = ColumnSpec(Integer, nullable=False)
TEXT = ColumnSpec(Text)
REQUIRED_TEXT = ColumnSpec(Text, nullable=False)
NUMERIC = ColumnSpec(SQLiteNumeric)
REAL_NUMBER = ColumnSpec(REAL)


def _column_type(annotation: object) -> ColumnSpec:
    annotation = _unwrap_optional(annotation)
    if annotation is bool or annotation is int:
        return INT
    if annotation is float:
        return REAL_NUMBER
    if get_origin(annotation) in {UnionType, Union} and set(get_args(annotation)) - {
        NoneType
    } == {int, float}:
        return NUMERIC
    return TEXT


def _unwrap_optional(annotation: object) -> object:
    origin = get_origin(annotation)
    if origin in {UnionType, Union}:
        args = [arg for arg in get_args(annotation) if arg is not NoneType]
        if len(args) == 1:
            return args[0]
    return annotation


def _list_item_annotation(annotation: object) -> object | None:
    annotation = _unwrap_optional(annotation)
    if get_origin(annotation) is list:
        args = get_args(annotation)
        return args[0] if args else str
    return None


def _is_model_annotation(annotation: object) -> TypeIs[type[BaseModel]]:
    annotation = _unwrap_optional(annotation)
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _field_external_name(field_name: str, field: object) -> str:
    alias = getattr(field, "alias", None)
    return alias or field_name


def _scalar_value(value: object) -> object:
    if isinstance(value, bool):
        return int(value)
    return value


def _json_column_type(value: object) -> ColumnSpec:
    if isinstance(value, int):
        return INT
    if isinstance(value, float):
        return REAL_NUMBER
    return TEXT


class SQLiteModelStore:
    def __init__(self, path: Path | str, *, reset: bool = True):
        self.path = path
        if path != ":memory:":
            self.path = Path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if reset and self.path.exists():
                self.path.unlink()

        self.engine = open_engine(self.path)
        self.session = Session(self.engine, expire_on_commit=False)
        self._uses_raw_fixtures = False
        self._clear_schema()
        event.listen(self.session, "after_soft_rollback", self._after_rollback)
        self._create_base_schema()

    @property
    def conn(self) -> sqlite3.Connection:
        """Independent SQLite fixture assertions can share this transaction."""
        self._uses_raw_fixtures = True
        return sqlite_driver(self.session.connection())

    def _clear_schema(self) -> None:
        self._registry = registry(metadata=MetaData())
        self._models: dict[str, type[Any]] = {}
        self._names: set[str] | None = None
        self._fetch_tables: set[str] | None = None

    def _after_rollback(self, _session: Session, _transaction: object) -> None:
        # A rolled-back ALTER or CREATE may have changed the reflected schema.
        self._clear_schema()

    def close(self) -> None:
        try:
            self.session.commit()
        finally:
            self.session.close()
            self._registry.dispose()
            self.engine.dispose()

    @contextmanager
    def transaction(self) -> Generator[None]:
        try:
            yield
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise

    @contextmanager
    def savepoint(self) -> Generator[None]:
        begin_sqlite_transaction(self.session.connection())
        with self.session.begin_nested():
            yield

    def _table_names(self) -> set[str]:
        if self._names is None or self._uses_raw_fixtures:
            self._names = set(inspect(self.session.connection()).get_table_names())
        return self._names

    def table(self, name: str) -> Table:
        table = self._registry.metadata.tables.get(name)
        if table is None:
            table = Table(
                name,
                self._registry.metadata,
                autoload_with=self.session.connection(),
                resolve_fks=False,
            )
            # Reflected NUMERIC columns keep the legacy driver binding behavior.
            for column in table.c:
                if isinstance(column.type, Numeric) and not isinstance(
                    column.type, Float
                ):
                    column.type = SQLiteNumeric()
            self._map_table(table)
        return table

    def _map_table(self, table: Table) -> None:
        if len(table.primary_key):
            model = type(f"Row_{table.name}", (), {})
            self._registry.map_imperatively(model, table)
            self._models[table.name] = model

    def model(self, name: str) -> type[Any]:
        self.table(name)
        return self._models[name]

    def register_table(self, name: str, *columns: Any, **options: Any) -> Table:
        if self.has_table(name):
            return self.table(name)
        table = Table(name, self._registry.metadata, *columns, **options)
        table.create(self.session.connection())
        self._table_names().add(name)
        if self._fetch_tables is not None and "fetch_id" in table.c:
            self._fetch_tables.add(name)
        self._map_table(table)
        return table

    def _create_base_schema(self) -> None:
        self.register_table(
            "metadata",
            Column("key", Text, primary_key=True, nullable=True),
            Column("value", Text, nullable=False),
        )
        self.register_table(
            "upstream_fetches",
            Column("id", Integer, primary_key=True, nullable=True),
            Column("source", Text, nullable=False),
            Column("method", Text, nullable=False),
            Column("url", Text, nullable=False),
            Column("context", Text),
            Column("ok", Integer, nullable=False),
            Column("error", Text),
            Column("fetched_at", Text, nullable=False),
            sqlite_autoincrement=True,
        )
        self.register_table(
            "jw_room_types",
            Column("id", Integer, primary_key=True, nullable=False),
            Column("semester_id", Text, primary_key=True, nullable=False),
            Column("code", Text, nullable=False),
            Column("nameZh", Text, nullable=False),
            Column("nameEn", Text),
            Column(
                "fetch_id", Integer, ForeignKey("upstream_fetches.id"), nullable=False
            ),
        )
        self.put_metadata(
            {
                "schema_version": SCHEMA_VERSION,
                "generated_at": datetime.now(UTC).isoformat(),
            }
        )

    def delete_fetches(self, fetch_ids: list[int]) -> None:
        if not fetch_ids:
            return

        for table_name in self._tables_with_column("fetch_id"):
            table = self.table(table_name)
            self.session.execute(delete(table).where(table.c.fetch_id.in_(fetch_ids)))
        fetch = self.model("upstream_fetches")
        self.session.execute(delete(fetch).where(fetch.id.in_(fetch_ids)))

    def has_table(self, table: str) -> bool:
        return table in self._table_names()

    def _tables_with_column(self, column_name: str) -> list[str]:
        if (
            column_name == "fetch_id"
            and self._fetch_tables is not None
            and not self._uses_raw_fixtures
        ):
            return sorted(self._fetch_tables)
        tables = inspect(self.session.connection()).get_multi_columns()
        names = {
            name
            for (_, name), columns in tables.items()
            if any(column["name"] == column_name for column in columns)
        }
        if column_name == "fetch_id":
            self._fetch_tables = names
        return sorted(names)

    def record_fetch(
        self,
        *,
        source: str,
        method: str,
        url: str,
        context: Mapping[str, Scalar | None] | None = None,
        ok: bool = True,
        error: str | None = None,
        fetched_at: str | None = None,
    ) -> int:
        # Detached collectors can finish well before the snapshot is assembled.
        if fetched_at is None:
            fetched_at = datetime.now(UTC).isoformat()
        elif datetime.fromisoformat(fetched_at).tzinfo is None:
            raise ValueError("Fetch timestamp must include a timezone")
        fetch = self.model("upstream_fetches")(
            source=source,
            method=method,
            url=url,
            context=(
                "&".join(
                    f"{key}={value}" for key, value in sorted((context or {}).items())
                )
                if context
                else None
            ),
            ok=int(ok),
            error=error,
            fetched_at=fetched_at,
        )
        self.session.add(fetch)
        self.session.flush()
        return int(fetch.id)

    def put_metadata(self, items: Mapping[str, str | int]) -> None:
        if items:
            table = self.table("metadata")
            statement = sqlite_insert(table)
            self.session.execute(
                statement.on_conflict_do_update(
                    index_elements=[table.c.key],
                    set_={"value": statement.excluded.value},
                ),
                [{"key": key, "value": str(value)} for key, value in items.items()],
            )

    def update_table_counts(self, tables) -> None:
        self.put_metadata(
            {
                f"{table}_count": self.session.execute(
                    select(func.count()).select_from(self.table(table))
                ).scalar_one()
                for table in tables
            }
        )

    def delete_source_fetches(self, source: str, *, context: str | None = None) -> None:
        fetch = self.model("upstream_fetches")
        statement = select(fetch.id).where(fetch.source == source)
        if context is not None:
            statement = statement.where(fetch.context == context)
        self.delete_fetches(list(self.session.scalars(statement)))

    def store_fetched_response(
        self,
        source: str,
        url: str,
        response: BaseModel,
        *,
        method: str = "GET",
        context: Mapping[str, Scalar | None] | None = None,
        row_context: Mapping[str, Scalar | None] | None = None,
    ) -> int:
        """Write a successful request and its rows in the caller's transaction."""
        fetch_id = self.record_fetch(
            source=source, method=method, url=url, context=context
        )
        return self.store_response(
            table_name=source, response=response, fetch_id=fetch_id, context=row_context
        )

    def register_response_model(
        self,
        *,
        table_name: str,
        response_model: type[BaseModel],
    ) -> None:
        self._ensure_response_schema(
            table_name,
            response_model,
            base_columns={"fetch_id": REQUIRED_INT},
            model_stack=(),
        )

    def store_response(
        self,
        *,
        table_name: str,
        response: BaseModel,
        fetch_id: int,
        context: Mapping[str, Scalar | None] | None = None,
    ) -> int:
        context = context or {}

        if isinstance(response, RootModel):
            root = response.root
            if isinstance(root, list):
                count = 0
                for position, item in enumerate(root):
                    if isinstance(item, BaseModel):
                        self._insert_model(
                            table_name,
                            item,
                            fetch_id=fetch_id,
                            context=context,
                            position=position,
                        )
                        count += 1
                return count
            if isinstance(root, BaseModel):
                self._insert_model(table_name, root, fetch_id=fetch_id, context=context)
                return 1
            return 0

        self._insert_model(table_name, response, fetch_id=fetch_id, context=context)
        return 1

    def store_json_response(
        self,
        *,
        table_name: str,
        payload: JsonValue,
        fetch_id: int,
        context: Mapping[str, Scalar | None] | None = None,
    ) -> int:
        return self._insert_json_value(
            table_name,
            payload,
            fetch_id=fetch_id,
            context=context or {},
        )

    def _ensure_response_schema(
        self,
        table_name: str,
        model_type: type[BaseModel],
        *,
        base_columns: Mapping[str, ColumnSpec],
        model_stack: tuple[type[BaseModel], ...],
    ) -> None:
        if issubclass(model_type, RootModel):
            root_annotation = model_type.model_fields["root"].annotation
            item_annotation = _list_item_annotation(root_annotation)
            if item_annotation is not None:
                self._ensure_annotation_schema(
                    table_name,
                    item_annotation,
                    base_columns={
                        **base_columns,
                        "position": REQUIRED_INT,
                    },
                    model_stack=model_stack,
                )
                return

            self._ensure_annotation_schema(
                table_name,
                root_annotation,
                base_columns=base_columns,
                model_stack=model_stack,
            )
            return

        self._ensure_model_schema(
            table_name,
            model_type,
            base_columns=base_columns,
            model_stack=model_stack,
        )

    def _ensure_annotation_schema(
        self,
        table_name: str,
        annotation: object,
        *,
        base_columns: Mapping[str, ColumnSpec],
        model_stack: tuple[type[BaseModel], ...],
    ) -> None:
        annotation = _unwrap_optional(annotation)
        if _is_model_annotation(annotation):
            self._ensure_model_schema(
                table_name,
                annotation,
                base_columns=base_columns,
                model_stack=model_stack,
            )
            return

        self._ensure_table(
            table_name,
            {
                **base_columns,
                "value": _column_type(annotation),
            },
        )

    def _ensure_model_schema(
        self,
        table_name: str,
        model_type: type[BaseModel],
        *,
        base_columns: Mapping[str, ColumnSpec],
        model_stack: tuple[type[BaseModel], ...],
    ) -> None:
        scalar_columns = dict(base_columns)
        if issubclass(model_type, UpstreamSnapshotModel):
            scalar_columns["payload_json"] = REQUIRED_TEXT
        nested_items: list[tuple[str, object, bool]] = []
        include_nested = model_type not in model_stack

        for field_name, field in model_type.model_fields.items():
            external_name = _field_external_name(field_name, field)
            annotation = field.annotation
            list_item = _list_item_annotation(annotation)

            if list_item is not None:
                if include_nested:
                    nested_items.append((external_name, list_item, True))
                continue

            if _is_model_annotation(annotation):
                if include_nested:
                    nested_items.append((external_name, annotation, False))
                continue

            scalar_columns[external_name] = _column_type(annotation)

        self._ensure_table(table_name, scalar_columns)

        if not include_nested:
            return

        next_stack = (*model_stack, model_type)
        for field_name, annotation, is_list in nested_items:
            child_base_columns = {
                "fetch_id": REQUIRED_INT,
                "parent_store_id": REQUIRED_INT,
            }
            if is_list:
                child_base_columns["position"] = REQUIRED_INT
            self._ensure_annotation_schema(
                f"{table_name}_{field_name}",
                annotation,
                base_columns=child_base_columns,
                model_stack=next_stack,
            )

    def _ensure_table(
        self, table_name: str, columns: Mapping[str, ColumnSpec]
    ) -> Table:
        table = self._registry.metadata.tables.get(table_name)
        if table is None:
            if not self.has_table(table_name):
                return self.register_table(
                    table_name,
                    Column("store_id", Integer, primary_key=True, nullable=True),
                    *(
                        spec.column(name)
                        for name, spec in columns.items()
                        if name != "store_id"
                    ),
                    sqlite_autoincrement=True,
                )
            table = self.table(table_name)

        missing = [
            (name, spec) for name, spec in columns.items() if name not in table.c
        ]
        if missing:
            migration = Operations(
                MigrationContext.configure(self.session.connection())
            )
            mapper = inspect(self.model(table_name))
            for name, spec in missing:
                column = spec.column(name)
                migration.add_column(table_name, spec.column(name))
                table.append_column(column)
                mapper.add_property(name, column)
                if name == "fetch_id" and self._fetch_tables is not None:
                    self._fetch_tables.add(table_name)
        return table

    def _insert_model(
        self,
        table_name: str,
        model: BaseModel,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int | None = None,
        position: int | None = None,
    ) -> int:
        scalar_columns: dict[str, ColumnSpec] = {
            "fetch_id": REQUIRED_INT,
        }
        scalar_values: dict[str, object] = {"fetch_id": fetch_id}
        if isinstance(model, UpstreamSnapshotModel):
            scalar_columns["payload_json"] = REQUIRED_TEXT
            scalar_values["payload_json"] = model.model_dump_json(
                by_alias=True, exclude_unset=True
            )

        if parent_store_id is not None:
            scalar_columns["parent_store_id"] = REQUIRED_INT
            scalar_values["parent_store_id"] = parent_store_id

        if position is not None:
            scalar_columns["position"] = REQUIRED_INT
            scalar_values["position"] = position

        for key, value in context.items():
            scalar_columns[key] = (
                _column_type(type(value)) if value is not None else TEXT
            )
            scalar_values[key] = _scalar_value(value)

        nested_items: list[tuple[str, object, object]] = []
        for field_name, field in model.__class__.model_fields.items():
            external_name = _field_external_name(field_name, field)
            annotation = field.annotation
            value = getattr(model, field_name)
            list_item = _list_item_annotation(annotation)

            if list_item is not None:
                nested_items.append((external_name, list_item, value))
                continue

            if _is_model_annotation(annotation):
                nested_items.append((external_name, annotation, value))
                continue

            scalar_columns[external_name] = _column_type(annotation)
            scalar_values[external_name] = _scalar_value(value)

        store_id = self._insert_row(table_name, scalar_columns, scalar_values)

        for field_name, annotation, value in nested_items:
            if value is None:
                continue
            child_table_name = f"{table_name}_{field_name}"
            self._insert_nested(
                child_table_name,
                value,
                annotation,
                fetch_id=fetch_id,
                context=context,
                parent_store_id=store_id,
            )

        return store_id

    def _insert_nested(
        self,
        table_name: str,
        value: object,
        annotation: object,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int,
    ) -> None:
        annotation = _unwrap_optional(annotation)

        if isinstance(value, list):
            for position, item in enumerate(value):
                if isinstance(item, BaseModel):
                    self._insert_model(
                        table_name,
                        item,
                        fetch_id=fetch_id,
                        context=context,
                        parent_store_id=parent_store_id,
                        position=position,
                    )
                else:
                    self._insert_scalar_child(
                        table_name,
                        item,
                        annotation,
                        fetch_id=fetch_id,
                        context=context,
                        parent_store_id=parent_store_id,
                        position=position,
                    )
            return

        if isinstance(value, BaseModel):
            self._insert_model(
                table_name,
                value,
                fetch_id=fetch_id,
                context=context,
                parent_store_id=parent_store_id,
            )

    def _insert_scalar_child(
        self,
        table_name: str,
        value: object,
        annotation: object,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int,
        position: int,
    ) -> None:
        columns: dict[str, ColumnSpec] = {
            "fetch_id": REQUIRED_INT,
            "parent_store_id": REQUIRED_INT,
            "position": REQUIRED_INT,
            "value": _column_type(annotation),
        }
        values: dict[str, object] = {
            "fetch_id": fetch_id,
            "parent_store_id": parent_store_id,
            "position": position,
            "value": _scalar_value(value),
        }

        for key, context_value in context.items():
            columns[key] = (
                _column_type(type(context_value)) if context_value is not None else TEXT
            )
            values[key] = _scalar_value(context_value)

        self._insert_row(table_name, columns, values)

    def _insert_json_value(
        self,
        table_name: str,
        value: object,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int | None = None,
        position: int | None = None,
    ) -> int:
        if isinstance(value, Mapping):
            self._insert_json_object(
                table_name,
                value,
                fetch_id=fetch_id,
                context=context,
                parent_store_id=parent_store_id,
                position=position,
            )
            return 1

        if isinstance(value, list):
            count = 0
            for item_position, item in enumerate(value):
                count += self._insert_json_value(
                    table_name,
                    item,
                    fetch_id=fetch_id,
                    context=context,
                    parent_store_id=parent_store_id,
                    position=item_position,
                )
            return count

        if value is not None and not isinstance(value, (str, int, float, bool)):
            raise TypeError(f"Unsupported JSON scalar: {type(value).__name__}")
        self._insert_json_scalar(
            table_name,
            value,
            fetch_id=fetch_id,
            context=context,
            parent_store_id=parent_store_id,
            position=position,
        )
        return 1

    def _json_base_row(
        self,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int | None,
        position: int | None,
    ) -> tuple[dict[str, ColumnSpec], dict[str, object]]:
        columns: dict[str, ColumnSpec] = {"fetch_id": REQUIRED_INT}
        values: dict[str, object] = {"fetch_id": fetch_id}

        if parent_store_id is not None:
            columns["parent_store_id"] = REQUIRED_INT
            values["parent_store_id"] = parent_store_id
        if position is not None:
            columns["position"] = REQUIRED_INT
            values["position"] = position

        for key, context_value in context.items():
            columns[key] = _json_column_type(context_value)
            values[key] = _scalar_value(context_value)

        return columns, values

    def _insert_json_object(
        self,
        table_name: str,
        value: Mapping[str, object],
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int | None,
        position: int | None,
    ) -> int:
        columns, values = self._json_base_row(
            fetch_id=fetch_id,
            context=context,
            parent_store_id=parent_store_id,
            position=position,
        )
        nested_items: list[tuple[str, object]] = []

        for key, item in value.items():
            if isinstance(item, Mapping | list):
                nested_items.append((key, item))
                continue
            columns[key] = _json_column_type(item)
            values[key] = _scalar_value(item)

        store_id = self._insert_row(table_name, columns, values)
        for key, item in nested_items:
            self._insert_json_value(
                f"{table_name}_{key}",
                item,
                fetch_id=fetch_id,
                context=context,
                parent_store_id=store_id,
            )
        return store_id

    def _insert_json_scalar(
        self,
        table_name: str,
        value: JsonScalar,
        *,
        fetch_id: int,
        context: Mapping[str, Scalar | None],
        parent_store_id: int | None,
        position: int | None,
    ) -> None:
        columns, values = self._json_base_row(
            fetch_id=fetch_id,
            context=context,
            parent_store_id=parent_store_id,
            position=position,
        )
        columns["value"] = _json_column_type(value)
        values["value"] = _scalar_value(value)
        self._insert_row(table_name, columns, values)

    def _insert_row(
        self,
        table_name: str,
        columns: Mapping[str, ColumnSpec],
        values: Mapping[str, object],
    ) -> int:
        table = self._ensure_table(table_name, columns)
        result = cast(
            CursorResult[Any], self.session.execute(table.insert(), dict(values))
        )
        key = result.inserted_primary_key
        if key is None or key[0] is None:
            raise RuntimeError("SQLite insert did not return a row ID")
        return int(key[0])
