"""Check public WeChat account identities without changing the feed inventory."""

from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from dotenv import dotenv_values

INVENTORY = Path(__file__).resolve().parents[1] / "static/feed_source.json"
GATEWAY = "https://i.weread.qq.com/api/agent/gateway"
SITE = "https://life-ustc.tiankaima.dev"
DIRECTORY = f"{SITE}/api/publications/sources"


def account_id(value: str) -> str:
    match = re.fullmatch(r"(?:MP_WXS_|wechat-)([1-9][0-9]{4,18})", value)
    if not match:
        raise ValueError
    return "MP_WXS_" + match[1]


def link_id(value: str) -> str:
    """Use only an explicit account number, without requesting the article."""
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or url.netloc != "mp.weixin.qq.com"
        or url.path not in ("/s", "/mp/appmsg/show")
    ):
        raise ValueError
    (biz,) = parse_qs(url.query, keep_blank_values=True, max_num_fields=80)["__biz"]
    if not re.fullmatch(r"[A-Za-z0-9+/]{7,26}={0,2}", biz):
        raise ValueError
    digits = base64.b64decode(biz + "=" * (-len(biz) % 4), validate=True)
    return account_id("MP_WXS_" + digits.decode("ascii"))


def inputs(args: argparse.Namespace) -> dict[str, str]:
    rows = {account_id(value): "" for value in args.id}
    if args.links:
        for line in args.links.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                rows[link_id(line.strip())] = ""
    if args.registry:
        with args.registry.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                mp_id = account_id(row["id"])
                name = (row["name"] or "").strip()
                if not name or mp_id in rows and rows[mp_id]:
                    raise ValueError
                rows[mp_id] = name
    if not (args.id or args.links or args.registry):
        for source in json.loads(INVENTORY.read_text(encoding="utf-8"))["sources"]:
            path = urlsplit(source["url"]).path
            if m := re.fullmatch(r"/feeds?/(MP_WXS_[^/]+)\.rss", path):
                rows[account_id(m[1])] = source["locales"]["zh"]
    if not rows:
        raise ValueError
    return rows


def api_key(path: Path) -> str:
    key = os.getenv("WEREAD_API_KEY") or dotenv_values(path, interpolate=False).get(
        "WEREAD_API_KEY"
    )
    if not key or not re.fullmatch(r"wrk-[A-Za-z0-9_+=./~-]+", key):
        raise ValueError
    return key


def source_id(mp_id: str) -> str:
    return "wechat-" + mp_id.removeprefix("MP_WXS_")


def coverage(client: httpx.Client) -> dict[str, dict]:
    response = client.send(httpx.Request("GET", DIRECTORY))
    response.raise_for_status()
    (group,) = (
        row for row in response.json()["groups"] if row["organizationLevel"] == "wechat"
    )
    result = {}
    for row in group["sources"]:
        mp_id = account_id(row["id"])
        name = row["name"]
        if (
            row["id"] != source_id(mp_id)
            or mp_id in result
            or not isinstance(name, str)
            or not name.strip()
            or not name.isprintable()
        ):
            raise ValueError
        result[mp_id] = {
            "name": name,
            "articles": row["publicationCount"],
            "latest": row["lastPublishedAt"],
        }
    return result


def subscriptions(selected: dict[str, str], directory: dict[str, dict]) -> bytes:
    """Export published names and fixed archive URLs, never input labels or links."""
    root = ET.Element("opml", version="2.0")
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "Life@USTC · 微信公众号归档"
    body = ET.SubElement(root, "body")
    for mp_id in selected:
        name = directory[mp_id]["name"]
        source = source_id(mp_id)
        ET.SubElement(
            body,
            "outline",
            type="rss",
            text=name,
            title=name,
            xmlUrl=f"{SITE}/news/sources/{source}/feed.xml",
            htmlUrl=f"{SITE}/news?source={source}",
        )
    ET.indent(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def profile(client: httpx.Client, key: str, mp_id: str) -> str | None:
    request = httpx.Request(
        "POST",
        GATEWAY,
        headers={"Authorization": f"Bearer {key}"},
        json={"api_name": "/book/info", "skill_version": "1.0.6", "bookId": mp_id},
    )
    response = client.send(request)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or data.get("errcode") not in (0, None):
        raise ValueError
    name = data.get("title")
    if (
        data.get("bookId") != mp_id
        or not isinstance(name, str)
        or not name.strip()
        or len(name) > 200
        or not name.isprintable()
        or name.strip().startswith(("=", "+", "-", "@"))
        or "已注销" in name
        or key in name
    ):
        return None
    return name.strip()


def export(path: Path, verified: dict[str, str]) -> None:
    with path.open("x", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "name", "aliases", "campus_hosts"])
        for mp_id, name in verified.items():
            writer.writerow([mp_id, name, "", ""])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--id", action="append", default=[], help="MP_WXS_… or wechat-…"
    )
    parser.add_argument("--links", type=Path, help="one public long link per line")
    parser.add_argument("--registry", type=Path, help="crawler account CSV")
    parser.add_argument("--coverage", action="store_true", help="compare public counts")
    parser.add_argument(
        "--opml",
        type=Path,
        help="save selected public archive feeds (implies --coverage)",
    )
    parser.add_argument("--weread", action="store_true", help="check public profiles")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--output", type=Path, help="new CSV for verified accounts")
    args = parser.parse_args(argv)
    if args.opml:
        args.coverage = True
    if args.output and not args.weread:
        parser.error("--output requires --weread")
    try:
        rows = inputs(args)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        print("Invalid inventory, account ID or public long link.", file=sys.stderr)
        return 2
    try:
        key = api_key(args.env_file) if args.weread else ""
    except (OSError, ValueError):
        print("Check local WEREAD_API_KEY configuration.", file=sys.stderr)
        return 2

    verified = {}
    report = []
    failed = False
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        directory = {}
        if args.coverage:
            try:
                directory = coverage(client)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                print("Public directory unavailable.", file=sys.stderr)
                failed = True
        stopped = False
        for i, (mp_id, label) in enumerate(rows.items()):
            row: dict = {"id": mp_id, "label": label}
            if args.coverage:
                row["server"] = directory.get(mp_id)
            if key:
                row["weread"] = None
                if not stopped:
                    if i:
                        time.sleep(1)
                    try:
                        row["weread"] = profile(client, key, mp_id)
                    except (httpx.HTTPError, ValueError):
                        print("WeRead lookup stopped.", file=sys.stderr)
                        stopped = True
                if row["weread"]:
                    verified[mp_id] = row["weread"]
                else:
                    failed = True
            report.append(row)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.opml:
        if not rows.keys() <= directory.keys():
            print(
                "OPML requires all selected accounts in the public directory.",
                file=sys.stderr,
            )
            return 1
        try:
            data = subscriptions(rows, directory)
            with args.opml.open("xb") as stream:
                stream.write(data)
        except OSError:
            print("Cannot create a new OPML file.", file=sys.stderr)
            return 2
    if args.output and verified:
        try:
            export(args.output, verified)
        except OSError:
            print("Cannot create a new output file.", file=sys.stderr)
            return 2
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
