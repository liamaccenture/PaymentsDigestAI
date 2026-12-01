# PymntNewsBot — Claude Context

## Project Overview

An automated **payments industry newsletter generator** for UK/EMEA audiences. It:
1. Aggregates articles from RSS feeds (regulators, industry publications, financial news)
2. Scrapes press releases directly from payment scheme websites (Visa, etc.)
3. Sends the full article list to an LLM (OpenAI or Anthropic) for curation and summarisation
4. Fills an HTML email template with the AI-generated content
5. Saves two outputs: a browser preview and an Outlook-compatible email HTML

Target audience: UK/EMEA payments industry professionals and leaders.
Curators: Liam Grimwood + Morgan Moloney (Manchester Payments Team).

---

## File Structure

| File | Purpose |
|------|---------|
| `NewsBot.py` | Single-file application — all logic lives here |
| `quality_check.py` | Post-run QA (report only): repeats vs the previous fortnightly edition, fact check (links/figures/dates vs the model input, plus one AI claim check), structure and prompt-rule checks. Writes `QualityReports/QualityReport_<timestamp>.md/.json`; in Actions it also shows on the run page and is committed beside the newsletter |
| `TEMPLATE.html` | HTML email template using `{{VARIABLE}}` placeholders — single source of truth for both outputs |
| `requirements.txt` | Python dependencies for local install and GitHub Actions CI |
| `.github/workflows/newsletter.yml` | GitHub Actions weekly schedule (Monday 07:00 UTC) |
| `GeneratedReports/` | Timestamped output files written by NewsBot.py each run |
| `Archived/` | Old versions of the script — not used |

---

## Key Configuration (in NewsBot.py)

- **`LLM_PROVIDER`** (line ~18): `"openai"` or `"anthropic"` — controls which API is called.
- **`OPENAI_MODEL`** (line ~22): Currently `gpt-5.6-luna` (cheapest; enough once full-text enrichment is on). Change here to switch model, or set `NEWSBOT_MODEL=<model>` for a one-off run.
- **Full-text enrichment** (`enrich_articles`, `FULLTEXT_*`): most RSS snippets are ~160 chars, so the top thin-snippet items (max 40, round-robin across sources) have their article body fetched. This is what gives the cheap model enough detail to be specific.
- **Testing only** (a normal run always gathers fresh data and saves nothing extra): `NEWSBOT_SAVE_INPUT=1` saves the model input to `GeneratedInputs/` (git-ignored); `NEWSBOT_INPUT_FILE=<path>` replays a saved input for like-for-like model/prompt comparison.
- **Quality check** (`quality_check.py`, step 4 of a run): never changes or blocks the newsletter. Status is PASS / REVIEW (warnings) / ATTENTION (errors). "Previous edition" = newest `PaymentsNewsReport_*.html` at least 12 days old (fortnightly send; skips unsent weekly runs) in the New/Archived Actions folders or `GeneratedReports/`. `NEWSBOT_QA=0` skips it; `NEWSBOT_QA_LLM=0` skips only the extra AI call.
- **`KEY_NUMBERS` `NOTE` field**: optional short context under a stat card (e.g. "Up 0.25 percentage points"); must come from the input.
- **`ANTHROPIC_MODEL`** (line ~25): Currently `claude-sonnet-4-6`.
- **`RSS_FEEDS`** (lines ~55–85): Dictionary of source name → RSS URL. Covers BoE, FCA, ECB, PYMNTS, Payments Dive, Electronic Payments International, UK Finance, Pay.UK, EMA, EPC, FT, Sky News, etc. Each organisation counts as one source (all BoE feeds = "Bank of England") for the prompt's per-organisation story caps.
- **`articles_per_feed`**: Articles fetched per feed (default: 15, so prolific feeds reach back across the fortnight).
- **Scheme sources** (`fetch_scheme_press`): Visa is read from its own press-release RSS (`VISA_PRESS_FEED`). Mastercard and SWIFT block scripted access (403), so they are read via `SCHEME_NEWS_FEEDS` (Google News RSS limited to their own domains).
- **`MAX_ARTICLE_AGE_DAYS`**: Articles older than this (default 14, for the fortnightly send) are dropped at fetch time; the prompt reads the same constant via `{MAX_AGE_DAYS}`.
- **Tracked events** (`KnownEvents.json`, `load_events`, `update_event_store`): auto-populated. Each run saves the model's future-dated EVENTS (exact ISO date, URL must exist in the input) and feeds them into the next run, so events outlive the 14-day article window; past ones drop out. No hand-maintained list. The workflow commits the file back so it persists in CI. Replays (`NEWSBOT_INPUT_FILE`) don't update it.
- **`NEWSLETTER_PROMPT`**: Large system prompt defining newsletter structure, section rules, geographic filters, and word/length constraints.
- **`OPENAI_MAX_TOKENS`**: Token cap for OpenAI response (default: 8000).

