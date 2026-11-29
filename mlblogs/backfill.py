"""Archive backfill: pull each blog's history (default: since 2018), not just what the feed shows.

Feeds only expose the latest 10-50 posts, so older years would otherwise stay empty.
Each source can list one or more `archive` strategies in config/sources.yaml; URLs found
by all strategies that work are unioned:

  medium      - Medium publications: walks /archive/YYYY/MM pages
  paged_feed  - feeds that paginate (WordPress: ?paged=N; Shopify: ?page=N)
  feed_full   - feeds that already contain the whole history (no item cap)
  sitemap     - sitemap.xml (follows sitemap indexes), filtered by a URL regex
  paged_html  - numbered index pages, filtered by a URL regex

Article pages found this way are fetched once each (politely: one request per second per
host, robots.txt respected) to read title / publish date / description, then classified
like weekly posts. Re-running is cheap: anything already seen is skipped.

    python -m mlblogs.backfill --probe                 # discovery only -> data/backfill_report.json
    python -m mlblogs.backfill --since 2018-01-01      # the real thing
    python -m mlblogs.backfill --sources Netflix,Meta  # subset
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlsplit

from .classify import make_classifier
from .common import (ARTICLES_PATH, DATA_DIR, REJECTED_PATH, article_id, github_summary,
                     load_json, load_yaml, now_iso, save_json)
from .crawl import _record, _rejected_record, _sort, apply_overrides
from .fetch import (TIMEOUT, Post, extract_links, make_session, parse_article_page, parse_feed,
                    robots_allows)

log = logging.getLogger("mlblogs.backfill")

SKIPPED_PATH = DATA_DIR / "backfill_skipped.json"   # posts older than --since / undatable
REPORT_PATH = DATA_DIR / "backfill_report.json"
HOST_INTERVAL = 1.0      # seconds between requests to the same host
MAX_PAGES = 400          # safety cap for paged strategies
MAX_ARTICLES_PER_SOURCE = 3000


class HostThrottle:
    def __init__(self, interval: float):
        self.interval, self.lock, self.next_ok = interval, threading.Lock(), {}
        self.host_locks: dict[str, threading.Lock] = {}

    def wait(self, url: str) -> None:
        host = urlsplit(url).netloc
        with self.lock:
            hl = self.host_locks.setdefault(host, threading.Lock())
        with hl:
            delay = self.next_ok.get(host, 0) - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.next_ok[host] = time.monotonic() + self.interval


@dataclass
class Candidate:
    url: str
    post: Post | None = None       # set when the strategy already has full metadata (feeds)
    lastmod: str | None = None     # YYYY-MM-DD from sitemaps


class Fetcher:
    def __init__(self, interval: float = HOST_INTERVAL):
        self.session = make_session()
        self.throttle = HostThrottle(interval)

    def get(self, url: str, html: bool = True):
        self.throttle.wait(url)
        headers = {"Accept": "text/html,application/xhtml+xml"} if html else {}
        r = self.session.get(url, timeout=TIMEOUT, headers=headers)
        r.raise_for_status()
        return r


# ------------------------------------------------------------------ strategies

def _months(since: date):
    today = date.today()
    y, m = since.year, since.month
    while (y, m) <= (today.year, today.month):
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)


def medium_base(src: dict, cfg: dict) -> str:
    if cfg.get("base"):
        return cfg["base"].rstrip("/")
    url = src["url"]
    if "medium.com/feed/" in url:
        return "https://medium.com/" + url.split("medium.com/feed/")[1].strip("/")
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"


_MEDIUM_JSON_PREFIX = re.compile(r"^\s*\]\)\}while\(1\);</x>")


def _medium_json_posts(text: str, base: str, company: str) -> list[Candidate]:
    """Parse Medium's `?format=json` payload (prefixed with an anti-JSON-hijacking guard)."""
    import json
    data = json.loads(_MEDIUM_JSON_PREFIX.sub("", text, count=1))
    refs = (data.get("payload") or {}).get("references") or {}
    out = []
    for p in (refs.get("Post") or {}).values():
        slug = p.get("uniqueSlug")
        if not slug or not p.get("firstPublishedAt"):
            continue
        published = date.fromtimestamp(p["firstPublishedAt"] / 1000).isoformat()
        subtitle = ((p.get("content") or {}).get("subtitle") or "")
        url = f"{base}/{slug}"
        out.append(Candidate(url, post=Post(url=url, title=p.get("title", "").strip(), company=company,
                                            published=published, summary=subtitle[:320])))
    return out


