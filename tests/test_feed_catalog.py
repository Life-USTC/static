import json
import unittest
from pathlib import Path
from urllib.parse import urlsplit

CATALOG = Path(__file__).resolve().parents[1] / "static" / "feed_source.json"


class FeedCatalogTest(unittest.TestCase):
    def test_sources_are_distinct_and_decodable(self):
        sources = json.loads(CATALOG.read_text(encoding="utf-8"))["sources"]
        self.assertIsInstance(sources, list)
        self.assertTrue(sources, "Empty feed catalog")

        # The reader stores sources by URL and visibility choices by Chinese name.
        seen: dict[tuple[str, str], int] = {}
        for position, source in enumerate(sources, start=1):
            with self.subTest(position=position):
                self.assertIsInstance(source, dict)
                self.assertIsInstance(source.get("locales"), dict)
                for field, value in (
                    ("id", source.get("id")),
                    ("url", source.get("url")),
                    ("locales.zh", source["locales"].get("zh")),
                ):
                    self.assertIsInstance(value, str, field)
                    self.assertTrue(value.strip(), f"Blank {field}")
                    if (field, value) in seen:
                        first = seen[field, value]
                        self.fail(f"Duplicate {field} in rows {first} and {position}")
                    seen[field, value] = position

                url = urlsplit(source["url"])
                self.assertIn(url.scheme, ("http", "https"))
                self.assertTrue(url.hostname, "Missing feed host")
                self.assertNotRegex(url.netloc, r"\s", "Whitespace in feed host")
                for field in ("color", "description"):
                    self.assertIsInstance(source.get(field), str | None, field)
                if (icons := source.get("icons")) is not None:
                    self.assertIsInstance(icons, dict)
                    self.assertIsInstance(icons.get("sf-symbols"), str | None)
