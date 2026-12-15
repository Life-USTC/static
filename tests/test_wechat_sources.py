import base64
import csv
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx

from tools import wechat_sources as sources

LUG = "MP_WXS_3013577784"
SECOND = "MP_WXS_12345"
BIZ = base64.b64encode(b"3013577784").decode()
KEY = "wrk-example"
ARTICLE = f"https://mp.weixin.qq.com/s?mid=42&__biz={BIZ}"


class WeChatSourceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "export.csv"
        self.env = self.root / "test.env"
        self.env.write_text(f"WEREAD_API_KEY={KEY}\n")
        self.start = self.enterContext(patch("tools.wechat_sources.time.sleep"))
        self.enterContext(patch.dict(os.environ, {"WEREAD_API_KEY": ""}))

    def check_cli(self, *args, handler=None, status=0):
        def send(request):
            if handler is None:
                self.fail("unexpected network access")
            return handler(request)

        client = httpx.Client(transport=httpx.MockTransport(send))
        out, err = io.StringIO(), io.StringIO()
        with (
            patch("tools.wechat_sources.httpx.Client", return_value=client),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = sources.main(list(args))
        self.assertEqual(code, status, err.getvalue())
        for private in (KEY, "private-field", "mp.weixin.qq.com/s?"):
            self.assertNotIn(private, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue() or "[]")

    def test_inventory_has_separate_ids_and_needs_no_key(self):
        with patch("tools.wechat_sources.api_key", side_effect=AssertionError):
            rows = self.check_cli()
        self.assertTrue(any(row["id"] == LUG for row in rows))
        self.assertTrue(all(row["label"] for row in rows))
        self.assertEqual(len({row["id"] for row in rows}), len(rows))

    def test_links_and_ids_are_merged_without_forwarding_url(self):
        links = self.root / "public.txt"
        links.write_text(f"\n{ARTICLE}&extra=private-field\n")
        registry = self.root / "registry.csv"
        registry.write_text(f"id,name,aliases,campus_hosts\n{LUG},中科大LUG,,\n")
        rows = self.check_cli(
            "--links",
            str(links),
            "--id",
            "wechat-3013577784",
            "--registry",
            str(registry),
        )
        self.assertEqual(rows, [{"id": LUG, "label": "中科大LUG"}])
        self.assertEqual(
            sources.link_id(ARTICLE.replace("/s?", "/mp/appmsg/show?")), LUG
        )
        for bad in (
            ARTICLE + "&__biz=",
            ARTICLE.replace("mp.weixin.qq.com", "mp.weixin.qq.com.example"),
            ARTICLE.replace("/s?", "/unknown?"),
            ARTICLE.replace(BIZ, "###"),
            ARTICLE.replace(BIZ, "YWJjZGVm"),
            "https://mp.weixin.qq.com/s/short-link",
            "",
        ):
            links.write_text(bad)
            self.check_cli("--links", str(links), "--weread", status=2)
        self.check_cli("--id", "MP_WXS_0000", status=2)
        registry.write_text("id,name\nMP_WXS_12345\n")
        self.check_cli("--registry", str(registry), status=2)

    def test_public_counts_and_private_lookups_use_separate_headers(self):
        def service(request):
            self.assertNotIn("cookie", request.headers)
            if request.method == "GET":
                self.assertEqual(str(request.url), sources.DIRECTORY)
                self.assertNotIn("authorization", request.headers)
                group = {
                    "organizationLevel": "wechat",
                    "sources": [
                        {
                            "id": "wechat-3013577784",
                            "name": "中科大LUG",
                            "publicationCount": 172,
                            "lastPublishedAt": None,
                        }
                    ],
                }
                return httpx.Response(200, json={"groups": [group]})
            self.assertEqual(str(request.url), sources.GATEWAY)
            self.assertEqual(request.headers["authorization"], f"Bearer {KEY}")
            self.assertEqual(
                json.loads(request.content),
                {
                    "api_name": "/book/info",
                    "bookId": LUG,
                    "skill_version": "1.0.6",
                },
            )
            return httpx.Response(
                200,
                json={
                    "bookId": LUG,
                    "title": "中科大LUG",
                    "secret": "private-field",
                },
            )

        args = [
            "--id",
            LUG,
            "--weread",
            "--coverage",
            "--env-file",
            str(self.env),
            "--output",
            str(self.out),
        ]
        (result,) = self.check_cli(*args, handler=service)
        self.assertEqual(result["server"]["articles"], 172)
        self.assertEqual(result["weread"], "中科大LUG")
        with self.out.open(newline="") as stream:
            self.assertEqual(
                list(csv.reader(stream)),
                [["id", "name", "aliases", "campus_hosts"], [LUG, "中科大LUG", "", ""]],
            )
        self.out.write_text("preserved")
        self.check_cli(*args, handler=service, status=2)
        self.assertEqual(self.out.read_text(), "preserved")

    def test_unavailable_profile_does_not_enter_partial_export(self):
        def reply(request):
            mp_id = json.loads(request.content)["bookId"]
            title = "LUG" if mp_id == LUG else "该账号已注销"
            return httpx.Response(200, json={"bookId": mp_id, "title": title})

        with patch.dict(os.environ, {"WEREAD_API_KEY": KEY}):
            rows = self.check_cli(
                "--weread",
                "--id",
                LUG,
                "--id",
                SECOND,
                "--output",
                str(self.out),
                handler=reply,
                status=1,
            )
        self.assertEqual([row["weread"] for row in rows], ["LUG", None])
        self.start.assert_called_once_with(1)
        self.assertNotIn(SECOND, self.out.read_text())

    def test_untrusted_profiles_and_gateway_errors(self):
        args = [
            "--weread",
            "--env-file",
            str(self.env),
            "--id",
            LUG,
            "--output",
            str(self.out),
        ]
        for payload in (
            {"bookId": SECOND, "title": "Other"},
            {"bookId": LUG, "title": "=1+1"},
            {"bookId": LUG, "title": KEY},
            {"bookId": LUG},
            {"errcode": -1, "message": "private-field"},
        ):
            self.check_cli(
                *args,
                handler=lambda _, data=payload: httpx.Response(200, json=data),
                status=1,
            )
            self.assertFalse(self.out.exists())
        for status in (302, 401, 429, 503):
            seen = []

            def failed(request, code=status, log=seen):
                log.append(request.url)
                return httpx.Response(
                    code,
                    headers={"location": "https://example.org"},
                    text="private-field",
                )

            self.check_cli(*args, "--id", SECOND, handler=failed, status=1)
            self.assertEqual(seen, [sources.GATEWAY])
        self.assertFalse(self.out.exists())

    def test_missing_key_or_directory_failure(self):
        self.check_cli("--weread", "--env-file", str(self.root / "missing"), status=2)
        with self.assertRaises(SystemExit):
            self.check_cli("--output", str(self.out))

        def unavailable(_):
            raise httpx.ReadTimeout("private-field")

        (row,) = self.check_cli(
            "--coverage", "--id", LUG, handler=unavailable, status=1
        )
        self.assertIsNone(row["server"])
