import json
from datetime import datetime, timezone

import pytest

from mlblogs import build_site, crawl, newsletter
from mlblogs.common import load_json, load_yaml
from mlblogs.fetch import parse_feed


@pytest.fixture
def fake_sources(monkeypatch, fixture_bytes):
    """Replace network fetches with fixtures; return a dict to control them."""
    ctl = {"Example": "medium_feed.xml", "AtomCo": "atom_feed.xml", "fail": set()}
    sources = {"sources": [{"name": "Example", "type": "rss", "url": "x"},
                           {"name": "AtomCo", "type": "rss", "url": "y"},
                           {"name": "Broken", "type": "rss", "url": "z"},
                           {"name": "Off", "type": "rss", "url": "w", "enabled": False}]}
    real_load_yaml = load_yaml
    monkeypatch.setattr(crawl, "load_yaml",
                        lambda n: sources if n == "sources.yaml" else real_load_yaml(n))

    def fake_fetch(session, src, known):
        if src["name"] == "Broken" or src["name"] in ctl["fail"]:
            raise ConnectionError("HTTP 403")
        assert src["name"] != "Off"
        return parse_feed(fixture_bytes(ctl[src["name"]]), src["name"], 50)
    monkeypatch.setattr(crawl, "fetch_source", fake_fetch)
    return ctl


def test_crawl_end_to_end(root, fake_sources):
    assert crawl.crawl() == 0  # 1/3 failed: below alert threshold
    doc = load_json(root / "data" / "articles.json", None)
    titles = [a["title"] for a in doc["articles"]]
    assert len(titles) == 3 and not any("Kafka" in t or "Ladder" in t for t in titles)
    assert [a["published"] for a in doc["articles"]] == sorted((a["published"] for a in doc["articles"]), reverse=True)
    assert doc["articles"][0]["url"] == "https://atom.example.com/posts/llm-inference"
    rejected = load_json(root / "data" / "rejected.json", None)
    assert len(rejected) == 2

    state = load_json(root / "data" / "state.json", None)
    assert state["sources"]["Broken"]["consecutive_failures"] == 1
    assert state["sources"]["Example"]["last_count"] == 3
    first_newsletter_mark = state["last_newsletter_at"]  # set on first run so backfill isn't emailed

    # second run: nothing new, nothing duplicated, failure streak grows
    assert crawl.crawl() == 0
    doc2 = load_json(root / "data" / "articles.json", None)
    assert len(doc2["articles"]) == 3
    state2 = load_json(root / "data" / "state.json", None)
    assert state2["sources"]["Broken"]["consecutive_failures"] == 2
    assert state2["last_newsletter_at"] == first_newsletter_mark


def test_crawl_alerts_when_most_sources_fail(root, fake_sources):
    fake_sources["fail"].update({"Example", "AtomCo"})
    assert crawl.crawl() == 1


def test_overrides(root, fake_sources):
    (root / "config" / "overrides.yaml").write_text(
        "include:\n"
        "  - url: https://medium.com/example-engineering/kafka-ghi789\n"
        "    categories: [mlsys]\n"
        "  - url: https://classic.example.com/pinsage\n"
        "    title: PinSage\n    company: Pinterest\n    published: 2018-08-16\n    categories: [recsys]\n"
        "exclude:\n"
        "  - https://atom.example.com/posts/llm-inference/\n")
    crawl.crawl()
    arts = {a["title"]: a for a in load_json(root / "data" / "articles.json", None)["articles"]}
    assert arts["Migrating Our Kafka Clusters With Zero Downtime"]["categories"] == ["mlsys"]
    assert arts["PinSage"]["published"] == "2018-08-16"
    assert not any("LLM Inference" in t for t in arts)


