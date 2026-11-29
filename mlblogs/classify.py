"""Decide whether a post is about ML and which categories it belongs to.

Two classifiers:
  * KeywordClassifier - free, deterministic, decent. Always available.
  * LLMClassifier     - Claude via the Anthropic API, much more accurate.
                        Used when ANTHROPIC_API_KEY is set; falls back to
                        keywords on any error so a bad API day never breaks
                        the weekly run.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass

import requests

from .fetch import Post

log = logging.getLogger(__name__)

TITLE_WEIGHT, SUMMARY_WEIGHT, THRESHOLD = 3, 1, 2


@dataclass
class Verdict:
    is_ml: bool
    categories: list[str]
    method: str


def _compile(keywords: list[str]) -> list[re.Pattern]:
    # whole-word, case-insensitive, optional plural suffix. A trailing hyphen is
    # allowed so "RAG-based" / "LLM-powered" match, a leading one is not ("non-ML").
    return [re.compile(r"(?<![\w-])" + re.escape(k.lower()) + r"(?:s|es)?(?!\w)") for k in keywords]


def _score(patterns: list[re.Pattern], title: str, summary: str) -> int:
    return sum(TITLE_WEIGHT * bool(p.search(title)) + SUMMARY_WEIGHT * bool(p.search(summary))
               for p in patterns)


class KeywordClassifier:
    name = "keywords"

    def __init__(self, categories: list[dict], ml_signal_keywords: list[str]):
        self.order = [c["id"] for c in categories]
        self.patterns = {c["id"]: _compile(c.get("keywords", [])) for c in categories}
        self.signal = _compile(ml_signal_keywords)

    def classify_one(self, post: Post, all_ml: bool = False) -> Verdict:
        title = post.title.lower()
        summary = (post.summary + " " + " ".join(post.tags)).lower()
        cats = [cid for cid in self.order
                if _score(self.patterns[cid], title, summary) >= THRESHOLD]
        is_ml = bool(cats) or all_ml or _score(self.signal, title, summary) >= THRESHOLD
        return Verdict(is_ml, normalize_categories(cats, self.order, is_ml), self.name)

    def classify(self, items: list[tuple[Post, bool]]) -> list[Verdict]:
        return [self.classify_one(p, all_ml) for p, all_ml in items]


def normalize_categories(cats: list[str], order: list[str], is_ml: bool) -> list[str]:
    cats = [c for c in order if c in set(cats)]  # dedupe, keep config order
    if "genrec" in cats and "recsys" not in cats:
        cats.insert(cats.index("genrec") + 1, "recsys")
    if is_ml and not cats:
        cats = ["applied"] if "applied" in order else order[-1:]
    return cats if is_ml else []


class LLMClassifier:
    name = "llm"
    API_URL = "https://api.anthropic.com/v1/messages"
    BATCH = 20

    def __init__(self, categories: list[dict], fallback: KeywordClassifier,
                 api_key: str, model: str | None = None):
        self.categories = categories
        self.order = [c["id"] for c in categories]
        self.fallback = fallback
        self.api_key = api_key
        self.model = model or os.environ.get("LLM_MODEL", "claude-haiku-5-5")
        self.session = requests.Session()

    def _prompt(self, batch: list[tuple[int, Post, bool]]) -> str:
        cat_lines = "\n".join(f'- "{c["id"]}": {c["label"]}. {c.get("description", "").strip()}'
                              for c in self.categories)
        posts = "\n".join(
            json.dumps({"i": i, "company": p.company, "title": p.title,
                        "summary": p.summary[:300], "research_blog": all_ml})
            for i, p, all_ml in batch)
        return f"""You curate a reading list of machine-learning engineering blog posts from tech companies, for engineers who want to learn how companies build ML systems (and prepare for ML system design interviews).

For each post decide:
1. is_ml: true if the post is substantially about machine learning or AI systems the company built, trained, evaluated, served, or applied (models, ML infrastructure, recommender/search/ads ranking, LLM applications), OR about online experimentation / A/B testing methodology or causal inference (these count even without ML). false for general backend, mobile, frontend, security, databases, culture/hiring, events, and posts that merely mention adopting an AI coding assistant without describing how an ML system works. Posts from research_blog=true sources are ML unless clearly not.
2. categories: one or more ids from the list below, most relevant first. Empty if is_ml is false.

Categories:
{cat_lines}

Posts (one JSON object per line):
{posts}

Respond with ONLY a JSON array, one object per post, like:
[{{"i": 0, "is_ml": true, "categories": ["recsys", "mlsys"]}}]"""

    def _call(self, prompt: str) -> str:
        r = self.session.post(
            self.API_URL,
            headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": self.model, "max_tokens": 2000, "temperature": 0,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=90,
        )
        r.raise_for_status()
        return "".join(b.get("text", "") for b in r.json().get("content", []))

    @staticmethod
    def _parse(text: str) -> list[dict]:
        m = re.search(r"\[.*\]", text, re.S)
        if not m:
            raise ValueError("no JSON array in LLM response")
        return json.loads(m.group(0))

    def classify(self, items: list[tuple[Post, bool]]) -> list[Verdict]:
        verdicts: list[Verdict | None] = [None] * len(items)
        indexed = [(i, p, a) for i, (p, a) in enumerate(items)]
        for start in range(0, len(indexed), self.BATCH):
            batch = indexed[start:start + self.BATCH]
            try:
                results = {int(r["i"]): r for r in self._parse(self._call(self._prompt(batch)))}
                for i, p, a in batch:
                    r = results.get(i)
                    if r is None:
                        verdicts[i] = self.fallback.classify_one(p, a)
                        continue
                    is_ml = bool(r.get("is_ml"))
                    cats = [c for c in r.get("categories", []) if c in self.order]
                    verdicts[i] = Verdict(is_ml, normalize_categories(cats, self.order, is_ml), self.name)
            except Exception as exc:  # noqa: BLE001 - never let the LLM break the crawl
                log.warning("LLM classification failed for batch at %d (%s); using keywords", start, exc)
                for i, p, a in batch:
                    verdicts[i] = self.fallback.classify_one(p, a)
        return verdicts  # type: ignore[return-value]


def make_classifier(categories: list[dict], ml_signal_keywords: list[str]):
    kw = KeywordClassifier(categories, ml_signal_keywords)
    key = os.environ.get("ANTHROPIC_API_KEY")
    if key:
        log.info("Using LLM classifier (%s)", os.environ.get("LLM_MODEL", "claude-haiku-5-5"))
        return LLMClassifier(categories, kw, key)
    log.info("ANTHROPIC_API_KEY not set; using keyword classifier")
    return kw
