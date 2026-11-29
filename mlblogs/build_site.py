"""Assemble the static site into _site/ (what GitHub Pages serves).

    python -m mlblogs.build_site && python -m http.server -d _site 8000
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from xml.sax.saxutils import escape

from .common import ARTICLES_PATH, ROOT, load_categories, load_json

OUT = ROOT / "_site"
FEED_ITEMS = 50


def build_feed(articles: list[dict], labels: dict, site_url: str) -> str:
    items = []
    for a in articles[:FEED_ITEMS]:
        pub = datetime.fromisoformat(a["published"]).replace(tzinfo=timezone.utc)
        cats = "".join(f"<category>{escape(labels.get(c, c))}</category>" for c in a["categories"])
        items.append(
            f"<item><title>{escape(a['company'] + ': ' + a['title'])}</title>"
            f"<link>{escape(a['url'])}</link><guid isPermaLink=\"false\">{a['id']}</guid>"
            f"<pubDate>{format_datetime(pub)}</pubDate>{cats}"
            f"<description>{escape(a.get('summary', ''))}</description></item>")
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0"><channel>'
            "<title>ML Engineering Blogs</title>"
            f"<link>{escape(site_url)}</link>"
            "<description>Machine learning posts from company engineering blogs</description>"
            + "".join(items) + "</channel></rss>\n")


def main() -> int:
    site_url = os.environ.get("SITE_URL", "").rstrip("/") + "/"
    doc = load_json(ARTICLES_PATH, {"articles": [], "updated_at": None})
    categories = load_categories()
    labels = {c["id"]: c["label"] for c in categories}

    if OUT.exists():
        shutil.rmtree(OUT)
    shutil.copytree(ROOT / "site", OUT)
    payload = {
        "meta": {
            "updated_at": doc.get("updated_at"),
            "site_url": site_url,
            "buttondown_username": os.environ.get("BUTTONDOWN_USERNAME", ""),
            "categories": [{"id": c["id"], "label": c["label"]} for c in categories],
        },
        "articles": [{k: a[k] for k in ("id", "url", "title", "company", "published", "summary", "categories")}
                     for a in doc["articles"]],
    }
    (OUT / "articles.json").write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                                       encoding="utf-8")
    (OUT / "feed.xml").write_text(build_feed(doc["articles"], labels, site_url), encoding="utf-8")
    print(f"Built {OUT} with {len(doc['articles'])} articles")
    return 0


if __name__ == "__main__":
    sys.exit(main())
