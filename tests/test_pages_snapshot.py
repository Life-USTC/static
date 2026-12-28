import gzip
import hashlib
import io
import json
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.sqlite_store import GUESSES_FILENAME
from tools.pages_snapshot import (
    FULL_SNAPSHOT_FILENAME,
    MANIFEST_FILENAME,
    RELEASE_MANIFEST_FILENAME,
    RELEASE_SNAPSHOT_FILENAME,
    SNAPSHOT_FILENAME,
    prepare_release,
    report_pages_usage,
    restore_release,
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
                    (1,'jw'),(2,'catalog_teach_course_infos'),(3,'jw_catalog_lesson_infos'),
                    (4,'young_student_series_items'),(5,'young_mobile_item_end_list'),
                    (6,'young_student_title_history');
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT);
                INSERT INTO metadata VALUES
                    ('legacy','kept'),('catalog_semester_details_461','{}'),('jw_catalog_semester_461','{}'),
                    ('schema_version','6'),('generated_at','2026-11-26T00:00:00+00:00'),
                    ('curriculum_unavailable_semester_ids','401,402'),
                    ('catalog_exam_unavailable_semester_ids','402'),
                    ('young_series_confirmed_parents','1'),
                    ('young_title_history_matched','1');
                CREATE TABLE jw_lessons(
                    fetch_id INTEGER REFERENCES upstream_fetches(id));
                INSERT INTO jw_lessons VALUES(1);
                CREATE TABLE catalog_teach_course_infos_desc(fetch_id INTEGER);
                CREATE TABLE jw_catalog_lesson_infos(fetch_id INTEGER);
                INSERT INTO jw_catalog_lesson_infos VALUES(3);
                CREATE TABLE young_event_payloads(
                    fetch_id INTEGER REFERENCES upstream_fetches(id),
                    payload_json TEXT);
                INSERT INTO young_event_payloads VALUES(5,'{"id":"ordinary"}');
                CREATE TABLE young_student_series_items(
                    fetch_id INTEGER REFERENCES upstream_fetches(id),
                    payload_json TEXT);
                INSERT INTO young_student_series_items
                    VALUES(4,'{"id":"series-session"}');
                CREATE TABLE young_student_title_history(
                    fetch_id INTEGER REFERENCES upstream_fetches(id),
                    payload_json TEXT);
                INSERT INTO young_student_title_history VALUES(6,'{"id":"title-hit"}');
                CREATE TABLE young_mobile_item_end_list_result_records(
                    fetch_id INTEGER REFERENCES upstream_fetches(id), id TEXT);
                INSERT INTO young_mobile_item_end_list_result_records
                    VALUES(5,'ordinary');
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

    def test_stale_build_status_cannot_be_attached_to_a_new_generation(self):
        path = self.build / "build-status.json"
        status = json.loads(path.read_text())
        status["generatedAt"] = "2026-11-25T00:00:00+00:00"
        path.write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, "another snapshot generation"):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())

    def test_degraded_publication_reports_cache_age_without_exposing_diagnostics(self):
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.executemany(
                "INSERT INTO metadata VALUES (?, ?)",
                [
                    ("curriculum_retained_semester_ids", "461"),
                    (
                        "collector_last_success_section_catalog",
                        "2026-09-01T08:00:00+08:00",
                    ),
                    ("collector_last_success_jw", "2026-11-27T00:00:00Z"),
                    ("collector_last_success_young", "not a timestamp"),
                ],
            )
        path = self.build / "build-status.json"
        status = json.loads(path.read_text())
        builders = status["builders"]
        builders.pop("jw")
        builders["young"] = {"status": "failed", "error": "invalid: private URL"}
        builders["section_catalog"] = {
            "status": "failed",
            "error": "ReadTimeout",
            "lastSuccessfulAt": "2026-11-25T00:00:00Z",
            "detail": "private URL",
        }
        builders["blackboard"]["lastSuccessfulAt"] = "2026-11-21T00:00:00"
        status["extra"] = "private URL"
        path.write_text(json.dumps(status))
        stage(self.build, self.pages, publish=True)
        published = (self.pages / "build-status.json").read_text()
        self.assertNotIn("private", published)
        report = json.loads(published)
        manifest = json.loads((self.pages / MANIFEST_FILENAME).read_text())
        self.assertEqual(report["health"], "degraded")
        self.assertEqual(report["health"], manifest["health"])
        self.assertEqual(report["retainedCurriculumSemesterJwIds"], [461])
        self.assertNotIn(
            "retainedCurriculumSemesterJwIds", manifest["sourceAvailability"]
        )
        rows = report["builders"]
        self.assertEqual(
            rows["section_catalog"],
            {
                "status": "failed",
                "error": "ReadTimeout",
                "lastSuccessfulAt": "2026-09-01T00:00:00+00:00",
            },
        )
        self.assertEqual(rows["jw"], {"status": "failed", "lastSuccessfulAt": None})
        for name in ("young", "blackboard"):
            self.assertIsNone(rows[name]["lastSuccessfulAt"])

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
        status = json.loads((pages / "build-status.json").read_text())
        self.assertEqual(status["health"], "complete")
        self.assertEqual(status["snapshotSha256"], manifest["snapshot"]["sha256"])
        self.assertEqual(status["generatedAt"], manifest["generatedAt"])
        self.assertIsNone(status["builders"]["jw"]["lastSuccessfulAt"])
        second = root / "second"
        stage(build, second, publish=True)
        self.assertEqual((second / FULL_SNAPSHOT_FILENAME).read_bytes(), packed)
        self.assertEqual(gzip.decompress(packed), original)
        self.assertEqual(raw.read_bytes(), original)
        self.assertFalse((pages / "contract-report.json").exists())
        self.assertFalse((pages / SNAPSHOT_FILENAME).exists())
        self.assertTrue((pages / ".nojekyll").is_file())
        for source, target in ((pages, restored), (build, legacy)):
            stage(source, target, publish=False)
            self.assertEqual((target / SNAPSHOT_FILENAME).read_bytes(), original)
        # Give the truncated gzip valid compressed bytes and size receipts so
        # SQLite is still protected by the gzip reader's end-of-stream check.
        truncated = packed[:-4]
        archive.write_bytes(truncated)
        manifest["compressedSnapshot"].update(
            size=len(truncated), sha256=hashlib.sha256(truncated).hexdigest()
        )
        (pages / MANIFEST_FILENAME).write_text(json.dumps(manifest))
        with self.assertRaises(EOFError):
            stage(pages, restored, publish=False)
        self.assertEqual((restored / SNAPSHOT_FILENAME).read_bytes(), original)

    def test_release_contains_only_the_two_snapshot_files(self):
        original = self.raw.read_bytes()
        release = self.root / "release"
        restored = self.root / "release-restored"
        prepare_release(self.build, release)
        self.assertEqual(
            sorted(path.name for path in release.iterdir()),
            sorted([RELEASE_MANIFEST_FILENAME, RELEASE_SNAPSHOT_FILENAME]),
        )
        manifest = json.loads((release / RELEASE_MANIFEST_FILENAME).read_text())
        self.assertEqual(
            manifest["compressedSnapshot"]["url"], RELEASE_SNAPSHOT_FILENAME
        )
        self.assertIn("builders", manifest)
        restore_release(release, restored / SNAPSHOT_FILENAME)
        self.assertEqual((restored / SNAPSHOT_FILENAME).read_bytes(), original)

    def test_restores_historical_gzip_without_a_manifest(self) -> None:
        original = self.raw.read_bytes()
        historical = self.root / "historical"
        historical.mkdir()
        (historical / FULL_SNAPSHOT_FILENAME).write_bytes(gzip.compress(original))
        restored = self.root / "restored"
        stage(historical, restored, publish=False)
        self.assertEqual((restored / SNAPSHOT_FILENAME).read_bytes(), original)

    def test_rejects_a_modern_publication_missing_its_complete_archive(self) -> None:
        stage(self.build, self.pages, publish=True)
        (self.pages / FULL_SNAPSHOT_FILENAME).unlink()
        # Old Pages artifacts can contain a reduced database beside the gzip.
        (self.pages / SNAPSHOT_FILENAME).write_bytes(self.raw.read_bytes())
        restored = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "requires the complete gzip archive"):
            stage(self.pages, restored, publish=False)
        self.assertFalse(restored.exists())

    def test_rejects_valid_gzip_from_another_generation(self) -> None:
        stage(self.build, self.pages, publish=True)
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.execute(
                "UPDATE metadata SET value=? WHERE key='generated_at'",
                ("2026-11-26T00:00:01+00:00",),
            )
        archive = self.pages / FULL_SNAPSHOT_FILENAME
        packed = gzip.compress(self.raw.read_bytes())
        archive.write_bytes(packed)
        manifest_path = self.pages / MANIFEST_FILENAME
        manifest = json.loads(manifest_path.read_text())
        manifest["compressedSnapshot"].update(
            size=len(packed), sha256=hashlib.sha256(packed).hexdigest()
        )
        manifest_path.write_text(json.dumps(manifest))
        restored = self.root / "restored"
        with self.assertRaisesRegex(ValueError, "Expanded SQLite checksum differs"):
            stage(self.pages, restored, publish=False)
        self.assertFalse(restored.exists())

    def test_rejects_mismatched_publication_receipts(self) -> None:
        stage(self.build, self.pages, publish=True)
        manifest_path = self.pages / MANIFEST_FILENAME
        original = manifest_path.read_text()
        restored = self.root / "restored"
        cases = (
            ("compressedSnapshot", "sha256", "0" * 64, "archive checksum"),
            ("compressedSnapshot", "size", 1, "archive size"),
            ("compressedSnapshot", "url", "other.gz", "archive name"),
            ("snapshot", "size", 1, "Expanded SQLite size"),
            ("snapshot", "size", self.raw.stat().st_size + 1, "Expanded SQLite size"),
            ("snapshot", "size", True, "Invalid snapshot artifact identity"),
            ("snapshot", "sha256", "unknown", "Invalid snapshot artifact identity"),
            (None, "generatedAt", "2026-11-26T00:00:01+00:00", "SQLite metadata"),
            (None, "snapshotSchemaVersion", "5", "SQLite metadata"),
            (None, "manifestVersion", True, "Unsupported snapshot manifest"),
        )
        for section, key, value, error in cases:
            with self.subTest(section=section, key=key, value=value):
                manifest = json.loads(original)
                entry = manifest if section is None else manifest[section]
                entry[key] = value
                manifest_path.write_text(json.dumps(manifest))
                with self.assertRaisesRegex(ValueError, error):
                    stage(self.pages, restored, publish=False)
                self.assertFalse(restored.exists())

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

    def test_budget_counts_only_published_files_including_nested_assets(self):
        assets = {
            GUESSES_FILENAME: b"separate guesses",
            "feed_source.json": b"[]",
            "imgs/rooms/a.png": b"map",
        }
        for name, data in assets.items():
            path = self.build / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        # The uncompressed input alone would exhaust this budget.
        with patch("tools.pages_snapshot.PAGES_MAX_BYTES", self.raw.stat().st_size):
            size = stage(self.build, self.pages, publish=True)
        for name, data in assets.items():
            self.assertEqual((self.pages / name).read_bytes(), data)
        total = sum(p.stat().st_size for p in self.pages.rglob("*") if p.is_file())
        self.assertEqual(size, total)

        with patch("tools.pages_snapshot.PAGES_MAX_BYTES", total):
            stage(self.build, self.root / "at-limit", publish=True)
            (self.build / "imgs/rooms/b.png").write_bytes(b"x")
            rejected = self.root / "rejected"
            with self.assertRaisesRegex(ValueError, "above the site limit"):
                stage(self.build, rejected, publish=True)
            self.assertFalse(rejected.exists())

    def test_pages_usage_warns_at_ninety_percent(self):
        summary = self.root / "summary.md"
        summary.write_text("Collector results\n")
        with patch("tools.pages_snapshot.PAGES_MAX_BYTES", 1_000):
            for size, warning in ((899, False), (900, True), (1_000, True)):
                with self.subTest(size=size), redirect_stdout(io.StringIO()) as output:
                    report_pages_usage(size, summary)
                    self.assertIn(f"{1_000 - size} bytes remaining", output.getvalue())
                    self.assertEqual("::warning::" in output.getvalue(), warning)
        report = summary.read_text()
        self.assertTrue(report.startswith("Collector results\n"))
        self.assertIn("900 of 1,000 bytes (100 bytes remaining)", report)
        self.assertNotIn("::warning::", report)

    def test_rejects_missing_fetch_even_without_a_declared_foreign_key(self):
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.execute("INSERT INTO jw_catalog_lesson_infos VALUES (999)")
        with self.assertRaisesRegex(ValueError, "missing fetch reference"):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())

    def test_rejects_broken_foreign_keys_in_the_full_snapshot(self):
        with closing(sqlite3.connect(self.raw)) as db, db:
            db.execute("INSERT INTO jw_lessons VALUES (999)")
        original = self.raw.read_bytes()
        with self.assertRaisesRegex(ValueError, "foreign key"):
            stage(self.build, self.pages, publish=True)
        self.assertFalse(self.pages.exists())
        self.assertEqual(self.raw.read_bytes(), original)
