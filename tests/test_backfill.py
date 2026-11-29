import time
from datetime import date

from mlblogs import backfill, fetch
from mlblogs.fetch import Post


class R:
    def __init__(self, text):
        self.text, self.content, self.status_code = text, text.encode(), 200


class FakeFetcher:
    """Stands in for backfill.Fetcher: serves canned pages, 404s everything else."""
    def __init__(self, pages):
        self.pages, self.calls = pages, []
        self.session = self

    def get(self, url, html=True, **kw):
        self.calls.append(url)
        if url.endswith("/robots.txt"):
            return R("User-agent: *\nAllow: /\n")
        if url not in self.pages:
            raise RuntimeError(f"404 {url}")
        return R(self.pages[url])


def article(title, published):
    return (f'<html><head><meta property="og:title" content="{title}">'
            f'<meta property="article:published_time" content="{published}T10:00:00Z">'
            f'<meta property="og:description" content="About {title}."></head></html>')


def rss(items):
    body = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate></item>" for t, u, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'


def setup_function():
    fetch._robots_cache.clear()


def test_medium_archive_discovery(monkeypatch):
    monkeypatch.setattr(backfill, "_months", lambda since: [(2019, 1), (2019, 2)])
    base = "https://medium.com/acme-eng"
    f = FakeFetcher({
        f"{base}/archive/2019/01": f'<a href="{base}/two-tower-retrieval-1a2b3c4d5e6f?source=collection_archive">x</a>'
                                    f'<a href="{base}/about">about</a><a href="https://medium.com/other/x-1a2b3c4d5e6f">o</a>',
        f"{base}/archive/2019/02": f'<a href="/acme-eng/feature-store-abcdef123456">y</a>'
                                    f'<a href="{base}/two-tower-retrieval-1a2b3c4d5e6f">dup</a>',
    })
    src = {"name": "Acme", "url": "https://medium.com/feed/acme-eng"}
    cands = backfill.discover_medium(f, src, {}, date(2019, 1, 1), {})
    assert sorted(c.url for c in cands) == [f"{base}/feature-store-abcdef123456",
                                             f"{base}/two-tower-retrieval-1a2b3c4d5e6f"]
    assert backfill.medium_base({"url": "https://netflixtechblog.com/feed"}, {}) == "https://netflixtechblog.com"


def test_paged_feed_stops_at_since_and_at_end():
    tmpl = "https://blog.example.com/feed/?paged={n}"
    f = FakeFetcher({
        tmpl.format(n=1): rss([("New ML post", "https://blog.example.com/a", "Mon, 02 Mar 2020 10:00:00 GMT")]),
        tmpl.format(n=2): rss([("Old post", "https://blog.example.com/b", "Mon, 02 Mar 2015 10:00:00 GMT")]),
        tmpl.format(n=3): rss([("Older", "https://blog.example.com/c", "Mon, 02 Mar 2014 10:00:00 GMT")]),
    })
    stats = {}
    cands = backfill.discover_paged_feed(f, {"name": "E"}, {"url": tmpl}, date(2018, 1, 1), stats)
    assert [c.url for c in cands] == ["https://blog.example.com/a", "https://blog.example.com/b"]
    assert "older than since" in stats["stopped"] and cands[0].post.title == "New ML post"

    # a site that ignores ?paged= keeps returning page 1 -> must stop, not loop 400 times
    f2 = FakeFetcher({tmpl.format(n=n): rss([("Same", "https://blog.example.com/a", "Mon, 02 Mar 2020 10:00:00 GMT")])
                      for n in range(1, 5)})
    stats = {}
    backfill.discover_paged_feed(f2, {"name": "E"}, {"url": tmpl}, date(2018, 1, 1), stats)
    assert len(f2.calls) == 2 and "no new items" in stats["stopped"]


def test_sitemap_index_pattern_and_lastmod():
    ns = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
    f = FakeFetcher({
        "https://x.com/sitemap.xml": f'<sitemapindex {ns}><sitemap><loc>https://x.com/sm-blog.xml</loc></sitemap>'
                                     f'<sitemap><loc>https://x.com/sm-cities.xml</loc></sitemap></sitemapindex>',
        "https://x.com/sm-blog.xml": f'<urlset {ns}>'
                                     f'<url><loc>https://x.com/blog/new-post</loc><lastmod>2021-05-01</lastmod></url>'
                                     f'<url><loc>https://x.com/blog/ancient</loc><lastmod>2012-05-01</lastmod></url>'
                                     f'<url><loc>https://x.com/blog/</loc></url>'
                                     f'<url><loc>https://x.com/blog/undated</loc></url></urlset>',
    })
    cfg = {"url": "https://x.com/sitemap.xml", "index_pattern": "blog", "pattern": r"^https://x\.com/blog/[a-z-]+$"}
    cands = backfill.discover_sitemap(f, {"name": "X"}, cfg, date(2018, 1, 1), {})
    assert {c.url: c.lastmod for c in cands} == {"https://x.com/blog/new-post": "2021-05-01",
                                                 "https://x.com/blog/undated": None}
    assert "https://x.com/sm-cities.xml" not in f.calls


