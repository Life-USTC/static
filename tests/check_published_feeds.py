"""Check the public RSS and Atom sources manually, outside the snapshot job."""

import json
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx

CATALOG = Path(__file__).resolve().parents[1] / "static" / "feed_source.json"
PUBLISHED = "https://static.life-ustc.tiankaima.dev/feed_source.json"
ATOM = "{http://www.w3.org/2005/Atom}"
FEED_LIMIT = 2 * 1024 * 1024
HEADERS = {
    "Accept-Encoding": "identity",
    "User-Agent": "Life-USTC-FeedCheck/1.0 (+https://github.com/Life-USTC/static)",
}


class FeedCheckError(Exception):
    """Only fixed diagnostics and HTTP status codes may appear in output."""


def read(client: httpx.Client, url: str, limit: int) -> bytes:
    # A standalone request omits cookies received from another channel.
    request = httpx.Request("GET", url, headers=HEADERS)
    with closing(client.send(request, stream=True, follow_redirects=False)) as response:
        if response.status_code != 200:
            raise FeedCheckError(f"HTTP {response.status_code}")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise FeedCheckError("unexpected content encoding")
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > limit:
                raise FeedCheckError("response too large")
            data.extend(chunk)
        return bytes(data)


def web_link(text: str) -> bool:
    try:
        url = urlsplit(text)
        return (
            url.scheme in ("http", "https")
            and bool(url.hostname)
            and not any(char.isspace() for char in url.netloc)
            and url.port != 0
        )
    except ValueError:
        return False


class FeedTree(ET.TreeBuilder):
    def doctype(self, name: str, pubid: str | None, system: str | None) -> None:
        raise FeedCheckError("unexpected XML document type")


def articles(body: bytes) -> tuple[str, int]:
    try:
        root = ET.fromstring(body, parser=ET.XMLParser(target=FeedTree()))
    except (ET.ParseError, ValueError, LookupError):
        raise FeedCheckError("invalid XML") from None

    links: set[str] = set()
    if root.tag == "rss" and (channel := root.find("channel")) is not None:
        kind = "RSS"
        for item in channel.findall("item"):
            link = item.findtext("link", "").strip()
            if item.findtext("title", "").strip() and web_link(link):
                links.add(link)
    elif root.tag == ATOM + "feed":
        kind = "Atom"
        for entry in root.findall(ATOM + "entry"):
            title = entry.find(ATOM + "title")
            if title is None or not any(text.strip() for text in title.itertext()):
                continue
            for item in entry.findall(ATOM + "link"):
                href = item.get("href", "").strip()
                rel = item.get("rel", "alternate").lower()
                if rel == "alternate" and web_link(href):
                    links.add(href)
                    break
    else:
        raise FeedCheckError("expected RSS or Atom")
    return kind, len(links)


def check(client: httpx.Client, catalog: bytes) -> bool:
    try:
        if read(client, PUBLISHED, 65536) != catalog:
            raise FeedCheckError("published catalog differs from checkout")
    except FeedCheckError as exc:
        print(f"catalog {exc}")
        return False
    except (httpx.HTTPError, httpx.InvalidURL):
        print("catalog request failed")
        return False

    sources = json.loads(catalog)["sources"]
    available = 0
    for source in sources:
        name = source["id"]
        try:
            kind, count = articles(read(client, source["url"], FEED_LIMIT))
            print(f"{name} HTTP 200 {kind} articles={count}")
            if count:
                available += 1
        except FeedCheckError as exc:
            print(f"{name} {exc}")
        except (httpx.HTTPError, httpx.InvalidURL):
            print(f"{name} request failed")
    print(f"Available feeds {available}/{len(sources)}")
    return available > 0 and available == len(sources)


if __name__ == "__main__":
    with httpx.Client(timeout=10, trust_env=False) as client:
        raise SystemExit(0 if check(client, CATALOG.read_bytes()) else 1)
