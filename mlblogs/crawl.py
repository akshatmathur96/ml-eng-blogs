"""Weekly crawl: fetch all sources, keep new ML posts, update data/*.json.

Usage:
    python -m mlblogs.crawl                 # normal run
    python -m mlblogs.crawl --only Netflix  # debug one source (no writes)
    python -m mlblogs.crawl --reclassify    # re-run the classifier over everything stored
"""
from __future__ import annotations

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date

from .classify import make_classifier
from .common import (ARTICLES_PATH, REJECTED_PATH, STATE_PATH, article_id, canonical_url,
                     github_summary, load_json, load_yaml, now_iso, save_json)
from .fetch import Post, company_of, fetch_source, make_session, parse_article_page

log = logging.getLogger("mlblogs.crawl")

FAIL_RATIO_ALERT = 0.5  # fail the job (=> GitHub emails you) if more sources than this fail


def _record(post: Post, categories: list[str], method: str, first_seen: str) -> dict:
    published = post.published or first_seen[:10]
    if published > date.today().isoformat():
        published = date.today().isoformat()
    return {
        "id": article_id(post.url),
        "url": canonical_url(post.url),
        "title": post.title,
        "company": post.company,
        "published": published,
        "summary": post.summary,
        "categories": categories,
        "classifier": method,
        "first_seen": first_seen,
    }


def _rejected_record(post: Post, first_seen: str) -> dict:
    return {"url": canonical_url(post.url), "title": post.title, "company": post.company,
            "published": post.published, "summary": post.summary[:200], "first_seen": first_seen}


def _sort(articles: dict) -> list[dict]:
    return sorted(articles.values(), key=lambda a: (a["published"], a["first_seen"]), reverse=True)


def apply_overrides(articles: dict, rejected: dict, overrides: dict, session, ts: str) -> None:
    for url in overrides.get("exclude") or []:
        aid = article_id(url)
        articles.pop(aid, None)
    for inc in overrides.get("include") or []:
        aid = article_id(inc["url"])
        if aid in articles:
            rec = articles[aid]
        else:
            r = rejected.pop(aid, None)
            if r:
                post = Post(url=r["url"], title=r["title"], company=r["company"],
                            published=r.get("published"), summary=r.get("summary", ""))
            elif inc.get("title") and inc.get("company"):
                post = Post(url=inc["url"], title=inc["title"], company=inc["company"],
                            published=str(inc["published"]) if inc.get("published") else None)
            else:
                try:
                    resp = session.get(inc["url"], timeout=(10, 30))
                    resp.raise_for_status()
                    post = parse_article_page(resp.text, inc["url"], inc.get("company", "Other"))
                except Exception as exc:  # noqa: BLE001
                    log.warning("override include %s: could not fetch metadata (%s); add title/company",
                                inc["url"], exc)
                    continue
                if not post:
                    continue
            rec = _record(post, inc.get("categories") or ["applied"], "manual", ts)
            articles[aid] = rec
        for key in ("title", "company", "summary"):
            if inc.get(key):
                rec[key] = inc[key]
        if inc.get("published"):
            rec["published"] = str(inc["published"])
        if inc.get("categories"):
            rec["categories"] = list(inc["categories"])
            rec["classifier"] = "manual"


