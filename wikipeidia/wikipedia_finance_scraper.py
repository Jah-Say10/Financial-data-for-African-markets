#!/usr/bin/env python3
"""
wikipedia_finance_scraper.py
============================
Builds a Wikipedia corpus on African + global finance for LLM training.

Uses the official MediaWiki API (not raw HTML crawling), so it is polite,
stable, and returns clean metadata.

Pipeline
--------
1. Candidate discovery
   - curated seed titles (African institutions, currencies, global finance)
   - per-country title templates (Economy of X, Banking in X, Taxation in X ...)
   - keyword searches (global + per African country)
   - recursive category crawl (depth-limited, with exclusion patterns)
   - optional link expansion (pages linked from many collected pages)
   - optional counterpart pages in other languages (e.g. French) via langlinks
2. Resolution + dedup: redirects resolved, one record per pageid, disambiguation
   / tiny pages dropped, content-hash dedup, resumable across runs.
3. Extraction per page: summary, full text (by section), infobox, tables,
   references (text + URLs), categories, links, external links, metadata.
4. Output (under <out>/):
     raw_documents/wikipedia/pages.jsonl           full structured records
     raw_documents/wikipedia/training_corpus.jsonl {"id","title","url","text",...}
     metadata/wikipedia_index.csv                  one row per page (+ resume state)

Install:   pip install requests beautifulsoup4 lxml
Run:       python wikipedia_finance_scraper.py --out finance_llm_dataset \
               --contact you@example.com --langs en --also-langs fr
Test run:  python wikipedia_finance_scraper.py --max-pages 50 --category-depth 1

Wikipedia text is CC BY-SA 4.0: keep the url/title/license fields for attribution.
"""
import argparse
import csv
import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

log = logging.getLogger("wikiscrape")

# --------------------------------------------------------------------------- #
# Seeds
# --------------------------------------------------------------------------- #
AFRICAN_COUNTRIES = [
    "Algeria", "Angola", "Benin", "Botswana", "Burkina Faso", "Burundi", "Cameroon",
    "Cape Verde", "the Central African Republic", "Chad", "the Comoros",
    "the Democratic Republic of the Congo", "the Republic of the Congo", "Djibouti",
    "Egypt", "Equatorial Guinea", "Eritrea", "Eswatini", "Ethiopia", "Gabon",
    "the Gambia", "Ghana", "Guinea", "Guinea-Bissau", "Ivory Coast", "Kenya",
    "Lesotho", "Liberia", "Libya", "Madagascar", "Malawi", "Mali", "Mauritania",
    "Mauritius", "Morocco", "Mozambique", "Namibia", "Niger", "Nigeria", "Rwanda",
    "São Tomé and Príncipe", "Senegal", "Seychelles", "Sierra Leone", "Somalia",
    "South Africa", "South Sudan", "Sudan", "Tanzania", "Togo", "Tunisia", "Uganda",
    "Zambia", "Zimbabwe",
]

COUNTRY_TITLE_TEMPLATES = [
    "Economy of {c}", "Banking in {c}", "Taxation in {c}", "Economic history of {c}",
    "List of banks in {c}", "Central Bank of {c}", "Bank of {c}",
]

COUNTRY_SEARCH_TEMPLATES = [
    "{c} central bank", "{c} stock exchange", "{c} banking sector",
    "{c} fintech mobile money", "{c} taxation", "{c} currency exchange rate",
    "{c} public debt", "{c} financial regulation",
]

