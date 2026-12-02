from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import REAL, Index, Integer, Text, delete, insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from .models.api.catalog_api_teach_lesson_list_for_teach import (
    TeachLessonListResponse,
)
from .models.api.jw_ws_schedule_table_datum import (
    JwWsScheduleTableDatumResponse,
)
from .sqlite_backend import open_engine
from .sqlite_store import GUESSES_FILENAME, SCHEMA_VERSION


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

    def delete_semester(self, semester_id: str) -> None:
        self.session.execute(
            delete(_TeacherSectionGuess).where(
                _TeacherSectionGuess.semester_id == semester_id
            )
        )

    def add_teacher_section_guesses(
        self,
        *,
        semester_id: str,
        catalog_lessons: TeachLessonListResponse,
        jw_schedules: Sequence[JwWsScheduleTableDatumResponse] | None,
    ) -> None:
        schedule_people: dict[tuple[int, str], tuple[int | None, int | None]] = {}
        for jw_schedule in jw_schedules or []:
            if not jw_schedule.result:
                continue
            for schedule in jw_schedule.result.scheduleList or []:
                if schedule.lessonId is None or not schedule.personName:
                    continue
                key = (schedule.lessonId, schedule.personName)
                if key not in schedule_people:
                    schedule_people[key] = (schedule.teacherId, schedule.personId)

        rows = []
        for lesson in catalog_lessons.root or []:
            if lesson is None or lesson.id is None:
                continue
            for assignment in lesson.teacherAssignmentList or []:
                if assignment is None or not assignment.cn:
                    continue
                teacher_id, person_id = schedule_people.get(
                    (lesson.id, assignment.cn), (None, None)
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

                rows.append(
                    {
                        "semester_id": semester_id,
                        "lesson_id": lesson.id,
                        "lesson_code": lesson.code,
                        "teacher_name": assignment.cn,
                        "teacher_name_en": assignment.en,
                        "department_code": assignment.departmentCode,
                        "teacher_id": teacher_id,
                        "person_id": person_id,
                        "match_source": match_source,
                        "confidence": confidence,
                        "reason": reason,
                    }
                )

        if rows:
            self.session.execute(
                insert(_TeacherSectionGuess),
                rows,
                execution_options={"render_nulls": True},
            )
