import json
import shutil
import sqlite3
import unittest
from collections.abc import Collection
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from sqlalchemy import Column, ForeignKey, Integer, Text, insert

from src.http import RequestSession
from src.models.blackboard import ACCESS_PUBLIC, BlackboardResource
from src.platforms.bb import BlackboardResult, CrawlResult, apply_blackboard
from src.platforms.catalog.semesters import refresh_catalog_curriculum
from src.platforms.jw import refresh_jw
from src.platforms.young import (
    YOUNG_ACTIVE_SOURCE,
    YOUNG_ENDED_SOURCE,
    YoungResult,
    apply_young,
)
from src.sqlite_store import (
    GUESSES_FILENAME,
    SNAPSHOT_FILENAME,
    SQLiteModelStore,
    SQLiteNumeric,
)
from src.upstream_contracts import CATALOG_EXAMS, CATALOG_SEMESTERS, JW_SCHEDULES
from tests.test_curriculum import LESSON_ID, TERM, _Upstream
from tools.platform_snapshots import (
    PLATFORMS,
    PreviousCurriculumRequiredError,
    _import_jw,
    extract,
    merge,
    restore_missing_exams,
    write_result,
)
from tools.snapshot_health import PLATFORM_BUILDERS

NOW = "2026-01-01T00:00:00+00:00"
LATER = "2026-01-02T00:00:00+00:00"
PRECISE_VALUE = 2**53 + 1
BLACKBOARD_ORIGIN = "https://www.bb.ustc.edu.cn"
BLACKBOARD_URL = BLACKBOARD_ORIGIN + "/resource.pdf"
JW_PRECISION_SOURCE = "jw_copy_precision"


def _young_result(name: str, synced_at: str = NOW) -> YoungResult:
    return YoungResult(
        active={
            "success": True,
            "result": {"total": 1, "records": [{"id": "event-1", "itemName": name}]},
        },
        ended={"success": True, "result": {"total": 0, "records": []}},
        names=None,
        names_fetch_failed=False,
        synced_at=synced_at,
    )


def _blackboard_result(tag: str) -> BlackboardResult:
    resource = BlackboardResource(
        course_id="_1_1",
        requested_url=BLACKBOARD_URL,
        final_url=BLACKBOARD_URL,
        status=200,
        etag=tag,
        access_state=ACCESS_PUBLIC,
        source_page=BLACKBOARD_ORIGIN,
        fetched_at=NOW,
    )
    return BlackboardResult(
        base_url=BLACKBOARD_ORIGIN,
        courses={"_1_1": CrawlResult(resources=[resource])},
        request_count=1,
        synced_at=NOW,
    )


def _store_jw_precision_sample(
    store: SQLiteModelStore,
    *,
    row_id: int = 1,
    value: int,
    label: str | None = None,
    fetched_at: str = NOW,
) -> int:
    columns = [
        Column("id", Integer, primary_key=True),
        Column("fetch_id", Integer, ForeignKey("upstream_fetches.id"), nullable=False),
        Column("value", SQLiteNumeric(), nullable=False),
    ]
    if label is not None:
        columns.append(Column("label", Text, nullable=False))
    table = store.register_table(JW_PRECISION_SOURCE, *columns)
    receipt = store.record_fetch(
        source=JW_PRECISION_SOURCE,
        method="GET",
        url=f"https://example.test/precision/{row_id}",
        fetched_at=fetched_at,
    )
    values = {"id": row_id, "fetch_id": receipt, "value": value}
    store.session.execute(
        insert(table).values(values if label is None else values | {"label": label})
    )
    return receipt


def _write_status(build: Path, platform: str, *, failed: bool, observed: str) -> None:
    (build / "build-status.json").write_text(
        json.dumps(
            {
                "builders": {
                    name: (
                        {"status": "failed", "error": "ReadTimeout"}
                        if failed
                        else {"status": "ok", "lastSuccessfulAt": observed}
                    )
                    for name in PLATFORM_BUILDERS[platform]
                }
            }
        ),
        encoding="utf-8",
    )