SEED_TITLES = [
    # Africa: institutions, blocs, markets, currencies
    "African Development Bank", "Afreximbank", "African Union",
    "African Continental Free Trade Area", "East African Community",
    "Southern African Development Community", "Common Market for Eastern and Southern Africa",
    "Economic Community of West African States", "West African Economic and Monetary Union",
    "Central Bank of West African States", "Bank of Central African States",
    "Economic and Monetary Community of Central Africa", "CFA franc",
    "West African CFA franc", "Central African CFA franc", "Eco (currency)",
    "Bourse Régionale des Valeurs Mobilières", "Johannesburg Stock Exchange",
    "Nigerian Exchange Group", "Nairobi Securities Exchange", "Egyptian Exchange",
    "Casablanca Stock Exchange", "Ghana Stock Exchange", "Botswana Stock Exchange",
    "Stock exchanges in Africa", "M-Pesa", "Mobile banking", "Mobile money",
    "Economy of Africa", "Economic history of Africa", "Debt relief for Africa",
    "Heavily Indebted Poor Countries", "Structural adjustment",
    "Egyptian pound", "Nigerian naira", "South African rand", "Kenyan shilling",
    "Ghanaian cedi", "Moroccan dirham", "Ethiopian birr", "Tanzanian shilling",
    "Ugandan shilling", "Zambian kwacha", "Algerian dinar", "Tunisian dinar",
    "Mauritian rupee", "Botswana pula", "Rwandan franc", "Angolan kwanza",
    "Mozambican metical", "Zimbabwean dollar", "Malawian kwacha", "Namibian dollar",
    "South African Reserve Bank", "Central Bank of Nigeria", "Central Bank of Kenya",
    "Bank of Ghana", "Central Bank of Egypt", "Bank Al-Maghrib",
    "Standard Bank", "Ecobank", "Access Bank", "Attijariwafa Bank", "Absa Group",
    "Flutterwave", "Paystack", "Interswitch", "Chipper Cash", "Jumia",
    "Sovereign wealth fund", "Eurobond", "Microfinance", "Remittance",
    # Global finance
    "International Monetary Fund", "World Bank", "World Bank Group",
    "Bank for International Settlements", "Basel III", "Basel Accords",
    "Bretton Woods system", "Gold standard", "Fiat money", "Central bank",
    "Federal Reserve", "European Central Bank", "Bank of England", "Bank of Japan",
    "People's Bank of China", "Monetary policy", "Quantitative easing", "Inflation targeting",
    "Interest rate", "Yield curve", "Foreign exchange market", "Exchange rate",
    "Balance of payments", "Sovereign debt", "Bond (finance)", "Stock market",
    "Stock exchange", "Derivative (finance)", "Hedge fund", "Private equity",
    "Venture capital", "Exchange-traded fund", "Mutual fund", "Pension fund",
    "Capital asset pricing model", "Modern portfolio theory", "Efficient-market hypothesis",
    "Black–Scholes model", "Value at risk", "Credit rating agency", "Credit risk",
    "Financial regulation", "Financial crisis", "Great Depression", "2007–2008 financial crisis",
    "European debt crisis", "Asian financial crisis", "Latin American debt crisis",
    "Financial technology", "Cryptocurrency", "Bitcoin", "Blockchain", "Central bank digital currency",
    "Taxation", "Value-added tax", "Corporate tax", "Double taxation", "Tax haven",
    "Transfer pricing", "International Financial Reporting Standards", "Generally Accepted Accounting Principles",
    "OHADA", "Accounting", "Auditing", "Anti-money laundering", "Financial Action Task Force",
    "Development finance institution", "Foreign direct investment", "Official development assistance",
    "Paris Club", "Washington Consensus", "Keynesian economics", "Monetarism",
]

GENERIC_SEARCHES = [
    "African economy", "African banking", "African fintech", "African stock exchanges",
    "African currencies", "African central banks", "mobile money Africa",
    "microfinance Africa", "sovereign debt Africa", "financial inclusion Africa",
    "monetary union Africa", "development bank Africa", "taxation Africa",
    "financial regulation", "banking regulation", "monetary policy", "fiscal policy",
    "financial markets", "capital markets", "investment banking", "commercial bank",
    "central bank history", "financial crisis", "foreign exchange", "international finance",
    "financial instruments", "asset management", "insurance industry", "credit rating",
    "payment systems", "cryptocurrency regulation", "economic history", "public finance",
    "international monetary system", "development finance", "corporate finance",
    "financial accounting", "tax law", "stock market index", "commodity market",
]

