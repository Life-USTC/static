import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import Column, Integer, MetaData, Table

from src.sqlite_backend import open_engine, sqlite_driver
from tests.fixtures.catalog_cache import seed_catalog_cache
from tools.verify_build import (
    BUILDER_NAMES,
    CONTRACT_BUILDERS,
    DEFAULT_DIAGNOSTIC_DIR,
    BuildVerificationError,
    _verify_builder_outputs,
    _verify_section_counts,
    main,
    verify_build,
)


class BuildVerificationTest(unittest.TestCase):
    def test_direct_script_entrypoint(self) -> None:
        subprocess.run([sys.executable, "tools/verify_build.py", "--help"], check=True)

    def test_section_coverage_matches_each_semester(self) -> None:
        engine = open_engine(":memory:")
        self.addCleanup(engine.dispose)
        db = self.enterContext(engine.connect())
        driver = sqlite_driver(db)
        driver.executescript("""
            CREATE TABLE metadata(key TEXT, value TEXT);
            CREATE TABLE catalog_teach_lesson_infos(semester_id TEXT);
            INSERT INTO metadata VALUES
                ('catalog_semester_details_1','{"lesson_profile_rows":1}');
            INSERT INTO catalog_teach_lesson_infos VALUES ('1');
        """)
        _verify_section_counts(db)
        for sql in (
            "INSERT INTO catalog_teach_lesson_infos VALUES ('2')",
            "DELETE FROM catalog_teach_lesson_infos",
        ):
            db.exec_driver_sql(sql)
            with self.assertRaises(BuildVerificationError):
                _verify_section_counts(db)

    def test_publication_rejects_a_snapshot_missing_cached_catalog_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sqlite3.connect(root / "life-ustc-static.sqlite").close()
            builders = {name: {"status": "failed"} for name in BUILDER_NAMES}
            with self.assertRaisesRegex(BuildVerificationError, "no such table"):
                _verify_builder_outputs(root, builders)

    def _build(self, successful: tuple[str, ...]) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        build_dir = root / "build"
        schema_dir = build_dir / "schemas" / "upstream"
        schema_dir.mkdir(parents=True)
        for index in range(11):
            (schema_dir / f"schema-{index}.expected.schema.json").write_text(
                "{}", encoding="utf-8"
            )
        builders = {
            name: {"status": "ok" if name in successful else "failed"}
            for name in BUILDER_NAMES
        }
        (build_dir / "build-status.json").write_text(
            json.dumps({"builders": builders}), encoding="utf-8"
        )
        (build_dir / "imgs" / "rooms").mkdir(parents=True)
        (build_dir / "imgs" / "rooms" / "3A201.png").write_bytes(b"png")
        (build_dir / "room_maps.json").write_text(
            json.dumps(
                {"rooms": [{"code": "3A201", "imagePath": "imgs/rooms/3A201.png"}]}
            ),
            encoding="utf-8",
        )

        snapshot = build_dir / "life-ustc-static.sqlite"
        seed_catalog_cache(snapshot)
        if "jw" in successful:
            schema = MetaData()
            for name in (
                "jw_catalog_course_infos",
                "jw_catalog_lesson_infos",
                "jw_ws_schedule_table_datum",
            ):
                Table(name, schema, Column("id", Integer))
            engine = open_engine(snapshot)
            self.addCleanup(engine.dispose)
            schema.create_all(engine)
        if "catalog_curriculum" in successful:
            (build_dir / "life-ustc-static-guesses.sqlite").touch()
        return build_dir

    def test_failed_curriculum_source_skips_missing_contract_report(self) -> None:
        build_dir = self._build(("catalog_curriculum",))
        summary = build_dir / "summary.md"
        status_path = build_dir / "build-status.json"
        status = json.loads(status_path.read_text())
        status["builders"]["jw"].update(
            error="ReadTimeout", lastSuccessfulAt="2026-09-01T00:00:00+00:00"
        )
        status_path.write_text(json.dumps(status))
        verify_build(
            build_dir=build_dir,
            status_path=status_path,
            diagnostic_dir=build_dir / "missing-observed",
            summary_path=summary,
        )
        self.assertIn("Contract diagnostics are skipped", summary.read_text())
        self.assertIn(
            "| jw | failed (ReadTimeout) | 2026-09-01T00:00:00+00:00 |",
            summary.read_text(),
        )
        self.assertIn("| young | failed | unknown |", summary.read_text())

    def test_split_build_validates_observed_report_only_when_requested(self) -> None:
        build_dir = self._build(CONTRACT_BUILDERS)
        status_path = build_dir / "build-status.json"
        verify_build(build_dir=build_dir, status_path=status_path)

        diagnostic_dir = build_dir / "observed"
        with self.assertRaisesRegex(BuildVerificationError, "Expected 5 observed"):
            verify_build(
                build_dir=build_dir,
                status_path=status_path,
                diagnostic_dir=diagnostic_dir,
            )
        diagnostic_dir.mkdir()
        for index in range(5):
            (diagnostic_dir / f"schema-{index}.observed.schema.json").write_text(
                "{}", encoding="utf-8"
            )
        (diagnostic_dir / "contract-report.json").write_text(
            '{"summary":{"errors":0,"warnings":0,"issueCounts":{}},"coverage":{}}',
            encoding="utf-8",
        )
        summary = build_dir / "summary.md"
        verify_build(
            build_dir=build_dir,
            status_path=status_path,
            diagnostic_dir=diagnostic_dir,
            summary_path=summary,
        )
        self.assertIn("## Upstream contract diagnostics", summary.read_text())

    def test_successful_collector_requires_tables_in_snapshot(self) -> None:
        for builder, table in (
            ("young", "young_mobile_item_enrolment_list"),
            ("blackboard", "blackboard_resources"),
        ):
            with self.subTest(builder=builder):
                build_dir = self._build((builder,))
                with self.assertRaisesRegex(BuildVerificationError, table):
                    verify_build(
                        build_dir=build_dir,
                        status_path=build_dir / "build-status.json",
                    )

    def test_cli_opt_in_uses_default_diagnostic_dir(self) -> None:
        with (
            patch("sys.argv", ["verify_build.py", "--verify-contracts"]),
            patch("tools.verify_build.verify_build") as verify,
        ):
            self.assertEqual(main(), 0)
        self.assertEqual(
            verify.call_args.kwargs["diagnostic_dir"], DEFAULT_DIAGNOSTIC_DIR
        )
