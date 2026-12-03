# ML Eng Blogs

A weekly-updated, filterable list of **machine learning posts from company engineering blogs** (Netflix, Pinterest, Meta, Airbnb, Spotify, Stripe, Google Research, plus enterprise-AI vendors like Scale AI, Databricks and Anthropic, ~30 in all), plus an optional weekly email digest.

Useful for keeping up with how companies build ML systems, and for **ML system design interview prep** (filter by *Recommender Systems*, *Generative Recommenders*, *Search, Ads & Ranking*, *ML Systems & Infra*, *LLMs & GenAI*, *Enterprise AI & Agents*, *A/B Testing & Experimentation*, *Causal Inference*, *Applied ML*).

There are no servers or databases to look after. It runs on free GitHub Actions + GitHub Pages; Buttondown handles subscribers and email.

```
            every Monday (GitHub Actions cron)
┌────────────────────────────────────────────────────────────┐
│ crawl:  RSS/Atom feeds (+ HTML index pages for the few      │
│         blogs without feeds) → dedupe by canonical URL      │
│         → classify (Claude Haiku, or free keyword fallback) │
│         → data/articles.json  (git is the database)         │
│ email:  posts first seen since last digest → Buttondown API │
│ deploy: site/ + articles.json + feed.xml → GitHub Pages     │
└────────────────────────────────────────────────────────────┘
```

## Setup (about 15 minutes, one time)

1. **Create a public GitHub repo** and push this code to `main`.
   (Public keeps Actions minutes and Pages free.)
