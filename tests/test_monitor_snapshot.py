import io
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from tools.monitor_snapshot import RECEIPT, monitor
from tools.snapshot_health import BUILDER_NAMES


class SnapshotMonitorTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 18, 10, tzinfo=UTC)
        self.elapsed = 0
        clock = self.enterContext(patch("tools.monitor_snapshot.datetime"))
        clock.now.side_effect = lambda _: self.now + timedelta(seconds=self.elapsed)
        self.enterContext(
            patch("tools.monitor_snapshot.time.monotonic", lambda: self.elapsed)
        )
        self.enterContext(patch("tools.monitor_snapshot.time.sleep", self.advance))
        self.fetch = self.enterContext(patch("tools.monitor_snapshot.fetch"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.identity = {
            "generatedAt": "2026-12-18T09:55:00.123456Z",
            "sha256": "a" * 64,
        }
        self.receipt = {
            "snapshot": self.identity
            | {"generatedAt": "2026-12-18T09:55:00.123Z", "youngSyncedAt": None}
        }
        self.old = {
            "snapshot": {
                "generatedAt": "2026-12-15T13:29:37.613Z",
                "sha256": "b" * 64,
                "youngSyncedAt": None,
            }
        }
        common = {"generatedAt": self.identity["generatedAt"], "health": "complete"}
        self.manifest = common | {
            "manifestVersion": 1,
            "snapshot": self.identity,
            "sourceAvailability": {
                "unavailableCurriculumSemesterJwIds": [],
                "unavailableExamSemesterJwIds": [],
            },
        }
        self.status: dict = common | {
            "snapshotSha256": self.identity["sha256"],
            "builders": {
                name: {"status": "ok", "lastSuccessfulAt": common["generatedAt"]}
                for name in BUILDER_NAMES
            },
            "retainedCurriculumSemesterJwIds": [],
        }

    def advance(self, seconds):
        self.elapsed += seconds

    def test_pinned_import_survives_old_receipt_and_network_error(self):
        self.fetch.side_effect = [self.old, OSError("private detail"), self.receipt]
        monitor(self.identity)
        self.assertEqual(self.elapsed, 120)
        self.assertEqual([c.args[0] for c in self.fetch.call_args_list], [RECEIPT] * 3)
        self.assertIn("Generation to confirmation: 420s", self.output.getvalue())
        self.assertNotIn("private detail", self.output.getvalue())

    def test_slow_success_warns_without_failing(self):
        self.fetch.side_effect = [self.old] * 6 + [self.receipt]
        monitor(self.identity)
        self.assertIn("::warning::", self.output.getvalue())

    def test_wrong_hash_never_confirms(self):
        self.fetch.return_value = self.receipt
        with self.assertRaises(SystemExit):
            monitor(self.identity | {"sha256": "c" * 64})
        self.assertEqual(self.elapsed, 1800)
        self.assertIn("differs", self.output.getvalue())

    def test_hourly_monitor_recovers_from_publication_switch(self):
        self.fetch.side_effect = [
            OSError(),
            self.manifest,
            self.status,
            self.old,
            self.manifest,
            self.status,
            self.receipt,
        ]
        monitor()
        self.assertEqual(self.elapsed, 120)
        self.assertNotIn("Generation to confirmation", self.output.getvalue())

    def test_hourly_monitor_stops_after_rollout_grace(self):
        self.fetch.side_effect = [self.manifest, self.status, self.old] * 32
        with self.assertRaises(SystemExit):
            monitor()
        self.assertAlmostEqual(self.elapsed, 1500.123456, places=5)
        self.assertIn("older applied snapshot", self.output.getvalue())

    def test_matching_receipt_does_not_mask_stale_collectors(self):
        self.status["builders"]["jw"]["lastSuccessfulAt"] = "2026-12-16T09:00:00Z"
        self.fetch.side_effect = [self.manifest, self.status, self.receipt] * 3
        with self.assertRaises(SystemExit):
            monitor()
        self.assertEqual(self.elapsed, 120)
        self.assertIn("stale", self.output.getvalue())

    def test_invalid_deployment_cannot_fall_back_to_publication(self):
        with self.assertRaises(SystemExit):
            monitor({})
        self.fetch.assert_not_called()
