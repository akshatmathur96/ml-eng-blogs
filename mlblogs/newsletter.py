"""Weekly digest email via Buttondown.

Bundles every article first seen since the last newsletter into one email.

Usage:
    python -m mlblogs.newsletter --dry-run       # print the email, send nothing
    python -m mlblogs.newsletter --mode draft    # create a draft in Buttondown to review
    python -m mlblogs.newsletter --mode send     # send to all subscribers

Env: BUTTONDOWN_API_KEY (required to send), SITE_URL (for links).
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

from .common import (ARTICLES_PATH, STATE_PATH, github_summary, load_categories, load_json,
                     now_iso, parse_iso, save_json)

log = logging.getLogger("mlblogs.newsletter")

API_URL = "https://api.buttondown.com/v1/emails"
FRESHNESS_DAYS = 30   # don't email posts whose publish date is older than this
MAX_ITEMS = 60


def select_new(articles: list[dict], state: dict, now: datetime) -> list[dict]:
    since = parse_iso(state["last_newsletter_at"]) if state.get("last_newsletter_at") else now - timedelta(days=7)
    oldest_pub = (now - timedelta(days=FRESHNESS_DAYS)).date().isoformat()
    picked = [a for a in articles
              if parse_iso(a["first_seen"]) > since and a["published"] >= oldest_pub]
    return sorted(picked, key=lambda a: a["published"], reverse=True)


def _short(text: str, n: int = 200) -> str:
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def _md_escape(text: str) -> str:
    return text.replace("[", "\\[").replace("]", "\\]")


def render(items: list[dict], categories: list[dict], site_url: str, total: int,
           now: datetime) -> tuple[str, str]:
    labels = {c["id"]: c["label"] for c in categories}
    order = [c["id"] for c in categories]
    shown, extra = items[:MAX_ITEMS], max(0, len(items) - MAX_ITEMS)
    groups: dict[str, list[dict]] = {}
    for a in shown:
        primary = next((c for c in order if c in a["categories"]), order[-1])
        groups.setdefault(primary, []).append(a)

    companies = len({a["company"] for a in items})
    subject = (f"ML Eng Blogs Weekly · {now:%b %-d}: {len(items)} new post"
               f"{'s' if len(items) != 1 else ''} from {companies} compan{'ies' if companies != 1 else 'y'}")
    out = [f"**{len(items)} new ML engineering posts** this week. "
           f"[Browse and filter all {total} posts]({site_url}).", ""]
    for cid in order:
        if cid not in groups:
            continue
        out += [f"## {labels[cid]}", ""]
        for a in groups[cid]:
            pub = datetime.fromisoformat(a["published"])
            others = [labels[c] for c in a["categories"] if c != cid and c in labels]
            meta = f"{a['company']} · {pub:%b %-d}" + (f" · also: {', '.join(others)}" if others else "")
            out.append(f"**[{_md_escape(a['title'])}]({a['url']})**  ")
            out.append(f"{meta}  ")
            if a.get("summary"):
                out.append(_short(a["summary"]))
            out.append("")
    if extra:
        out += [f"…and {extra} more on [the site]({site_url}).", ""]
    out += ["---", f"You're getting this because you subscribed at {site_url}."]
    return subject, "\n".join(out)


def send(subject: str, body: str, mode: str, api_key: str, idempotency_key: str) -> dict:
    status = "about_to_send" if mode == "send" else "draft"
    headers = {
        "Authorization": f"Token {api_key}",
        "X-API-Version": "2026-04-01",
        "X-Idempotency-Key": idempotency_key,  # a retried run won't double-send
    }
    if status == "about_to_send":
        headers["X-Buttondown-Live-Dangerously"] = "true"  # required to send (not draft) via API
    r = requests.post(API_URL, headers=headers, timeout=60,
                      json={"subject": subject, "body": body, "status": status})
    if r.status_code >= 400:
        raise RuntimeError(f"Buttondown API {r.status_code}: {r.text[:500]}")
    return r.json()


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["send", "draft"], default=os.environ.get("NEWSLETTER_MODE", "send"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    site_url = os.environ.get("SITE_URL", "").rstrip("/") + "/"
    now = datetime.now(timezone.utc)
    articles = load_json(ARTICLES_PATH, {"articles": []})["articles"]
    state = load_json(STATE_PATH, {})
    items = select_new(articles, state, now)
    if not items:
        log.info("No new articles since %s; nothing to send.", state.get("last_newsletter_at"))
        github_summary("## Newsletter\nNo new articles this week; nothing sent.")
        return 0

    subject, body = render(items, load_categories(), site_url, len(articles), now)
    github_summary(f"## Newsletter preview ({args.mode})\n**{subject}**\n\n{body}")
    if args.dry_run:
        print(subject, "\n\n", body, sep="")
        return 0

    api_key = os.environ.get("BUTTONDOWN_API_KEY")
    if not api_key:
        log.warning("BUTTONDOWN_API_KEY not set; skipping send (preview is in the job summary).")
        return 0

    idem = f"mlblogs-{state.get('last_newsletter_at', now.date().isoformat())}-{args.mode}"
    resp = send(subject, body, args.mode, api_key, idem)
    log.info("Buttondown accepted email %s (%s) with %d articles.", resp.get("id"), args.mode, len(items))
    state["last_newsletter_at"] = now_iso()
    state["last_newsletter"] = {"at": state["last_newsletter_at"], "mode": args.mode,
                                "articles": len(items), "subject": subject, "id": resp.get("id")}
    save_json(STATE_PATH, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
