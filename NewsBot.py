import sys
import io

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
import feedparser
from datetime import datetime, timedelta, timezone
import calendar
import re
from html import escape
import requests
from bs4 import BeautifulSoup
import os
import json
from dotenv import load_dotenv

load_dotenv()

# ========================================================================================
# ── AI PROVIDER SWITCH ──────────────────────────────────────────────────────────────────
# Set to "openai" or "anthropic"
LLM_PROVIDER = "openai"

# Model names (change here to upgrade/downgrade)
# OPENAI_MODEL    = "gpt-5.5"               # TEMP: trialling gpt-5.5 — better capability + token efficiency
# Default is luna: with full-text enrichment (see enrich_articles) it matches terra's specificity at ~1/10 the cost.
# For a one-off test of another model without editing this file: NEWSBOT_MODEL=gpt-5.6-terra python NewsBot.py
OPENAI_MODEL = os.environ.get("NEWSBOT_MODEL", "gpt-5.6-luna")
# OPENAI_MODEL = "gpt-5.6-terra"  # previous default — better depth on thin RSS snippets, ~10x the cost
# OPENAI_MODEL  = "gpt-4o-mini"           # previous model — uncomment to revert (~40x cheaper)
ANTHROPIC_MODEL = (
    "claude-sonnet-4-6"  # alt: "claude-haiku-4-5-20251001", "claude-opus-4-6"
)

# Max output tokens per provider
# gpt-5.5 has improved token efficiency so real usage may be lower than gpt-4o-mini baseline (~1,800 tokens)
OPENAI_MAX_TOKENS = 8000
ANTHROPIC_MAX_TOKENS = (
    4500  # raised to accommodate KEY_NUMBERS block and enhanced prompts
)

if LLM_PROVIDER == "openai":
    from openai import OpenAI

    _key = os.environ.get("OPENAI_API_KEY")
    if not _key:
        raise EnvironmentError("OPENAI_API_KEY not found. Add it to your .env file.")
    client = OpenAI(api_key=_key)

elif LLM_PROVIDER == "anthropic":
    import anthropic as anthropic_sdk

    _key = os.environ.get("ANTHROPIC_API_KEY")
    if not _key:
        raise EnvironmentError("ANTHROPIC_API_KEY not found. Add it to your .env file.")
    client = anthropic_sdk.Anthropic(api_key=_key)

else:
    raise ValueError(
        f"Unknown LLM_PROVIDER: '{LLM_PROVIDER}'. Use 'openai' or 'anthropic'."
    )
# ────────────────────────────────────────────────────────────────────────────────────────

# Cost per token by model (input_rate, output_rate) — update when pricing changes
PRICING = {
    "gpt-5.6-luna": (0.20 / 1_000_000, 1.20 / 1_000_000),
    "gpt-5.6-terra": (2.00 / 1_000_000, 12.00 / 1_000_000),
    "gpt-5.5": (5.00 / 1_000_000, 30.00 / 1_000_000),
    "gpt-4o-mini": (0.15 / 1_000_000, 0.60 / 1_000_000),
    "gpt-4o": (2.50 / 1_000_000, 10.00 / 1_000_000),
    "claude-sonnet-4-6": (3.00 / 1_000_000, 15.00 / 1_000_000),
    "claude-haiku-4-5-20251001": (0.80 / 1_000_000, 4.00 / 1_000_000),
    "claude-opus-4-6": (15.0 / 1_000_000, 75.00 / 1_000_000),
}

# Tracked events: auto-populated, not hand-maintained. Each run saves the future-dated events the
# model finds (with an exact ISO date) to KnownEvents.json; the next run feeds them back in so they
# survive the article age window, and they drop out once the date has passed. In CI the workflow
# commits the file back to the repo so the list persists between runs.
EVENTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "KnownEvents.json")


def _norm_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()


