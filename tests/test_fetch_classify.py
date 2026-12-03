from mlblogs.classify import KeywordClassifier, LLMClassifier, normalize_categories
from mlblogs.common import article_id, canonical_url, load_yaml
from mlblogs.fetch import Post, extract_links, parse_article_page, parse_feed


def kw():
    cfg = load_yaml("categories.yaml")
    return KeywordClassifier(cfg["categories"], cfg["ml_signal_keywords"])


def test_canonical_url_strips_tracking_and_dedupes():
    a = "https://Medium.com/example/post-abc123?source=rss----abc---4"
    b = "http://medium.com/example/post-abc123/?utm_source=twitter#comments"
    assert canonical_url(a) == "https://medium.com/example/post-abc123"
    assert article_id(a) == article_id(b)
    assert canonical_url("https://x.com/p?id=7&utm_medium=x") == "https://x.com/p?id=7"


def test_parse_rss(fixture_bytes):
    posts = parse_feed(fixture_bytes("medium_feed.xml"), "Example", 50)
    assert [p.published for p in posts] == ["2026-11-23", "2026-11-20", "2026-11-17"]
    first = posts[0]
    assert first.title.startswith("Scaling Two-Tower")
    assert "Continue reading" not in first.summary and "two-tower" in first.summary
    assert "machine-learning" in first.tags


def test_parse_atom_falls_back_to_updated(fixture_bytes):
    posts = parse_feed(fixture_bytes("atom_feed.xml"), "Atom", 50)
    assert posts[0].published == "2026-11-25"
    assert posts[1].published == "2026-11-10"  # no <published>, uses <updated>


def test_max_items(fixture_bytes):
    assert len(parse_feed(fixture_bytes("medium_feed.xml"), "Example", 1)) == 1


def test_html_link_extraction_and_article_parse(fixture_bytes):
    html = fixture_bytes("list_page.html").decode()
    links = extract_links(html, "https://www.example.com/en-US/blog/engineering/",
                          r"^https://www\.example\.com/[a-zA-Z-]+/blog/[a-z0-9-]+/?$")
    assert links == ["https://www.example.com/en-US/blog/feature-store-v2/",
                     "https://www.example.com/en-US/blog/eta-model/"]
    post = parse_article_page(fixture_bytes("article_page.html").decode(), links[0], "Example")
    assert post.title.startswith("Feature Store v2:")
    assert post.published == "2026-11-18"
    assert "p99" in post.summary


def test_keyword_classifier(fixture_bytes):
    c = kw()
    posts = parse_feed(fixture_bytes("medium_feed.xml"), "Example", 50)
    recsys, genrec, kafka = (c.classify_one(p) for p in posts)
    assert recsys.is_ml and recsys.categories[0] == "recsys"
    assert genrec.is_ml and genrec.categories[:2] == ["genrec", "recsys"]
    assert not kafka.is_ml and kafka.categories == []

    atom = parse_feed(fixture_bytes("atom_feed.xml"), "Atom", 50)
    llm, ladder = (c.classify_one(p) for p in atom)
    assert "llm" in llm.categories and "mlsys" in llm.categories
    assert not ladder.is_ml
    # research blogs: everything counts as ML
    assert c.classify_one(atom[1], all_ml=True).categories == ["applied"]


def test_hyphenated_terms_match():
    c = kw()
    v = c.classify_one(Post("u", "From Static Help Content to a RAG-Based Onboarding Agent", "B", None))
    assert v.is_ml and "llm" in v.categories
    assert not c.classify_one(Post("u", "Our non-ml platform team offsite", "B", None)).is_ml


def test_normalize_categories():
    order = ["genrec", "recsys", "search", "llm", "mlsys", "applied"]
    assert normalize_categories(["mlsys", "genrec", "mlsys"], order, True) == ["genrec", "recsys", "mlsys"]
    assert normalize_categories([], order, True) == ["applied"]
    assert normalize_categories(["llm"], order, False) == []


