from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import REAL, Index, Integer, Text, delete, insert, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .sqlite_backend import open_engine
from .sqlite_store import GUESSES_FILENAME, SCHEMA_VERSION, SQLiteModelStore
from .upstream_contracts import CATALOG_LESSONS, JW_SCHEDULES


class _GuessBase(DeclarativeBase):
    pass


class _GuessMetadata(_GuessBase):
    __tablename__ = "metadata"

    key: Mapped[str] = mapped_column(Text, primary_key=True, nullable=True)
    value: Mapped[str] = mapped_column(Text)


class _TeacherSectionGuess(_GuessBase):
    __tablename__ = "teacher_section_guesses"
    __table_args__ = (
        Index("teacher_section_guesses_lesson_idx", "semester_id", "lesson_id"),
        Index("teacher_section_guesses_teacher_idx", "teacher_name", "departmentCode"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, nullable=True)
    semester_id: Mapped[str] = mapped_column(Text)
    lesson_id: Mapped[int] = mapped_column(Integer)
    lesson_code: Mapped[str | None] = mapped_column(Text)
    teacher_name: Mapped[str] = mapped_column(Text)
    teacher_name_en: Mapped[str | None] = mapped_column(Text)
    department_code: Mapped[str | None] = mapped_column("departmentCode", Text)
    teacher_id: Mapped[int | None] = mapped_column("teacherId", Integer)
    person_id: Mapped[int | None] = mapped_column("personId", Integer)
    match_source: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(REAL)
    reason: Mapped[str] = mapped_column(Text)


class SQLiteGuessStore:
    def __init__(self, path: Path, *, reset: bool = True):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if reset and self.path.exists():
            self.path.unlink()

        self.engine = open_engine(self.path)
        _GuessBase.metadata.create_all(self.engine)
        for index in _GuessBase.metadata.tables[
            _TeacherSectionGuess.__tablename__
        ].indexes:
            index.create(self.engine, checkfirst=True)
        self.session = Session(self.engine)
        statement = sqlite_insert(_GuessMetadata)
        self.session.execute(
            statement.on_conflict_do_update(
                index_elements=[_GuessMetadata.key],
                set_={"value": statement.excluded.value},
            ),
            [
                {"key": "schema_version", "value": str(SCHEMA_VERSION)},
                {"key": "generated_at", "value": datetime.now(UTC).isoformat()},
                {"key": "filename", "value": GUESSES_FILENAME},
            ],
        )

    def close(self) -> None:
        try:
            self.session.commit()
        finally:
            self.session.close()
            self.engine.dispose()

    def rollback(self) -> None:
        self.session.rollback()

    def rebuild_from_snapshot(self, store: SQLiteModelStore) -> None:
        lessons = store.table(CATALOG_LESSONS)
        self.session.execute(delete(_TeacherSectionGuess))
        if "semester_id" not in lessons.c:
            return
        assignments = store.table(f"{CATALOG_LESSONS}_teacherAssignmentList")
        schedules = store.table(f"{JW_SCHEDULES}_result_scheduleList")
        names = store.session.execute(
            select(
                schedules.c["lessonId"],
                schedules.c["personName"],
                schedules.c["teacherId"],
                schedules.c["personId"],
            )
            .where(
                schedules.c["lessonId"].is_not(None), schedules.c["personName"] != ""
            )
            .order_by(schedules.c.fetch_id, schedules.c.position)
        )
        schedule_people = {}
        for lesson_id, person_name, teacher_id, person_id in names:
            schedule_people.setdefault(
                (lesson_id, person_name), (teacher_id, person_id)
            )

        rows = store.session.execute(
            select(
                lessons.c.semester_id,
                lessons.c.id,
                lessons.c.code,
                assignments.c.cn,
                assignments.c.en,
                assignments.c["departmentCode"],
            )
            .join(assignments, assignments.c.parent_store_id == lessons.c.store_id)
            .where(assignments.c.cn != "")
        )
        for batch in rows.partitions(1_000):
            records = []
            for semester_id, lesson_id, code, name, name_en, department in batch:
                teacher_id, person_id = schedule_people.get(
                    (lesson_id, name), (None, None)
                )
                if teacher_id is not None or person_id is not None:
                    match_source = "jw_schedule_personName"
                    confidence = 0.8
                    reason = (
                        "Matched catalog teacher assignment to JW schedule row by "
                        "same lesson id and teacher name."
                    )
                else:
                    match_source = "catalog_lesson_teacherAssignmentList"
                    confidence = 0.6
                    reason = (
                        "Catalog teacher assignment is directly attached to the "
                        "lesson, but no JW teacher/person id was available."
                    )

                records.append(
                    {
                        "semester_id": semester_id,
                        "lesson_id": lesson_id,
                        "lesson_code": code,
                        "teacher_name": name,
                        "teacher_name_en": name_en,
                        "department_code": department,
                        "teacher_id": teacher_id,
                        "person_id": person_id,
                        "match_source": match_source,
                        "confidence": confidence,
                        "reason": reason,
                    }
                )
            self.session.execute(
                insert(_TeacherSectionGuess),
                records,
                execution_options={"render_nulls": True},
            )
