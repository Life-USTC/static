import io
import json
import unittest
from contextlib import redirect_stdout

import httpx

from tests.check_published_feeds import FEED_LIMIT, PUBLISHED, check

RSS = b"""<rss version="2.0"><channel><title/>
<item><title>Campus</title><link>https://example.org/a</link></item>
<item><title>Duplicate</title><link>https://example.org/a</link></item>
<item><title>No link</title></item>
<item><title>Invalid host</title><link>https://bad host/article</link></item>
<item><title>Invalid port</title><link>https://example.org:bad/article</link></item>
<item><link>https://example.org/b</link></item>
</channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title type="xhtml"><div xmlns="http://www.w3.org/1999/xhtml">Notice</div></title>
<link rel="self" href="https://example.org/self"/>
<link rel="alternate" href="file:///book"/>
<link href="https://example.org/a"/></entry>
<entry><title>Metadata</title><link rel="self" href="https://example.org/b"/></entry>
</feed>"""


class PublishedFeedTests(unittest.TestCase):
    def run_check(self, feeds, published=None):
        sources = [
            {"id": name, "url": f"https://feeds.example.org/{name}"} for name in feeds
        ]
        catalog = json.dumps({"sources": sources}).encode()
        calls = []

        def respond(request):
            calls.append(str(request.url))
            self.assertNotIn("Cookie", request.headers)
            self.assertEqual(request.method, "GET")
            if str(request.url) == PUBLISHED:
                if published is not None:
                    return published
                return httpx.Response(200, content=catalog)
            reply = feeds[request.url.path[1:]]
            if isinstance(reply, Exception):
                raise reply
            return reply

        output = io.StringIO()
        with (
            httpx.Client(transport=httpx.MockTransport(respond)) as client,
            redirect_stdout(output),
        ):
            ok = check(client, catalog)
        expected = [PUBLISHED]
        if published is None:
            expected.extend(source["url"] for source in sources)
        self.assertEqual(calls, expected)
        return ok, output.getvalue()

    def test_usable_links_without_fetching_articles(self):
        ok, output = self.run_check(
            {
                "campus": httpx.Response(
                    200, content=RSS, headers={"Set-Cookie": "session=private"}
                ),
                "notices": httpx.Response(200, content=ATOM),
            }
        )
        self.assertTrue(ok)
        self.assertEqual(
            output.splitlines(),
            [
                "campus HTTP 200 RSS articles=1",
                "notices HTTP 200 Atom articles=1",
                "Available feeds 2/2",
            ],
        )

    def test_catalog_must_match_before_reading_any_channel(self):
        for result in (
            httpx.Response(200, json={"sources": []}),
            httpx.Response(200, content=b"x" * 65537),
            httpx.Response(503),
        ):
            ok, output = self.run_check({"campus": httpx.Response(200)}, result)
            self.assertFalse(ok)
            self.assertTrue(output.startswith("catalog "))

    def test_one_failure_does_not_hide_the_other_channels(self):
        ok, output = self.run_check(
            {
                "down": httpx.Response(525, text="private"),
                "redirect": httpx.Response(302, headers={"location": "/private"}),
                "offline": httpx.ReadTimeout("private"),
                "html": httpx.Response(200, text="<html>private</html>"),
                "broken": httpx.Response(200, content=b"private"),
                "empty": httpx.Response(200, content=b"<rss><channel/></rss>"),
                "large": httpx.Response(200, content=b"x" * (FEED_LIMIT + 1)),
                "doctype": httpx.Response(200, content=b"<!DOCTYPE rss>" + RSS),
                "working": httpx.Response(200, content=RSS),
            }
        )
        self.assertFalse(ok)
        self.assertNotIn("private", output)
        self.assertIn("down HTTP 525", output)
        self.assertIn("empty HTTP 200 RSS articles=0", output)
        self.assertIn("large response too large", output)
        self.assertIn("doctype unexpected XML document type", output)
        self.assertIn("working HTTP 200 RSS articles=1", output)
        self.assertIn("Available feeds 1/9", output)
