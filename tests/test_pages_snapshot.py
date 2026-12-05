import gzip
import hashlib
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.pages_snapshot import (
    FULL_SNAPSHOT_FILENAME,
    MANIFEST_FILENAME,
    SNAPSHOT_FILENAME,
    stage,
)
from tools.snapshot_health import PLATFORM_BUILDERS


class PagesSnapshotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.build = self.root / "build"
        self.build.mkdir()
        self.pages = self.root / "pages"
        self.raw = self.build / SNAPSHOT_FILENAME
        with closing(sqlite3.connect(self.raw)) as db:
            db.executescript("""
                CREATE TABLE upstream_fetches(id INTEGER PRIMARY KEY, source TEXT);
                INSERT INTO upstream_fetches VALUES
                    (1,'jw'),(2,'catalog_teach_course_infos'),(3,'jw_catalog_lesson_infos');
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO metadata VALUES
                    ('legacy','kept'),('catalog_semester_details_461','{}'),('jw_catalog_semester_461','{}'),
                    ('schema_version','6'),('generated_at','2026-11-26T00:00:00+00:00'),
                    ('curriculum_unavailable_semester_ids','401,402'),
                    ('catalog_exam_unavailable_semester_ids','402');
                CREATE TABLE jw_lessons(
                    fetch_id INTEGER REFERENCES upstream_fetches(id));
                INSERT INTO jw_lessons VALUES(1);
                CREATE TABLE catalog_teach_course_infos_desc(fetch_id INTEGER);
                CREATE TABLE jw_catalog_lesson_infos(fetch_id INTEGER);
                INSERT INTO jw_catalog_lesson_infos VALUES(3);
            """)
        (self.build / "contract-report.json").touch()
        (self.build / "build-status.json").write_text(
            json.dumps(
                {
                    "builders": {
                        name: {"status": "ok"}
                        for group in PLATFORM_BUILDERS.values()
                        for name in group
                    }
                }
            )
        )

    def test_package_and_restore_current_and_legacy_formats(self):
        root, build, pages, raw = self.root, self.build, self.pages, self.raw
        restored, legacy = root / "restored", root / "legacy"
        original = raw.read_bytes()
        stage(build, pages, publish=True)
        archive = pages / FULL_SNAPSHOT_FILENAME
        packed = archive.read_bytes()
        manifest = json.loads((pages / MANIFEST_FILENAME).read_text())
        self.assertEqual(manifest["manifestVersion"], 1)
        self.assertEqual(manifest["snapshotSchemaVersion"], "6")
        self.assertEqual(manifest["health"], "complete")
        self.assertEqual(
            manifest["sourceAvailability"],
            {
                "unavailableCurriculumSemesterJwIds": [401, 402],
                "unavailableExamSemesterJwIds": [402],
            },
        )
        self.assertEqual(
            manifest["snapshot"],
            {
                "sha256": hashlib.sha256(original).hexdigest(),
                "size": len(original),
            },
        )
        self.assertEqual(
            manifest["compressedSnapshot"],
            {
                "url": FULL_SNAPSHOT_FILENAME,
                "sha256": hashlib.sha256(packed).hexdigest(),
                "size": len(packed),
            },
        )
        self.assertEqual(
            json.loads((pages / "build-status.json").read_text())["health"],
            "complete",
        )
        second = root / "second"
        stage(build, second, publish=True)
        self.assertEqual((second / FULL_SNAPSHOT_FILENAME).read_bytes(), packed)
        self.assertEqual(gzip.decompress(packed), original)
        self.assertEqual(raw.read_bytes(), original)
        self.assertFalse((pages / "contract-report.json").exists())
        with closing(sqlite3.connect(pages / SNAPSHOT_FILENAME)) as db:
            for query, expected in (
                ("SELECT id FROM upstream_fetches", [(1,)]),
                (
                    "SELECT key FROM metadata ORDER BY key",
                    [
                        ("catalog_exam_unavailable_semester_ids",),
                        ("curriculum_unavailable_semester_ids",),
                        ("generated_at",),
                        ("legacy",),
                        ("schema_version",),
                    ],
                ),
                ("SELECT fetch_id FROM jw_lessons", [(1,)]),
            ):
                self.assertEqual(db.execute(query).fetchall(), expected, query)
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT * FROM catalog_teach_course_infos_desc")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("SELECT * FROM jw_catalog_lesson_infos")
        for source, target in ((pages, restored), (build, legacy)):
            stage(source, target, publish=False)
            self.assertEqual((target / SNAPSHOT_FILENAME).read_bytes(), original)
        archive.write_bytes(packed[:-4])
        with self.assertRaises(EOFError):
            stage(pages, restored, publish=False)
        self.assertEqual((restored / SNAPSHOT_FILENAME).read_bytes(), original)

    def test_refuses_a_rollback_journal_or_wal_sidecar(self) -> None:
        original = self.raw.read_bytes()
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                sidecar = self.raw.with_name(self.raw.name + suffix)
                sidecar.touch()
                try:
                    with self.assertRaisesRegex(ValueError, "Close SQLite writers"):
                        stage(self.build, self.pages, publish=True)
                finally:
                    sidecar.unlink(missing_ok=True)
                self.assertFalse(self.pages.exists())
                self.assertEqual(self.raw.read_bytes(), original)

    def test_over_budget_snapshot_leaves_build_intact(self) -> None:
        original = self.raw.read_bytes()
        with (
            patch("tools.pages_snapshot.PAGES_MAX_BYTES", 1),
            self.assertRaisesRegex(ValueError, "above the site limit"),
        ):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())
        self.assertEqual(self.raw.read_bytes(), original)

    def test_rejects_legacy_rows_with_omitted_fetch_provenance(self) -> None:
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.execute("INSERT INTO jw_lessons VALUES (2)")
        original = self.raw.read_bytes()
        with self.assertRaisesRegex(
            ValueError, "jw_lessons contains a missing fetch reference"
        ):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())
        self.assertEqual(self.raw.read_bytes(), original)

    def test_rejects_empty_legacy_table_referencing_an_omitted_table(self) -> None:
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.executescript("""
                CREATE TABLE catalog_teach_course_infos(id INTEGER PRIMARY KEY);
                CREATE TABLE legacy_course_links(
                    course_id INTEGER REFERENCES catalog_teach_course_infos(id)
                );
            """)
        original = self.raw.read_bytes()
        with self.assertRaisesRegex(
            ValueError, "legacy_course_links references omitted table"
        ):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())
        self.assertEqual(self.raw.read_bytes(), original)