def test_newsletter_select_and_render():
    now = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    arts = [
        {"id": "1", "url": "https://a/1", "title": "Semantic IDs [part 1]", "company": "A",
         "published": "2026-11-27", "summary": "s" * 400, "categories": ["genrec", "recsys"],
         "first_seen": "2026-11-30T02:00:00+00:00"},
        {"id": "2", "url": "https://b/2", "title": "Feature store", "company": "B",
         "published": "2026-11-25", "summary": "", "categories": ["mlsys"],
         "first_seen": "2026-11-30T02:00:00+00:00"},
        {"id": "3", "url": "https://c/3", "title": "Old but newly crawled", "company": "C",
         "published": "2024-01-01", "summary": "", "categories": ["recsys"],
         "first_seen": "2026-11-30T02:00:00+00:00"},
        {"id": "4", "url": "https://d/4", "title": "Already emailed", "company": "D",
         "published": "2026-11-20", "summary": "", "categories": ["llm"],
         "first_seen": "2026-11-22T02:00:00+00:00"},
    ]
    picked = newsletter.select_new(arts, {"last_newsletter_at": "2026-11-23T03:00:00+00:00"}, now)
    assert [a["id"] for a in picked] == ["1", "2"]
    subject, body = newsletter.render(picked, load_yaml("categories.yaml")["categories"],
                                      "https://me.github.io/ml/", 10, now)
    assert subject == "ML Eng Blogs Weekly · Nov 30: 2 new posts from 2 companies"
    assert body.index("## Generative Recommenders") < body.index("## ML Systems & Infra")
    assert "\\[part 1\\]" in body and "also: Recommender Systems" in body
    assert "https://me.github.io/ml/" in body


def test_newsletter_send_flow(root, fake_sources, monkeypatch):
    crawl.crawl()
    state_path = root / "data" / "state.json"
    state = load_json(state_path, None)
    state["last_newsletter_at"] = "2026-11-01T00:00:00+00:00"  # pretend last email was earlier
    state_path.write_text(json.dumps(state))
    monkeypatch.setattr(newsletter, "datetime", type("D", (datetime,), {
        "now": staticmethod(lambda tz=None: datetime(2026, 11, 30, 3, tzinfo=timezone.utc))}))

    # no API key: preview only, state untouched
    assert newsletter.main(["--mode", "send"]) == 0
    assert load_json(state_path, None)["last_newsletter_at"] == "2026-11-01T00:00:00+00:00"

    sent = {}

    class Resp:
        status_code = 201
        def json(self): return {"id": "em_123"}

    def fake_post(url, headers, json, timeout):
        sent.update(url=url, headers=headers, body=json)
        return Resp()
    monkeypatch.setenv("BUTTONDOWN_API_KEY", "k")
    monkeypatch.setattr(newsletter.requests, "post", fake_post)
    assert newsletter.main(["--mode", "send"]) == 0
    assert sent["body"]["status"] == "about_to_send"
    assert sent["headers"]["X-Buttondown-Live-Dangerously"] == "true"
    assert sent["headers"]["Authorization"] == "Token k"
    assert "3 new posts" in sent["body"]["subject"]
    new_state = load_json(state_path, None)
    assert new_state["last_newsletter"]["id"] == "em_123"

    # immediately running again finds nothing new
    sent.clear()
    assert newsletter.main(["--mode", "send"]) == 0
    assert sent == {}


def test_build_site(root, fake_sources, monkeypatch):
    crawl.crawl()
    monkeypatch.setenv("BUTTONDOWN_USERNAME", "mlblogs")
    monkeypatch.setenv("SITE_URL", "https://me.github.io/ml")
    assert build_site.main() == 0
    out = root / "_site"
    payload = json.loads((out / "articles.json").read_text())
    assert payload["meta"]["buttondown_username"] == "mlblogs"
    assert payload["meta"]["site_url"] == "https://me.github.io/ml/"
    assert len(payload["articles"]) == 3 and "first_seen" not in payload["articles"][0]
    assert (out / "index.html").exists()
    feed = parse_feed((out / "feed.xml").read_bytes(), "self", 50)
    assert len(feed) == 3 and feed[0].title.startswith("AtomCo: ")