def load_events() -> list:
    """Stored events whose date has not passed, soonest first. Missing/corrupt file = empty list."""
    try:
        with open(EVENTS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return []
    today = datetime.now().strftime("%Y-%m-%d")
    events = [e for e in raw if isinstance(e, dict) and e.get("iso", "") >= today and e.get("event")]
    return sorted(events, key=lambda e: e["iso"])


def update_event_store(events_block: str, document: str) -> int:
    """Merge the model's EVENTS block into KnownEvents.json. Returns the number of new events.

    Guards against invented events: needs a valid future ISO date and a URL that appears in the input."""
    today = datetime.now().strftime("%Y-%m-%d")
    stored = load_events()
    added = 0
    for card in _parse_cards(events_block):
        iso, name, url = card.get("ISO", ""), card.get("EVENT", ""), card.get("URL", "")
        try:
            datetime.strptime(iso, "%Y-%m-%d")
        except ValueError:
            continue
        if iso < today or not name or not url or url not in document:
            continue
        key = _norm_name(name)
        if any(e["iso"] == iso and (_norm_name(e["event"]) in key or key in _norm_name(e["event"])) for e in stored):
            continue
        stored.append(
            {
                "date": card.get("DATE", iso),
                "iso": iso,
                "event": name,
                "type": card.get("TYPE", "reg"),
                "url": url,
                "relevance": card.get("REL", "Medium"),
                "first_seen": today,
            }
        )
        added += 1
    stored.sort(key=lambda e: e["iso"])
    with open(EVENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(stored, f, indent=2, ensure_ascii=False)
        f.write("\n")
    return added


RSS_FEEDS = {
    # ===== CENTRAL BANKS & REGULATORS =====
    "Bank of England - News": "https://www.bankofengland.co.uk/rss/news",
    "Bank of England - Publications": "https://www.bankofengland.co.uk/rss/publications",
    "Bank of England - Prudential Regulation": "https://www.bankofengland.co.uk/rss/prudential-regulation-publications",
    "FCA - News": "https://www.fca.org.uk/news/rss.xml",
    "HM Treasury": "https://www.gov.uk/government/organisations/hm-treasury.atom",
    "ECB - Press Releases": "https://www.ecb.europa.eu/rss/press.html",
    "European Banking Authority": "https://www.eba.europa.eu/rss.xml",
    "Financial Stability Board": "https://www.fsb.org/feed/",
    # ===== PAYMENTS INDUSTRY PUBLICATIONS =====
    "PaymentsSource": "https://www.americanbanker.com/feed?rss=true",
    "PYMNTS": "https://www.pymnts.com/feed/",
    "Finextra - Payments": "https://www.finextra.com/rss/channel.aspx?channel=payments",
    "The Payments Association": "https://www.thepaymentsassociation.org/feed/",
    "Business Wire - Payments": "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJaF1hQWA==",
    "Payments Dive": "https://www.paymentsdive.com/feeds/news/",
    "Electronic Payments International": "https://www.electronicpaymentsinternational.com/feed/",
    # ===== UK FINANCIAL SERVICES & PAYMENT BODIES =====
    "UK Finance": "https://www.ukfinance.org.uk/rss.xml",
    "Pay.UK": "https://www.wearepay.uk/feed/",
    "Electronic Money Association": "https://e-ma.org/feed/",
    "European Payments Council": "https://www.europeanpaymentscouncil.eu/rss.xml",
    # ===== INFRASTRUCTURE & NETWORKS =====
    "EBA Clearing": "https://www.ebaclearing.eu/feed/",
    # ===== GENERAL FINANCIAL NEWS =====
    "Financial Times - Payments": "https://www.ft.com/payments?format=rss",
    "Sky News - Business": "https://feeds.skynews.com/feeds/rss/business.xml",
}

# Inactive feeds (kept for reference):
# 'SWIFT':          'https://www.swift.com/news-events/rss'  — unstable, do not use
# 'Fintech Weekly': 'https://www.fintechweekly.com/feed/'    — low signal

# Fortnightly cadence: prolific feeds publish ~12-16 items/week, so 7 only reached back ~3 days.
articles_per_feed = 15

# Only articles published within this many days are kept (undated items are kept).
MAX_ARTICLE_AGE_DAYS = 14  # newsletter is sent fortnightly

# Mastercard and SWIFT block scripted access to their own newsrooms (HTTP 403, including with a
# browser User-Agent), so their announcements are read through Google News RSS, restricted to each
# scheme's own domain. Links are Google News redirects that open the original article.
SCHEME_NEWS_FEEDS = {
    "Mastercard": f"https://news.google.com/rss/search?q=site:mastercard.com+when:{MAX_ARTICLE_AGE_DAYS}d&hl=en-GB&gl=GB&ceid=GB:en",
    "SWIFT": f"https://news.google.com/rss/search?q=site:swift.com+when:{MAX_ARTICLE_AGE_DAYS}d&hl=en-GB&gl=GB&ceid=GB:en",
}
SCHEME_NEWS_MAX_ITEMS = 12
VISA_PRESS_FEED = "https://investor.visa.com/rss/pressrelease.aspx"
# Job adverts and login pages that site-restricted searches pick up.
SCHEME_NEWS_JUNK = re.compile(
    r"^\s*(-|(director|senior|manager|vice president|head of|principal|associate|analyst|engineer|specialist|login|careers?|jobs?|case studies)\b)",
    re.IGNORECASE,
)

# Tells the model how much weight each source deserves (see SOURCE QUALITY in the prompt).
SOURCE_TYPES = {
    "Regulator": ["Bank of England - News", "Bank of England - Publications", "Bank of England - Prudential Regulation",
                  "FCA - News", "HM Treasury", "ECB - Press Releases", "European Banking Authority", "Financial Stability Board"],
    "Industry body": ["UK Finance", "The Payments Association", "Pay.UK", "Electronic Money Association",
                      "European Payments Council"],
    "Scheme / infrastructure (company-issued, promotional)": ["Visa", "Mastercard", "SWIFT", "EBA Clearing"],
    "Wire (company-issued press release)": ["Business Wire - Payments"],
    "Trade press": ["PaymentsSource", "PYMNTS", "Finextra - Payments", "Payments Dive", "Electronic Payments International"],
    "Mainstream press": ["Financial Times - Payments", "Sky News - Business"],
}
SOURCE_TYPE_BY_NAME = {name: kind for kind, names in SOURCE_TYPES.items() for name in names}

# ── FULL-TEXT ENRICHMENT ────────────────────────────────────────────────────────────────
# Most RSS feeds give only a headline and one sentence (median ~160 chars), so a cheap model has to
# guess scale and detail. For the most relevant thin items we fetch the article body instead.
FULLTEXT_ENABLED = True
FULLTEXT_MAX_ARTICLES = 40   # cap on pages fetched per run (bounds both time and input tokens)
FULLTEXT_MAX_PER_SOURCE = 4  # so one prolific feed can't use the whole budget
FULLTEXT_THIN_BELOW = 600    # only enrich items whose feed summary is shorter than this (chars)
FULLTEXT_MAX_CHARS = 2500    # body text kept per article (~600 tokens)
FULLTEXT_KEYWORDS = re.compile(
    r"payment|rtgs|fps|bacs|chaps|iso 20022|sepa|psd3|open banking|vrp|fraud|scam|resilien|dora|"
    r"stablecoin|tokeni|wholesale|infrastructure|settlement|clearing|swift|visa|mastercard|"
    r"digital euro|quantum|cyber|outage|safeguarding|consult|bank rate|monetary policy|interest rate|"
    r"inflation|\bmpc\b|fee cap|interchange|fine[ds]?\b|penalt",
    re.IGNORECASE,
)

# ========================================================================================


def is_too_old(entry) -> bool:
    """True if the feed entry has a date older than MAX_ARTICLE_AGE_DAYS. Undated entries are kept."""
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return False
    published = datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    return datetime.now(timezone.utc) - published > timedelta(days=MAX_ARTICLE_AGE_DAYS)


def fetch_news():
    """
    Fetch news articles from all RSS feeds
    """

    print("\n" + "=" * 70)
    print("STEP 1: FETCHING NEWS FROM RSS FEEDS")
    print("=" * 70)

    allArticles = []

    for source_name, feed_url in RSS_FEEDS.items():
        try:
            print(f"\nFetching from {source_name}...")
            print(f"   URL: {feed_url}")

            # Use feedparser directly so sites that check the User-Agent (e.g. UK Finance)
            # receive feedparser's own UA rather than a bare requests UA.
            # Fall back to a requests pre-fetch only for SSL cert failures, where
            # feedparser's built-in urllib doesn't expose ssl_verify.
            feed = feedparser.parse(feed_url)
            if (
                feed.bozo
                and isinstance(getattr(feed, "bozo_exception", None), Exception)
                and "SSL" in str(feed.bozo_exception)
            ):
                print(f"   ⚠️  SSL cert error — retrying without verification")
                raw = requests.get(
                    feed_url,
                    timeout=20,
                    headers={"User-Agent": "Mozilla/5.0"},
                    verify=False,
                )
                feed = feedparser.parse(raw.content)

            # Check if feed loaded successfully
            if feed.bozo and not feed.entries:
                print(
                    f"   ⚠️  Warning: Feed may have issues ({getattr(feed, 'bozo_exception', '')})"
                )

            # Extract articles
            article_count = 0
            too_old = 0
            for entry in feed.entries:
                if article_count >= articles_per_feed:
                    break
                if is_too_old(entry):
                    too_old += 1
                    continue
                article = {
                    "source": source_name,
                    "title": entry.get("title", "No title"),
                    "link": entry.get("link", ""),
                    "published": entry.get("published", "No date"),
                    "summary": entry.get(
                        "summary", entry.get("description", "No summary")
                    ),
                }
                allArticles.append(article)
                article_count += 1

            old_note = f" (skipped {too_old} older than {MAX_ARTICLE_AGE_DAYS} days)" if too_old else ""
            print(f"   ✓ Got {article_count} articles{old_note}")

        except Exception as e:
            print(f"   ✗ Error: {e}")
            continue

    print(f"\n{'='*70}")
    print(f"✓ TOTAL ARTICLES COLLECTED: {len(allArticles)}")
    print(f"{'='*70}")

    return allArticles


def fetch_full_text(url: str, max_chars: int = FULLTEXT_MAX_CHARS) -> str:
    """Best-effort article body text. Returns '' on any failure (paywall, 403, non-HTML...)."""
    try:
        r = requests.get(
            url,
            timeout=12,
            headers={"User-Agent": "Mozilla/5.0 (compatible; PaymentsNewsBot/1.0)"},
        )
        r.raise_for_status()
        if "html" not in r.headers.get("Content-Type", "html"):
            return ""
        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form", "noscript"]):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paras = [p.get_text(" ", strip=True) for p in root.find_all(["p", "li"])]
        text = " ".join(p for p in paras if len(p) > 40)  # drop menu/cookie crumbs
        return re.sub(r"\s+", " ", text)[:max_chars]
    except Exception:
        return ""


def organisation(article: dict) -> str:
    """Publishing organisation, so 'Bank of England - News/Publications/Prudential' count as one."""
    return (article.get("source") or "").split(" - ")[0].strip()


_TITLE_STOP = set(
    "the a an and or of to in on for with from by at as is are be its it this that new says say "
    "will after over into about their more than has have not but out up how why what who".split()
)


def add_coverage_counts(articles: list) -> None:
    """Hint for 'is this already well known?': how many OTHER organisations ran a similar headline.

    Crude token overlap, so it undercounts when headlines are worded differently; the prompt treats it
    as a hint only. 0 means only one organisation in the input covers the story."""
    def tokens(a):
        words = re.findall(r"[a-z0-9]{4,}", (a.get("title") or "").lower())
        return {w for w in words if w not in _TITLE_STOP}

    toks = [tokens(a) for a in articles]
    for i, a in enumerate(articles):
        orgs = set()
        for j, b in enumerate(articles):
            if i != j and organisation(b) != organisation(a) and len(toks[i] & toks[j]) >= 3:
                orgs.add(organisation(b))
        a["also_reported_by"] = len(orgs)


def enrich_articles(articles: list) -> list:
    """Replace thin feed summaries with article body text for the most relevant items."""
    if not FULLTEXT_ENABLED:
        return articles

    def clean_len(a):
        return len(re.sub(r"<[^>]+?>", "", a.get("summary", "")).strip())

    def score(a):
        # Topic relevance only. Deliberately NOT weighted by source type: giving regulators the
        # richest text made the model favour them (BoE filled ~40% of story slots).
        return min(len(FULLTEXT_KEYWORDS.findall(a.get("title", ""))), 3)

    candidates = [
        a for a in articles
        if a.get("link", "").startswith("http")
        and "news.google.com" not in a["link"]  # redirect pages have no article body
        and clean_len(a) < FULLTEXT_THIN_BELOW
    ]
    candidates.sort(key=score, reverse=True)
    # Spread the budget round-robin by ORGANISATION (all Bank of England feeds count as one): every
    # organisation's best item first, then each one's second best, and so on.
    per_source: dict = {}
    ranked = []
    for a in candidates:
        rank = per_source.get(organisation(a), 0)
        per_source[organisation(a)] = rank + 1
        if rank < FULLTEXT_MAX_PER_SOURCE:
            ranked.append((rank, -score(a), a))
    ranked.sort(key=lambda t: (t[0], t[1]))
    candidates = [a for _, _, a in ranked[:FULLTEXT_MAX_ARTICLES]]
    if not candidates:
        return articles

    print(f"\nFetching full text for {len(candidates)} thin-snippet articles...")
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=8) as pool:
        texts = list(pool.map(lambda a: fetch_full_text(a["link"]), candidates))

    enriched = 0
    for a, text in zip(candidates, texts):
        if len(text) > clean_len(a) + 200:  # only if it genuinely adds information
            a["summary"] = text
            enriched += 1
    print(f"✓ Enriched {enriched}/{len(candidates)} articles with full text")
    return articles


def fetch_press_page(url, source_name, max_items=5):
    headers = {"User-Agent": "PaymentsNewsBot/1.0"}
    r = requests.get(url, headers=headers, timeout=25)
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")

    items = []

    # Very defensive parsing: headings + nearest text
    for h in soup.find_all(["h2", "h3"])[:max_items]:
        title = h.get_text(strip=True)
        if not title or len(title) < 8:
            continue

        link = None
        if h.find("a"):
            link = h.find("a").get("href")
            if link and link.startswith("/"):
                link = url.split("/")[0] + "//" + url.split("/")[2] + link

        summary = ""
        p = h.find_next("p")
        if p:
            summary = p.get_text(strip=True)

        items.append(
            {
                "source": source_name,
                "title": title,
                "link": link or url,
                "published": "Press release",
                "summary": summary,
                "region": "Global (UK/EMEA relevant)",
                "scheme": source_name,
            }
        )

    return items


def fetch_scheme_news_feed(source_name, feed_url, max_items=SCHEME_NEWS_MAX_ITEMS, google_news=True):
    """Scheme announcements from an RSS feed (Google News search limited to the scheme's own site,
    or a scheme's own feed when google_news=False)."""
    feed = feedparser.parse(feed_url)
    items = []
    for entry in feed.entries:
        if len(items) >= max_items:
            break
        title = entry.get("title", "").strip()
        if google_news:
            title = re.sub(r"\s+-\s+[^-]+$", "", title).strip()  # drop trailing " - Publisher"
        if SCHEME_NEWS_JUNK.match(title) or len(title) < 8 or is_too_old(entry):
            continue
        items.append(
            {
                "source": source_name,
                "title": title,
                "link": entry.get("link", ""),
                "published": entry.get("published", "No date"),
                "summary": re.sub(r"<[^>]+?>", "", entry.get("summary", "")).strip(),
                "region": "Global (UK/EMEA relevant)",
                "scheme": source_name,
            }
        )
    return items


def fetch_scheme_press():
    all_items = []

    # Visa publishes its own press-release RSS (the old HTML scrape only returned page headings
    # such as "Press releases" / "Media kits").
    try:
        items = fetch_scheme_news_feed("Visa", VISA_PRESS_FEED, max_items=SCHEME_NEWS_MAX_ITEMS, google_news=False)
        all_items += items
        print(f"✓ Fetched {len(items)} Visa press releases")
    except Exception as e:
        print(f"⚠️  Skipped Visa press releases: {e}")

    for name, feed_url in SCHEME_NEWS_FEEDS.items():
        try:
            items = fetch_scheme_news_feed(name, feed_url)
            all_items += items
            print(f"✓ Fetched {len(items)} {name} announcements (via news feed)")
        except Exception as e:
            print(f"⚠️  Skipped {name} announcements: {e}")

    return all_items


# ========================================================================================


def build_ai_input_document(articles):
    """Turn RSS articles into a compact, model-friendly document."""
    lines = []

    # Tracked events carried over from earlier runs (KnownEvents.json), so they survive the article age window.
    known_block = "[TRACKED_EVENTS — carried over from earlier runs; include future-dated ones in the EVENTS table]\n"
    for ev in load_events():
        known_block += f"Date: {ev['date']} | ISO: {ev['iso']} | Event: {ev['event']} | Type: {ev['type']} | URL: {ev['url']} | Relevance: {ev['relevance']}\n"
    lines.append(known_block)

    add_coverage_counts(articles)
    for i, article in enumerate(articles, 1):
        # Clean summary (RSS summaries can be HTML)
        summary = re.sub(r"<[^>]+?>", "", article.get("summary", "")).strip()
        # Keep it bounded
        summary = summary[:3000]

        lines.append(
            f"[{i}]\n"
            f"Region: {article.get('region', 'Global')}\n"
            f"Scheme: {article.get('scheme', 'None')}\n"
            f"Source: {article.get('source')}\n"
            f"Source type: {SOURCE_TYPE_BY_NAME.get(article.get('source'), 'Other')}\n"
            f"Title: {article.get('title')}\n"
            f"Published: {article.get('published')}\n"
            f"Also reported by: {article.get('also_reported_by', 0)} other organisation(s)\n"
            f"Link: {article.get('link')}\n"
            f"Summary: {summary}\n"
        )

    return "\n".join(lines)


# ========================================================================================


def extract_blocks(text: str) -> dict:
    blocks = {}
    pattern = re.compile(
        r"\[(?:BLOCK|BODY):(?P<name>[A-Z_]+)\]\s*(?P<body>.*?)\s*\[END\]", re.DOTALL
    )
    for m in pattern.finditer(text):
        blocks[m.group("name")] = m.group("body").strip()
    return blocks


# ── EMAIL RENDERING HELPERS ─────────────────────────────────────────────────────────────
# Outlook desktop renders HTML with Word: it ignores border-radius, div padding and margins.
# So each "box" is a VML rounded rectangle for Outlook (inside <!--[if mso]>) and a normal
# CSS div for every other client (Gmail, Outlook web/mobile, Apple Mail).
# `width` is the box's outer width in px (needed by VML); `arc` is VML corner roundness in %
# of the box's shorter side, so use small values for tall boxes and larger for small tiles.
EMAIL_FONT = "font-family:Arial,Helvetica,sans-serif;"
EMAIL_CONTENT_W = 566  # inner width of a section box (600 - 2*16 padding - border)


def email_box_open(width, bg="#ffffff", border="#d1d5db", pad=16, arc=4, radius=14):
    # Outlook gets a plain bordered table, NOT a VML roundrect: a filled VML shape sits on top of
    # its contents in sent mail, so links inside (e.g. the "Read" buttons) can't be clicked.
    return (
        # width="100%" (not `width`): Word draws the border outside a fixed width, which overflowed the
        # parent cell by 2px and clipped the right-hand border.
        f'<!--[if mso]><table width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{bg}" '
        f'style="border:1px solid {border};" role="presentation"><tr><td style="padding:{pad}px;"><![endif]-->'
        f'<!--[if !mso]><!--><div style="background:{bg};border:1px solid {border};'
        f'border-radius:{radius}px;padding:{pad}px;"><!--<![endif]-->'
    )


def email_box_close():
    return "<!--[if mso]></td></tr></table><![endif]--><!--[if !mso]><!--></div><!--<![endif]-->"


def email_box(inner, width, **kw):
    return email_box_open(width, **kw) + inner + email_box_close()


def email_stack(items, gap=10):
    """Vertical list with spacer rows (Word ignores margins between blocks)."""
    spacer = (
        f'<tr><td height="{gap}" style="height:{gap}px;font-size:1px;line-height:1px;">&nbsp;</td></tr>'
    )
    rows = spacer.join(f"<tr><td>{i}</td></tr>" for i in items)
    return f'<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">{rows}</table>'


def email_button(url, text="Read &#8594;"):
    # Original table layout (known to render correctly in Outlook); only change is target="_blank".
    return (
        '<table cellpadding="0" cellspacing="0" border="0" role="presentation"><tr>'
        '<td bgcolor="#2563eb" style="background:#2563eb;border-radius:10px;padding:8px 16px;">'
        f'<a href="{url}" target="_blank" style="color:#ffffff;{EMAIL_FONT}font-size:13px;font-weight:700;text-decoration:none;">{text}</a>'
        "</td></tr></table>"
    )


def parse_stories(block_text: str, email: bool = False) -> str:
    FONT = "font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial,sans-serif;"
    TAG_INLINE = {
        "tag-risk": "background:#fef2f2;color:#b91c1c;border:1px solid #fecaca;",
        "tag-regulatory": "background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;",
        "tag-tech": "background:#f0fdf4;color:#15803d;border:1px solid #bbf7d0;",
        "tag-infra": "background:#fff7ed;color:#c2410c;border:1px solid #fed7aa;",
        "tag-macro": "background:#faf5ff;color:#7e22ce;border:1px solid #e9d5ff;",
        "tag-market": "background:#ecfeff;color:#0e7490;border:1px solid #a5f3fc;",
        "tag-scheme": "background:#ecfdf5;color:#065f46;border:1px solid #a7f3d0;",
    }

    html_parts = []
    for chunk in block_text.strip().split("---"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = {}
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line and ":" in line:
                for part in line.split("|"):
                    part = part.strip()
                    if ":" in part:
                        k, _, v = part.partition(":")
                        fields[k.strip()] = v.strip()
            elif ":" in line:
                key, _, val = line.partition(":")
                fields[key.strip()] = val.strip()

        src_tag = fields.get("SRC", "")
        tag_raw = fields.get("TAG", "")
        label = fields.get("LABEL", "")
        head = fields.get("HEAD", "")
        why = fields.get("WHY", "")
        take = fields.get("TAKE", "")
        consult = fields.get("CONSULT", "")
        url = fields.get("URL", "#")
        scheme = fields.get("SCHEME", "")
        geo = fields.get("GEO", "")

        tag_style = TAG_INLINE.get(
            tag_raw, "background:#f3f4f6;color:#374151;border:1px solid #e5e7eb;"
        )

        if email:
            lis = "".join(
                f'<li style="margin:0 0 5px;font-size:13px;line-height:1.45;color:#374151;{EMAIL_FONT}">'
                f"<b>{k}:</b> {escape(v)}</li>"
                for k, v in (
                    ("Why it matters", why),
                    ("Key takeaway", take),
                    ("Opportunity", consult),
                    ("Scheme impact", scheme),
                    ("UK/EMEA relevance", geo),
                )
                if v
            )
            inner = (
                f'<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">'
                f'<tr valign="middle"><td style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#4b5563;{EMAIL_FONT}">{escape(src_tag)}</td>'
                f'<td align="right"><span style="font-size:11px;font-weight:700;padding:3px 9px;border-radius:999px;{tag_style}{EMAIL_FONT}">&nbsp;{escape(label)}&nbsp;</span></td></tr>'
                f'<tr><td colspan="2" style="padding-top:8px;font-size:15px;font-weight:700;line-height:1.3;color:#111827;{EMAIL_FONT}">{escape(head)}</td></tr>'
                f'<tr><td colspan="2" style="padding-top:8px;"><ul style="margin:0;padding-left:18px;">{lis}</ul></td></tr>'
                f'<tr><td colspan="2" style="padding-top:10px;">{email_button(escape(url))}</td></tr>'
                f"</table>"
            )
            html_parts.append(email_box(inner, EMAIL_CONTENT_W, border="#e5e7eb", pad=14, arc=6))
            continue

        extra_bullets = ""
        if scheme:
            extra_bullets += (
                f'<li style="margin:4px 0;font-size:13px;line-height:1.45;{FONT}">'
                f"<b>Scheme impact:</b> {escape(scheme)}</li>\n"
            )
        if geo:
            extra_bullets += (
                f'<li style="margin:4px 0;font-size:13px;line-height:1.45;{FONT}">'
                f"<b>UK/EMEA relevance:</b> {escape(geo)}</li>\n"
            )

        consult_li = (
            f'    <li style="margin:4px 0;font-size:13px;line-height:1.45;{FONT}"><b>Opportunity:</b> {escape(consult)}</li>\n'
            if consult
            else ""
        )

        html_parts.append(
            # Outer card — table replaces div.story so Outlook renders the border
            f'<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation" class="story"'
            f' style="border:1px solid #d1d5db;border-radius:14px;margin-bottom:12px;background:#ffffff;">\n'
            f'<tr><td style="padding:14px;{FONT}">\n'
            # Kicker row — table replaces div.kicker (flex not supported in Outlook)
            f'  <table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">\n'
            f'  <tr valign="middle">\n'
            f'    <td style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#4b5563;{FONT}">{escape(src_tag)}</td>\n'
            f'    <td align="right">'
            f'<span class="tag {escape(tag_raw)}" style="font-size:11px;font-weight:600;border-radius:999px;padding:4px 9px;{tag_style}{FONT}">'
            f"{escape(label)}</span></td>\n"
            f"  </tr>\n"
            f"  </table>\n"
            # Headline
            f'  <h3 style="margin:8px 0 6px;font-size:14px;color:#111827;{FONT}">{escape(head)}</h3>\n'
            # Bullets
            f'  <ul style="margin:10px 0 0;padding-left:18px;color:#374151;">\n'
            f'    <li style="margin:4px 0;font-size:13px;line-height:1.45;{FONT}"><b>Why it matters:</b> {escape(why)}</li>\n'
            f'    <li style="margin:4px 0;font-size:13px;line-height:1.45;{FONT}"><b>Key takeaway:</b> {escape(take)}</li>\n'
            f"{consult_li}"
            f"{extra_bullets}"
            f"  </ul>\n"
            # Filled blue button — renders as a proper CTA in Outlook
            f'  <a href="{url}" class="btn" style="display:inline-block;margin-top:10px;padding:8px 14px;border-radius:10px;'
            f'background:#2563eb;font-size:12px;color:#ffffff;font-weight:600;text-decoration:none;{FONT}"'
            f' aria-label="Read more: {escape(head)}">Read &#8594;</a>\n'
            f"</td></tr>\n"
            f"</table>"
        )
    return email_stack(html_parts, 12) if email else "\n".join(html_parts)


def parse_key_numbers(block_text: str, email: bool = False) -> str:
    """Convert compact key-numbers format to an Outlook-compatible 4-cell table."""
    NUM_COLORS = {
        "kn-warn": "#c2410c",
        "kn-good": "#15803d",
        "kn-brand": "#2563eb",
    }
    cards = []
    for chunk in block_text.strip().split("---"):
        chunk = chunk.strip()
        if not chunk:
            continue
        fields = {}
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line and ":" in line:
                for part in line.split("|"):
                    part = part.strip()
                    if ":" in part:
                        k, _, v = part.partition(":")
                        fields[k.strip()] = v.strip()
            elif ":" in line:
                key, _, val = line.partition(":")
                fields[key.strip()] = val.strip()

        val = escape(fields.get("VAL", "—"))
        label = escape(fields.get("LABEL", ""))
        src = escape(fields.get("SRC", ""))
        cls = fields.get("CLASS", "kn-brand")
        url = fields.get("URL", "#")
        note = escape(fields.get("NOTE", ""))
        num_color = NUM_COLORS.get(cls, "#2563eb")
        cards.append((val, label, src, num_color, url, note))

    while len(cards) < 3:
        cards.append(("—", "No data", "", "#2563eb", "#", ""))
    cards = cards[:4]

    if email:
        # 2x2 grid of rounded boxes; cells carry class="stack" so phones get one column.
        def cell(c, pad, span=1):
            val, label, src, num_color, url, note = c
            note_html = (
                f'<p style="margin:2px 0 0;font-size:12px;color:#4b5563;{EMAIL_FONT}">{note}</p>'
                if note
                else ""
            )
            inner = (
                f'<p style="margin:0;font-size:26px;font-weight:700;line-height:1.1;{EMAIL_FONT}">'
                f'<a href="{url}" style="color:{num_color};text-decoration:none;">{val}</a></p>'
                f'<p style="margin:4px 0 0;font-size:13px;color:#374151;{EMAIL_FONT}">{label}</p>'
                f"{note_html}"
                f'<p style="margin:4px 0 0;font-size:11px;color:#6b7280;font-style:italic;{EMAIL_FONT}">{src}</p>'
            )
            return (
                f'<td class="stack" width="{"100%" if span == 2 else "50%"}" colspan="{span}" valign="top" style="padding:{pad};">'
                f'{email_box(inner, EMAIL_CONTENT_W if span == 2 else 292, border="#e5e7eb", pad=14, arc=10)}</td>'
            )

        if len(cards) == 3:  # third card spans the full width
            last_row = f"<tr>{cell(cards[2], '0', span=2)}</tr>"
        else:
            last_row = f"<tr>{cell(cards[2], '0 4px 0 0')}{cell(cards[3], '0 0 0 4px')}</tr>"
        return (
            '<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">'
            f"<tr>{cell(cards[0], '0 4px 8px 0')}{cell(cards[1], '0 0 8px 4px')}</tr>"
            f"{last_row}"
            "</table>"
        )

    tds = []
    for i, (val, label, src, num_color, url, note) in enumerate(cards):
        right_pad = "padding-right:12px;" if i < len(cards) - 1 else ""
        note_html = (
            f'<div style="font-size:11px;color:#4b5563;line-height:1.3;margin-top:2px;">{note}</div>'
            if note
            else ""
        )
        tds.append(
            f'<td width="{100 // len(cards)}%" valign="top" height="1" style="{right_pad}">'
            f'<a href="{url}" target="_blank" rel="noopener noreferrer" style="display:block;height:100%;background:#ffffff;border:1px solid #e5e7eb;border-radius:14px;padding:14px 16px;text-decoration:none;color:inherit;box-sizing:border-box;">'
            f'<div style="font-size:24px;font-weight:800;color:{num_color};line-height:1;margin-bottom:3px;">{val}</div>'
            f'<div style="font-size:12px;color:#6b7280;line-height:1.3;">{label}</div>'
            f"{note_html}"
            f'<div style="font-size:10px;color:#6b7280;margin-top:5px;font-style:italic;">{src}</div>'
            f"</a>"
            f"</td>"
        )

    return (
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation"><tr>'
        + "".join(tds)
        + "</tr></table>"
    )


def _parse_cards(block_text: str) -> list[dict]:
    """Parse '---'-separated compact blocks of KEY:value|KEY:value lines."""
    cards = []
    for chunk in block_text.strip().split("---"):
        fields = {}
        for line in chunk.strip().splitlines():
            for part in line.split("|"):
                k, sep, v = part.partition(":")
                if sep and k.strip().isupper():
                    fields[k.strip()] = v.strip()
        if fields:
            cards.append(fields)
    return cards


# type -> (border, background, label colour)
TAKEAWAY_STYLES = {
    "default": ("#2563eb", "#f8faff", "#2563eb"),
    "risk": ("#b91c1c", "#fef9f9", "#b91c1c"),
    "tech": ("#15803d", "#f6fef8", "#15803d"),
    "macro": ("#7e22ce", "#fdf8ff", "#7e22ce"),
    "market": ("#0e7490", "#f3fcfd", "#0e7490"),
    "scheme": ("#065f46", "#f0fdfb", "#065f46"),
}


def parse_takeaways(block_text: str, email: bool = False) -> str:
    cards = _parse_cards(block_text)[:4]
    if not cards:
        return ""

    def card(c, pad="0"):
        border, bg, lab = TAKEAWAY_STYLES.get(c.get("TYPE", ""), TAKEAWAY_STYLES["default"])
        size = "14px" if email else "12px"
        return (
            f'<td class="stack" width="{"100%" if email else "50%"}" valign="top" style="padding:{pad};">'
            f'<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation"><tr>'
            f'<td><div style="border-left:4px solid {border};border-radius:0 12px 12px 0;background:{bg};padding:10px 12px;font-family:Arial,Helvetica,sans-serif;">'
            f'<div style="font-size:12px;font-weight:700;color:{lab};text-transform:uppercase;letter-spacing:.06em;margin-bottom:3px;">{escape(c.get("LABEL", ""))}</div>'
            f'<div style="font-size:{size};color:#111827;line-height:1.45;">{escape(c.get("TEXT", ""))}</div>'
            f"</div>"
            f"</td></tr></table></td>"
        )

    if email:  # single column: one rounded box per takeaway, outlined in its accent colour
        items = []
        for c in cards:
            border, bg, lab = TAKEAWAY_STYLES.get(c.get("TYPE", ""), TAKEAWAY_STYLES["default"])
            inner = (
                f'<p style="margin:0;font-size:12px;font-weight:700;color:{lab};text-transform:uppercase;letter-spacing:.06em;{EMAIL_FONT}">{escape(c.get("LABEL", ""))}</p>'
                f'<p style="margin:3px 0 0;font-size:14px;color:#111827;line-height:1.45;{EMAIL_FONT}">{escape(c.get("TEXT", ""))}</p>'
            )
            items.append(email_box(inner, EMAIL_CONTENT_W, bg=bg, border=border, pad=12, arc=12))
        return email_stack(items, 8)
    else:  # two-column grid
        rows = ""
        for i in range(0, len(cards), 2):
            pair = cards[i : i + 2]
            tds = card(pair[0], f"{'10px' if i else '0'} 5px 0 0")
            if len(pair) > 1:
                tds += card(pair[1], f"{'10px' if i else '0'} 0 0 5px")
            rows += f'<tr valign="top">{tds}</tr>'
    return f'<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">{rows}</table>'


EVENT_BADGES = {
    "reg": ("Regulatory", "#1d4ed8", "#eff6ff", "#bfdbfe"),
    "comp": ("Compliance", "#b91c1c", "#fef2f2", "#fecaca"),
    "infra": ("Infrastructure", "#c2410c", "#fff7ed", "#fed7aa"),
    "scheme": ("Scheme", "#065f46", "#ecfdf5", "#a7f3d0"),
}


def parse_events(block_text: str, email: bool = False) -> str:
    events = _parse_cards(block_text)
    if not events:
        return '<div class="muted" style="font-size:14px;color:#4b5563;">No upcoming events detected.</div>'

    def parts(e):
        name, colour, bg, border = EVENT_BADGES.get(e.get("TYPE", ""), ("Event", "#374151", "#f3f4f6", "#e5e7eb"))
        title = escape(e.get("EVENT", ""))
        if e.get("URL"):
            title = f'<a href="{escape(e["URL"])}" style="color:#2563eb;text-decoration:underline;">{title}</a>'
        badge = (
            f'<span class="ev-badge ev-{escape(e.get("TYPE", ""))}" style="font-size:12px;font-weight:600;color:{colour};'
            f'background:{bg};border:1px solid {border};border-radius:999px;padding:2px 7px;">{name}</span>'
        )
        return escape(e.get("DATE", "")), title, badge, escape(e.get("REL", ""))

    if email:  # one rounded box per event: date tile | title + type badge + relevance
        items = []
        for e in events:
            _, title, badge, _ = parts(e)
            _, colour, bg, border = EVENT_BADGES.get(e.get("TYPE", ""), ("", "#374151", "#f3f4f6", "#e5e7eb"))
            words = e.get("DATE", "").split()
            if len(words) >= 2 and words[0].isdigit():  # "22 Oct" / "1 Jan 2027"
                top, bottom, top_size = words[0], " ".join(words[1:]).upper(), "22px"
            else:  # "Nov 2026" - no day number
                top, bottom, top_size = " ".join(words[:1]).upper(), " ".join(words[1:]).upper(), "16px"
            rel = e.get("REL", "")
            rel_colour, rel_bg = {"High": ("#b91c1c", "#fef2f2"), "Medium": ("#b45309", "#fffbeb")}.get(
                rel, ("#4b5563", "#f3f4f6")
            )
            tile = (
                '<table width="60" cellpadding="0" cellspacing="0" border="0" role="presentation"><tr>'
                f'<td align="center" bgcolor="{bg}" style="background:{bg};border:1px solid {border};border-radius:12px;padding:8px 2px;">'
                f'<p style="margin:0;font-size:{top_size};font-weight:700;line-height:1.1;color:{colour};{EMAIL_FONT}">{escape(top)}</p>'
                f'<p style="margin:2px 0 0;font-size:10px;font-weight:700;letter-spacing:.06em;color:{colour};{EMAIL_FONT}">{escape(bottom)}</p>'
                "</td></tr></table>"
            )
            inner = (
                '<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation"><tr valign="middle">'
                f'<td width="76" style="width:76px;">{tile}</td>'
                f'<td style="{EMAIL_FONT}">'
                f'<p style="margin:0;font-size:14px;font-weight:700;line-height:1.35;color:#111827;{EMAIL_FONT}">{title}</p>'
                f'<p style="margin:6px 0 0;">{badge} <span style="font-size:12px;font-weight:600;color:{rel_colour};background:{rel_bg};border-radius:999px;padding:2px 8px;{EMAIL_FONT}">&nbsp;{escape(rel)} relevance&nbsp;</span></p>'
                "</td></tr></table>"
            )
            items.append(email_box(inner, EMAIL_CONTENT_W, border="#e5e7eb", pad=10, arc=10))
        return email_stack(items, 8)

    head = "".join(f'<th scope="col" align="left">{h}</th>' for h in ("Date", "Event", "Type", "Relevance"))
    body = ""
    for e in events:
        date, title, badge, rel = parts(e)
        body += f"<tr><td>{date}</td><td>{title}</td><td>{badge}</td><td>{rel}</td></tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def render_quick_links(links_html: str, email: bool = False) -> str:
    if not email:
        return links_html
    links = re.findall(r'<a\s+[^>]*href="([^"]+)"[^>]*>(.*?)</a>', links_html, re.DOTALL)
    return "".join(
        f'<p style="margin:0 0 10px;font-size:15px;line-height:1.4;font-family:Arial,Helvetica,sans-serif;">'
        f'<a href="{url}" style="color:#2563eb;text-decoration:underline;">{title}</a></p>'
        for url, title in links
    )


def parse_focus(block: str) -> tuple[str, str]:
    # expects:
    # FOCUS_TITLE=...
    # FOCUS_SUBTITLE=...
    title = ""
    subtitle = ""
    for line in block.splitlines():
        line = line.strip()
        if line.startswith("FOCUS_TITLE="):
            title = line.split("=", 1)[1].strip()
        elif line.startswith("FOCUS_SUBTITLE="):
            subtitle = line.split("=", 1)[1].strip()
    return title, subtitle


def fill_template(template_html: str, mapping: dict) -> str:
    out = template_html
    for k, v in mapping.items():
        out = out.replace(f"{{{{{k}}}}}", v)
    return out


NEWSLETTER_PROMPT = """
    AUDIENCE: Accenture payments consultants and leaders in the UK and EMEA, who advise banks, PSPs, schemes
    and fintechs. They read this digest to spot client conversations, regulation-driven programmes and market shifts.
    Their work covers: payments and core modernisation; ISO 20022 and rails migration (FPS, Bacs, CHAPS, T2, SEPA Instant,
    New Payments Architecture); open banking, A2A and VRP; fraud, scams and financial crime; operational resilience
    (including DORA and third-party/cloud risk); regulatory change programmes; cards and scheme compliance; and AI/agentic
    payments. Favour stories that create client demand, regulatory deadlines or delivery risk. Skip generic fintech,
    crypto-price and consumer-product noise.

    Be concise and information-dense. Do not over-explain.
    Collapse duplicate stories across sources into a single narrative.
    Surface second-order implications.

    SPECIFICITY AND SCALE (CRITICAL): readers are consultants who size programmes of work. Never flatten a significant
    change into a generic label. State the nature and magnitude of the change, using the input's own wording: e.g.
    "large-scale transformation of the RTGS/payments infrastructure" and not "operational changes"; "sector-wide, multi-year
    migration" and not "updates". Prefer concrete nouns, numbers, dates, named schemes and affected participants over
    vague verbs. If the input does not support a claim about scale, do not invent one, but never understate what it does say.

    GROUNDING AND LINKS (CRITICAL): every claim in a story's WHY, TAKE and CONSULT lines must be stated in the article
    its URL points to. Do not name specific schemes, systems or participants (e.g. FPS, Bacs, CHAPS), implementation
    dates or mechanisms that the article does not itself mention, even if they are the obvious implication; keep the
    implication general ("UK retail payment rails") unless the text names them. CONSULT is the one place for inference,
    and it must stay general too. Link each story and key number to the article that actually contains its main figure or
    fact (e.g. a statistic announced in a press release links to the press release, not to a related consultation
    paper); if the supporting facts sit in two articles, use the one with the headline fact and keep the other facts out.

    RECENCY: today is {TODAY}. Use only items published in the last {MAX_AGE_DAYS} days and ignore anything older, however relevant.
    Within that window prioritise by payments relevance first, then recency.

    SOURCE QUALITY: every article has a "Source type". Treat Regulator and Industry body items as primary evidence.
    Scheme/infrastructure and Wire items are company-issued and promotional: report them as announcements
    ("Visa announces...") and never as independent validation or market fact. Prefer a regulator or independent source
    when one covers the same story. Do not present rumour or unattributed claims as fact.
    No single company (e.g. Mastercard or Visa) may supply more than two stories across the whole newsletter.

    IMPACT OVER SOURCE (CRITICAL): choose stories by their impact on UK/EMEA payments firms and their clients,
    whoever reported them. Regulator status is not a reason to include an item: a consultation, speech or
    forum minute with no change to rules, cost, delivery or risk is low impact. Trade press, industry bodies,
    schemes and mainstream press can carry the highest-impact stories (market moves, outages, enforcement, product
    launches, deals). Treat one organisation's feeds as one source (all Bank of England feeds = "Bank of England").
    No single organisation may supply more than TWO stories in TOP_STORIES and THREE across the whole newsletter
    (FOCUS, TOP_STORIES, RESILIENCE, MACRO). If more than two of its items are high impact, keep the best two and
    put the rest in QUICK_LINKS. Aim for TOP_STORIES to draw on at least three different organisations.

    AWARENESS (CRITICAL): readers follow the headline news already, so the digest earns its place by surfacing what
    they probably have NOT seen. Each article shows "Also reported by: N other organisation(s)". A high N means the
    story is widely known: include it only if it is genuinely major, give the angle readers will not have already
    (consequence, implementation detail, who is exposed) instead of recapping the headline, and use at most ONE such
    item in TOP_STORIES. Favour high-impact items with a low N: primary-source detail, under-reported rule or pricing
    changes, early signals, enforcement and incident reports, niche but material items for UK/EMEA payments.
    N is only a hint (it undercounts); use judgement.

    PRIORITY TOPICS (high priority even when the source is not the owner of the topic):
    - Card schemes and SWIFT (Visa, Mastercard, SWIFT): rules, pricing, access, messaging standards.
    - UK rails and policy: Pay.UK (FPS, Bacs, CHAPS, New Payments Architecture), PSR/FCA payments policy and APP fraud
      reimbursement, open banking and VRP, FCA safeguarding, Bank of England RTGS.
    - EU/EEA: PSD3 and the Payment Services Regulation, Instant Payments Regulation and Verification of Payee,
      SEPA Instant, EPI/Wero, digital euro, T2, DORA, EBA and ECB payments work.
    - Cross-cutting: ISO 20022 migration, stablecoins and tokenised deposits, agentic/AI payments, fraud and scams.

    GEOGRAPHIC RULE (CRITICAL): primary audience is UK and EMEA payments professionals.
    Prioritise UK first, then EMEA. Include global items ONLY with clear UK/EMEA implications.
    Exclude US-only or APAC-only items unless they directly affect UK/EMEA firms
    (e.g. a US Fed rate decision with no BoE response or UK transmission mechanism should be excluded).
    LEADING-INDICATOR EXCEPTION: TOP_STORIES may include at most ONE global (US/APAC/other) item that is an early signal
    of a UK/EMEA shift (e.g. a new rail, wallet, stablecoin rule or agentic-payments launch). It MUST carry a GEO line
    stating the likely UK/EMEA route; if you cannot state one, exclude it.

    Return ONLY the blocks below. No markdown. No HTML wrapper tags.

    [BLOCK:FOCUS]
    FOCUS_TITLE=max 8 words
    FOCUS_SUBTITLE=max 20 words
    [END]

    [BLOCK:KEY_NUMBERS]
    3-4 cards. Use real numbers from the input only. Never invent figures. Do NOT pad: if only 3 genuine figures or dates
    exist, return 3. A regulatory deadline from the input or the known events list may be used as a date metric
    (e.g. VAL="30 Sep", LABEL="FCA deadline"). URL must exist in the input document.
    CLASS: kn-warn=negative/risk, kn-good=positive/growth, kn-brand=neutral.
    Format — one card per block, separated by --- on its own line:
    VAL:VALUE|LABEL:short label|SRC:source name|CLASS:kn-[warn|good|brand]
    NOTE:short context line, max 8 words (OPTIONAL)
    URL:https://...
    NOTE rule: a NOTE is REQUIRED whenever the figure is a rate, price, volume, fine or other measure that has moved
    and the input (the same article OR any other article in the input, e.g. the story that explains the move) states the
    previous value or direction: write the change, e.g. "Up from 3.75%" or "Down from 4.00%". Rates, fees and fines
    almost always qualify, so search the input for the prior value before leaving a rate card without a NOTE.
    Also use a NOTE for a comparison or what a date/deadline applies to. Omit the line only for cards where no
    context exists in the input (e.g. a plain date). The context MUST come from the input document. Never use memory
    or outside knowledge for a previous value.
    ---
    [END]

    [BLOCK:TOP_STORIES]
    4-5 stories. UK/EMEA only, plus at most one leading-indicator item (see rule above).
    Use compact format — Python renders the HTML:
    SRC:SOURCE|TAG:tag-[risk|regulatory|tech|infra|macro|scheme|market]|LABEL:TAG_TEXT
    HEAD:Headline — max 12 words
    WHY:Why it matters — max 18 words
    TAKE:Key takeaway — max 18 words
    CONSULT:Specific consulting workstream this creates (e.g. ISO 20022 remediation, APP fraud controls, resilience testing) — max 18 words (omit line entirely if no genuine angle exists)
    URL:https://...
    SCHEME:Scheme impact (optional — only for scheme stories)
    GEO:UK/EMEA relevance (optional — required for the leading-indicator item)
    ---
    [END]

    [BLOCK:RESILIENCE]
    2-3 stories on operational resilience and the risks that threaten it: outages and incidents, operational-resilience
    and third-party/cloud-concentration rules (FCA/PRA, DORA, critical third parties), plus fraud, scams, financial crime
    and cyber affecting payments. UK regulators (FCA, PRA, BoE, PSR) and EU first. Same compact format as TOP_STORIES.
    Use tag-risk, or tag-regulatory when the story is resilience or risk rule-making. Pure compliance or rule-change
    stories with no resilience or risk angle belong in TOP_STORIES.
    [END]

    [BLOCK:MACRO]
    2-3 stories for "Market & macro". Two kinds only:
    (a) Market moves: M&A, funding, partnerships and joint ventures, vendor/bank/fintech/PSP deals, pricing or fee changes (tag-market).
    A scheme's or vendor's own product launch or pilot is NOT a market move: put it in TOP_STORIES (tag-scheme or tag-tech).
    (b) Macro signals with a direct payments transmission: rates (float and margin), FX and cross-border flows,
    consumer spend and cash decline, interchange or fee-cap decisions (tag-macro).
    Include at least one market move when the input has one. Exclude general economic news with no payments link.
    Same compact format.
    [END]

    [BLOCK:EVENTS]
    Max 6 upcoming events, future dates only (today is {TODAY}). Input-only. Python renders the table.
    Include the TRACKED_EVENTS entries that are still in the future and add any new future-dated events, deadlines,
    consultation closing dates, go-lives and conferences announced in the articles. If more than 6 qualify, prefer
    High relevance and the soonest dates.
    PAYMENTS ONLY (CRITICAL): an event qualifies only if it is directly about payments: payment rails and schemes,
    PSPs/e-money/open banking, payments or safeguarding regulation, APP fraud/scams, payments resilience and
    payments-specific financial crime, stablecoins or crypto used for payments, or a payments industry conference.
    Exclude general financial services with no direct payments effect (pensions, mortgages, insurance, savings,
    investment, general banking prudential or consumer-credit items) even when the regulator is the FCA or BoE.
    A broad rule such as Basel 3.1 qualifies only when the input ties it to payments firms. If unsure, leave it out.
    Apply this test to TRACKED_EVENTS as well and drop any that fail it.
    One event per block, separated by --- on its own line:
    DATE:12 Nov 2026|EVENT:event name|TYPE:[reg|comp|infra|scheme]|REL:[High|Medium|Watch]|ISO:2026-11-12
    URL:https://... (source URL from the input document; REQUIRED, omit the event if there is none)
    ---
    ISO is REQUIRED: the exact date as YYYY-MM-DD. If the input gives only a month, use the last day of that month. If the
    input does not support any date, omit the event; never guess a date.
    If none, leave the block empty.
    [END]

    [BLOCK:TAKEAWAYS]
    3-4 cards. Only as many as are genuinely useful. One sentence each, max 20 words. Python renders the layout.
    LABEL: Resilience signal | Regulatory deadline | Tech opportunity | Scheme change | Consulting demand | Market move | Macro watch
    TYPE: risk | tech | macro | scheme | market | default (default for regulatory/consulting)
    One card per block, separated by --- on its own line:
    TYPE:[risk|tech|macro|scheme|market|default]|LABEL:label
    TEXT:the takeaway sentence
    ---
    [END]

    [BLOCK:QUICK_LINKS]
    6-8 links. Near-misses only: payments-relevant UK/EMEA stories that almost made a main section, and useful
    primary-source reads (regulator publications, scheme or rail notices). No off-topic filler and nothing already used above.
    <a href="URL">TITLE</a>
    [END]

    Rules:
    - URLs must exist in the input document. Do not invent links.
    - FOCUS_TITLE: max 8 words. FOCUS_SUBTITLE: max 20 words.
    Tag classes (pick the single best fit):
    tag-risk=outages/operational resilience/third-party risk/fraud/scams/financial crime/cyber |
    tag-regulatory=rules, consultations, enforcement and deadlines from FCA/PRA/BoE/PSR/HMT/EU |
    tag-tech=ISO20022/AI/cloud/tokenisation/wallets |
    tag-infra=payment rails and market infrastructure: FPS/Bacs/CHAPS/RTGS/T2/SEPA/NPA |
    tag-scheme=Visa/Mastercard/SWIFT/EPI-Wero rules, pricing and products |
    tag-market=M&A/funding/partnerships/vendor, bank and PSP moves |
    tag-macro=rates/FX/consumer spend/fee caps with a payments link
    """


def build_mapping(blocks: dict, articles: list, provider_label: str, email: bool) -> dict:
    """Template variables for either output. email=True uses the simplified email renderers."""
    focus_title, focus_subtitle = parse_focus(blocks.get("FOCUS", ""))
    focus_title = focus_title or "Payments signals"
    focus_subtitle = focus_subtitle or "Regulation • Resilience • Rails"
    date_line = f"{datetime.now().strftime('%d %b %Y')} • {len(articles)} reports summarised"
    footer = escape("Payments News • Auto-generated")
    if not email:
        footer += f' &nbsp;|&nbsp; <span style="font-style:italic;">Generated by {escape(provider_label)}</span>'

    return {
        "TITLE": "Payments Tech Industry Digest",
        "DATE_LINE": escape(date_line),
        "FOCUS_TITLE": escape(focus_title),
        "FOCUS_SUBTITLE": escape(focus_subtitle),
        "KEY_NUMBERS": parse_key_numbers(blocks.get("KEY_NUMBERS", ""), email),
        "TOP_STORIES": parse_stories(blocks.get("TOP_STORIES", ""), email),
        "RESILIENCE": parse_stories(blocks.get("RESILIENCE", ""), email),
        "MACRO": parse_stories(blocks.get("MACRO", ""), email),
        "EVENTS": parse_events(blocks.get("EVENTS", ""), email),
        "TAKEAWAYS": parse_takeaways(blocks.get("TAKEAWAYS", ""), email),
        "QUICK_LINKS": render_quick_links(blocks.get("QUICK_LINKS", ""), email),
        "AI_PROVIDER": escape(provider_label),
        "AUTHORS": author_section_html(email),
        "MAX_WIDTH": "600" if email else "1080",
        "FOOTER_NOTE": footer,
    }


def generate_newsletter_html(client, articles, template_path="TEMPLATE.html"):
    document = build_ai_input_document(articles)
    # TESTING ONLY — a normal run always uses freshly gathered data and writes nothing extra.
    #   NEWSBOT_SAVE_INPUT=1        save this run's model input to GeneratedInputs/
    #   NEWSBOT_INPUT_FILE=<path>   replay a saved input instead of the fresh data (model/prompt A/B tests)
    replay = os.environ.get("NEWSBOT_INPUT_FILE")
    if replay:
        with open(replay, encoding="utf-8") as f:
            document = f.read()
        print(f"↻ Replaying saved input: {replay}")
    elif os.environ.get("NEWSBOT_SAVE_INPUT") == "1":
        inputs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "GeneratedInputs")
        os.makedirs(inputs_dir, exist_ok=True)
        input_path = os.path.join(inputs_dir, f"AIInput_{datetime.now():%d-%m-%y_%H-%M}.txt")
        with open(input_path, "w", encoding="utf-8") as f:
            f.write(document)
        print(f"🗒️  Saved model input: GeneratedInputs/{os.path.basename(input_path)}")
    today_str = datetime.now().strftime("%d %b %Y")
    prompt = NEWSLETTER_PROMPT.replace("{TODAY}", today_str).replace("{MAX_AGE_DAYS}", str(MAX_ARTICLE_AGE_DAYS))

    # ── CALL SELECTED PROVIDER ──────────────────────────────────────────────
    if LLM_PROVIDER == "openai":
        resp = client.responses.create(
            model=OPENAI_MODEL,
            input=[
                {
                    "role": "system",
                    "content": "You are an expert payments news editor producing HTML fragments for a fixed email template.",
                },
                {
                    "role": "user",
                    "content": prompt
                    + "\n\n---BEGIN DOCUMENT---\n"
                    + document
                    + "\n---END DOCUMENT---",
                },
            ],
            max_output_tokens=OPENAI_MAX_TOKENS,
        )
        ai_text = resp.output_text
        usage = getattr(resp, "usage", None)
        input_tokens = (
            getattr(usage, "input_tokens", None) if usage is not None else None
        )
        output_tokens = (
            getattr(usage, "output_tokens", None) if usage is not None else None
        )
        model_used = resp.model
        provider_label = f"OpenAI · {model_used}"

    elif LLM_PROVIDER == "anthropic":
        resp = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            system="You are an expert payments news editor producing HTML fragments for a fixed email template.",
            messages=[
                {
                    "role": "user",
                    "content": prompt
                    + "\n\n---BEGIN DOCUMENT---\n"
                    + document
                    + "\n---END DOCUMENT---",
                }
            ],
        )
        ai_text = resp.content[0].text
        input_tokens = resp.usage.input_tokens
        output_tokens = resp.usage.output_tokens
        model_used = resp.model
        provider_label = f"Anthropic · {model_used}"

    # ── TOKEN USAGE + COST ───────────────────────────────────────────────────
    print(
        {
            "model": model_used,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
    )

    if input_tokens is not None and output_tokens is not None:
        for key, (in_rate, out_rate) in PRICING.items():
            if key in model_used:
                cost = input_tokens * in_rate + output_tokens * out_rate
                print(f"Cost (estimated): ${cost:.6f}")
                break

    blocks = extract_blocks(ai_text)

    if not replay:  # replays are tests: don't let them change the tracked events
        added = update_event_store(blocks.get("EVENTS", ""), document)
        print(f"🗓️  Tracked events: {len(load_events())} upcoming ({added} new this run)")

    with open(template_path, "r", encoding="utf-8") as f:
        template = f.read()

    mapping = build_mapping(blocks, articles, provider_label, email=False)

    # `document` is returned so the quality check can verify the output against exactly what the model saw.
    return fill_template(template, mapping), blocks, provider_label, document


def qa_llm_call(system: str, user: str):
    """One extra model call for the AI fact check in quality_check.py (same provider and model).

    Returns (text, meta) where meta holds the model, token counts and estimated cost for the QA report."""
    if LLM_PROVIDER == "openai":
        resp = client.responses.create(
            model=OPENAI_MODEL,
            input=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_output_tokens=OPENAI_MAX_TOKENS,
        )
        text, usage, model_used = resp.output_text, getattr(resp, "usage", None), resp.model
        in_tok = getattr(usage, "input_tokens", None) if usage is not None else None
        out_tok = getattr(usage, "output_tokens", None) if usage is not None else None
    else:
        resp = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=ANTHROPIC_MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": user}],
        )
        text, model_used = resp.content[0].text, resp.model
        in_tok, out_tok = resp.usage.input_tokens, resp.usage.output_tokens
    cost = None
    if in_tok is not None and out_tok is not None:
        for key, (in_rate, out_rate) in PRICING.items():
            if key in model_used:
                cost = in_tok * in_rate + out_tok * out_rate
                print(f"   QA check cost (estimated): ${cost:.6f}")
                break
    meta = {"model": model_used, "input_tokens": in_tok, "output_tokens": out_tok, "cost_usd": cost}
    return text, meta