def crawl(only: str | None = None) -> int:
    sources = [s for s in load_yaml("sources.yaml")["sources"]
               if s.get("enabled", True) and s.get("weekly", True)]
    if only:
        sources = [s for s in sources if s["name"].lower() == only.lower()]
        if not sources:
            log.error("no enabled source named %r", only)
            return 2
    cat_cfg = load_yaml("categories.yaml")
    overrides = load_yaml("overrides.yaml")
    articles = {a["id"]: a for a in load_json(ARTICLES_PATH, {"articles": []})["articles"]}
    rejected: dict = load_json(REJECTED_PATH, {})
    state: dict = load_json(STATE_PATH, {})
    known = set() if only else set(articles) | set(rejected)  # --only shows everything
    excluded = {article_id(u) for u in overrides.get("exclude") or []}
    ts = now_iso()
    session = make_session()

    def run(src):
        try:
            return src, fetch_source(session, src, known), None
        except Exception as exc:  # noqa: BLE001 - one bad source must not kill the run
            return src, [], f"{type(exc).__name__}: {exc}"[:300]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(run, sources))

    new_items: list[tuple[Post, bool]] = []
    batch_ids: set[str] = set()
    health = []
    for src, posts, err in results:
        fresh = 0
        for p in posts:
            aid = article_id(p.url)
            if aid in known or aid in batch_ids or aid in excluded:
                continue
            batch_ids.add(aid)
            new_items.append((p, bool(src.get("all_ml"))))
            fresh += 1
        health.append((src["name"], err, len(posts), fresh))
        if err:
            log.warning("%-18s FAILED %s", src["name"], err)
        else:
            log.info("%-18s %3d posts, %3d new", src["name"], len(posts), fresh)

    if only:
        clf = make_classifier(cat_cfg["categories"], cat_cfg.get("ml_signal_keywords", []))
        for (p, _), v in zip(new_items, clf.classify(new_items)):
            print(f"{'ML ' if v.is_ml else '-- '} {p.published} {v.categories} {p.title}")
        return 0

    added = 0
    if new_items:
        clf = make_classifier(cat_cfg["categories"], cat_cfg.get("ml_signal_keywords", []))
        for (p, _), v in zip(new_items, clf.classify(new_items)):
            aid = article_id(p.url)
            if v.is_ml:
                articles[aid] = _record(p, v.categories, v.method, ts)
                added += 1
            else:
                rejected[aid] = _rejected_record(p, ts)

    apply_overrides(articles, rejected, overrides, session, ts)

    save_json(ARTICLES_PATH, {"updated_at": ts, "articles": _sort(articles)})
    save_json(REJECTED_PATH, dict(sorted(rejected.items())))

    src_state = state.setdefault("sources", {})
    failures = 0
    for name, err, total, fresh in health:
        s = src_state.setdefault(name, {})
        if err:
            failures += 1
            s["consecutive_failures"] = s.get("consecutive_failures", 0) + 1
            s["last_error"] = err
        else:
            s.update(consecutive_failures=0, last_ok=ts, last_count=total)
            s.pop("last_error", None)
    state["last_crawl_at"] = ts
    if "last_newsletter_at" not in state:
        # First ever run: the backfill shouldn't be emailed as "new this week".
        state["last_newsletter_at"] = now_iso()
    save_json(STATE_PATH, state)

    lines = [f"## Crawl {ts}", "",
             f"**{added} new ML articles** from {len(new_items)} new posts; "
             f"{len(articles)} total. {failures}/{len(health)} sources failed.", "",
             "| Source | Status | Posts in feed | New |", "|---|---|---|---|"]
    for name, err, total, fresh in sorted(health, key=lambda h: (h[1] is None, h[0])):
        streak = src_state[name].get("consecutive_failures", 0)
        status = f"❌ {err} (failing {streak} run(s))" if err else "✅"
        lines.append(f"| {name} | {status} | {total} | {fresh} |")
    github_summary("\n".join(lines))
    log.info("Added %d ML articles (%d total). %d/%d sources failed.",
             added, len(articles), failures, len(health))

    if health and failures / len(health) > FAIL_RATIO_ALERT:
        log.error("More than %d%% of sources failed - something systemic is wrong.",
                  int(FAIL_RATIO_ALERT * 100))
        return 1
    return 0


def reclassify() -> int:
    """Re-run the classifier over stored + rejected posts (after changing keywords or adding an API key).
    Manually overridden articles are left alone."""
    cat_cfg = load_yaml("categories.yaml")
    articles = {a["id"]: a for a in load_json(ARTICLES_PATH, {"articles": []})["articles"]}
    rejected: dict = load_json(REJECTED_PATH, {})
    all_ml = {company_of(s) for s in load_yaml("sources.yaml")["sources"] if s.get("all_ml")}
    pool = []  # (id, Post, all_ml, first_seen)
    for aid, a in articles.items():
        if a.get("classifier") != "manual":
            pool.append((aid, Post(a["url"], a["title"], a["company"], a["published"], a["summary"]),
                         a["company"] in all_ml, a["first_seen"]))
    for aid, r in rejected.items():
        pool.append((aid, Post(r["url"], r["title"], r["company"], r.get("published"), r.get("summary", "")),
                     r["company"] in all_ml, r["first_seen"]))
    clf = make_classifier(cat_cfg["categories"], cat_cfg.get("ml_signal_keywords", []))
    verdicts = clf.classify([(p, m) for _, p, m, _ in pool])
    moved_in = moved_out = 0
    for (aid, p, _, fs), v in zip(pool, verdicts):
        if v.is_ml:
            if aid in rejected:
                rejected.pop(aid)
                moved_in += 1
            articles[aid] = _record(p, v.categories, v.method, fs)
        else:
            if aid in articles:
                articles.pop(aid)
                moved_out += 1
            rejected[aid] = _rejected_record(p, fs)
    apply_overrides(articles, rejected, load_yaml("overrides.yaml"), make_session(), now_iso())
    save_json(ARTICLES_PATH, {"updated_at": now_iso(), "articles": _sort(articles)})
    save_json(REJECTED_PATH, dict(sorted(rejected.items())))
    log.info("Reclassified %d posts: %d newly ML, %d dropped, %d ML total.",
             len(pool), moved_in, moved_out, len(articles))
    return 0


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--only", help="crawl a single source by name and print verdicts (no writes)")
    ap.add_argument("--reclassify", action="store_true", help="re-run classifier over stored data")
    args = ap.parse_args(argv)
    if args.reclassify:
        return reclassify()
    return crawl(only=args.only)


if __name__ == "__main__":
    sys.exit(main())
