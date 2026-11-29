import json
import time
from datetime import date

from mlblogs import backfill, fetch
from mlblogs.common import article_id, load_json

NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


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
            return R(self.pages.get(url, "User-agent: *\nAllow: /\n"))
        if url not in self.pages:
            raise RuntimeError(f"404 {url}")
        return R(self.pages[url])


def article(title, published=None):
    date_meta = f'<meta property="article:published_time" content="{published}T10:00:00Z">' if published else ""
    return (f'<html><head><meta property="og:title" content="{title}">{date_meta}'
            f'<meta property="og:description" content="About {title}."></head><body><p>x</p></body></html>')


def rss(items):
    body = "".join(f"<item><title>{t}</title><link>{u}</link><pubDate>{d}</pubDate></item>" for t, u, d in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'


def sitemap(urls):
    return f'<urlset {NS}>' + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


def setup_function():
    fetch._robots_cache.clear()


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
    f = FakeFetcher({
        "https://x.com/sitemap.xml": f'<sitemapindex {NS}><sitemap><loc>https://x.com/sm-blog.xml</loc></sitemap>'
                                     f'<sitemap><loc>https://x.com/sm-cities.xml</loc></sitemap></sitemapindex>',
        "https://x.com/sm-blog.xml": f'<urlset {NS}>'
                                     f'<url><loc>https://x.com/blog/new-post</loc><lastmod>2021-05-01</lastmod></url>'
                                     f'<url><loc>https://x.com/blog/ancient</loc><lastmod>2012-05-01</lastmod></url>'
                                     f'<url><loc>https://x.com/blog/</loc></url>'
                                     f'<url><loc>https://x.com/blog/undated</loc></url></urlset>',
    })
    cfg = {"url": "https://x.com/sitemap.xml", "index_pattern": "blog", "pattern": r"^https://x\.com/blog/[a-z-]+$"}
    stats = {}
    cands = backfill.discover_sitemap(f, {"name": "X"}, cfg, date(2018, 1, 1), stats)
    assert {c.url: c.lastmod for c in cands} == {"https://x.com/blog/new-post": "2021-05-01",
                                                 "https://x.com/blog/undated": None}
    assert "https://x.com/sm-cities.xml" not in f.calls
    assert stats["urls_in_sitemaps"] == 4 and stats["sample_unmatched"] == ["https://x.com/blog/"]


def test_wayback_is_an_address_index_only():
    cdx = [["original", "timestamp"],
           ["http://eng.example.com:80/2019/03/ranking-at-scale?utm_source=x", "20190305120000"],
           ["https://eng.example.com/2019/03/ranking-at-scale", "20200101000000"],  # later capture
           ["https://eng.example.com/2015/01/old-post", "20150101000000"],         # before since
           ["https://eng.example.com/tag/ml", "20190101000000"],                   # not a post
           ["https://eng.example.com/2021/06/undated-page", "20210607000000"]]
    query = (backfill.CDX_URL + "?url=eng.example.com/&matchType=prefix&output=json&fl=original,timestamp"
             "&filter=statuscode:200&collapse=urlkey&limit=200000")
    f = FakeFetcher({query: json.dumps(cdx),
                     "https://eng.example.com/2019/03/ranking-at-scale": article("Ranking at Scale", "2019-03-04"),
                     "https://eng.example.com/2021/06/undated-page": article("Undated")})
    cfg = {"prefix": "eng.example.com/", "pattern": r"^https://eng\.example\.com/20[0-9]{2}/[0-9]{2}/[^/]+$"}
    cands = {c.url: c for c in backfill.discover_wayback(f, {"name": "E"}, cfg, date(2018, 1, 1), {})}
    assert sorted(cands) == ["https://eng.example.com/2019/03/ranking-at-scale",
                             "https://eng.example.com/2021/06/undated-page"]
    assert cands["https://eng.example.com/2019/03/ranking-at-scale"].wayback_ts == "20190305120000"

    p = backfill.fetch_article(f, cands["https://eng.example.com/2019/03/ranking-at-scale"], "E")
    assert (p.title, p.published) == ("Ranking at Scale", "2019-03-04")
    # page has no date -> the date in the URL wins over the first-capture date
    p = backfill.fetch_article(f, cands["https://eng.example.com/2021/06/undated-page"], "E")
    assert (p.title, p.published) == ("Undated", "2021-06-01")
    # ...and with no date anywhere else, first capture is the approximation
    f.pages["https://eng.example.com/undated"] = article("No date anywhere")
    c = backfill.Candidate("https://eng.example.com/undated", wayback_ts="20210607000000")
    assert backfill.fetch_article(f, c, "E").published == "2021-06-07"
    # posts are only ever read from the live site, never from archived copies
    assert not any("/web/" in u for u in f.calls)


def test_live_page_failure_is_an_error_not_an_archive_fallback():
    import pytest
    c = backfill.Candidate("https://blocked.example.com/2019/01/post", wayback_ts="20190101000000")
    with pytest.raises(RuntimeError):
        backfill.fetch_article(FakeFetcher({}), c, "B")


def test_robots_disallow_skips_article():
    f = FakeFetcher({"https://r.example.com/robots.txt": "User-agent: *\nDisallow: /\n"})
    assert backfill.fetch_article(f, "https://r.example.com/post", "R") is None
    assert "https://r.example.com/post" not in f.calls


def test_run_source_filters_dates_and_known():
    base = "https://blog.example.com"
    urls = {k: f"{base}/{k}" for k in ("recsys", "old", "nodate", "known")}
    f = FakeFetcher({
        f"{base}/sitemap.xml": sitemap(urls.values()),
        urls["recsys"]: article("Two-tower recommendations", "2019-01-10"),
        urls["old"]: article("Ancient recommender", "2016-01-10"),
        urls["nodate"]: article("No date"),
    })
    src = {"name": "Acme", "archive": {"type": "sitemap", "url": f"{base}/sitemap.xml",
                                       "pattern": r"^https://blog\.example\.com/[a-z]+$"}}
    res = backfill.run_source(f, src, date(2018, 1, 1), {article_id(urls["known"])}, time.monotonic() + 60, probe=False)
    assert [p.title for p in res["posts"]] == ["Two-tower recommendations"]
    assert sorted(res["skipped"].values()) == ["before_since", "no_date"]
    assert urls["known"] not in f.calls


def test_main_end_to_end(root, monkeypatch):
    base = "https://blog.example.com"
    pages = {f"{base}/sitemap.xml": sitemap([f"{base}/ab-test", f"{base}/k8s", f"{base}/ab-test-copy"]),
             f"{base}/ab-test": article("Interpreting A/B test results", "2019-01-05"),
             f"{base}/ab-test-copy": article("Interpreting A/B Test Results", "2019-01-05"),  # same post, 2nd URL
             f"{base}/k8s": article("Our Kubernetes upgrade", "2019-01-06")}
    monkeypatch.setattr(backfill, "Fetcher", lambda: FakeFetcher(pages))
    real = backfill.load_yaml
    monkeypatch.setattr(backfill, "load_yaml", lambda n: {"sources": [
        {"name": "Acme", "type": "rss", "url": f"{base}/feed",
         "archive": {"type": "sitemap", "url": f"{base}/sitemap.xml", "pattern": r"^https://blog\.example\.com/[a-z0-9-]+$"}}]}
        if n == "sources.yaml" else real(n))
    assert backfill.main(["--since", "2018-01-01"]) == 0
    arts = load_json(root / "data" / "articles.json", None)["articles"]
    assert [(a["title"], a["categories"], a["published"]) for a in arts] == \
        [("Interpreting A/B test results", ["abtest"], "2019-01-05")]
    assert len(load_json(root / "data" / "rejected.json", None)) == 1
    assert "duplicate_title" in load_json(root / "data" / "backfill_skipped.json", None).values()
    report = load_json(root / "data" / "backfill_report.json", None)
    assert report["sources"][0]["added_ml"] == 1
    # second run fetches nothing new
    assert backfill.main(["--since", "2018-01-01"]) == 0
    assert len(load_json(root / "data" / "articles.json", None)["articles"]) == 1


def test_url_date_and_title_cleanup():
    assert backfill.url_date("https://engineering.atspotify.com/2013/01/rock-the-night") == "2013-01-01"
    assert backfill.url_date("https://research.atspotify.com/2020/4/podcasts") == "2020-04-01"
    assert backfill.url_date("https://doordash.engineering/2019/03/05/ml-platform") == "2019-03-05"
    assert backfill.url_date("https://netflixtechblog.com/post-abc") is None
    c = backfill.clean_site_title
    assert c("Rock the night | Spotify Engineering", "Spotify") == "Rock the night"
    assert c("Zalando Engineering Blog - Writing Python scripts", "Zalando") == "Writing Python scripts"
    assert c("From Monolith to Multicloud - Snap Engineering", "Snap") == "From Monolith to Multicloud"
    assert c("Part 1 - Building the ML Platform", "Uber") == "Part 1 - Building the ML Platform"


def test_url_date_overrides_migration_date():
    url = "https://engineering.atspotify.com/2013/01/rock-the-night"
    f = FakeFetcher({url: article("Rock the night | Spotify Engineering", "2022-05-25")})
    p = backfill.fetch_article(f, url, "Spotify")
    assert (p.title, p.published) == ("Rock the night", "2013-01-01")
    url2 = "https://engineering.atspotify.com/2019/03/ok-post"
    f = FakeFetcher({url2: article("OK", "2019-03-14")})
    assert backfill.fetch_article(f, url2, "Spotify").published == "2019-03-14"  # same month: keep exact day