# ========================================================================================
# ── OUTLOOK EMAIL OUTPUT ────────────────────────────────────────────────────────────────
# Added by Morgan Moloney — Outlook-compatible email rendering.
# generate_outlook_email_html() reuses the AI blocks from generate_newsletter_html()
# (no second API call) and injects the author section below.
# Replace [Job Title] placeholders before sending.
# ========================================================================================

AUTHOR_SECTION_HTML = """
<table width="100%" cellpadding="22" cellspacing="0" border="0" bgcolor="#ffffff"
  style="background:#ffffff;border:1px solid #d1d5db;border-radius:16px;" role="presentation">
  <tr><td style="font-family:Arial,Helvetica,sans-serif;">
    <div style="font-size:16px;font-weight:700;padding-bottom:10px;border-bottom:1px solid #e5e7eb;color:#111827;margin-bottom:16px;">Curators</div>
    <table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">
      <tr valign="middle">

        <!-- Liam Grimwood -->
        <td width="100%" style="padding-bottom:14px;">
          <table cellpadding="0" cellspacing="0" border="0" role="presentation">
            <tr valign="middle">
              <td width="81" style="padding-right:12px;">
                <!--[if !mso]><!-->
                <img src="data:image/jpeg;base64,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" width="69" height="69" alt="Liam Grimwood" style="border-radius:50%;display:block;">
                <!--<![endif]-->
                <!--[if mso]><table cellpadding="0" cellspacing="0" border="0" width="69" height="69"><tr><td width="69" height="69" align="center" valign="middle" bgcolor="#3A0CA3" style="font-size:18px;font-weight:700;color:#ffffff;font-family:Arial,sans-serif;">LG</td></tr></table><![endif]-->
              </td>
              <td>
                <div style="font-size:14px;font-weight:700;color:#111827;font-family:Arial,Helvetica,sans-serif;">Liam Grimwood</div>
                <div style="font-size:12px;color:#6b7280;font-family:Arial,Helvetica,sans-serif;padding-top:2px;">Creator &amp; Co-curator</div>
              </td>
            </tr>
          </table>
        </td>
      </tr>
      <tr valign="middle">

        <!-- Morgan Moloney -->
        <td width="100%">
          <table cellpadding="0" cellspacing="0" border="0" role="presentation">
            <tr valign="middle">
              <td width="81" style="padding-right:12px;">
                <!--[if !mso]><!-->
                <img src="data:image/jpeg;base64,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" width="69" height="69" alt="Morgan Moloney" style="border-radius:50%;display:block;">
                <!--<![endif]-->
                <!--[if mso]><table cellpadding="0" cellspacing="0" border="0" width="69" height="69"><tr><td width="69" height="69" align="center" valign="middle" bgcolor="#7F16FF" style="font-size:18px;font-weight:700;color:#ffffff;font-family:Arial,sans-serif;">MM</td></tr></table><![endif]-->
              </td>
              <td>
                <div style="font-size:14px;font-weight:700;color:#111827;font-family:Arial,Helvetica,sans-serif;">Morgan Moloney</div>
                <div style="font-size:12px;color:#6b7280;font-family:Arial,Helvetica,sans-serif;padding-top:2px;">Co-curator, automation delivery</div>
              </td>
            </tr>
          </table>
        </td>

      </tr>
    </table>
  </td></tr>
</table>
"""


