import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.snapshot_health import BUILDER_NAMES, main, publication_summary


class PublishedHealthTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 13, 10, tzinfo=UTC)
        clock = self.enterContext(
            patch("tools.snapshot_health.datetime", wraps=datetime)
        )
        clock.now.return_value = self.now
        stamp = "2026-12-13T08:30:00+00:00"
        self.scope: dict[str, list[int]] = {
            "unavailableCurriculumSemesterJwIds": [],
            "unavailableExamSemesterJwIds": [],
        }
        self.builders: dict[str, dict[str, object]] = {
            name: {"status": "ok", "lastSuccessfulAt": stamp} for name in BUILDER_NAMES
        }
        self.manifest: dict[str, object] = {
            "manifestVersion": 1,
            "generatedAt": stamp,
            "snapshot": {"sha256": "b" * 64},
            "health": "complete",
            "sourceAvailability": self.scope,
        }
        self.status: dict[str, object] = {
            "generatedAt": stamp,
            "snapshotSha256": "b" * 64,
            "health": "complete",
            "retainedCurriculumSemesterJwIds": [128],
            "builders": self.builders,
        }

    def test_source_age_uses_the_exact_boundary_and_time_zone(self):
        self.builders["jw"]["lastSuccessfulAt"] = "2026-12-12T18:00:00+08:00"
        text, ok = publication_summary(self.manifest, self.status, self.now, 24)
        self.assertTrue(ok)
        self.assertIn("| jw | ok | 2026-12-12 10:00:00 | 24h 00m |", text)
        self.assertIn("| publication | complete | 2026-12-13 08:30:00 | 1h 30m |", text)
        self.assertIn("- Retained curriculum semesters: **1**", text)
        later = self.now + timedelta(microseconds=1)
        text, ok = publication_summary(self.manifest, self.status, later, 24)
        self.assertFalse(ok)
        self.assertEqual(text.count("stale"), 1)
        self.assertTrue(publication_summary(self.manifest, self.status, later)[1])

    def test_failed_collection_shows_last_success_without_disclosing_errors(self):
        self.manifest["health"] = self.status["health"] = "degraded"
        self.builders["young"] = {
            "status": "failed",
            "lastSuccessfulAt": "2026-12-11T10:00:00Z",
            "error": "private upstream details",
        }
        self.scope["unavailableExamSemesterJwIds"] = [101, 102]
        text, ok = publication_summary(self.manifest, self.status, self.now, 24)
        self.assertFalse(ok)
        self.assertIn("| young | failed | 2026-12-11 10:00:00 | 48h 00m  stale |", text)
        self.assertIn("exams **2**", text)
        self.assertNotIn("private", text)

    def test_mixed_publications_do_not_display_collector_times(self):
        for key, value in (
            ("generatedAt", "2026-12-12T08:30:00+00:00"),
            ("snapshotSha256", "c" * 64),
            ("health", "degraded"),
        ):
            with self.subTest(key=key):
                text, ok = publication_summary(
                    self.manifest, self.status | {key: value}, self.now
                )
                self.assertFalse(ok)
                self.assertIn("disagree", text)
                self.assertNotIn("young", text)

    def test_unavailable_semesters_and_missing_sources_fail_independently(self):
        scope = self.scope["unavailableCurriculumSemesterJwIds"]
        scope.append(128)
        self.assertFalse(publication_summary(self.manifest, self.status, self.now)[1])
        scope.clear()
        builders = self.builders
        del builders["young"]
        builders["private unknown source"] = {"status": "private"}
        text, ok = publication_summary(self.manifest, self.status, self.now)
        self.assertFalse(ok)
        self.assertIn("inventory", text)
        self.assertIn("| young | unknown | unknown | unknown |", text)
        self.assertNotIn("private", text)

    def test_invalid_or_future_success_is_unknown(self):
        for value in (
            None,
            0,
            "private",
            "2026-12-13T08:00:00",
            "2026-12-13T08:30:01Z",
        ):
            with self.subTest(value=value):
                self.builders["jw"]["lastSuccessfulAt"] = value
                text, ok = publication_summary(self.manifest, self.status, self.now)
                self.assertFalse(ok)
                self.assertIn("| jw | ok | unknown | unknown |", text)
                self.assertNotIn("private", text)

    def test_malformed_publication_cannot_pass(self):
        for override in (
            {"manifestVersion": True},
            {"snapshot": {"sha256": "bad"}},
            {"generatedAt": "2026-12-13T10:01:00Z"},
            {"sourceAvailability": {}},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError):
                publication_summary(self.manifest | override, self.status, self.now)

    def test_local_platform_check_still_uses_only_artifacts(self):
        with (
            TemporaryDirectory() as root,
            patch("sys.argv", ["snapshot_health", root, "--platform", "young"]),
            patch("tools.snapshot_health.read_json") as read,
            redirect_stdout(io.StringIO()) as output,
        ):
            path = Path(root) / "collector-status-young" / "build-status.json"
            path.parent.mkdir()
            path.write_text(json.dumps({"builders": {"young": {"status": "ok"}}}))
            main()
            self.assertIn("completed successfully", output.getvalue())
            path.write_text(json.dumps({"builders": {"young": {"status": "failed"}}}))
            with self.assertRaisesRegex(SystemExit, "Incomplete collectors: young"):
                main()
            read.assert_not_called()

    def test_command_only_reads_public_json(self):
        with (
            patch("sys.argv", ["snapshot_health", "--published"]),
            patch(
                "tools.request_import.urlopen",
                side_effect=[
                    io.BytesIO(json.dumps(value).encode())
                    for value in (self.manifest, self.status)
                ],
            ) as fetch,
            redirect_stdout(io.StringIO()) as output,
        ):
            main()
        self.assertEqual(
            [call.args[0].get_method() for call in fetch.call_args_list], ["GET", "GET"]
        )
        self.assertEqual(
            [call.args[0].full_url for call in fetch.call_args_list],
            [
                "https://github.com/Life-USTC/static/releases/latest/download/manifest.json",
                "https://github.com/Life-USTC/static/releases/latest/download/build-status.json",
            ],
        )
        self.assertIn("blackboard", output.getvalue())

    def test_opt_in_compares_the_exact_applied_snapshot_at_postgres_precision(self):
        stamp = "2026-12-13T16:30:00.842746+08:00"
        self.manifest["generatedAt"] = self.status["generatedAt"] = stamp
        receipt = {
            "snapshot": {
                "sha256": "b" * 64,
                "generatedAt": "2026-12-13T08:30:00.842Z",
                "youngSyncedAt": "2026-12-13T08:28:45.906Z",
            }
        }
        url = "https://server.example/api/catalog/snapshot"
        with (
            patch("sys.argv", ["snapshot_health", "--published", "--applied-url", url]),
            patch(
                "tools.request_import.urlopen",
                side_effect=[
                    io.BytesIO(json.dumps(value).encode())
                    for value in (self.manifest, self.status, receipt)
                ],
            ) as fetch,
            redirect_stdout(io.StringIO()) as output,
        ):
            main()
        request = fetch.call_args_list[2].args[0]
        self.assertEqual(request.full_url, url)
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.get_header("Cache-control"), "no-cache")
        self.assertEqual(
            request.get_header("User-agent"), "Life-USTC-Snapshot-Health/1.0"
        )
        self.assertTrue(
            all(
                not call.args[0].has_header("User-agent")
                for call in fetch.call_args_list[:2]
            )
        )
        self.assertIn("Applied snapshot matches the publication", output.getvalue())
        self.assertIn("Generated 2026-12-13T08:30:00.842Z", output.getvalue())
        self.assertIn("Young last synced 2026-12-13T08:28:45.906Z", output.getvalue())
        self.assertIn("Cache confirmation needs a separate receipt", output.getvalue())

    def test_opt_in_distinguishes_lag_mismatch_absence_and_bad_responses(self):
        applied = {
            "sha256": "b" * 64,
            "generatedAt": "2026-12-13T08:30:00.000Z",
            "youngSyncedAt": None,
        }
        another = applied | {"sha256": "c" * 64}
        earlier = "2026-12-13T08:00:00.000Z"
        later = "2026-12-13T09:00:00.000Z"
        cases = (
            ({"snapshot": applied}, "Young last synced unknown", 0),
            (
                {"snapshot": another | {"generatedAt": earlier}},
                "older applied snapshot",
                1,
            ),
            ({"snapshot": another}, "Applied snapshot differs", 1),
            (
                {"snapshot": applied | {"generatedAt": earlier}},
                "Applied snapshot differs",
                1,
            ),
            (
                {"snapshot": another | {"generatedAt": later}},
                "Applied snapshot differs",
                1,
            ),
            ({"snapshot": None}, "Server has no applied snapshot", 1),
            ({}, "Applied snapshot receipt unavailable", 1),
            ({"snapshot": "private"}, "Applied snapshot receipt unavailable", 1),
            (
                {"snapshot": applied | {"sha256": "B" * 64}},
                "Applied snapshot receipt unavailable",
                1,
            ),
            (
                {"snapshot": applied | {"youngSyncedAt": "private"}},
                "Applied snapshot receipt unavailable",
                1,
            ),
            (TimeoutError("private"), "Applied snapshot receipt unavailable", 1),
        )
        argv = [
            "snapshot_health",
            "--published",
            "--applied-url",
            "https://server.example/snapshot",
        ]
        for receipt, message, exit_code in cases:
            with (
                self.subTest(receipt=receipt),
                patch("sys.argv", argv),
                patch(
                    "tools.snapshot_health.read_json",
                    side_effect=[self.manifest, self.status, receipt],
                ),
                redirect_stdout(io.StringIO()) as output,
            ):
                if exit_code:
                    with self.assertRaises(SystemExit) as error:
                        main()
                    self.assertEqual(error.exception.code, exit_code)
                else:
                    main()
                self.assertIn(message, output.getvalue())
                self.assertNotIn("private", output.getvalue())

    def test_opt_in_skips_server_read_when_publication_files_disagree(self):
        argv = [
            "snapshot_health",
            "--published",
            "--applied-url",
            "https://server.example/snapshot",
        ]
        with (
            patch("sys.argv", argv),
            patch(
                "tools.snapshot_health.read_json",
                side_effect=[self.manifest, self.status | {"snapshotSha256": "c" * 64}],
            ) as read,
            redirect_stdout(io.StringIO()) as output,
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(read.call_count, 2)
        self.assertIn("Published files disagree", output.getvalue())

    def test_unavailable_or_invalid_responses_never_print_the_payload(self):
        for response in (
            TimeoutError("private"),
            io.BytesIO(b"private"),
            io.BytesIO(b"x" * 65537),
        ):
            with (
                self.subTest(response=response),
                patch("sys.argv", ["snapshot_health", "--published"]),
                patch("tools.request_import.urlopen", side_effect=[response]),
                self.assertRaises(SystemExit) as error,
            ):
                main()
            self.assertNotIn("private", str(error.exception))
            self.assertNotEqual(error.exception.code, 0)

    def test_published_age_failure_and_invalid_options_have_distinct_exit_codes(self):
        with (
            patch(
                "sys.argv", ["snapshot_health", "--published", "--max-age-hours", "1"]
            ),
            patch(
                "tools.snapshot_health.read_json",
                side_effect=[self.manifest, self.status],
            ),
            redirect_stdout(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 1)
        for args in (
            ["--published", "--max-age-hours", "0"],
            ["artifacts", "--max-age-hours", "2"],
            ["--published", "--platform", "jw"],
            ["artifacts", "--published"],
            ["artifacts", "--applied-url", "https://server.example/snapshot"],
            ["--published", "--applied-url", "file:///private"],
            ["--published", "--applied-url", "https://private@server.example/snapshot"],
        ):
            with (
                self.subTest(args=args),
                patch("sys.argv", ["snapshot_health", *args]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                main()
            self.assertEqual(error.exception.code, 2)