class PlatformSnapshotTest(unittest.IsolatedAsyncioTestCase):
    async def _prepare_parts(
        self,
        root: Path,
        *,
        failed: Collection[str] = (),
        previous: Path | None = None,
        catalog_lesson_id: int = LESSON_ID,
    ) -> Path:
        upstream = _Upstream(catalog_id=catalog_lesson_id)
        catalog = root / "collect-catalog"
        jw = root / "collect-jw"
        if previous is not None:
            catalog.mkdir(parents=True)
            shutil.copyfile(previous, catalog / SNAPSHOT_FILENAME)
        async with (
            httpx.AsyncClient(
                transport=httpx.MockTransport(upstream.catalog)
            ) as catalog_client,
            httpx.AsyncClient(
                transport=httpx.MockTransport(upstream.jw), follow_redirects=True
            ) as jw_client,
        ):
            with closing(
                SQLiteModelStore(catalog / SNAPSHOT_FILENAME, reset=False)
            ) as store:
                await refresh_catalog_curriculum(
                    RequestSession(client=catalog_client, page=None),
                    store,
                    verify_upstream_contract=previous is not None,
                )
                if previous is None:
                    _store_jw_precision_sample(store, value=1)
                    apply_young(store, _young_result("previous event"))
                    apply_blackboard(store, _blackboard_result('"previous"'))
            with closing(SQLiteModelStore(jw / SNAPSHOT_FILENAME)) as store:
                _store_jw_precision_sample(
                    store, value=PRECISE_VALUE, label="new", fetched_at=LATER
                )
                await refresh_jw(RequestSession(client=jw_client, page=None), store)
                store.record_fetch(
                    source="catalog_cached_only",
                    method="GET",
                    url="https://example.test/unused",
                )

        young = root / "collect-young"
        blackboard = root / "collect-blackboard"
        young.mkdir()
        blackboard.mkdir()
        if "young" not in failed:
            write_result(
                young, "young", _young_result("fresh event", LATER if previous else NOW)
            )
        if "blackboard" not in failed:
            write_result(blackboard, "blackboard", _blackboard_result('"fresh"'))

        parts = root / "parts"
        for platform, build in zip(
            PLATFORMS, (catalog, jw, young, blackboard), strict=True
        ):
            _write_status(
                build,
                platform,
                failed=platform in failed,
                observed=LATER if previous else NOW,
            )
            extract(build, parts / f"static-{platform}", platform)
        self.assertEqual(upstream.schedule_posts, [[LESSON_ID]])
        return parts

    def _assert_optional_rows(
        self, build: Path, *, event: str, etag: str, young_synced_at: str = NOW
    ) -> None:
        with closing(sqlite3.connect(build / SNAPSHOT_FILENAME)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT itemName "
                    "FROM young_mobile_item_enrolment_list_result_records"
                ).fetchall(),
                [(event,)],
            )
            self.assertCountEqual(
                db.execute(
                    "SELECT source, fetched_at FROM upstream_fetches "
                    "WHERE source IN (?, ?)",
                    (YOUNG_ACTIVE_SOURCE, YOUNG_ENDED_SOURCE),
                ).fetchall(),
                [
                    (YOUNG_ACTIVE_SOURCE, young_synced_at),
                    (YOUNG_ENDED_SOURCE, young_synced_at),
                ],
            )
            self.assertEqual(
                db.execute("SELECT etag FROM blackboard_resources").fetchall(),
                [(etag,)],
            )
        cache = json.loads(
            (build / "blackboard-cache.json").read_text(encoding="utf-8")
        )
        self.assertEqual(cache[BLACKBOARD_URL]["etag"], etag)

    async def test_restore_only_failed_exams_for_matching_ended_terms(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            await self._prepare_parts(root)
            previous = root / "collect-catalog" / SNAPSHOT_FILENAME
            current = root / "current.sqlite"
            shutil.copyfile(previous, current)
            self.assertEqual(restore_missing_exams(previous, current), set())
            with closing(sqlite3.connect(current)) as db:
                db.execute(
                    "UPDATE upstream_fetches SET ok=0 WHERE source=?", (CATALOG_EXAMS,)
                )
                db.execute(f'UPDATE {CATALOG_SEMESTERS} SET "end"="2099-01-01"')
                db.commit()
                self.assertEqual(restore_missing_exams(previous, current), set())
                db.execute(f'UPDATE {CATALOG_SEMESTERS} SET "end"="2021-07-01"')
                db.commit()
                self.assertEqual(restore_missing_exams(previous, current), {TERM})
                self.assertEqual(
                    db.execute(
                        "SELECT ok FROM upstream_fetches WHERE source=?",
                        (CATALOG_EXAMS,),
                    ).fetchall(),
                    [(1,)],
                )
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_independent_platforms_merge_without_fetch_id_collisions(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        parts = await self._prepare_parts(root)
        inputs = {
            platform: parts / f"static-{platform}" / SNAPSHOT_FILENAME
            for platform in ("catalog", "jw")
        }
        originals = {platform: path.read_bytes() for platform, path in inputs.items()}
        self.assertFalse((parts / "static-young" / SNAPSHOT_FILENAME).exists())
        self.assertFalse((parts / "static-blackboard" / SNAPSHOT_FILENAME).exists())
        with closing(sqlite3.connect(inputs["catalog"])) as db:
            first_catalog_fetch = db.execute(
                "SELECT source, url FROM upstream_fetches WHERE id=1"
            ).fetchone()
            self.assertIsNotNone(first_catalog_fetch)
        with closing(sqlite3.connect(inputs["jw"])) as db:
            self.assertEqual(
                db.execute("SELECT source FROM upstream_fetches WHERE id=1").fetchone(),
                (JW_PRECISION_SOURCE,),
            )
            self.assertIsNone(
                db.execute(
                    "SELECT id FROM upstream_fetches WHERE source='catalog_cached_only'"
                ).fetchone()
            )

        build = root / "merged"
        merge(parts, build)
        with closing(sqlite3.connect(build / SNAPSHOT_FILENAME)) as db:
            precision = db.execute(
                "SELECT f.id, f.source, r.value, typeof(r.value), r.label "
                "FROM jw_copy_precision r JOIN upstream_fetches f ON f.id=r.fetch_id"
            ).fetchone()
            self.assertIsNotNone(precision)
            self.assertGreater(precision[0], 1)
            self.assertEqual(
                precision[1:], (JW_PRECISION_SOURCE, PRECISE_VALUE, "integer", "new")
            )
            self.assertEqual(
                db.execute(
                    "SELECT source, url FROM upstream_fetches WHERE id=1"
                ).fetchone(),
                first_catalog_fetch,
            )
            self.assertEqual(
                db.execute(
                    "SELECT upstream_fetches.source, lessons.id "
                    "FROM jw_ws_schedule_table_datum_result_lessonList AS lessons "
                    "JOIN upstream_fetches ON upstream_fetches.id=lessons.fetch_id"
                ).fetchall(),
                [(JW_SCHEDULES, LESSON_ID)],
            )
            self.assertEqual(
                db.execute(
                    "SELECT value FROM metadata "
                    "WHERE key='curriculum_successful_semester_ids'"
                ).fetchone(),
                (TERM,),
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with closing(sqlite3.connect(build / GUESSES_FILENAME)) as guesses:
            self.assertEqual(
                guesses.execute(
                    "SELECT lesson_id, teacherId FROM teacher_section_guesses"
                ).fetchall(),
                [(LESSON_ID, 27)],
            )
        self._assert_optional_rows(build, event="fresh event", etag='"fresh"')
        status = json.loads((build / "build-status.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(status["builders"]),
            {name for group in PLATFORM_BUILDERS.values() for name in group},
        )
        self.assertEqual(status["health"], "complete")
        for platform, path in inputs.items():
            self.assertEqual(path.read_bytes(), originals[platform])

    async def test_failed_optional_collectors_preserve_previous_rows(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        parts = await self._prepare_parts(root, failed={"young", "blackboard"})
        build = root / "merged"
        merge(parts, build)
        self._assert_optional_rows(build, event="previous event", etag='"previous"')
        status = json.loads((build / "build-status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["health"], "degraded")
        for platform in ("young", "blackboard"):
            self.assertEqual(status["builders"][platform]["status"], "failed")
            self.assertNotIn("lastSuccessfulAt", status["builders"][platform])

    async def test_failed_refresh_uses_last_success_from_the_restored_snapshot(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        previous = root / "previous"
        merge(await self._prepare_parts(root / "first"), previous)
        parts = await self._prepare_parts(
            root / "second", previous=previous / SNAPSHOT_FILENAME, failed={"young"}
        )
        current = root / "current"
        merge(parts, current)
        status = json.loads((current / "build-status.json").read_text())
        self.assertEqual(status["health"], "degraded")
        self.assertEqual(
            status["builders"]["young"],
            {"status": "failed", "error": "ReadTimeout", "lastSuccessfulAt": NOW},
        )
        self.assertEqual(status["builders"]["blackboard"]["lastSuccessfulAt"], LATER)
        self._assert_optional_rows(current, event="fresh event", etag='"fresh"')

        recovered = root / "recovered"
        merge(
            await self._prepare_parts(
                root / "third", previous=current / SNAPSHOT_FILENAME
            ),
            recovered,
        )
        status = json.loads((recovered / "build-status.json").read_text())
        self.assertEqual(status["health"], "complete")
        self.assertEqual(
            status["builders"]["young"], {"status": "ok", "lastSuccessfulAt": LATER}
        )
        self._assert_optional_rows(
            recovered, event="fresh event", etag='"fresh"', young_synced_at=LATER
        )

    async def test_collector_cannot_replace_another_platforms_status(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        parts = await self._prepare_parts(root)
        status = parts / "static-young" / "build-status.json"
        status.write_text(json.dumps({"builders": {"jw": {"status": "ok"}}}))
        with self.assertRaisesRegex(ValueError, "Unexpected young collector set"):
            merge(parts, root / "merged")
        self.assertFalse((root / "merged").exists())

    async def test_corrupt_result_does_not_publish_partial_output(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        parts = await self._prepare_parts(root)
        (parts / "static-young" / "young.json.gz").write_bytes(b"broken gzip")
        build = root / "merged"
        with self.assertRaises(OSError):
            merge(parts, build)
        self.assertFalse(build.exists())

    async def test_mismatched_curriculum_restores_previously_published_pair(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        previous = root / "previous"
        merge(await self._prepare_parts(root / "prior-collectors"), previous)
        snapshot = previous / SNAPSHOT_FILENAME
        original = snapshot.read_bytes()

        parts = await self._prepare_parts(
            root / "current-collectors",
            previous=snapshot,
            catalog_lesson_id=LESSON_ID + 1,
        )
        build = root / "merged"
        with self.assertRaisesRegex(PreviousCurriculumRequiredError, TERM):
            merge(parts, build)
        self.assertFalse(build.exists())

        merge(parts, build, previous=snapshot)

        with closing(sqlite3.connect(build / SNAPSHOT_FILENAME)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT value FROM metadata "
                    "WHERE key='curriculum_retained_semester_ids'"
                ).fetchone(),
                (TERM,),
            )
            self.assertEqual(
                db.execute(
                    "SELECT id FROM catalog_teach_lesson_list_for_teach"
                ).fetchall(),
                [(LESSON_ID,)],
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with closing(sqlite3.connect(build / GUESSES_FILENAME)) as guesses:
            self.assertEqual(
                guesses.execute(
                    "SELECT lesson_id, teacherId FROM teacher_section_guesses"
                ).fetchall(),
                [(LESSON_ID, 27)],
            )
        self.assertEqual(snapshot.read_bytes(), original)

    def test_unchanged_jw_receipt_keeps_its_id_and_updated_receipt_is_remapped(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        catalog = root / "catalog.sqlite"
        jw = root / "jw.sqlite"
        with closing(SQLiteModelStore(catalog)) as store:
            catalog_receipt = store.record_fetch(
                source=CATALOG_SEMESTERS,
                method="GET",
                url="https://example.test/semesters",
            )
            retained = _store_jw_precision_sample(store, value=1)
            obsolete = _store_jw_precision_sample(store, row_id=2, value=2)
        with closing(SQLiteModelStore(jw)) as store:
            incoming_retained = _store_jw_precision_sample(store, value=1)
            incoming_updated = _store_jw_precision_sample(
                store, row_id=2, value=PRECISE_VALUE, fetched_at=LATER
            )
        self.assertEqual(incoming_retained, catalog_receipt)
        self.assertEqual(incoming_updated, retained)

        _import_jw(jw, catalog)

        with closing(sqlite3.connect(catalog)) as db:
            rows = db.execute(
                "SELECT r.id, f.id, r.value, f.fetched_at "
                "FROM jw_copy_precision r JOIN upstream_fetches f ON f.id=r.fetch_id "
                "ORDER BY r.id"
            ).fetchall()
            self.assertEqual(rows[0], (1, retained, 1, NOW))
            self.assertEqual(rows[1], (2, obsolete + 1, PRECISE_VALUE, LATER))
            self.assertIsNone(
                db.execute(
                    "SELECT id FROM upstream_fetches WHERE id=?", (obsolete,)
                ).fetchone()
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
