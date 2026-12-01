"""Post-run quality check for the generated newsletter.

Runs after every NewsBot run and writes a report; it never changes or blocks the newsletter.

Checks
  1. Repeats   - stories, key numbers and links already used in the previous week's edition
  2. Facts     - every link must come from the input; every figure must appear in its source article;
                 linked articles must be inside the age window; events must be in the future
  3. AI check  - one extra (cheap) model call that checks each story's claims against its source
                 article text, and whether a repeated story adds a genuine new development
  4. Structure - required blocks, section counts, word limits, per-organisation caps, missing fields,
                 duplicates inside the edition, unfilled template placeholders

Kept free of NewsBot imports so it can be tested without an API key. NewsBot passes in a
`call_llm(system, user) -> str` function for the AI check (omit it, or set NEWSBOT_QA_LLM=0, to skip).
"""

import glob
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlparse

from bs4 import BeautifulSoup

STORY_BLOCKS = {"TOP_STORIES": "Top stories", "RESILIENCE": "Resilience", "MACRO": "Market & macro"}
# (min, max) items per block, from NEWSLETTER_PROMPT
COUNT_LIMITS = {
    "TOP_STORIES": (4, 5), "RESILIENCE": (2, 3), "MACRO": (2, 3),
    "KEY_NUMBERS": (3, 4), "TAKEAWAYS": (3, 4), "EVENTS": (0, 6), "QUICK_LINKS": (6, 8),
}
REQUIRED_BLOCKS = ["FOCUS", "KEY_NUMBERS", "TOP_STORIES", "RESILIENCE", "MACRO", "EVENTS", "TAKEAWAYS", "QUICK_LINKS"]
STORY_WORD_LIMITS = {"HEAD": 12, "WHY": 18, "TAKE": 18, "CONSULT": 18}
MIN_GAP_DAYS = 12         # previous edition = newest one at least this old: the newsletter sends fortnightly, so skip unsent in-between weekly runs
TITLE_MATCH = 0.6         # headline word-overlap that counts as the same story
SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
_STOP = set("the a an of for to in on and as at by with from into across its is are be uk eu new says".split())
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


# ── small helpers ───────────────────────────────────────────────────────────────────────

def norm_url(u: str) -> str:
    p = urlparse((u or "").strip())
    host = p.netloc.lower().removeprefix("www.")
    return host + re.sub(r"/+", "/", p.path).rstrip("/").lower()


def title_tokens(t: str) -> set:
    return {w for w in re.findall(r"[a-z0-9£$€%.]+", (t or "").lower()) if w not in _STOP and len(w) > 1}


def same_title(a: str, b: str) -> bool:
    ta, tb = title_tokens(a), title_tokens(b)
    return bool(ta and tb) and len(ta & tb) / len(ta | tb) >= TITLE_MATCH


def words(s: str) -> int:
    return len((s or "").split())


def parse_cards(block_text: str) -> list:
    """'---'-separated cards of KEY:value|KEY:value lines (same format NewsBot renders)."""
    cards = []
    for chunk in (block_text or "").split("---"):
        fields = {}
        for line in chunk.strip().splitlines():
            for part in line.split("|"):
                k, sep, v = part.strip().partition(":")
                if sep and k.strip().isupper():
                    fields[k.strip()] = v.strip()
        if fields:
            cards.append(fields)
    return cards


