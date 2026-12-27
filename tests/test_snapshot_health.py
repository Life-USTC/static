import json
import tempfile
import unittest
from pathlib import Path

from tools.snapshot_health import PLATFORM_BUILDERS, build_health, incomplete_collectors


class CollectorCompletenessTest(unittest.TestCase):
    def test_partial_success_is_degraded_at_publication(self):
        self.assertEqual(build_health({"jw": {"status": "ok"}}), "degraded")

    def test_all_collectors_must_report_fresh_success(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for platform, names in PLATFORM_BUILDERS.items():
                target = root / f"collector-status-{platform}"
                target.mkdir()
                (target / "build-status.json").write_text(
                    json.dumps({"builders": {name: {"status": "ok"} for name in names}})
                )
            self.assertEqual(incomplete_collectors(root), [])
            jw = root / "collector-status-jw" / "build-status.json"
            jw.write_text(json.dumps({"builders": {"jw": {"status": "failed"}}}))
            self.assertEqual(incomplete_collectors(root), ["jw"])
            self.assertEqual(incomplete_collectors(root, "young"), [])

    def test_flat_artifact_only_satisfies_the_selected_platform(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            status = root / "build-status.json"
            status.write_text(json.dumps({"builders": {"jw": {"status": "ok"}}}))
            self.assertEqual(incomplete_collectors(root, "jw"), [])
            self.assertTrue(incomplete_collectors(root, "young"))
            self.assertEqual(len(incomplete_collectors(root)), len(PLATFORM_BUILDERS))
            status.write_text(json.dumps({"builders": {"jw": {"status": "failed"}}}))
            self.assertEqual(incomplete_collectors(root, "jw"), ["jw"])

    def test_missing_and_malformed_results_fail_closed(self):
        for payload in (
            None,
            "invalid",
            "[]",
            '{"builders":{}}',
            '{"builders":{"jw":null}}',
        ):
            with (
                self.subTest(payload=payload),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                target = root / "collector-status-jw"
                target.mkdir()
                if payload is not None:
                    (target / "build-status.json").write_text(payload)
                self.assertTrue(incomplete_collectors(root, "jw"))

    def test_one_success_cannot_hide_missing_catalog_builders(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "collector-status-catalog"
            target.mkdir()
            (target / "build-status.json").write_text(
                json.dumps({"builders": {"course_catalog": {"status": "ok"}}})
            )
            self.assertTrue(incomplete_collectors(root, "catalog"))