2. **Turn on Pages:** repo **Settings → Pages → Build and deployment → Source: GitHub Actions**.
3. **Newsletter (optional, free up to 100 subscribers):**
   - Sign up at [buttondown.com](https://buttondown.com), confirm your email address (the API refuses to send until you do), and pick a username.
   - Copy your API key from Buttondown **Settings → API**.
   - In the repo, go to **Settings → Secrets and variables → Actions**:
     - *Secrets* tab: `BUTTONDOWN_API_KEY` = your key
     - *Variables* tab: `BUTTONDOWN_USERNAME` = your Buttondown username (this turns on the subscribe box)
4. **Better categorization (optional, recommended):** add secret `ANTHROPIC_API_KEY`.
   Without it a keyword classifier is used: free, but noticeably less accurate. With it, Claude Haiku classifies only *new* posts each week, which typically costs well under $1/month.
5. **First run:** **Actions → "Weekly crawl, newsletter & deploy" → Run workflow** (leave newsletter = `skip`).
   This backfills whatever the feeds currently expose (usually 10–50 posts per blog) and deploys the site to
   `https://<you>.github.io/<repo>/`. The backfill is never emailed; the first digest only contains posts found after this run.
6. (Optional) Next week, or right away after a second run, use **Run workflow → newsletter = `draft`** to see a digest as a draft in Buttondown before trusting it to send on its own.

After that, it runs every Monday at 07:47 IST. GitHub emails you if a run fails.

### Optional repo variables

| Variable | Default | Purpose |
|---|---|---|
| `NEWSLETTER_MODE` | `send` | Scheduled runs: `send`, `draft` (review in Buttondown first), or `off` |
| `SITE_URL` | `https://<owner>.github.io/<repo>/` | Set if you use a custom domain |
| `LLM_MODEL` | `claude-haiku-5-5` | Model used for classification |

## Backfilling older posts (one time)

Feeds only show each blog's latest 10–50 posts. To pull history back to 2018, run **Actions → Backfill archive → Run workflow** (defaults are fine). It takes 30–90 minutes, publishes the site when done, and is safe to re-run: posts already seen are skipped, so a run that hits the time limit just continues next time.

How it reaches old posts is set per blog under `archive:` in `config/sources.yaml`: paged feeds, sitemaps, or the Internet Archive's index of addresses for sites without a sitemap. Posts are always read from the blog's own site, robots.txt is respected, and **blogs that block automated access are not backfilled**. Tick *probe* to check which strategies work without fetching posts; results land in `data/backfill_report.json`.

## Day-to-day

**Add or remove a company:** edit `config/sources.yaml`. Use the RSS feed if the blog has one (look for `/feed`, `/rss`, `atom.xml`, or `medium.com/feed/<publication>`). Otherwise use `type: html` with the blog's index page and a regex for article URLs. Try it locally before committing:

```bash
pip install -r requirements.txt
python -m mlblogs.crawl --only "Netflix"     # prints what it found and how it classified each post; writes nothing
```

**A post is mis-categorized, missing, or shouldn't be there:** add it to `config/overrides.yaml` (`include` with `categories`, or `exclude`). Overrides are applied on every crawl. Everything the classifier rejected is in `data/rejected.json`, so you can check for false negatives.

**Change the categories:** edit `config/categories.yaml`. Descriptions are given to the LLM and keywords drive the fallback. Then re-run the classifier over everything already stored:

```bash
ANTHROPIC_API_KEY=... python -m mlblogs.crawl --reclassify && git commit -am "reclassify" && git push
```

**A source is failing:** each run's **job summary** (click the run in the Actions tab) has a table of every source with its status, how many runs in a row it has failed, and how many posts it found. One failing blog never breaks the run. The job only fails, and so emails you, when more than half the sources fail.

**Preview locally:**

```bash
python -m mlblogs.build_site && python -m http.server -d _site 8000   # http://localhost:8000
python -m mlblogs.newsletter --dry-run                                # prints this week's email
python -m pytest -q
```

## Known limitations

- **Medium-hosted blogs (Netflix, Pinterest, Airbnb, Lyft, Instacart, Booking, Expedia, Walmart, Flipkart, Myntra, Nextdoor, Coupang) and Etsy** allow their RSS feeds but block everything else from GitHub's servers, so they work weekly but **can't be backfilled**: their history starts at the first crawl. Add classic older posts (PinSage, Netflix's recommender series, and so on) through `overrides.yaml` with `title`, `company` and `published`.
- **DoorDash and X** block GitHub's servers entirely, **LinkedIn**'s robots.txt forbids crawling, and **Swiggy** doesn't answer GitHub's servers. **Uber** builds its blog index with JavaScript and stops serving readable pages after a few requests. All five are disabled; use `overrides.yaml` for their key posts.
- **Dropbox** works weekly but stops serving readable pages after a few requests, so only part of its history was backfilled.
- Research-lab blogs (Google Research, Amazon Science, Spotify Research) make up most of the 2018–2025 archive, and without an LLM key most of their posts land in *Applied ML*. Use the company filter, or add `ANTHROPIC_API_KEY` and run the backfill workflow with *reclassify* ticked for much sharper categories.
- Categories are automatic and sometimes wrong. The LLM classifier is far better than keywords.

## Design notes (why it's built this way)

| Decision | Why | Revisit when |
|---|---|---|
| RSS first, HTML scraping only as fallback | Feeds are stable, cheap and polite. Scrapers break whenever a site's layout changes | n/a |
| JSON in git instead of a database | A few thousand rows, one weekly writer. You get history, diffs and backups for free | >50k posts or multiple writers |
| Static site on Pages | No server to patch or pay for. All filtering runs in the browser | Full-text search over article bodies |
| Buttondown for email | Handles signup, double opt-in, unsubscribe, deliverability and the legal footer. Free ≤100 subscribers, then $9/mo | You outgrow its pricing (then: Resend/SES plus your own subscriber store) |
| LLM classification optional with keyword fallback | Accuracy when you want it, zero cost and zero failure modes when you don't. An API outage falls back to keywords | n/a |
| Digest = "first seen since last email" | Robust to blogs that backdate posts. A newly added source's backlog isn't emailed (only posts published in the last 30 days qualify) | n/a |

## Layout

```
config/sources.yaml      companies to crawl
config/categories.yaml   categories (UI filters + classifier)
config/overrides.yaml    manual include/exclude
mlblogs/                 crawl.py, fetch.py, classify.py, newsletter.py, build_site.py
data/                    articles.json (the list), rejected.json, state.json; committed by the bot
site/index.html          the whole UI (vanilla JS, no build step)
.github/workflows/       weekly.yml (crawl → email → deploy), ci.yml (tests)
```