SEED_CATEGORIES = [
    # Africa
    "Category:Economy of Africa", "Category:Banks of Africa", "Category:Banking in Africa",
    "Category:Central banks of Africa", "Category:Stock exchanges in Africa",
    "Category:Currencies of Africa", "Category:Financial services companies of Africa",
    "Category:Financial technology companies of Africa", "Category:Economic history of Africa",
    "Category:Taxation in Africa", "Category:Economic communities of Africa",
    "Category:Economy of West Africa", "Category:Economy of East Africa",
    "Category:Economy of Southern Africa", "Category:Economy of Central Africa",
    "Category:Economy of North Africa", "Category:Mobile banking",
    # Global
    "Category:Banking", "Category:Banks", "Category:Central banks", "Category:Financial markets",
    "Category:Financial regulation", "Category:Financial institutions", "Category:Financial crises",
    "Category:Financial economics", "Category:Monetary policy", "Category:Fiscal policy",
    "Category:Taxation", "Category:Investment", "Category:Investment banking",
    "Category:Currencies", "Category:Foreign exchange market", "Category:Stock exchanges",
    "Category:Bonds (finance)", "Category:Derivatives (finance)", "Category:Securities (finance)",
    "Category:Financial technology", "Category:Cryptocurrencies", "Category:Payment systems",
    "Category:Insurance", "Category:Microfinance", "Category:Development finance institutions",
    "Category:International finance", "Category:International monetary systems",
    "Category:International macroeconomics", "Category:Public finance", "Category:Government debt",
    "Category:Economic history", "Category:Financial accounting", "Category:Accounting",
    "Category:Auditing", "Category:Financial risk", "Category:Credit", "Category:Loans",
    "Category:Sovereign wealth funds", "Category:Pension funds", "Category:Hedge funds",
    "Category:Private equity", "Category:Venture capital", "Category:Mutual funds",
    "Category:Economic indicators", "Category:Inflation", "Category:Interest rates",
    "Category:International Monetary Fund", "Category:World Bank Group",
    "Category:Bretton Woods system", "Category:Money laundering",
]

# Categories we never descend into (prevents topic drift into people, media, sports...)
CATEGORY_EXCLUDE = re.compile(
    r"people|biograph|births|deaths|alumni|bankers|economists|businesspeople|"
    r"films|novels|television|albums|songs|video games|sport|football|olympic|"
    r"stubs|wikipedia|templates|navigational|redirects|disambiguation|"
    r"by country|by nationality|by city|by year|by decade|in popular culture|"
    r"fictional|museums|buildings|monuments|awards|organizations established|"
    r"establishments in|disestablishments in",
    re.I,
)

# Relevance keywords (title + short description + categories + lead paragraph)
KEYWORDS = [
    "financ", "bank", "monetary", "currency", "fiscal", "tax", "invest", "stock",
    "bond", "securit", "exchange", "econom", "fintech", "insurance", "credit", "loan",
    "debt", "inflation", "capital market", "microfinanc", "mobile money", "payment",
    "commodit", "imf", "world bank", "gdp", "audit", "accounting", "derivative",
    "hedge fund", "equity", "pension", "budget", "sovereign", "treasury", "remittance",
    "cryptocurrenc", "blockchain", "trade", "interest rate", "liquidity", "asset",
    "monnaie", "banque", "fiscal", "impôt", "bourse", "économi", "finance", "crédit",
]
KEYWORD_RE = [re.compile(k, re.I) for k in KEYWORDS]

STOP_SECTIONS = {
    "references", "external links", "see also", "notes", "further reading",
    "bibliography", "sources", "footnotes", "citations", "notes and references",
    "références", "liens externes", "voir aussi", "notes et références", "bibliographie",
    "annexes", "articles connexes", "sources et références",
}

NOISE_SELECTORS = [
    ".mw-editsection", "style", "script", ".navbox", ".navbox-styles", ".metadata",
    ".hatnote", ".sistersitebox", ".noprint", ".mw-empty-elt", "sup.reference",
    ".thumb", ".gallery", ".toc", "table.sidebar", ".shortdescription",
    ".mw-references-wrap", ".reflist", ".refbegin", ".authority-control", ".mw-cite-backlink",
]
NOISE_TABLE_CLASSES = ("navbox", "sidebar", "metadata", "ambox", "mbox", "vertical-navbox", "navbar")