# Outlook (desktop + web) and Gmail block base64 "data:" images, so for the EMAIL copy photos
# must be hosted at a public https URL (or attached inline as CID when SMTP sending is built).
# Paste the URLs here; leave blank to fall back to the embedded photos (fine for the browser
# copy and for pasting into an Outlook compose window; initials show in Outlook desktop).
AUTHOR_PHOTO_URLS = {
    "Liam Grimwood": "",
    "Morgan Moloney": "",
}


AUTHOR_ROLES = {
    "Liam Grimwood": "Creator &amp; Co-curator",
    "Morgan Moloney": "Co-curator, automation delivery",
}


def author_section_html(email: bool) -> str:
    if not email:
        return AUTHOR_SECTION_HTML

    def person(name):
        # Photo: hosted URL if configured, else the embedded base64 (create_outlook_draft.py
        # converts embedded images to inline attachments). No Outlook initials fallback:
        # Word shows the real <img> fine once it is an inline attachment.
        m = re.search(r'src="(data:image/[^"]+)"\s+width="69"\s+height="69"\s+alt="%s"' % re.escape(name), AUTHOR_SECTION_HTML)
        src = AUTHOR_PHOTO_URLS.get(name) or (m.group(1) if m else "")
        return (
            f'<td class="stack" width="100%" valign="middle" style="padding:6px 0;">'
            f'<table cellpadding="0" cellspacing="0" border="0" role="presentation"><tr valign="middle">'
            f'<td width="81" style="padding-right:12px;"><img src="{src}" width="69" height="69" alt="{name}" '
            f'style="display:block;border-radius:50%;"></td>'
            f'<td style="{EMAIL_FONT}"><p style="margin:0;font-size:14px;font-weight:700;color:#111827;">{name}</p>'
            f'<p style="margin:2px 0 0;font-size:12px;color:#6b7280;">{AUTHOR_ROLES[name]}</p></td>'
            f"</tr></table></td>"
        )

    inner = (
        f'<p style="margin:0 0 10px;font-size:16px;font-weight:700;color:#111827;{EMAIL_FONT}">Curators</p>'
        '<table width="100%" cellpadding="0" cellspacing="0" border="0" role="presentation">'
        f'<tr>{person("Liam Grimwood")}</tr><tr>{person("Morgan Moloney")}</tr></table>'
    )
    return email_box(inner, 600, pad=16, arc=6)