def test_run_source_filters_dates_and_known(monkeypatch):
    monkeypatch.setattr(backfill, "_months", lambda since: [(2019, 1)])
    base = "https://medium.com/acme-eng"
    urls = {k: f"{base}/{k}-1a2b3c4d5e6f" for k in ("recsys", "old", "nodate", "known")}
    f = FakeFetcher({
        f"{base}/archive/2019/01": "".join(f'<a href="{u}">x</a>' for u in urls.values()),
        urls["recsys"]: article("Two-tower recommendations", "2019-01-10"),
        urls["old"]: article("Ancient recommender", "2016-01-10"),
        urls["nodate"]: '<meta property="og:title" content="No date">',
    })
    src = {"name": "Acme", "url": "https://medium.com/feed/acme-eng", "archive": {"type": "medium"}}
    res = backfill.run_source(f, src, date(2018, 1, 1), {fetch_id(urls["known"])}, time.monotonic() + 60, probe=False)
    assert [p.title for p in res["posts"]] == ["Two-tower recommendations"]
    assert sorted(res["skipped"].values()) == ["before_since", "no_date"]
    assert urls["known"] not in f.calls


def fetch_id(u):
    from mlblogs.common import article_id
    return article_id(u)


def test_main_end_to_end(root, monkeypatch):
    base = "https://medium.com/acme-eng"
    pages = {f"{base}/archive/2019/01": f'<a href="{base}/ab-1a2b3c4d5e6f">a</a><a href="{base}/k8s-1a2b3c4d5e60">b</a>',
             f"{base}/ab-1a2b3c4d5e6f": article("Interpreting A/B test results", "2019-01-05"),
             f"{base}/k8s-1a2b3c4d5e60": article("Our Kubernetes upgrade", "2019-01-06")}
    monkeypatch.setattr(backfill, "_months", lambda since: [(2019, 1)])
    monkeypatch.setattr(backfill, "Fetcher", lambda: FakeFetcher(pages))
    import mlblogs.backfill as b
    real = b.load_yaml
    monkeypatch.setattr(b, "load_yaml", lambda n: {"sources": [
        {"name": "Acme", "type": "rss", "url": "https://medium.com/feed/acme-eng", "archive": {"type": "medium"}}]}
        if n == "sources.yaml" else real(n))
    assert backfill.main(["--since", "2018-01-01"]) == 0
    from mlblogs.common import load_json
    arts = load_json(root / "data" / "articles.json", None)["articles"]
    assert [(a["title"], a["categories"], a["published"]) for a in arts] == \
        [("Interpreting A/B test results", ["abtest"], "2019-01-05")]
    assert len(load_json(root / "data" / "rejected.json", None)) == 1
    report = load_json(root / "data" / "backfill_report.json", None)
    assert report["sources"][0]["added_ml"] == 1
    # second run fetches nothing new
    assert backfill.main(["--since", "2018-01-01"]) == 0
    assert len(load_json(root / "data" / "articles.json", None)["articles"]) == 1


def test_medium_json_fallback(monkeypatch):
    import json
    monkeypatch.setattr(backfill, "_months", lambda since: [(2019, 1)])
    base = "https://medium.com/acme-eng"
    payload = {"payload": {"references": {"Post": {
        "p1": {"title": "Ranking at Acme", "uniqueSlug": "ranking-at-acme-1a2b3c4d5e6f",
               "firstPublishedAt": 1547000000000, "content": {"subtitle": "Learning to rank"}},
        "p2": {"title": "Draft", "uniqueSlug": "draft-abcdef123456"}}}}}
    f = FakeFetcher({f"{base}/archive/2019/01": "<html><script>app()</script></html>",  # JS shell, no links
                     f"{base}/archive/2019/01?format=json": "])}while(1);</x>" + json.dumps(payload)})
    stats = {}
    cands = backfill.discover_medium(f, {"name": "Acme", "url": "https://medium.com/feed/acme-eng"}, {},
                                     date(2018, 1, 1), stats)
    assert stats["mode"] == "json" and len(cands) == 1
    p = cands[0].post
    assert (p.url, p.title, p.published[:7], p.summary) == (f"{base}/ranking-at-acme-1a2b3c4d5e6f",
                                                             "Ranking at Acme", "2019-01", "Learning to rank")