# --------------------------------------------------------------------------- #
# API client
# --------------------------------------------------------------------------- #
class Wiki:
    def __init__(self, lang: str, user_agent: str, delay: float):
        self.lang = lang
        self.api = f"https://{lang}.wikipedia.org/w/api.php"
        self.session = requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.delay = delay
        self._lock = threading.Lock()
        self._last = 0.0

    def get(self, **params):
        params.update(format="json", formatversion=2, maxlag=5)
        for attempt in range(6):
            with self._lock:  # global throttle across threads
                wait = self.delay - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
            try:
                r = self.session.get(self.api, params=params, timeout=60)
                if r.status_code in (429, 503):
                    time.sleep(2 ** attempt * 2)
                    continue
                r.raise_for_status()
                data = r.json()
                err = data.get("error")
                if err:
                    if err.get("code") == "maxlag":
                        time.sleep(5)
                        continue
                    log.warning("API error %s for %s", err, {k: v for k, v in params.items() if k != "text"})
                    return None
                return data
            except (requests.RequestException, ValueError) as e:
                log.debug("retry %d: %s", attempt, e)
                time.sleep(2 ** attempt)
        return None


# --------------------------------------------------------------------------- #
# Candidate discovery
# --------------------------------------------------------------------------- #
def norm_title(t: str) -> str:
    return t.replace("_", " ").strip()


def category_members(wiki: Wiki, cat: str):
    cont = {}
    while True:
        d = wiki.get(action="query", list="categorymembers", cmtitle=cat, cmlimit=500,
                     cmtype="page|subcat", cmprop="title|type", **cont)
        if not d:
            return
        for m in d["query"]["categorymembers"]:
            yield m
        if "continue" not in d:
            return
        cont = d["continue"]


def crawl_categories(wiki, seeds, max_depth, max_cats):
    cand, seen = {}, set()
    queue = deque((c, 0) for c in seeds)
    while queue and len(seen) < max_cats:
        cat, depth = queue.popleft()
        if cat in seen:
            continue
        seen.add(cat)
        n_pages = 0
        for m in category_members(wiki, cat):
            if m["ns"] == 0:
                t = norm_title(m["title"])
                cand[t] = min(cand.get(t, 99), depth)
                n_pages += 1
            elif m["ns"] == 14 and depth < max_depth and not CATEGORY_EXCLUDE.search(m["title"]):
                queue.append((m["title"], depth + 1))
        log.info("category %-70s depth=%d pages=%d (total candidates %d)", cat[:70], depth, n_pages, len(cand))
    return cand


def search_titles(wiki, query, limit):
    out, offset = [], 0
    while len(out) < limit:
        d = wiki.get(action="query", list="search", srsearch=query, srnamespace=0,
                     srlimit=min(50, limit - len(out)), sroffset=offset, srprop="")
        if not d:
            break
        hits = d["query"]["search"]
        out += [norm_title(h["title"]) for h in hits]
        if "continue" not in d or not hits:
            break
        offset = d["continue"]["sroffset"]
    return out


def build_seed_candidates(wiki, args):
    cand = {}
    for t in SEED_TITLES:
        cand[t] = 0
    for c in AFRICAN_COUNTRIES:
        for tpl in COUNTRY_TITLE_TEMPLATES:
            cand[tpl.format(c=c)] = 0
    if not args.no_search:
        for q in GENERIC_SEARCHES:
            for t in search_titles(wiki, q, args.search_limit):
                cand.setdefault(t, 1)
        for c in AFRICAN_COUNTRIES:
            name = c.replace("the ", "", 1) if c.startswith("the ") else c
            for tpl in COUNTRY_SEARCH_TEMPLATES:
                for t in search_titles(wiki, tpl.format(c=name), args.country_search_limit):
                    cand.setdefault(t, 1)
        log.info("after searches: %d candidates", len(cand))
    return cand