def test_llm_classifier_parses_and_falls_back():
    cfg = load_yaml("categories.yaml")
    fallback = KeywordClassifier(cfg["categories"], cfg["ml_signal_keywords"])
    clf = LLMClassifier(cfg["categories"], fallback, api_key="test")
    items = [(Post("https://a/1", "How we built our ads auction", "A", "2026-11-01"), False),
             (Post("https://a/2", "Holiday party recap", "A", "2026-11-01"), False)]

    clf._call = lambda prompt: ('Sure! [{"i": 0, "is_ml": true, "categories": ["search", "bogus"]},'
                                ' {"i": 1, "is_ml": false, "categories": []}]')
    v = clf.classify(items)
    assert (v[0].is_ml, v[0].categories, v[0].method) == (True, ["search"], "llm")
    assert (v[1].is_ml, v[1].categories) == (False, [])

    def boom(prompt):
        raise RuntimeError("API down")
    clf._call = boom
    v = clf.classify(items)
    assert all(x.method == "keywords" for x in v)


class _Resp:
    def __init__(self, status, text=""):
        self.status_code, self.text, self.content = status, text, text.encode()

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class _Session:
    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def get(self, url, **kw):
        self.calls.append(url)
        return _Resp(200, self.pages[url]) if url in self.pages else _Resp(404)


def test_fetch_html_source(fixture_bytes, monkeypatch):
    from mlblogs import fetch
    monkeypatch.setattr(fetch.time, "sleep", lambda s: None)
    fetch._robots_cache.clear()
    base = "https://www.example.com"
    article = fixture_bytes("article_page.html").decode()
    sess = _Session({
        base + "/robots.txt": "User-agent: *\nDisallow: /en-US/blog/eta-model/\n",
        base + "/en-US/blog/engineering/": fixture_bytes("list_page.html").decode(),
        base + "/en-US/blog/feature-store-v2/": article,
    })
    src = {"name": "Example", "type": "html", "list_url": base + "/en-US/blog/engineering/",
           "link_pattern": r"^https://www\.example\.com/[a-zA-Z-]+/blog/[a-z0-9-]+/?$"}
    posts = fetch.fetch_source(sess, src, known_ids=set())
    assert [p.title for p in posts] == ["Feature Store v2: Real-Time Features for 1,000 ML Models"]
    assert base + "/en-US/blog/eta-model/" not in sess.calls  # robots.txt respected

    # already-known articles are not re-fetched
    sess.calls.clear()
    assert fetch.fetch_source(sess, src, known_ids={article_id(base + "/en-US/blog/feature-store-v2/")}) == []
    assert base + "/en-US/blog/feature-store-v2/" not in sess.calls


def test_fetch_html_blocked_by_robots(fixture_bytes):
    import pytest
    from mlblogs import fetch
    fetch._robots_cache.clear()
    sess = _Session({"https://blocked.example.com/robots.txt": "User-agent: *\nDisallow: /\n"})
    with pytest.raises(PermissionError):
        fetch.fetch_source(sess, {"name": "B", "type": "html", "list_url": "https://blocked.example.com/blog",
                                  "link_pattern": "."}, set())


def test_company_override():
    from mlblogs.fetch import company_of
    assert company_of({"name": "Stripe Dev Blog", "company": "Stripe"}) == "Stripe"
    assert company_of({"name": "Netflix"}) == "Netflix"


def test_enterprise_category():
    c = kw()
    for title in ["Agent platform (Part 1): How we help Grab build and run AI agents at scale",
                  "From Pilot to Production with Custom Judges",
                  "Effective context engineering for AI agents"]:
        v = c.classify_one(Post("u", title, "X", None))
        assert "enterprise" in v.categories, title
    assert "enterprise" not in c.classify_one(Post("u", "Two-tower retrieval for home feed", "X", None)).categories
