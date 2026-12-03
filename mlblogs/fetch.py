"""Fetching posts from RSS/Atom feeds and plain HTML blog index pages."""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import feedparser
import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

SITE_URL = os.environ.get("SITE_URL", "https://github.com")
USER_AGENT = (
    "Mozilla/5.0 (compatible; MLEngBlogsBot/1.0; weekly digest of ML engineering posts; "
    f"+{SITE_URL})"
)
TIMEOUT = (10, 30)  # (connect, read): fail fast on hosts that drop our connections
SUMMARY_CHARS = 320


@dataclass
class Post:
    url: str
    title: str
    company: str
    published: str | None  # YYYY-MM-DD
    summary: str = ""
    tags: list[str] = field(default_factory=list)  # feed-provided categories, used as hints


def make_session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=2, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET",), respect_retry_after_header=True)
    s.mount("https://", HTTPAdapter(max_retries=retry))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, text/html;q=0.8, */*;q=0.5",
        "Accept-Language": "en-US,en;q=0.8",
    })
    return s


def clean_text(html_or_text: str, limit: int = SUMMARY_CHARS) -> str:
    if not html_or_text:
        return ""
    text = BeautifulSoup(html_or_text, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    # Medium appends "Continue reading on ..." boilerplate
    text = re.sub(r"Continue reading on .*$", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def _date_from_struct(st) -> str | None:
    if not st:
        return None
    try:
        return datetime(*st[:6], tzinfo=timezone.utc).date().isoformat()
    except (TypeError, ValueError):
        return None


def _date_from_string(s: str | None) -> str | None:
    if not s:
        return None
    s = s.strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    parsed = feedparser._parse_date(s)  # handles RFC822 and many odd formats
    return _date_from_struct(parsed)


# ---------------------------------------------------------------- RSS / Atom

def parse_feed(content: bytes, company: str, max_items: int) -> list[Post]:
    feed = feedparser.parse(content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"unparseable feed: {feed.get('bozo_exception')}")
    posts = []
    for e in feed.entries[:max_items]:
        link = e.get("link") or ""
        title = clean_text(e.get("title", ""), limit=300)
        if not link or not title:
            continue
        published = (_date_from_struct(e.get("published_parsed"))
                     or _date_from_struct(e.get("updated_parsed"))
                     or _date_from_string(e.get("published") or e.get("updated")))
        body = e.get("summary") or ""
        if not body and e.get("content"):
            body = e["content"][0].get("value", "")
        tags = [t.get("term", "") for t in e.get("tags", []) if t.get("term")]
        posts.append(Post(url=link, title=title, company=company, published=published,
                          summary=clean_text(body), tags=tags[:10]))
    return posts


def company_of(src: dict) -> str:
    """Display name for a source's posts; several sources can share one company."""
    return src.get("company") or src["name"]


def fetch_rss(session: requests.Session, src: dict) -> list[Post]:
    r = session.get(src["url"], timeout=TIMEOUT)
    r.raise_for_status()
    return parse_feed(r.content, company_of(src), src.get("max_items", 50))


# ---------------------------------------------------------------- HTML index pages

_robots_cache: dict[str, RobotFileParser] = {}


def robots_allows(session: requests.Session, url: str) -> bool:
    parts = urlsplit(url)
    base = f"{parts.scheme}://{parts.netloc}"
    rp = _robots_cache.get(base)
    if rp is None:
        rp = RobotFileParser()
        try:
            r = session.get(base + "/robots.txt", timeout=TIMEOUT)
            if r.status_code in (401, 403):
                rp.disallow_all = True
            elif r.status_code >= 400:
                rp.allow_all = True
            else:
                rp.parse(r.text.splitlines())
        except requests.RequestException:
            rp.allow_all = True
        _robots_cache[base] = rp
    return rp.can_fetch("MLEngBlogsBot", url)


def extract_links(html: str, base_url: str, pattern: str) -> list[str]:
    rx = re.compile(pattern)
    soup = BeautifulSoup(html, "html.parser")
    seen, out = set(), []
    for a in soup.find_all("a", href=True):
        href = urljoin(base_url, a["href"]).split("#")[0].split("?")[0]
        if rx.search(href) and href not in seen and href.rstrip("/") != base_url.rstrip("/"):
            seen.add(href)
            out.append(href)
    return out


_MONTHS = "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
_TEXT_DATE = re.compile(rf"\b(?:({_MONTHS})\.? (\d{{1,2}}),? (20\d\d)|(\d{{1,2}}) ({_MONTHS})\.? (20\d\d))\b", re.I)


def _date_from_text(soup) -> str | None:
    """Last resort: first 'November 25, 2026' / '25 Nov 2026' in the visible text near the top.
    Some blogs (Google Research, Dropbox) show the date but don't put it in any meta tag."""
    for tag in soup(["script", "style", "noscript", "nav", "footer"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)[:4000]
    m = _TEXT_DATE.search(text)
    if not m:
        return None
    mon, day, year = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
    try:
        return datetime.strptime(f"{mon[:3]} {day} {year}", "%b %d %Y").date().isoformat()
    except ValueError:
        return None


def parse_article_page(html: str, url: str, company: str) -> Post | None:
    soup = BeautifulSoup(html, "html.parser")

    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return tag["content"].strip()
        return None

    title = meta("og:title", "twitter:title") or (soup.title.string.strip() if soup.title and soup.title.string else None)
    if not title:
        return None
    published = _date_from_string(meta("article:published_time", "datePublished", "date",
                                       "publish_date", "parsely-pub-date"))
    if not published:
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except (json.JSONDecodeError, TypeError):
                continue
            items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
            for it in items:
                if isinstance(it, dict) and it.get("datePublished"):
                    published = _date_from_string(it["datePublished"])
                    break
            if published:
                break
    if not published:
        t = soup.find("time", attrs={"datetime": True})
        published = _date_from_string(t["datetime"]) if t else None
    if not published:
        published = _date_from_text(soup)
    summary = clean_text(meta("og:description", "description", "twitter:description") or "")
    return Post(url=url, title=clean_text(title, 300), company=company,
                published=published, summary=summary)


def fetch_html(session: requests.Session, src: dict, known_ids: set[str]) -> list[Post]:
    from .common import article_id

    list_url = src["list_url"]
    if not robots_allows(session, list_url):
        raise PermissionError("blocked by robots.txt")
    r = session.get(list_url, timeout=TIMEOUT, headers={"Accept": "text/html"})
    r.raise_for_status()
    links = extract_links(r.text, list_url, src["link_pattern"])
    if not links:
        every = extract_links(r.text, list_url, ".")
        sample = [u for u in every if urlsplit(u).netloc == urlsplit(list_url).netloc][:6]
        raise ValueError(f"no article links matched link_pattern ({len(every)} links on page, "
                         f"{len(r.text)} bytes; same-site examples: {sample})")
    new_links = [u for u in links if article_id(u) not in known_ids][: src.get("max_new", 15)]
    posts = []
    for url in new_links:
        if not robots_allows(session, url):
            continue
        time.sleep(1)  # be polite
        try:
            pr = session.get(url, timeout=TIMEOUT, headers={"Accept": "text/html"})
            pr.raise_for_status()
            post = parse_article_page(pr.text, url, company_of(src))
            if post:
                posts.append(post)
        except requests.RequestException as exc:
            log.warning("  %s: failed to fetch article %s: %s", src["name"], url, exc)
    return posts


def fetch_source(session: requests.Session, src: dict, known_ids: set[str]) -> list[Post]:
    kind = src.get("type", "rss")
    if kind == "rss":
        return fetch_rss(session, src)
    if kind == "html":
        return fetch_html(session, src, known_ids)
    raise ValueError(f"unknown source type {kind!r}")