# --------------------------------------------------------------------------- #
# Resolution (redirects, dedup, filtering)
# --------------------------------------------------------------------------- #
def resolve_titles(wiki, cand: dict):
    """Return {pageid: meta} with meta['depth'] = min depth of requesting titles."""
    metas = {}
    titles = list(cand)
    for i in range(0, len(titles), 50):
        chunk = titles[i:i + 50]
        d = wiki.get(action="query", titles="|".join(chunk), redirects=1,
                     prop="info|pageprops|description|revisions", rvprop="timestamp|ids",
                     inprop="url", ppprop="wikibase_item|disambiguation")
        if not d:
            continue
        q = d["query"]
        step1 = {x["from"]: x["to"] for x in q.get("normalized", [])}
        step2 = {x["from"]: x["to"] for x in q.get("redirects", [])}
        depth_by_final = {}
        for t in chunk:
            final = step2.get(step1.get(t, t), step1.get(t, t))
            depth_by_final[final] = min(depth_by_final.get(final, 99), cand[t])
        for p in q["pages"]:
            if p.get("missing") or p.get("invalid") or p.get("ns") != 0:
                continue
            props = p.get("pageprops", {})
            if "disambiguation" in props:
                continue
            rev = (p.get("revisions") or [{}])[0]
            pid = p["pageid"]
            depth = depth_by_final.get(p["title"], 99)
            if pid in metas:
                metas[pid]["depth"] = min(metas[pid]["depth"], depth)
                continue
            metas[pid] = {
                "pageid": pid, "title": p["title"], "length": p.get("length", 0),
                "url": p.get("fullurl"), "touched": p.get("touched"),
                "last_edit": rev.get("timestamp"), "revid": rev.get("revid"),
                "wikidata": props.get("wikibase_item"), "description": p.get("description"),
                "depth": depth,
            }
    return metas


# --------------------------------------------------------------------------- #
# HTML extraction
# --------------------------------------------------------------------------- #
WS = re.compile(r"\s+")


def clean(s: str) -> str:
    s = WS.sub(" ", s or "").strip()
    return re.sub(r"\s+([,.;:!?])", r"\1", s)


def to_int(v, default=1):
    try:
        return max(1, min(int(str(v).strip()), 50))
    except (ValueError, TypeError):
        return default


def parse_table(t):
    rows, span = [], {}
    for tr in t.find_all("tr"):
        pending = tr.find_all(["th", "td"], recursive=False)
        row, col = [], 0
        while pending or col in span:
            if col in span:
                txt, rem = span[col]
                row.append(txt)
                if rem <= 1:
                    del span[col]
                else:
                    span[col] = (txt, rem - 1)
                col += 1
                continue
            c = pending.pop(0)
            txt = clean(c.get_text(" ", strip=True))
            cs, rs = to_int(c.get("colspan")), to_int(c.get("rowspan"))
            for _ in range(cs):
                row.append(txt)
                if rs > 1:
                    span[col] = (txt, rs - 1)
                col += 1
        if any(row):
            rows.append(row)
    return rows


def table_to_markdown(tbl, max_rows=200):
    rows = tbl["rows"][:max_rows + 1]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    esc = lambda c: c.replace("|", "/")
    lines = ["| " + " | ".join(esc(c) for c in rows[0]) + " |",
             "|" + "---|" * width]
    lines += ["| " + " | ".join(esc(c) for c in r) + " |" for r in rows[1:]]
    return "\n".join(lines)