def generate_outlook_email_html(
    blocks: dict,
    articles: list,
    provider_label: str,
    template_path: str = "TEMPLATE_EMAIL.html",
) -> str:
    """
    Renders an Outlook-compatible email from pre-computed AI blocks.
    Call this after generate_newsletter_html() — it reuses the same blocks
    so no second API call is made.
    """
    with open(template_path, "r", encoding="utf-8") as f:
        template = f.read()

    mapping = build_mapping(blocks, articles, provider_label, email=True)

    return fill_template(template, mapping)


# ────────────────────────────────────────────────────────────────────────────────────────


# ========================================================================================

if __name__ == "__main__":
    print("\n" + "=" * 70)
    print("     PAYMENTS NEWS BOT")
    print("=" * 70)

    # Step 1: Fetch news
    articles = fetch_news()  # your RSS feeds
    scheme_articles = fetch_scheme_press()

    articles.extend(scheme_articles)
    if articles and not os.environ.get("NEWSBOT_INPUT_FILE"):
        articles = enrich_articles(articles)

    if not articles:
        print("\n❌ No articles found!")
    else:
        # Step 2: Generate browser preview (also runs the AI call)
        browser_html, ai_blocks, provider_label, ai_document = generate_newsletter_html(
            client, articles, template_path="TEMPLATE.html"
        )

        # Step 3: Generate Outlook email (reuses AI blocks — no second API call)
        outlook_html = generate_outlook_email_html(
            ai_blocks, articles, provider_label, template_path="TEMPLATE_EMAIL.html"
        )

        # Save both outputs
        output_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "GeneratedReports"
        )
        os.makedirs(output_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%d-%m-%y_%H-%M")

        browser_file = f"PaymentsNewsReport_{timestamp}.html"
        with open(os.path.join(output_dir, browser_file), "w", encoding="utf-8") as f:
            f.write(browser_html)

        email_file = f"PaymentsEmail_{timestamp}.html"
        with open(os.path.join(output_dir, email_file), "w", encoding="utf-8") as f:
            f.write(outlook_html)

        # Unsent Outlook draft (.msg) for the mailbox owner — pure Python, no Outlook needed, so it
        # also runs on the GitHub Actions runner.
        msg_file = None
        try:
            from make_msg import build_msg

            msg_file = os.path.basename(
                build_msg(os.path.join(output_dir, email_file))[0]
            )
        except Exception as e:
            print(f"\n⚠️  Skipped Outlook .msg draft: {e}")

        print(f"\n💾 Browser preview : GeneratedReports/{browser_file}")
        print(f"📧 Outlook email   : GeneratedReports/{email_file}")
        if msg_file:
            print(f"📨 Outlook draft   : GeneratedReports/{msg_file}  (double-click to open as a draft)")
        print(
            f"   Open the browser file to check layout; use the email file for sending."
        )

        # Step 4: Quality check — repeats vs previous edition, fact check, structure. Report only: it never
        # changes or blocks the newsletter. NEWSBOT_QA=0 skips it; NEWSBOT_QA_LLM=0 skips just the AI call.
        if os.environ.get("NEWSBOT_QA") != "0":
            print("\n" + "=" * 70)
            print("STEP 4: QUALITY CHECK")
            print("=" * 70)
            try:
                from quality_check import run_quality_check

                qa = run_quality_check(
                    ai_blocks,
                    ai_document,
                    repo_dir=os.path.dirname(os.path.abspath(__file__)),
                    edition_file=browser_file,
                    rendered_html={"Browser preview": browser_html, "Outlook email": outlook_html},
                    call_llm=qa_llm_call,
                    max_age_days=MAX_ARTICLE_AGE_DAYS,
                )
                sev = [f["severity"] for f in qa["findings"]]
                print(
                    f"🔎 Quality: {qa['status']} — {sev.count('error')} errors, "
                    f"{sev.count('warning')} warnings, {sev.count('info')} notes"
                )
                if qa["repeats"]:
                    r = qa["repeats"]
                    print(f"   Repeats: {r['repeated']}/{r['stories']} stories also ran in {r['previous_edition']}")
                if qa.get("ai_check"):
                    a = qa["ai_check"]
                    cost = f"${a['cost_usd']:.4f}" if a.get("cost_usd") is not None else "cost unknown"
                    print(f"   AI check: {a['model']} — {a['input_tokens']} in / {a['output_tokens']} out tokens, {cost}")
                for f in qa["findings"]:
                    if f["severity"] == "error":
                        print(f"   ✗ {f['where']}: {f['message']}")
                print(f"📋 Quality report  : QualityReports/{os.path.basename(qa['markdown_path'])}")
            except Exception as e:
                print(f"\n⚠️  Quality check failed to run (newsletter is unaffected): {e}")

        print("\n✅ SUCCESS!")


# TO DO:
# Tailor the number of reports to pull from each place based on their priority and gain
# Attach as an email
# Lambda
# Store arrays on S3 buckets
