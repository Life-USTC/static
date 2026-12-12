import json
import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import httpx

import main
from main import _run_builders
from src.http import RequestSession
from src.platforms.catalog.session import CatalogSession


class BuilderIsolationTest(unittest.IsolatedAsyncioTestCase):
    async def test_failed_builder_records_status_and_later_builder_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            status_path = root / "build-status.json"
            later_builder_ran = False

            async def failing_builder() -> None:
                raise RuntimeError("upstream unavailable")

            async def succeeding_builder() -> None:
                nonlocal later_builder_ran
                later_builder_ran = True

            with (
                patch.dict(os.environ, {"GITHUB_ACTIONS": ""}),
                self.assertLogs(level="ERROR") as logs,
            ):
                results = await _run_builders(
                    [
                        ("catalog", failing_builder),
                        ("young", succeeding_builder),
                    ],
                    status_path=status_path,
                )

            status = json.loads(status_path.read_text(encoding="utf-8"))

            self.assertTrue(later_builder_ran)
            self.assertEqual(results["catalog"]["status"], "failed")
            self.assertNotIn("lastSuccessfulAt", results["catalog"])
            self.assertNotIn("upstream unavailable", "".join(logs.output))
            self.assertNotIn("upstream unavailable", status_path.read_text())
            self.assertEqual(results["young"]["status"], "ok")
            observed = datetime.fromisoformat(results["young"]["lastSuccessfulAt"])
            self.assertIsNotNone(observed.tzinfo)
            self.assertLessEqual(
                observed, datetime.fromisoformat(status["generated_at"])
            )
            self.assertEqual(status["builders"], results)

    async def test_catalog_collectors_start_anonymous_even_with_credentials(self):
        sessions = []

        async def collect(session, store):
            sessions.append(session)

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(
                os.environ,
                {
                    "USTC_PORTAL_TOKEN": "dummy-user",
                    "USTC_IDENTITY": "graduate",
                },
                clear=True,
            ),
            patch.object(main, "__file__", str(Path(directory) / "main.py")),
            patch.object(main, "load_dotenv"),
            patch("sys.argv", ["main.py", "--catalog-relationships"]),
            patch.object(main, "refresh_catalog_groups", collect),
            patch.object(main, "refresh_study_plans", collect),
            patch.object(main, "export_upstream_schemas", return_value=[]),
            patch.object(
                main, "USTCSession", side_effect=AssertionError("unexpected login")
            ),
        ):
            await main._main()
        self.assertEqual(len(sessions), 2)
        self.assertIs(sessions[0], sessions[1])
        self.assertTrue(sessions[0].client.is_closed)

    async def test_required_catalog_login_precedes_all_collectors(self) -> None:
        events = []
        sessions = []

        async with httpx.AsyncClient() as client:

            @asynccontextmanager
            async def sign_in():
                events.append("login")
                yield RequestSession(client=client, page=None, timeout_ms=45_000)
                events.append("logout")

            async def collect(session, store):
                events.append("collect")
                sessions.append(session)

            auth = sign_in()
            with (
                tempfile.TemporaryDirectory() as directory,
                patch.dict(os.environ, {"USTC_CATALOG_REQUIRE_LOGIN": "1"}, clear=True),
                patch.object(main, "__file__", str(Path(directory) / "main.py")),
                patch.object(main, "load_dotenv"),
                patch("sys.argv", ["main.py", "--catalog-relationships"]),
                patch.object(main, "refresh_catalog_groups", collect),
                patch.object(main, "refresh_study_plans", collect),
                patch.object(main, "export_upstream_schemas", return_value=[]),
                patch.object(main, "USTCSession", return_value=auth) as authenticate,
            ):
                await main._main()

            authenticate.assert_called_once_with(catalog_login=True, jw_login=False)
            self.assertEqual(events, ["login", "collect", "collect", "logout"])
            self.assertIs(sessions[0], sessions[1])
            self.assertIsInstance(sessions[0], CatalogSession)
            self.assertIs(sessions[0].client, client)
            self.assertEqual(sessions[0].timeout_ms, 45_000)