def extract_content(html: str):
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")
    root = soup.find("div", class_="mw-parser-output") or soup

    # references first (they get removed afterwards)
    references = []
    for i, li in enumerate(root.select("ol.references > li"), 1):
        urls = [a["href"] for a in li.find_all("a", href=True)
                if a["href"].startswith(("http://", "https://", "//")) and "wikipedia.org" not in a["href"]]
        text = clean(re.sub(r"^\s*\^\s*", "", li.get_text(" ", strip=True)))
        if text:
            references.append({"index": i, "text": text, "urls": sorted(set(urls))})

    # tables and infobox
    infobox, tables = {}, []
    top_tables = [t for t in root.find_all("table") if not t.find_parent("table")]
    for t in top_tables:
        classes = " ".join(t.get("class", []))
        if any(c in classes for c in NOISE_TABLE_CLASSES):
            t.decompose()
            continue
        if "infobox" in classes:
            for tr in t.find_all("tr"):
                th, td = tr.find("th"), tr.find("td")
                if th and td:
                    k = clean(th.get_text(" ", strip=True))
                    v = clean(td.get_text(" ", strip=True))
                    if k and v:
                        infobox[k] = v
            t.decompose()
            continue
        h = t.find_previous(["h2", "h3", "h4"])
        section = clean(h.get_text(" ", strip=True)) if h else "Lead"
        cap = t.find("caption")
        rows = parse_table(t)
        if len(rows) >= 2 and sum(len(r) for r in rows) >= 4:
            tables.append({
                "section": section,
                "caption": clean(cap.get_text(" ", strip=True)) if cap else "",
                "header": rows[0],
                "rows": rows[1:][:2000],
                "n_rows": len(rows) - 1,
            })
        t.decompose()
    for tbl in tables:
        tbl["markdown"] = table_to_markdown({"rows": [tbl["header"]] + tbl["rows"]})

    for sel in NOISE_SELECTORS:
        for el in root.select(sel):
            el.decompose()

    # sections
    sections, cur, skipping = [], {"heading": "Lead", "level": 1, "paras": []}, False
    for el in root.find_all(["h2", "h3", "h4", "p", "li", "blockquote"]):
        if el.name in ("h2", "h3", "h4"):
            title, lvl = clean(el.get_text(" ", strip=True)), int(el.name[1])
            if lvl == 2:
                skipping = title.lower() in STOP_SECTIONS
            if skipping:
                continue
            sections.append(cur)
            cur = {"heading": title, "level": lvl, "paras": []}
            continue
        if skipping:
            continue
        if el.name == "p" and el.find_parent(["li", "blockquote"]):
            continue
        if el.name == "li" and el.find_parent(["li", "blockquote"]):
            continue
        txt = clean(el.get_text(" ", strip=True))
        if txt:
            cur["paras"].append(("- " + txt) if el.name == "li" else txt)
    sections.append(cur)
    sections = [{"heading": s["heading"], "level": s["level"], "text": "\n".join(s["paras"])}
                for s in sections if s["paras"]]
    summary = next((s["text"] for s in sections if s["heading"] == "Lead"), "")
    return summary, sections, infobox, tables, references


def relevance(meta, categories, summary):
    blob = " ".join([meta["title"], meta.get("description") or "", " ".join(categories), summary[:1500]])
    hits = [k for k, rx in zip(KEYWORDS, KEYWORD_RE) if rx.search(blob)]
    return len(hits), hits


def fetch_record(wiki: Wiki, meta):
    d = wiki.get(action="parse", pageid=meta["pageid"], prop="text|categories|externallinks|links|langlinks|revid|displaytitle",
                 disableeditsection=1, disabletoc=1, disablelimitreport=1)
    if not d or "parse" not in d:
        return None
    p = d["parse"]
    summary, sections, infobox, tables, references = extract_content(p["text"])
    full_text = "\n\n".join(
        (("#" * max(2, s["level"]) + " " + s["heading"] + "\n") if s["heading"] != "Lead" else "") + s["text"]
        for s in sections
    )
    categories = [c["category"].replace("_", " ") for c in p.get("categories", []) if not c.get("hidden")]
    score, hits = relevance(meta, categories, summary)
    return {
        "pageid": meta["pageid"], "lang": wiki.lang, "title": meta["title"], "url": meta["url"],
        "wikidata_id": meta["wikidata"], "short_description": meta["description"],
        "revid": p.get("revid", meta["revid"]), "last_edit": meta["last_edit"],
        "length_bytes": meta["length"], "scraped_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "license": "CC BY-SA 4.0",
        "summary": summary, "full_text": full_text, "sections": sections,
        "infobox": infobox, "tables": tables, "references": references,
        "categories": categories,
        "external_links": sorted(set(p.get("externallinks", []))),
        "internal_links": sorted({norm_title(x["title"]) for x in p.get("links", []) if x.get("ns") == 0 and x.get("exists", True)}),
        "langlinks": {x["lang"]: x["title"] for x in p.get("langlinks", [])},
        "relevance_score": score, "matched_keywords": hits,
        "word_count": len(full_text.split()),
        "content_hash": hashlib.sha1(full_text.encode("utf-8")).hexdigest(),
    }


