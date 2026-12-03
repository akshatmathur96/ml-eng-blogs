"""Archive backfill: pull each blog's history (default: since 2018), not just what the feed shows.

Feeds only expose the latest 10-50 posts, so older years would otherwise stay empty.
Each source can list one or more `archive` strategies in config/sources.yaml; URLs found
by all strategies that work are unioned:

  paged_feed  - feeds that paginate (WordPress: ?paged=N; Shopify: ?page=N)
  feed_full   - feeds that already contain the whole history (no item cap)
  sitemap     - sitemap.xml (follows sitemap indexes), filtered by a URL regex
  paged_html  - numbered index pages, filtered by a URL regex
  wayback     - the Internet Archive's index of captured URLs, for sites with no sitemap.
                Used ONLY as a list of addresses: every post is read from the blog's own
                site, never from archived copies. Not for sites that block us.

Article pages found this way are fetched once each from the live site (politely: one
request per second per host, robots.txt respected; sites that block us are not backfilled) to read title / publish date / description, then classified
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
from .fetch import (TIMEOUT, Post, company_of, extract_links, make_session, parse_article_page,
                    parse_feed, robots_allows)

log = logging.getLogger("mlblogs.backfill")

SKIPPED_PATH = DATA_DIR / "backfill_skipped.json"   # posts older than --since / undatable
REPORT_PATH = DATA_DIR / "backfill_report.json"
HOST_INTERVAL = 1.0      # seconds between requests to the same host
MAX_PAGES = 400          # safety cap for paged strategies
MAX_ARTICLES_PER_SOURCE = 3000


HOST_INTERVALS = {"web.archive.org": 2.0}  # one index query per source; be gentle anyway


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
            self.next_ok[host] = time.monotonic() + HOST_INTERVALS.get(host, self.interval)


@dataclass
class Candidate:
    url: str
    post: Post | None = None       # set when the strategy already has full metadata (feeds)
    lastmod: str | None = None     # YYYY-MM-DD from sitemaps (only trusted if the source says so)
    wayback_ts: str | None = None  # earliest Internet Archive capture, YYYYMMDDhhmmss (approx. date)


class Fetcher:
    def __init__(self, interval: float = HOST_INTERVAL):
        self.session = make_session()
        self.throttle = HostThrottle(interval)

    def get(self, url: str, html: bool = True, timeout=TIMEOUT):
        self.throttle.wait(url)
        headers = {"Accept": "text/html,application/xhtml+xml"} if html else {}
        r = self.session.get(url, timeout=timeout, headers=headers)
        r.raise_for_status()
        return r


# ------------------------------------------------------------------ strategies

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
        posts = parse_feed(r.content, company_of(src), 1000)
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
    return [Candidate(p.url, post=p) for p in parse_feed(r.content, company_of(src), 100000)]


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


CDX_URL = "https://web.archive.org/cdx/search/cdx"


def _normalize_archived(original: str) -> str:
    p = urlsplit(original)
    host = p.netloc.lower().split(":")[0]
    return f"https://{host}{p.path}".rstrip("/") if p.path not in ("", "/") else f"https://{host}/"


def discover_wayback(f: Fetcher, src: dict, cfg: dict, since: date, stats: dict) -> list[Candidate]:
    """List every URL under a prefix that the Internet Archive has captured, with its first
    capture time. One request per source, for sites that allow crawling but have no sitemap
    or paging. Only the addresses come from here; each post is then read from the live site."""
    import json
    rx = re.compile(cfg["pattern"])
    params = (f"?url={cfg['prefix']}&matchType=prefix&output=json&fl=original,timestamp"
              "&filter=statuscode:200&collapse=urlkey&limit=200000")
    r = f.get(CDX_URL + params, html=False, timeout=(15, 180))
    rows = json.loads(r.text or "[]")[1:]
    first: dict[str, str] = {}
    for original, ts in rows:
        u = _normalize_archived(original)
        if rx.search(u) and (u not in first or ts < first[u]):
            first[u] = ts
    since_ts = since.strftime("%Y%m%d")
    out = [Candidate(u, wayback_ts=ts) for u, ts in first.items() if ts[:8] >= since_ts]
    stats.update(captured_urls=len(rows), matched=len(first),
                 sample_unmatched=[_normalize_archived(o) for o, _ in rows if not rx.search(_normalize_archived(o))][:5])
    return out


STRATEGIES = {"paged_feed": discover_paged_feed,
              "feed_full": discover_feed_full, "sitemap": discover_sitemap,
              "paged_html": discover_paged_html,
              "wayback": discover_wayback}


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

_URL_DATE = re.compile(r"/(20\d\d)/(\d{1,2})(?:/(\d{1,2}))?/")


def url_date(url: str) -> str | None:
    """YYYY-MM[-DD] embedded in the path (/2019/03/slug, /2020/4/slug, /2019/03/05/slug)."""
    m = _URL_DATE.search(urlsplit(url).path + "/")
    if not m or not 1 <= int(m.group(2)) <= 12:
        return None
    return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3) or 1):02d}"


def clean_site_title(title: str, company: str) -> str:
    """Drop site names that pages append/prepend to og:title, e.g. 'X | Spotify Engineering',
    'Zalando Engineering Blog - X'. Only removes segments naming the company or a blog."""
    word = re.escape(company.split()[0].split(".")[0])
    site = rf"[^|–—]*(?:{word}|\bblog\b)[^|–—]*"
    t = re.sub(rf"\s+[|–—-]\s+{site}$", "", title, flags=re.I)
    t = re.sub(rf"^{site}\s+[|–—-]\s+", "", t, flags=re.I)
    return t.strip() or title


def fetch_article(f: Fetcher, c: "Candidate | str", company: str) -> Post | None:
    """Read title/date/description from the blog's own page (robots.txt respected).
    If the page shows no date, the Internet Archive's first-capture date is used as an
    approximation when we have one."""
    if isinstance(c, str):
        c = Candidate(c)
    if not robots_allows(f.session, c.url):
        return None
    post = parse_article_page(f.get(c.url).text, c.url, company)
    if not post:
        return None
    post.title = clean_site_title(post.title, company)
    # A date in the URL beats a page date from another month: sites that migrated CMS
    # (Spotify) stamp old posts with the migration date.
    ud = url_date(c.url)
    if ud and not (post.published or "").startswith(ud[:7]):
        post.published = ud
    if not post.published and c.wayback_ts:
        post.published = f"{c.wayback_ts[:4]}-{c.wayback_ts[4:6]}-{c.wayback_ts[6:8]}"
    return post


def run_source(f: Fetcher, src: dict, since: date, known: set[str], deadline: float, probe: bool) -> dict:
    t0 = time.monotonic()
    cands, strat_reports = discover(f, src, since, probe)
    res = {"source": src["name"], "strategies": strat_reports, "candidates": len(cands),
           "posts": [], "skipped": {}, "errors": 0, "complete": True}
    fresh = [c for c in cands if article_id(c.url) not in known]
    res["new_candidates"] = len(fresh)
    res["sample_urls"] = [c.url for c in cands[:5]]

    if probe:
        years = Counter((c.post.published or "????")[:4] if c.post else
                        (c.wayback_ts or c.lastmod or "????")[:4] for c in cands)
        res["by_year_hint"] = dict(sorted(years.items()))
        samples = []
        for c in [c for c in fresh if not c.post][:2]:
            try:
                p = fetch_article(f, c, company_of(src))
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
                post = fetch_article(f, c, company_of(src))
            except Exception as exc:  # noqa: BLE001
                res["errors"] += 1
                if res["errors"] <= 3:
                    log.warning("  %s: %s: %s", src["name"], c.url, exc)
                continue
            if post is None:
                res["skipped"][article_id(c.url)] = "unparseable_or_robots"
                continue
            if src.get("trust_lastmod"):
                post.published = post.published or c.lastmod
        if not post.published:
            res["skipped"][article_id(c.url)] = "no_date"
        elif post.published < since.isoformat():
            res["skipped"][article_id(c.url)] = "before_since"
        else:
            res["posts"].append(post)
    res["seconds"] = round(time.monotonic() - t0, 1)
    by_reason: dict[str, list[str]] = {}
    for c in fresh:
        r = res["skipped"].get(article_id(c.url))
        if r:
            by_reason.setdefault(r, []).append(c.url)
    res["skip_reasons"] = {r: len(v) for r, v in by_reason.items()}
    res["skip_samples"] = {r: v[:4] for r, v in by_reason.items()}
    return res


def _norm_title(t: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", t.lower()).strip()


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", default="2018-01-01")
    ap.add_argument("--sources", help="comma-separated source names (default: all with an archive config)")
    ap.add_argument("--probe", action="store_true", help="discovery only; write data/backfill_report.json")
    ap.add_argument("--max-minutes", type=float, default=300)
    ap.add_argument("--retry-skipped", action="store_true",
                    help="retry posts previously skipped as unparseable/robots/no_date")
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
    if args.retry_skipped:
        skipped = {k: v for k, v in skipped.items() if v in ("before_since", "duplicate_title")}
    known = set(articles) | set(rejected) | set(skipped)
    clf = None if args.probe else make_classifier(cat_cfg["categories"], cat_cfg.get("ml_signal_keywords", []))
    all_ml = {s["name"] for s in sources if s.get("all_ml")}
    fetcher = Fetcher()
    ts = now_iso()
    titles = {(a["company"], _norm_title(a["title"])) for a in articles.values()} | \
             {(r["company"], _norm_title(r["title"])) for r in rejected.values()}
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
            # the same post can live at two URLs (blog moved domains, Medium custom domain vs
            # medium.com/...): keep one per company+title
            fresh_posts = []
            for p in posts:
                key = (p.company, _norm_title(p.title))
                if key in titles:
                    skipped[article_id(p.url)] = "duplicate_title"
                else:
                    titles.add(key)
                    fresh_posts.append(p)
            posts = fresh_posts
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