def discover_medium(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    base = medium_base(src, cfg)
    pattern = "^" + re.escape(base) + r"/[^/?#]+-[0-9a-f]{8,12}$"
    seen: dict[str, Candidate] = {}
    if not robots_allows(f.session, base + "/archive"):
        raise PermissionError("archive blocked by robots.txt")
    months = list(_months(since))
    if stats.get("probe"):
        months = months[::6]  # sample Jan/Jul only
    mode = cfg.get("mode")  # None = auto-detect: html, falling back to json
    for y, m in months:
        if stats.get("over_budget"):
            break
        url = f"{base}/archive/{y}/{m:02d}"
        try:
            if mode != "json":
                r = f.get(url)
                links = extract_links(r.text, url, pattern)
                if "debug" not in stats:
                    stats["debug"] = {"status": r.status_code, "bytes": len(r.text),
                                      "a_tags": r.text.count("<a "), "post_links": len(links),
                                      "head": re.sub(r"\s+", " ", r.text[:300])}
                for link in links:
                    seen.setdefault(link, Candidate(link))
                if links or mode == "html":
                    mode = "html"
                    continue
            r = f.get(url + "?format=json", html=False)
            posts = _medium_json_posts(r.text, base, src["name"])
            stats.setdefault("json_debug", {"bytes": len(r.text), "posts": len(posts),
                                            "head": r.text[:120]})
            if posts:
                mode = "json"
            for c in posts:
                seen.setdefault(c.url, c)
        except Exception as exc:  # noqa: BLE001
            stats.setdefault("page_errors", []).append(f"{url}: {exc}"[:200])
            if len(stats["page_errors"]) >= 4 and not seen:
                raise RuntimeError("archive pages keep failing: " + stats["page_errors"][0])
    stats["mode"] = mode
    return list(seen.values())


def discover_paged_feed(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    out: dict[str, Candidate] = {}
    prev_first = None
    for n in range(1, (4 if stats.get("probe") else MAX_PAGES) + 1):
        if stats.get("over_budget"):
            break
        url = cfg["url"].format(n=n)
        try:
            r = f.get(url, html=False)
        except Exception as exc:  # noqa: BLE001  (WordPress returns 404 past the last page)
            if n == 1:
                raise
            stats["stopped"] = f"page {n}: {exc}"[:200]
            break
        posts = parse_feed(r.content, src["name"], 1000)
        if not posts or posts[0].url == prev_first:
            stats["stopped"] = f"page {n}: no new items"
            break
        prev_first = posts[0].url
        for p in posts:
            out.setdefault(p.url, Candidate(p.url, post=p))
        dated = [p.published for p in posts if p.published]
        if dated and max(dated) < since.isoformat():
            stats["stopped"] = f"page {n}: older than since"
            break
    stats["pages"] = n
    return list(out.values())


def discover_feed_full(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    r = f.get(cfg.get("url", src.get("url")), html=False)
    return [Candidate(p.url, post=p) for p in parse_feed(r.content, src["name"], 100000)]


_SM_NS = re.compile(r"^\{[^}]+\}")


def discover_sitemap(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    rx = re.compile(cfg["pattern"])
    index_rx = re.compile(cfg["index_pattern"]) if cfg.get("index_pattern") else None
    todo, done, out = [cfg["url"]], set(), {}
    total, unmatched = 0, []
    while todo and len(done) < (20 if stats.get("probe") else 300) and not stats.get("over_budget"):
        sm = todo.pop(0)
        if sm in done:
            continue
        done.add(sm)
        try:
            root = ET.fromstring(f.get(sm, html=False).content)
        except Exception as exc:  # noqa: BLE001
            if sm == cfg["url"]:
                raise
            stats.setdefault("sitemap_errors", []).append(f"{sm}: {exc}"[:200])
            continue
        kind = _SM_NS.sub("", root.tag)
        for node in root:
            loc = lastmod = None
            for child in node:
                tag = _SM_NS.sub("", child.tag)
                if tag == "loc":
                    loc = (child.text or "").strip()
                elif tag == "lastmod":
                    lastmod = (child.text or "").strip()[:10]
            if not loc:
                continue
            if kind == "sitemapindex":
                if not index_rx or index_rx.search(loc):
                    todo.append(loc)
            else:
                total += 1
                if not rx.search(loc):
                    if len(unmatched) < 5:
                        unmatched.append(loc)
                elif not lastmod or lastmod >= since.isoformat():
                    out.setdefault(loc, Candidate(loc, lastmod=lastmod))
    stats.update(sitemaps_read=len(done), urls_in_sitemaps=total, sample_unmatched=unmatched)
    return list(out.values())


def discover_paged_html(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    out: dict[str, Candidate] = {}
    last = cfg.get("start", 1) + (3 if stats.get("probe") else MAX_PAGES)
    for n in range(cfg.get("start", 1), last):
        if stats.get("over_budget"):
            break
        url = cfg["url"].format(n=n)
        try:
            r = f.get(url)
        except Exception as exc:  # noqa: BLE001
            if n == cfg.get("start", 1):
                raise
            stats["stopped"] = f"page {n}: {exc}"[:200]
            break
        new = [u for u in extract_links(r.text, url, cfg["pattern"]) if u not in out]
        if not new:
            stats["stopped"] = f"page {n}: no new links"
            break
        for u in new:
            out[u] = Candidate(u)
    return list(out.values())


STRATEGIES = {"medium": discover_medium, "paged_feed": discover_paged_feed,
              "feed_full": discover_feed_full, "sitemap": discover_sitemap,
              "paged_html": discover_paged_html}


def archive_configs(src: dict) -> list[dict]:
    a = src.get("archive")
    if not a:
        return []
    return a if isinstance(a, list) else [a]


def discover(f: Fetcher, src: dict, since: date, probe: bool = False) -> tuple[list[Candidate], list[dict]]:
    found: dict[str, Candidate] = {}
    reports = []
    for cfg in archive_configs(src):
        stats: dict = {"type": cfg["type"], "probe": probe}
        t0 = time.monotonic()
        budget = cfg.get("max_minutes", 4 if probe else 90) * 60
        timer = threading.Timer(budget, lambda st=stats: st.__setitem__("over_budget", True))
        timer.daemon = True
        timer.start()
        try:
            cands = STRATEGIES[cfg["type"]](f, src, cfg, since, stats)
            stats["found"] = len(cands)
            for c in cands:
                key = article_id(c.url)
                if key not in found or (c.post and not found[key].post):
                    found[key] = c
        except Exception as exc:  # noqa: BLE001
            stats["error"] = f"{type(exc).__name__}: {exc}"[:300]
        timer.cancel()
        stats["seconds"] = round(time.monotonic() - t0, 1)
        stats.pop("probe")
        reports.append(stats)
    return list(found.values()), reports


# ------------------------------------------------------------------ per-source run

def fetch_article(f: Fetcher, url: str, company: str) -> Post | None:
    if not robots_allows(f.session, url):
        return None
    return parse_article_page(f.get(url).text, url, company)


def run_source(f: Fetcher, src: dict, since: date, known: set[str], deadline: float, probe: bool) -> dict:
    t0 = time.monotonic()
    cands, strat_reports = discover(f, src, since, probe)
    res = {"source": src["name"], "strategies": strat_reports, "candidates": len(cands),
           "posts": [], "skipped": {}, "errors": 0, "complete": True}
    fresh = [c for c in cands if article_id(c.url) not in known]
    res["new_candidates"] = len(fresh)
    res["sample_urls"] = [c.url for c in cands[:5]]

    if probe:
        years = Counter((c.post.published or "????")[:4] if c.post else (c.lastmod or "????")[:4] for c in cands)
        res["by_year_hint"] = dict(sorted(years.items()))
        samples = []
        for c in [c for c in fresh if not c.post][:2]:
            try:
                p = fetch_article(f, c.url, src["name"])
                samples.append({"url": c.url, "title": p and p.title, "published": p and p.published})
            except Exception as exc:  # noqa: BLE001
                samples.append({"url": c.url, "error": str(exc)[:200]})
        res["sample_pages"] = samples
        res["seconds"] = round(time.monotonic() - t0, 1)
        return res

    for c in fresh[:MAX_ARTICLES_PER_SOURCE]:
        if time.monotonic() > deadline:
            res["complete"] = False
            break
        post = c.post
        if post is None:
            try:
                post = fetch_article(f, c.url, src["name"])
            except Exception as exc:  # noqa: BLE001
                res["errors"] += 1
                if res["errors"] <= 3:
                    log.warning("  %s: %s: %s", src["name"], c.url, exc)
                continue
            if post is None:
                res["skipped"][article_id(c.url)] = "unparseable_or_robots"
                continue
            post.published = post.published or c.lastmod
        if not post.published:
            res["skipped"][article_id(c.url)] = "no_date"
        elif post.published < since.isoformat():
            res["skipped"][article_id(c.url)] = "before_since"
        else:
            res["posts"].append(post)
    res["seconds"] = round(time.monotonic() - t0, 1)
    return res


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2018-01-01")
    ap.add_argument("--sources", help="comma-separated source names (default: all with an archive config)")
    ap.add_argument("--probe", action="store_true", help="discovery only; write data/backfill_report.json")
    ap.add_argument("--max-minutes", type=float, default=300)
    args = ap.parse_args(argv)

    since = date.fromisoformat(args.since)
    deadline = time.monotonic() + args.max_minutes * 60
    wanted = {s.strip().lower() for s in args.sources.split(",")} if args.sources else None
    sources = [s for s in load_yaml("sources.yaml")["sources"]
               if s.get("enabled", True) and archive_configs(s)
               and (wanted is None or s["name"].lower() in wanted)]
    if not sources:
        log.error("no matching sources with an `archive:` config")
        return 2

    cat_cfg = load_yaml("categories.yaml")
    articles = {a["id"]: a for a in load_json(ARTICLES_PATH, {"articles": []})["articles"]}
    rejected: dict = load_json(REJECTED_PATH, {})
    skipped: dict = load_json(SKIPPED_PATH, {})
    known = set(articles) | set(rejected) | set(skipped)
    clf = None if args.probe else make_classifier(cat_cfg["categories"], cat_cfg.get("ml_signal_keywords", []))
    all_ml = {s["name"] for s in sources if s.get("all_ml")}
    fetcher = Fetcher()
    ts = now_iso()
    report = {"since": args.since, "probe": args.probe, "started": ts, "sources": []}

    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futures = {pool.submit(run_source, fetcher, s, since, known, deadline, args.probe): s for s in sources}
        for fut in as_completed(futures):
            src = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:  # noqa: BLE001
                res = {"source": src["name"], "error": f"{type(exc).__name__}: {exc}"[:300], "posts": [], "skipped": {}}
            posts = res.pop("posts")
            added = 0
            if posts and clf:
                for p, v in zip(posts, clf.classify([(p, src["name"] in all_ml) for p in posts])):
                    aid = article_id(p.url)
                    if v.is_ml:
                        articles[aid] = _record(p, v.categories, v.method, ts)
                        added += 1
                    else:
                        rejected[aid] = _rejected_record(p, ts)
            skipped.update(res.pop("skipped", {}))
            res.update(fetched=len(posts), added_ml=added)
            report["sources"].append(res)
            log.info("%-18s candidates=%s new=%s fetched=%d ML=%d %s", src["name"], res.get("candidates"),
                     res.get("new_candidates"), len(posts), added,
                     res.get("error") or ("" if res.get("complete", True) else "(incomplete: time limit)"))
            save_json(REPORT_PATH, report)  # incremental, so a hung source can't hide results
            if not args.probe:  # save after every source so a timeout loses little
                save_json(ARTICLES_PATH, {"updated_at": ts, "articles": _sort(articles)})
                save_json(REJECTED_PATH, dict(sorted(rejected.items())))
                save_json(SKIPPED_PATH, dict(sorted(skipped.items())))

    if not args.probe:
        apply_overrides(articles, rejected, load_yaml("overrides.yaml"), fetcher.session, ts)
        save_json(ARTICLES_PATH, {"updated_at": ts, "articles": _sort(articles)})
    report["sources"].sort(key=lambda r: r["source"])
    report["finished"] = now_iso()
    save_json(REPORT_PATH, report)

    lines = [f"## Backfill since {args.since}{' (probe)' if args.probe else ''}", "",
             "| Source | Strategies | Candidates | New | Fetched | ML added | Notes |", "|---|---|---|---|---|---|---|"]
    for r in report["sources"]:
        strat = "; ".join(f"{s['type']}: {s.get('found', 'ERR ' + s.get('error', ''))}" for s in r.get("strategies", []))
        note = r.get("error") or ("" if r.get("complete", True) else "incomplete (time limit), re-run")
        lines.append(f"| {r['source']} | {strat} | {r.get('candidates', '')} | {r.get('new_candidates', '')} "
                     f"| {r.get('fetched', '')} | {r.get('added_ml', '')} | {note} |")
    github_summary("\n".join(lines))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