def training_text(rec):
    parts = [f"# {rec['title']}"]
    if rec["short_description"]:
        parts.append(rec["short_description"])
    parts.append(rec["full_text"])
    if rec["infobox"]:
        parts.append("## Key facts\n" + "\n".join(f"- {k}: {v}" for k, v in rec["infobox"].items()))
    for t in rec["tables"]:
        head = f"## Table: {t['caption'] or t['section']}"
        parts.append(head + "\n" + t["markdown"])
    return "\n\n".join(x for x in parts if x)


# --------------------------------------------------------------------------- #
# Output / state
# --------------------------------------------------------------------------- #
class Store:
    INDEX_COLS = ["lang", "pageid", "title", "url", "wikidata_id", "last_edit", "word_count",
                  "n_tables", "n_references", "n_categories", "relevance_score", "content_hash"]

    def __init__(self, out: Path):
        self.pages_dir = out / "raw_documents" / "wikipedia"
        self.meta_dir = out / "metadata"
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.meta_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.meta_dir / "wikipedia_index.csv"
        self.done, self.hashes, self.link_counter = set(), set(), Counter()
        new_index = not self.index_path.exists()
        if not new_index:
            with open(self.index_path, newline="", encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    self.done.add((row["lang"], int(row["pageid"])))
                    self.hashes.add(row["content_hash"])
            log.info("resuming: %d pages already collected", len(self.done))
        self.f_pages = open(self.pages_dir / "pages.jsonl", "a", encoding="utf-8", buffering=1)
        self.f_train = open(self.pages_dir / "training_corpus.jsonl", "a", encoding="utf-8", buffering=1)
        self.f_index = open(self.index_path, "a", newline="", encoding="utf-8", buffering=1)
        self.w_index = csv.DictWriter(self.f_index, fieldnames=self.INDEX_COLS)
        if new_index:
            self.w_index.writeheader()

    def add(self, rec):
        self.f_pages.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.f_train.write(json.dumps({
            "id": f"wiki-{rec['lang']}-{rec['pageid']}", "source": "wikipedia", "lang": rec["lang"],
            "title": rec["title"], "url": rec["url"], "license": rec["license"],
            "text": training_text(rec),
        }, ensure_ascii=False) + "\n")
        self.w_index.writerow({
            "lang": rec["lang"], "pageid": rec["pageid"], "title": rec["title"], "url": rec["url"],
            "wikidata_id": rec["wikidata_id"], "last_edit": rec["last_edit"], "word_count": rec["word_count"],
            "n_tables": len(rec["tables"]), "n_references": len(rec["references"]),
            "n_categories": len(rec["categories"]), "relevance_score": rec["relevance_score"],
            "content_hash": rec["content_hash"],
        })
        self.done.add((rec["lang"], rec["pageid"]))
        self.hashes.add(rec["content_hash"])
        self.link_counter.update(rec["internal_links"])

    def close(self):
        for f in (self.f_pages, self.f_train, self.f_index):
            f.close()


# --------------------------------------------------------------------------- #
# Collection round
# --------------------------------------------------------------------------- #
def collect(wiki: Wiki, cand: dict, store: Store, args, budget: int, force: bool = False):
    """Resolve candidates, fetch pages concurrently, filter, dedup, store. Returns #added."""
    if not cand or budget <= 0:
        return 0
    log.info("[%s] resolving %d candidate titles ...", wiki.lang, len(cand))
    metas = resolve_titles(wiki, cand)
    todo = [m for m in metas.values()
            if (wiki.lang, m["pageid"]) not in store.done and m["length"] >= args.min_bytes]
    todo.sort(key=lambda m: m["depth"])
    todo = todo[:budget]
    log.info("[%s] %d new pages to fetch (of %d resolved)", wiki.lang, len(todo), len(metas))
    added = skipped = 0
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(fetch_record, wiki, m): m for m in todo}
        for i, fut in enumerate(as_completed(futs), 1):
            m = futs[fut]
            try:
                rec = fut.result()
            except Exception as e:  # keep going on single-page failures
                log.warning("failed %s: %s", m["title"], e)
                continue
            if not rec or rec["word_count"] < args.min_words:
                skipped += 1
                continue
            trusted = force or m["depth"] <= args.trust_depth
            if not trusted and rec["relevance_score"] < args.min_score:
                skipped += 1
                continue
            if rec["content_hash"] in store.hashes:
                skipped += 1
                continue
            store.add(rec)
            added += 1
            if i % 25 == 0:
                log.info("[%s] %d/%d processed, %d added, %d skipped", wiki.lang, i, len(todo), added, skipped)
    log.info("[%s] round done: %d added, %d skipped", wiki.lang, added, skipped)
    return added


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="finance_llm_dataset")
    ap.add_argument("--contact", default="your-email@example.com",
                    help="Contact email, included in the User-Agent (Wikimedia policy)")
    ap.add_argument("--langs", default="en", help="Primary Wikipedia language editions, comma-separated")
    ap.add_argument("--also-langs", default="", help="Fetch counterpart pages in these languages via langlinks, e.g. fr")
    ap.add_argument("--max-pages", type=int, default=50000, help="Cap on pages per language")
    ap.add_argument("--category-depth", type=int, default=3)
    ap.add_argument("--max-categories", type=int, default=3000)
    ap.add_argument("--trust-depth", type=int, default=1,
                    help="Pages found at category depth <= this skip the relevance filter")
    ap.add_argument("--min-score", type=int, default=2, help="Min distinct finance keywords for non-trusted pages")
    ap.add_argument("--min-bytes", type=int, default=1500)
    ap.add_argument("--min-words", type=int, default=120)
    ap.add_argument("--expand-min-inlinks", type=int, default=0,
                    help="If >0: add pages linked from at least N collected pages (still relevance-filtered)")
    ap.add_argument("--expand-rounds", type=int, default=1)
    ap.add_argument("--search-limit", type=int, default=100, help="Results per generic search query")
    ap.add_argument("--country-search-limit", type=int, default=15)
    ap.add_argument("--no-search", action="store_true")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--delay", type=float, default=0.1, help="Min seconds between API requests")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    ua = f"FinanceLLMDatasetBuilder/1.0 (research; contact: {args.contact}) python-requests"
    store = Store(Path(args.out))
    try:
        for lang in [x.strip() for x in args.langs.split(",") if x.strip()]:
            wiki = Wiki(lang, ua, args.delay)
            cand = build_seed_candidates(wiki, args)
            cats = crawl_categories(wiki, SEED_CATEGORIES, args.category_depth, args.max_categories)
            for t, d in cats.items():
                cand[t] = min(cand.get(t, 99), d)
            log.info("[%s] total candidates: %d", lang, len(cand))
            total = collect(wiki, cand, store, args, args.max_pages)

            for r in range(args.expand_rounds if args.expand_min_inlinks > 0 else 0):
                known = {m for m in cand}
                new = {t: 99 for t, n in store.link_counter.items()
                       if n >= args.expand_min_inlinks and t not in known}
                if not new:
                    break
                log.info("[%s] link expansion round %d: %d candidates", lang, r + 1, len(new))
                cand.update(new)
                total += collect(wiki, new, store, args, args.max_pages - total)

            # counterpart pages in other languages
            for other in [x.strip() for x in args.also_langs.split(",") if x.strip() and x.strip() != lang]:
                titles = {}
                with open(store.pages_dir / "pages.jsonl", encoding="utf-8") as f:
                    for line in f:
                        rec = json.loads(line)
                        if rec["lang"] == lang and other in rec["langlinks"]:
                            titles[rec["langlinks"][other]] = 0
                log.info("[%s] %d counterpart titles for %s", lang, len(titles), other)
                collect(Wiki(other, ua, args.delay), titles, store, args, args.max_pages, force=True)
    except KeyboardInterrupt:
        log.warning("Interrupted. Progress is saved; re-run the same command to resume.")
    finally:
        store.close()
    log.info("Done. Output in %s", args.out)


if __name__ == "__main__":
    main()