---

## Core Logic Flow

```
python NewsBot.py
  ├── fetch_news()                    → parse RSS feeds via feedparser
  ├── fetch_scheme_press()            → scrape Visa press release HTML page
  ├── build_ai_input_document()       → format articles as structured text for AI
  ├── generate_newsletter_html_with_gpt()
  │     ├── LLM API call (OpenAI or Anthropic)
  │     ├── extract_blocks()          → parse [BLOCK:NAME]...[END] from AI output
  │     ├── parse_focus()             → extract FOCUS_TITLE + FOCUS_SUBTITLE
  │     ├── fill_template()           → replace {{VARS}} in TEMPLATE.html
  │     └── generate_outlook_email_html() → second pass for email-specific rendering
  └── Write to GeneratedReports/
        ├── PaymentsNewsReport_DD-MM-YY_HH-MM.html       (browser preview)
        └── PaymentsNewsReport_DD-MM-YY_HH-MM_email.html (Outlook email)
```

---

## TEMPLATE.html Layout

Two-column layout (60% left / 40% right) using table-based HTML for Outlook compatibility:

- **Left column**: Top Stories
- **Right column**: Events → Takeaways → Resilience → Further Reading
  - Further Reading has `flex:1` (CSS) so it stretches to match the left column height — works in browsers; Outlook falls back to natural stacking
- **Full width below columns**: Authors section (Liam Grimwood + Morgan Moloney), Footer

Hero header shows title, date, focus story, and key stat pills. AI provider label is intentionally omitted from the header.

---

## Newsletter Sections (AI-generated)

| Block | Content |
|-------|---------|
| `FOCUS` | Single headline story (title + subtitle) |
| `KEY_NUMBERS` | 3–4 stat pills (e.g. transaction volumes, fines) |
| `TOP_STORIES` | 4–5 curated articles with bullets (max one global leading-indicator item) |
| `RESILIENCE` | Operational resilience and risk: outages, third-party/cloud risk, fraud, financial crime, cyber |
| `MACRO` | "Market & macro": market moves (M&A, funding, partnerships, pricing) and macro signals with a payments link (rates, FX, fee caps) |
| `EVENTS` | Upcoming industry events table |
| `TAKEAWAYS` | Executive summary bullets |
| `QUICK_LINKS` | Short-form links to additional stories |

---

## Dependencies

```
feedparser       # RSS parsing
openai           # OpenAI API client
anthropic        # Anthropic API client
requests         # HTTP for press release scraping
beautifulsoup4   # HTML parsing for press pages
```

---

## Environment Variables

| Variable | Required for |
|----------|-------------|
| `OPENAI_API_KEY` | `LLM_PROVIDER = "openai"` |
| `ANTHROPIC_API_KEY` | `LLM_PROVIDER = "anthropic"` |

For GitHub Actions: add the relevant key as a repository secret under `liamaccenture/PaymentsDigestAI` → Settings → Secrets → Actions.

---

## Running the Bot

```bash
python NewsBot.py
```

Outputs two files in `GeneratedReports/`. Open the browser file to check layout; use the email file for sending.

---

## GitHub Actions Schedule

Workflow at `.github/workflows/newsletter.yml` runs every **Monday at 07:00 UTC** (08:00 UK / 09:00 CEST). The newsletter is sent fortnightly but the workflow still runs weekly; send every other run. Can also be triggered manually from the GitHub Actions tab. Generated HTML files are uploaded as artifacts (retained 30 days).

Email delivery (task 6) is not yet wired up — for now, download artifacts from the Actions run.

---

## Known Issues / TODOs

1. **Email sending**: `smtplib` is imported but not implemented. Next task — configure SMTP delivery to Liam and Morgan first, then wider distribution list.
2. **Mastercard/SWIFT**: Fetched via Google News RSS (their sites return 403). Items are title-only with Google redirect links; revisit if a direct feed becomes available.
3. **Outlook column alignment**: CSS flexbox aligns column bottoms in browsers; Outlook renders natural table stacking (right column may end slightly shorter than left — acceptable).