def parse_quick_links(block_text: str) -> list:
    return [{"url": u, "title": re.sub(r"<[^>]+>", "", t).strip()}
            for u, t in re.findall(r'<a\s+[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block_text or "", re.S)]


# Figures: "£2.5bn", "4%", "411,384", "0.25 percentage points", "2027"
_NUM = re.compile(r"(?<![\w.])([£$€]?)(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s?(%|bn|billion|m\b|million|k\b|bps|pp\b|percentage point)?", re.I)


def figures(text: str) -> list:
    """Numbers worth checking. Bare 1-9 are skipped (too common: dates, 'two', list counts)."""
    out = []
    for cur, num, unit in _NUM.findall(text or ""):
        val = num.replace(",", "")
        if not cur and not unit and "." not in val and int(val) < 10:
            continue
        out.append((f"{cur}{num}{unit or ''}".strip(), float(val), len(val.split(".")[1]) if "." in val else 0))
    return out


def figure_in(fig, source_values: set) -> bool:
    """True if the figure appears in the source, allowing for rounding (42.8% may be written 43%)."""
    _, val, decimals = fig
    return any(abs(round(v, decimals) - val) < 1e-9 for v in source_values)


def source_values(text: str) -> set:
    return {float(n.replace(",", "")) for _, n, _ in _NUM.findall(text or "")}


def parse_published(s: str):
    if not s or s == "No date":
        return None
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# ── input document (the ground truth the model was given) ──────────────────────────────────

def parse_input_document(document: str) -> dict:
    """Articles keyed by normalised link, plus every URL and the full text for figure searches."""
    articles = {}
    for m in re.finditer(r"^\[(\d+)\]\n(.*?)(?=^\[\d+\]\n|\Z)", document or "", re.S | re.M):
        body = m.group(2)
        rec = {}
        for key in ("Source", "Title", "Published", "Link"):
            f = re.search(rf"^{key}: (.*)$", body, re.M)
            rec[key.lower()] = f.group(1).strip() if f else ""
        s = re.search(r"^Summary: (.*)", body, re.S | re.M)
        rec["summary"] = s.group(1).strip() if s else ""
        rec["text"] = f"{rec['title']} {rec['summary']}"
        if rec["link"]:
            articles[norm_url(rec["link"])] = rec
    urls = {norm_url(u) for u in re.findall(r"https?://[^\s|<>\"]+", document or "")}
    return {"articles": articles, "urls": urls, "values": source_values(document)}


# ── previous edition (from its browser HTML, so it works for every archived edition) ───────

def _report_time(path: str):
    m = re.search(r"PaymentsNewsReport_(\d\d-\d\d-\d\d_\d\d-\d\d)\.html$", path)
    return datetime.strptime(m.group(1), "%d-%m-%y_%H-%M") if m else None


def find_previous_edition(repo_dir: str, now: datetime, exclude: str = ""):
    dirs = ["NewGitActionsGeneratedNewsletter", "ArchivedGitActionsGeneratedNewsletter", "GeneratedReports"]
    found = []
    for d in dirs:
        for p in glob.glob(os.path.join(repo_dir, d, "PaymentsNewsReport_*.html")):
            t = _report_time(p)
            if t and os.path.basename(p) != exclude and t <= now - timedelta(days=MIN_GAP_DAYS):
                found.append((t, p))
    return max(found)[1] if found else None


def parse_edition_html(path: str) -> dict:
    """Stories (h3 + its first link + bullet text), key numbers and further-reading links."""
    soup = BeautifulSoup(open(path, encoding="utf-8").read(), "html.parser")
    h2s = soup.find_all("h2")
    ed = {"stories": [], "keynums": [], "links": []}
    if not h2s:
        return ed
    for a in h2s[0].find_all_previous("a"):
        if (a.get("href") or "").startswith("http"):
            ed["keynums"].append({"text": a.get_text(" ", strip=True), "url": a["href"]})
    section, story = h2s[0].get_text(" ", strip=True).lower(), None
    for el in h2s[0].find_all_next():
        if el.name == "h2":
            section, story = el.get_text(" ", strip=True).lower(), None
        elif el.name == "h3" and not section.startswith(("upcoming", "key takeaway", "further")):
            story = {"title": el.get_text(" ", strip=True), "url": "", "text": ""}
            ed["stories"].append(story)
        elif el.name == "a" and (el.get("href") or "").startswith("http"):
            if story is not None and not story["url"]:
                story["url"] = el["href"]
            elif section.startswith("further"):
                ed["links"].append({"title": el.get_text(" ", strip=True), "url": el["href"]})
        elif el.name == "li" and story is not None:
            story["text"] += " " + el.get_text(" ", strip=True)
    return ed


# ── the checks ──────────────────────────────────────────────────────────────────────────

class Report:
    def __init__(self):
        self.findings = []

    def add(self, check, severity, where, message):
        self.findings.append({"check": check, "severity": severity, "where": where, "message": message})


def current_items(blocks: dict) -> dict:
    stories = []
    for block, label in STORY_BLOCKS.items():
        for i, c in enumerate(parse_cards(blocks.get(block, "")), 1):
            stories.append({**c, "_block": block, "_where": f"{label} #{i}"})
    keynums = [{**c, "_where": f"Key number #{i}"} for i, c in enumerate(parse_cards(blocks.get("KEY_NUMBERS", "")), 1)]
    links = [{**l, "_where": f"Further reading #{i}"} for i, l in enumerate(parse_quick_links(blocks.get("QUICK_LINKS", "")), 1)]
    events = [{**c, "_where": f"Event #{i}"} for i, c in enumerate(parse_cards(blocks.get("EVENTS", "")), 1)]
    return {"stories": stories, "keynums": keynums, "links": links, "events": events}


def check_repeats(rep, cur, prev, prev_name):
    """Returns the repeated stories (for the AI 'is it a genuine update?' check)."""
    if prev is None:
        rep.add("repeats", "info", "Edition", "No previous edition at least a week old was found, so repeats were not checked.")
        return []
    prev_story_urls = {norm_url(s["url"]): s for s in prev["stories"] if s["url"]}
    prev_any_urls = set(prev_story_urls) | {norm_url(k["url"]) for k in prev["keynums"]} | {norm_url(l["url"]) for l in prev["links"]}

    def match_story(url, title):
        nu = norm_url(url)
        if nu and "news.google.com" not in nu and nu in prev_story_urls:
            return prev_story_urls[nu]
        return next((s for s in prev["stories"] if same_title(title, s["title"])), None)

    repeated = []
    for s in cur["stories"]:
        p = match_story(s.get("URL", ""), s.get("HEAD", ""))
        if p:
            repeated.append({"current": s, "previous": p})
            rep.add("repeats", "warning", s["_where"],
                    f"“{s.get('HEAD', '')}” repeats the previous edition's story “{p['title']}”.")
        elif norm_url(s.get("URL", "")) in prev_any_urls:
            rep.add("repeats", "info", s["_where"],
                    f"“{s.get('HEAD', '')}” links an article that was in the previous edition's key numbers or further reading.")
    for k in cur["keynums"]:
        val = k.get("VAL", "")
        same_fig = [p for p in prev["keynums"] if val and p["text"].startswith(val + " ")]
        if same_fig or norm_url(k.get("URL", "")) in {norm_url(p["url"]) for p in prev["keynums"]}:
            rep.add("repeats", "warning", k["_where"], f"Key number “{val} {k.get('LABEL', '')}” was also a key number in the previous edition.")
    for l in cur["links"]:
        nu = norm_url(l["url"])
        if nu in prev_any_urls or any(same_title(l["title"], s["title"]) for s in prev["stories"]):
            rep.add("repeats", "info", l["_where"], f"“{l['title']}” was already in the previous edition.")
    total = len(cur["stories"])
    rep.repeat_summary = {"previous_edition": prev_name, "stories": total, "repeated": len(repeated),
                          "pct": round(100 * len(repeated) / total) if total else 0}
    return repeated


def check_facts(rep, cur, src, now, max_age_days):
    arts = src["articles"]

    def link_ok(where, url, what):
        if not url or url == "#":
            rep.add("facts", "error", where, f"{what} has no link.")
            return None
        nu = norm_url(url)
        if nu not in src["urls"]:
            rep.add("facts", "error", where, f"{what} links to {url}, which is not in the source articles (possibly invented).")
            return None
        return arts.get(nu)

    def figures_ok(where, text, art, what, severity):
        for fig in figures(text):
            if art and figure_in(fig, source_values(art["text"])):
                continue
            if figure_in(fig, src["values"]):
                if art:  # the prompt allows context from another article, so this is informational
                    rep.add("facts", "info", where, f"{what}: “{fig[0]}” is not in the linked article, but is in another source article.")
                continue
            rep.add("facts", severity, where, f"{what}: “{fig[0]}” does not appear in any source article.")

    def fresh_ok(where, art):
        d = parse_published(art.get("published")) if art else None
        if d and now.replace(tzinfo=timezone.utc) - d > timedelta(days=max_age_days):
            rep.add("facts", "warning", where, f"Linked article is dated {d:%d %b %Y}, older than {max_age_days} days.")

    for s in cur["stories"]:
        art = link_ok(s["_where"], s.get("URL", ""), "Story")
        claims = " ".join(s.get(k, "") for k in ("HEAD", "WHY", "TAKE", "CONSULT", "SCHEME", "GEO"))
        figures_ok(s["_where"], claims, art, "Story figure", "warning")
        fresh_ok(s["_where"], art)
    for k in cur["keynums"]:
        art = link_ok(k["_where"], k.get("URL", ""), "Key number")
        figures_ok(k["_where"], k.get("VAL", ""), art, "Key number", "error")
        figures_ok(k["_where"], k.get("NOTE", ""), art, "Key number note", "warning")
    for l in cur["links"]:
        link_ok(l["_where"], l["url"], "Further-reading link")
    for e in cur["events"]:
        if e.get("URL"):
            link_ok(e["_where"], e["URL"], "Event")
        d = event_date(e.get("DATE", ""), now)
        if d and d.date() < now.date():
            rep.add("facts", "error", e["_where"], f"Event “{e.get('EVENT', '')}” is dated {e.get('DATE')}, which has passed.")


def event_date(s: str, now: datetime):
    """Dates like '12 Nov', '1 Jan 2027', 'Nov 2026'. Without a year, only flag dates in the last 30 days
    (an earlier month without a year is most likely next year)."""
    m = re.match(r"^\s*(\d{1,2})?\s*([A-Za-z]{3})[a-z]*\.?\s*(\d{4})?\s*$", s or "")
    if not m or m.group(2).lower() not in _MONTHS:
        return None
    day, mon, year = int(m.group(1) or 28), _MONTHS[m.group(2).lower()], m.group(3)
    try:
        d = datetime(int(year) if year else now.year, mon, min(day, 28) if not m.group(1) else day)
    except ValueError:
        return None
    if not year and not (now - timedelta(days=30) <= d):
        return None
    return d


def check_structure(rep, blocks, cur, src, rendered_html):
    for b in REQUIRED_BLOCKS:
        if b not in blocks:
            rep.add("structure", "error", b, f"The {b} block is missing from the model output.")
    counts = {"TOP_STORIES": 0, "RESILIENCE": 0, "MACRO": 0}
    for s in cur["stories"]:
        counts[s["_block"]] += 1
    counts.update(KEY_NUMBERS=len(cur["keynums"]), QUICK_LINKS=len(cur["links"]), EVENTS=len(cur["events"]),
                  TAKEAWAYS=len(parse_cards(blocks.get("TAKEAWAYS", ""))))
    for b, (lo, hi) in COUNT_LIMITS.items():
        if b in blocks and not lo <= counts[b] <= hi:
            rep.add("structure", "warning", b, f"Has {counts[b]}; the prompt asks for {lo}–{hi}.")
    rep.counts = counts

    for s in cur["stories"]:
        missing = [k for k in ("HEAD", "WHY", "TAKE", "URL") if not s.get(k)]
        if missing:
            rep.add("structure", "error", s["_where"], f"Story is missing {', '.join(missing)}.")
        for k, lim in STORY_WORD_LIMITS.items():
            if words(s.get(k)) > lim + 2:
                rep.add("structure", "info", s["_where"], f"{k} is {words(s.get(k))} words (limit {lim}).")
    focus = dict(l.split("=", 1) for l in blocks.get("FOCUS", "").splitlines() if "=" in l)
    if words(focus.get("FOCUS_TITLE")) > 8 + 2:
        rep.add("structure", "info", "Focus", f"Focus title is {words(focus.get('FOCUS_TITLE'))} words (limit 8).")
    for c in parse_cards(blocks.get("TAKEAWAYS", "")):
        if words(c.get("TEXT")) > 20 + 3:
            rep.add("structure", "info", "Takeaways", f"“{c.get('LABEL', '')}” takeaway is {words(c.get('TEXT'))} words (limit 20).")

    # Per-organisation caps: 2 in Top stories, 3 across the main sections
    def org(url):
        a = src["articles"].get(norm_url(url))
        return (a["source"].split(" - ")[0].strip() if a else "") or urlparse(url).netloc.removeprefix("www.")
    top, allmain = {}, {}
    for s in cur["stories"]:
        o = org(s.get("URL", ""))
        allmain[o] = allmain.get(o, 0) + 1
        if s["_block"] == "TOP_STORIES":
            top[o] = top.get(o, 0) + 1
    for o, n in top.items():
        if n > 2:
            rep.add("structure", "warning", "Top stories", f"{o} supplies {n} top stories (cap is 2).")
    for o, n in allmain.items():
        if n > 3:
            rep.add("structure", "warning", "Edition", f"{o} supplies {n} stories across the main sections (cap is 3).")
    if len(top) < 3 and counts["TOP_STORIES"]:
        rep.add("structure", "info", "Top stories", f"Top stories draw on only {len(top)} organisation(s); the prompt aims for 3 or more.")

    # Duplicates inside this edition
    seen = {}
    for s in cur["stories"]:
        nu = norm_url(s.get("URL", ""))
        if nu and nu in seen:
            rep.add("structure", "warning", s["_where"], f"Same article as {seen[nu]}.")
        seen.setdefault(nu, s["_where"])
    for l in cur["links"]:
        if norm_url(l["url"]) in seen:
            rep.add("structure", "info", l["_where"], f"“{l['title']}” is already a story in {seen[norm_url(l['url'])]}.")

    for name, html in (rendered_html or {}).items():
        left = sorted(set(re.findall(r"\{\{([A-Z_]+)\}\}", html or "")))
        if left:
            rep.add("structure", "error", name, f"Unfilled template placeholders: {', '.join(left)}.")


AI_SYSTEM = ("You are a meticulous fact-checker for a payments industry newsletter. You compare newsletter text "
             "with the source article text you are given, and nothing else. Reply with JSON only.")


def build_ai_prompt(cur, src, repeated):
    def source(url):
        a = src["articles"].get(norm_url(url or ""))
        return f"{a['title']}\n{a['summary'][:4000]}" if a else "SOURCE NOT FOUND IN INPUT"
    items = []
    for i, s in enumerate(cur["stories"], 1):
        claim = "\n".join(f"{k}: {s[k]}" for k in ("HEAD", "WHY", "TAKE", "CONSULT", "SCHEME", "GEO") if s.get(k))
        items.append(f"### S{i} ({s['_where']})\nNEWSLETTER:\n{claim}\nSOURCE:\n{source(s.get('URL'))}")
    for i, k in enumerate(cur["keynums"], 1):
        claim = f"VALUE: {k.get('VAL', '')} | LABEL: {k.get('LABEL', '')} | NOTE: {k.get('NOTE', '')}"
        items.append(f"### K{i} ({k['_where']})\nNEWSLETTER:\n{claim}\nSOURCE:\n{source(k.get('URL'))}")
    for i, r in enumerate(repeated, 1):
        c = r["current"]
        items.append(f"### R{i} ({c['_where']})\nLAST WEEK:\n{r['previous']['title']}\n{r['previous']['text'].strip()}\n"
                     f"THIS WEEK:\n{c.get('HEAD', '')}\n{c.get('WHY', '')} {c.get('TAKE', '')}")
    return (
        "Check each item below.\n"
        "- S and K items: is every factual claim (who, what, numbers, dates, scale, status such as 'final' vs "
        "'proposed') supported by its SOURCE? Opinion and implications ('why it matters', consulting angles) are "
        "fine if they follow reasonably from the source. Verdict: supported | partly | unsupported.\n"
        "- R items: the same story ran in the previous edition. Does THIS EDITION report a genuine new development (new "
        "decision, figure, date or stage) or rehash the previous edition? Verdict: update | rehash.\n"
        'Reply as {"items":[{"id":"S1","verdict":"...","issue":"one short sentence, empty if supported/update"}]}\n\n'
        + "\n\n".join(items)
    )


def check_ai(rep, cur, src, repeated, call_llm):
    if call_llm is None or os.environ.get("NEWSBOT_QA_LLM") == "0":
        rep.add("ai", "info", "Edition", "AI fact check was skipped.")
        return
    try:
        raw = call_llm(AI_SYSTEM, build_ai_prompt(cur, src, repeated))
        if isinstance(raw, tuple):  # (text, {"model", "input_tokens", "output_tokens", "cost_usd"})
            raw, rep.ai_meta = raw
        data = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception as e:  # never let the QA step break a run
        rep.add("ai", "info", "Edition", f"AI fact check could not run: {e}")
        return
    where = {f"S{i}": s["_where"] for i, s in enumerate(cur["stories"], 1)}
    where.update({f"K{i}": k["_where"] for i, k in enumerate(cur["keynums"], 1)})
    where.update({f"R{i}": r["current"]["_where"] for i, r in enumerate(repeated, 1)})
    rep.ai_checked = 0
    for it in data.get("items", []):
        v, iid = (it.get("verdict") or "").lower(), it.get("id", "")
        loc, issue = where.get(iid, iid), (it.get("issue") or "").strip()
        rep.ai_checked += 1
        if v == "unsupported":
            rep.add("ai", "error", loc, f"Claim not supported by the source: {issue}")
        elif v == "partly":
            rep.add("ai", "warning", loc, f"Partly supported: {issue}")
        elif v == "rehash":
            rep.add("repeats", "warning", loc, f"Repeat adds nothing new since the previous edition: {issue}")
        elif v == "update":
            rep.add("repeats", "info", loc, "Repeat carries a genuine update since the previous edition." + (f" {issue}" if issue else ""))


# ── report output ───────────────────────────────────────────────────────────────────────

CHECK_NAMES = {"repeats": "Repeats from previous edition", "facts": "Fact check (rules)", "ai": "Fact check (AI)", "structure": "Quality & structure"}


def status_of(findings):
    sev = {f["severity"] for f in findings}
    return "ATTENTION" if "error" in sev else "REVIEW" if "warning" in sev else "PASS"


def to_markdown(rep, edition_name):
    f = sorted(rep.findings, key=lambda x: (SEVERITY_ORDER[x["severity"]], x["check"]))
    st = status_of(f)
    icon = {"PASS": "✅", "REVIEW": "🟡", "ATTENTION": "🔴"}[st]
    sev_icon = {"error": "🔴 Error", "warning": "🟡 Warning", "info": "ℹ️ Info"}
    rs = getattr(rep, "repeat_summary", None)
    lines = [f"# Newsletter quality report: {edition_name}", "",
             f"**Status: {icon} {st}** · {sum(x['severity'] == 'error' for x in f)} errors · "
             f"{sum(x['severity'] == 'warning' for x in f)} warnings · {sum(x['severity'] == 'info' for x in f)} notes", ""]
    if rs:
        lines += [f"**Repeats:** {rs['repeated']} of {rs['stories']} stories ({rs['pct']}%) also ran in "
                  f"`{rs['previous_edition']}`.", ""]
    ai = getattr(rep, "ai_meta", None)
    if ai:
        tok = (f"{ai['input_tokens']:,} input + {ai['output_tokens']:,} output tokens"
               if ai.get("input_tokens") is not None and ai.get("output_tokens") is not None else "tokens not reported")
        cost = f"${ai['cost_usd']:.4f} (estimated)" if ai.get("cost_usd") is not None else "cost unknown (model not in PRICING)"
        lines += [f"**AI check:** `{ai.get('model', '?')}` · {tok} · {cost}", ""]
    lines += ["| Check | Errors | Warnings | Notes |", "|---|---:|---:|---:|"]
    for c, name in CHECK_NAMES.items():
        cf = [x for x in f if x["check"] == c]
        lines.append(f"| {name} | {sum(x['severity'] == 'error' for x in cf)} | "
                     f"{sum(x['severity'] == 'warning' for x in cf)} | {sum(x['severity'] == 'info' for x in cf)} |")
    for c, name in CHECK_NAMES.items():
        cf = [x for x in f if x["check"] == c]
        if cf:
            lines += ["", f"## {name}", "", "| Severity | Where | Finding |", "|---|---|---|"]
            lines += [f"| {sev_icon[x['severity']]} | {x['where']} | {x['message'].replace('|', '/')} |" for x in cf]
    lines += ["", "_Errors: likely wrong or invented content - fix before sending. Warnings: check by eye. "
              "Notes: for information._"]
    return "\n".join(lines) + "\n"


def run_quality_check(blocks, document, repo_dir, edition_file, rendered_html=None, call_llm=None,
                      max_age_days=30, now=None):
    """Run every check, write QualityReports/QualityReport_<timestamp>.md + .json, return the report dict."""
    now = now or datetime.now()
    rep = Report()
    src = parse_input_document(document)
    cur = current_items(blocks)

    prev_path = find_previous_edition(repo_dir, now, exclude=edition_file)
    prev = parse_edition_html(prev_path) if prev_path else None
    repeated = check_repeats(rep, cur, prev, os.path.basename(prev_path) if prev_path else "")
    check_facts(rep, cur, src, now, max_age_days)
    check_structure(rep, blocks, cur, src, rendered_html)
    check_ai(rep, cur, src, repeated, call_llm)

    stamp = re.sub(r"^PaymentsNewsReport_|\.html$", "", edition_file) or f"{now:%d-%m-%y_%H-%M}"
    out_dir = os.path.join(repo_dir, "QualityReports")
    os.makedirs(out_dir, exist_ok=True)
    md = to_markdown(rep, edition_file)
    result = {"edition": edition_file, "generated": now.isoformat(timespec="minutes"),
              "status": status_of(rep.findings), "repeats": getattr(rep, "repeat_summary", None),
              "counts": getattr(rep, "counts", None), "ai_check": getattr(rep, "ai_meta", None),
              "findings": rep.findings}
    md_path = os.path.join(out_dir, f"QualityReport_{stamp}.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(md)
    with open(os.path.join(out_dir, f"QualityReport_{stamp}.json"), "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=1)
    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")  # shows on the Actions run page
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write(md)
    result["markdown_path"] = md_path
    return result
