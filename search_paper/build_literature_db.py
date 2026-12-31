#!/usr/bin/env python3
"""
build_literature_db.py
======================
Builds a structured literature database for a thesis on
"Artificial Intelligence in the financial sector: African companies and
financial institutions".

HOW IT STAYS HONEST
-------------------
* Every record comes from a real API response (OpenAlex, Crossref, Semantic
  Scholar). Nothing is generated or "remembered" by a language model.
* Fields that an API cannot give reliably (Data, Main findings, Relevance) are
  NOT guessed: they are marked "[TO VERIFY]" and an abstract excerpt is
  provided so you can fill them after reading the paper.
* Classification (A/B/C), country, AI technology, financial application and
  methodology are keyword-based HEURISTICS on title+abstract. They are
  flagged as "auto" and must be checked manually.

USAGE
-----
    pip install requests pandas openpyxl
    python build_literature_db.py --email you@university.edu
    python build_literature_db.py --email you@university.edu --from-year 2010 --per-query 300
    python build_literature_db.py --sources openalex crossref   # skip Semantic Scholar

Optional: export S2_API_KEY=... for a higher Semantic Scholar rate limit.

OUTPUT
------
    literature_db.xlsx   (sheets: All, A_Direct, B_Indirect, C_Foundations, Queries_log)
    literature_db.csv    (UTF-8 with BOM, opens correctly in Excel)

NOT COVERED BY OPEN APIS (search these by hand, then add rows manually):
    JSTOR, ScienceDirect/SpringerLink/Wiley/Emerald full text (their metadata is
    largely reached through Crossref/OpenAlex), ResearchGate, IDEAS/RePEc
    (no open API), and the AfDB / World Bank / IMF / IFC / BIS / OECD sites
    (partly reached via OpenAlex/Crossref; check their repositories directly).
"""

import argparse
import html
import itertools
import os
import re
import sys
import time
import unicodedata
from collections import OrderedDict

import pandas as pd
import requests

# --------------------------------------------------------------------------
# 1. SEARCH QUERIES
# --------------------------------------------------------------------------

AI_TERMS = [
    "artificial intelligence",
    "machine learning",
    "deep learning",
    "natural language processing",
    "big data analytics",
]

AFRICA_TERMS = [
    "Africa",
    "Sub-Saharan Africa",
    "South Africa",
    "Nigeria",
    "Kenya",
    "Ghana",
    "Egypt",
    "Morocco",
    "Senegal",
    "Cote d'Ivoire",
    "Rwanda",
    "WAEMU UEMOA",
    "Ethiopia",
    "Tanzania",
    "Uganda",
]

FIN_TOPICS = [
    "banking",
    "fintech",
    "insurance",
    "microfinance",
    "credit scoring",
    "credit risk",
    "lending",
    "fraud detection",
    "anti-money laundering",
    "financial inclusion",
    "mobile money",
    "investment management",
    "portfolio optimization",
    "financial forecasting",
    "stock market prediction",
    "corporate governance",
    "risk management",
    "regtech compliance",
]

CORPORATE_TOPICS = [
    "firm performance",
    "firm productivity",
    "firm value",
    "profitability",
    "operational efficiency",
    "digital transformation",
    "SMEs",
    "technology adoption",
    "barriers adoption infrastructure regulation skills data",
]

# (query, tag) -- tag "foundation" lets a paper into Category C without an AI term
FOUNDATION_QUERIES = [
    "machine learning empirical asset pricing",
    "machine learning credit scoring survey",
    "deep learning financial time series forecasting",
    "artificial intelligence corporate finance",
    "artificial intelligence firm performance",
    "AI adoption firm productivity",
    "AI adoption firm value stock returns",
    "machine learning in finance review",
    "fintech lending machine learning",
    "algorithmic trading machine learning",
    "textual analysis finance natural language processing",
    "explainable AI credit risk",
    "AI corporate governance",
    "artificial intelligence risk management banks",
    "technology adoption diffusion model firms",
    "panel data econometrics firm performance",
    "difference-in-differences fintech",
    "financial inclusion mobile money econometric",
]


def build_queries():
    qs = OrderedDict()
    # AI x Africa (general)
    for ai, af in itertools.product(AI_TERMS[:3], AFRICA_TERMS):
        qs[f"{ai} {af} finance"] = "africa"
    # AI x Africa x finance topic (Africa-wide + key countries)
    for ft in FIN_TOPICS:
        for af in ["Africa", "South Africa", "Nigeria", "Kenya", "Ghana", "Egypt", "Morocco", "Senegal"]:
            qs[f"artificial intelligence machine learning {ft} {af}"] = "africa"
    # corporate / firm-level
    for ct in CORPORATE_TOPICS:
        for af in ["Africa", "South Africa", "Nigeria", "Kenya", "Ghana", "Egypt"]:
            qs[f"artificial intelligence {ct} {af}"] = "africa"
    # comparisons
    qs["AI adoption Africa developed economies comparative"] = "africa"
    qs["financial technology Africa versus developed markets machine learning"] = "africa"
    # international foundations
    for fq in FOUNDATION_QUERIES:
        qs[fq] = "foundation"
    # international AI x finance topics (no Africa)
    for ai, ft in itertools.product(["machine learning", "deep learning", "artificial intelligence"], FIN_TOPICS):
        qs[f"{ai} {ft}"] = "international"
    return qs


# --------------------------------------------------------------------------
# 2. CLASSIFICATION VOCABULARIES (regex, lower-case matching)
# --------------------------------------------------------------------------

def rx(words):
    return re.compile(r"\b(?:" + "|".join(words) + r")\b", re.I)


AI_RX = rx([
    r"artificial intelligence", r"\bAI\b", r"machine learning", r"deep learning",
    r"neural network\w*", r"random forest", r"gradient boosting", r"xgboost",
    r"support vector", r"natural language processing", r"\bNLP\b", r"large language model\w*",
    r"\bLLM\w*", r"chatbot\w*", r"robo-?advis\w+", r"algorithmic trading", r"text mining",
    r"big data", r"predictive analytics", r"data mining", r"reinforcement learning",
    r"generative AI", r"\bLSTM\b", r"explainable AI",
])

FIN_RX = rx([
    r"financ\w+", r"bank\w*", r"fintech", r"insur\w+", r"microfinanc\w+", r"credit",
    r"lending", r"loan\w*", r"fraud", r"money laundering", r"\bAML\b", r"investment",
    r"portfolio", r"stock\w*", r"equity", r"asset pricing", r"capital market\w*",
    r"mobile money", r"payment\w*", r"regtech", r"corporate governance", r"financial risk",
    r"firm value", r"profitab\w+", r"return on assets", r"tobin",
])

FIRM_RX = rx([
    r"firm\w*", r"compan\w+", r"enterprise\w*", r"\bSMEs?\b", r"business\w*", r"corporate",
    r"productivity", r"performance", r"digital transformation", r"technology adoption",
    r"operational efficiency",
])

AFRICA_COUNTRIES = [
    "Algeria", "Angola", "Benin", "Botswana", "Burkina Faso", "Burundi", "Cameroon",
    "Cape Verde", "Cabo Verde", "Central African Republic", "Chad", "Comoros", "Congo",
    "Cote d'Ivoire", "Côte d'Ivoire", "Ivory Coast", "Djibouti", "Egypt", "Equatorial Guinea",
    "Eritrea", "Eswatini", "Swaziland", "Ethiopia", "Gabon", "Gambia", "Ghana", "Guinea",
    "Guinea-Bissau", "Kenya", "Lesotho", "Liberia", "Libya", "Madagascar", "Malawi", "Mali",
    "Mauritania", "Mauritius", "Morocco", "Mozambique", "Namibia", "Niger", "Nigeria",
    "Rwanda", "Sao Tome", "Senegal", "Seychelles", "Sierra Leone", "Somalia", "South Africa",
    "South Sudan", "Sudan", "Tanzania", "Togo", "Tunisia", "Uganda", "Zambia", "Zimbabwe",
]
AFRICA_REGION_RX = rx([
    r"africa\w*", r"sub-?saharan", r"maghreb", r"west africa\w*", r"east africa\w*",
    r"southern africa\w*", r"north africa\w*", r"WAEMU", r"UEMOA", r"CEMAC", r"ECOWAS",
    r"SADC", r"COMESA", r"BRVM", r"JSE", r"m-?pesa",
] + [re.escape(c) for c in AFRICA_COUNTRIES])
COUNTRY_RX = {c: re.compile(r"\b" + re.escape(c) + r"\b", re.I) for c in AFRICA_COUNTRIES}

AI_TECH = OrderedDict([
    ("Deep learning / neural networks", rx([r"deep learning", r"neural network\w*", r"\bLSTM\b", r"\bCNN\b", r"transformer\w*"])),
    ("Tree ensembles / boosting", rx([r"random forest", r"gradient boosting", r"xgboost", r"lightgbm", r"decision tree\w*"])),
    ("Support vector / kernel", rx([r"support vector", r"\bSVM\b"])),
    ("NLP / text mining / LLM", rx([r"natural language processing", r"\bNLP\b", r"text mining", r"textual analysis", r"sentiment", r"large language model\w*", r"\bLLM\w*", r"chatbot\w*"])),
    ("Reinforcement learning", rx([r"reinforcement learning"])),
    ("Generative AI", rx([r"generative AI", r"ChatGPT"])),
    ("Robo-advisory / algorithmic trading", rx([r"robo-?advis\w+", r"algorithmic trading"])),
    ("Big data / predictive analytics", rx([r"big data", r"predictive analytics", r"data mining"])),
    ("General machine learning", rx([r"machine learning"])),
    ("General AI (adoption/strategy)", rx([r"artificial intelligence", r"\bAI\b"])),
])

FIN_APP = OrderedDict([
    ("Credit scoring / credit risk", rx([r"credit scor\w+", r"credit risk", r"default prediction", r"loan default", r"creditworth\w+"])),
    ("Lending / fintech credit", rx([r"lending", r"digital loan\w*", r"fintech credit", r"peer-to-peer"])),
    ("Fraud detection / AML", rx([r"fraud", r"money laundering", r"\bAML\b"])),
    ("Banking (general)", rx([r"bank\w*"])),
    ("Insurance", rx([r"insur\w+"])),
    ("Microfinance", rx([r"microfinanc\w+", r"microcredit"])),
    ("Financial inclusion / mobile money", rx([r"financial inclusion", r"mobile money", r"m-?pesa"])),
    ("Investment / portfolio / trading", rx([r"portfolio", r"asset pricing", r"algorithmic trading", r"robo-?advis\w+", r"investment"])),
    ("Forecasting / stock market", rx([r"forecast\w*", r"stock (?:market|price|return)\w*", r"volatility"])),
    ("Corporate finance / firm performance", rx([r"firm performance", r"firm value", r"profitab\w+", r"productivity", r"return on assets", r"corporate finance", r"capital structure"])),
    ("Governance / risk management / compliance", rx([r"corporate governance", r"risk management", r"regtech", r"compliance", r"regulat\w+"])),
    ("Fintech (general)", rx([r"fintech", r"financial technolog\w+"])),
])

METHODS = OrderedDict([
    ("Panel data / fixed effects", rx([r"panel data", r"fixed effects?", r"random effects?", r"\bGMM\b"])),
    ("Regression / econometrics", rx([r"regression", r"econometric\w*", r"\bOLS\b", r"logit", r"probit", r"instrumental variable\w*", r"difference-in-differences?", r"\bDID\b"])),
    ("Machine learning models", rx([r"random forest", r"neural network\w*", r"gradient boosting", r"xgboost", r"support vector", r"deep learning"])),
    ("Survey / questionnaire", rx([r"survey\w*", r"questionnaire\w*", r"structural equation", r"\bSEM\b", r"PLS-SEM"])),
    ("Qualitative / case study / interviews", rx([r"qualitative", r"case stud\w+", r"interview\w*", r"thematic analysis"])),
    ("Systematic / literature review", rx([r"systematic (?:literature )?review", r"literature review", r"bibliometric\w*", r"meta-analysis", r"scoping review"])),
    ("Event study / time series", rx([r"event study", r"time series", r"\bARIMA\b", r"\bGARCH\b", r"cointegration", r"\bVAR\b"])),
    ("Conceptual / theoretical", rx([r"conceptual framework", r"theoretical model", r"theory"])),
])

DATA_HINTS = OrderedDict([
    ("Firm-level data", rx([r"firm-level", r"listed (?:firms|companies)", r"annual reports?", r"enterprise surveys?", r"worldbank enterprise"])),
    ("Bank-level data", rx([r"bank-level", r"banks? data", r"commercial banks"])),
    ("Survey data", rx([r"survey", r"questionnaire", r"respondents"])),
    ("Market data", rx([r"stock market data", r"stock prices?", r"index returns?", r"daily returns?"])),
    ("Mobile/transaction data", rx([r"mobile money data", r"transaction data", r"call detail records?"])),
    ("Global Findex / macro data", rx([r"findex", r"world development indicators", r"cross-country"])),
])

PRIORITY_JOURNALS = [
    "journal of finance", "journal of financial economics", "review of financial studies",
    "journal of banking & finance", "journal of banking and finance", "journal of corporate finance",
    "financial management", "african finance journal", "african development review",
    "journal of african business", "african journal of economic and management studies",
    "african journal of business management", "journal of financial stability",
    "journal of international money and finance", "emerging markets review",
    "finance research letters", "international review of financial analysis",
    "research in international business and finance", "technological forecasting and social change",
    "journal of financial services research", "journal of empirical finance",
]
INSTITUTIONS = ["world bank", "international monetary fund", "imf", "african development bank",
                "afdb", "international finance corporation", "ifc", "bank for international settlements",
                "bis", "oecd", "ssrn", "repec", "nber", "cepr", "afdb group"]

# --------------------------------------------------------------------------
# 3. HELPERS
# --------------------------------------------------------------------------

UA = "thesis-literature-db/1.0"


def norm_doi(doi):
    if not doi:
        return ""
    d = doi.strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    return d


def norm_title(t):
    t = unicodedata.normalize("NFKD", (t or "")).encode("ascii", "ignore").decode()
    t = re.sub(r"<[^>]+>", " ", t.lower())
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def clean_abstract(a):
    if not a:
        return ""
    a = re.sub(r"<[^>]+>", " ", a)
    a = html.unescape(a)
    a = re.sub(r"^\s*abstract[:\s]*", "", a, flags=re.I)
    return re.sub(r"\s+", " ", a).strip()


def get_json(url, params=None, headers=None, retries=4, pause=1.0):
    headers = dict(headers or {})
    headers.setdefault("User-Agent", UA)
    for attempt in range(retries):
        try:
            r = requests.get(url, params=params, headers=headers, timeout=45)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(pause * (2 ** attempt) + 1)
                continue
            return None
        except requests.RequestException:
            time.sleep(pause * (2 ** attempt))
    return None


def blank_record():
    return dict(title="", authors="", year=None, source="", doi="", url="", abstract="",
                cited_by=0, type="", found_by=set(), queries=set(), tags=set(),
                pdf_url="", oa_url="", license="")


# --------------------------------------------------------------------------
# 4. SOURCE CONNECTORS
# --------------------------------------------------------------------------

def rebuild_openalex_abstract(inv):
    if not inv:
        return ""
    pos = {}
    for word, idxs in inv.items():
        for i in idxs:
            pos[i] = word
    return " ".join(pos[i] for i in sorted(pos))


def search_openalex(query, per_query, from_year, email):
    url = "https://api.openalex.org/works"
    cursor, got = "*", 0
    flt = f"from_publication_date:{from_year}-01-01,type:article|preprint|book-chapter|report|dissertation|book"
    while got < per_query:
        params = {
            "search": query, "filter": flt, "per-page": min(200, per_query - got),
            "cursor": cursor, "mailto": email,
            "select": "id,doi,title,publication_year,authorships,primary_location,"
                      "abstract_inverted_index,cited_by_count,type,best_oa_location,open_access",
        }
        data = get_json(url, params)
        if not data or not data.get("results"):
            break
        for w in data["results"]:
            rec = blank_record()
            rec["title"] = w.get("title") or ""
            rec["authors"] = "; ".join(
                a["author"]["display_name"] for a in (w.get("authorships") or [])
                if a.get("author") and a["author"].get("display_name"))
            rec["year"] = w.get("publication_year")
            loc = w.get("primary_location") or {}
            src = loc.get("source") or {}
            rec["source"] = src.get("display_name") or ""
            rec["doi"] = norm_doi(w.get("doi"))
            rec["url"] = (f"https://doi.org/{rec['doi']}" if rec["doi"]
                          else loc.get("landing_page_url") or w.get("id") or "")
            rec["abstract"] = clean_abstract(rebuild_openalex_abstract(w.get("abstract_inverted_index")))
            rec["cited_by"] = w.get("cited_by_count") or 0
            rec["type"] = w.get("type") or ""
            best = w.get("best_oa_location") or {}
            rec["pdf_url"] = best.get("pdf_url") or ""
            rec["oa_url"] = (w.get("open_access") or {}).get("oa_url") or best.get("landing_page_url") or ""
            rec["license"] = best.get("license") or ""
            rec["found_by"].add("OpenAlex")
            yield rec
            got += 1
        cursor = (data.get("meta") or {}).get("next_cursor")
        if not cursor:
            break
        time.sleep(0.15)


def search_crossref(query, per_query, from_year, email):
    url = "https://api.crossref.org/works"
    cursor, got = "*", 0
    while got < per_query:
        params = {
            "query.bibliographic": query, "rows": min(100, per_query - got), "cursor": cursor,
            "filter": f"from-pub-date:{from_year}-01-01",
            "select": "DOI,title,author,issued,container-title,URL,abstract,type,is-referenced-by-count",
            "mailto": email,
        }
        data = get_json(url, params)
        msg = (data or {}).get("message") or {}
        items = msg.get("items") or []
        if not items:
            break
        for it in items:
            rec = blank_record()
            rec["title"] = " ".join(it.get("title") or [])
            rec["authors"] = "; ".join(
                " ".join(filter(None, [a.get("given"), a.get("family")])) or a.get("name", "")
                for a in (it.get("author") or []))
            parts = ((it.get("issued") or {}).get("date-parts") or [[None]])[0]
            rec["year"] = parts[0] if parts else None
            rec["source"] = " ".join(it.get("container-title") or [])
            rec["doi"] = norm_doi(it.get("DOI"))
            rec["url"] = it.get("URL") or (f"https://doi.org/{rec['doi']}" if rec["doi"] else "")
            rec["abstract"] = clean_abstract(it.get("abstract"))
            rec["cited_by"] = it.get("is-referenced-by-count") or 0
            rec["type"] = it.get("type") or ""
            rec["found_by"].add("Crossref")
            yield rec
            got += 1
        cursor = msg.get("next-cursor")
        if not cursor:
            break
        time.sleep(0.2)


def search_semanticscholar(query, per_query, from_year, email):
    url = "https://api.semanticscholar.org/graph/v1/paper/search"
    key = os.environ.get("S2_API_KEY")
    headers = {"x-api-key": key} if key else {}
    offset, got = 0, 0
    per_query = min(per_query, 900)  # API hard limit ~1000
    while got < per_query:
        params = {
            "query": query, "offset": offset, "limit": min(100, per_query - got),
            "year": f"{from_year}-", "fields": "title,authors,year,venue,externalIds,url,abstract,citationCount,publicationTypes,openAccessPdf",
        }
        data = get_json(url, params, headers, pause=3.0)
        items = (data or {}).get("data") or []
        if not items:
            break
        for p in items:
            rec = blank_record()
            rec["title"] = p.get("title") or ""
            rec["authors"] = "; ".join(a.get("name", "") for a in (p.get("authors") or []))
            rec["year"] = p.get("year")
            rec["source"] = p.get("venue") or ""
            ext = p.get("externalIds") or {}
            rec["doi"] = norm_doi(ext.get("DOI"))
            rec["url"] = f"https://doi.org/{rec['doi']}" if rec["doi"] else (p.get("url") or "")
            rec["abstract"] = clean_abstract(p.get("abstract"))
            rec["cited_by"] = p.get("citationCount") or 0
            rec["type"] = ",".join(p.get("publicationTypes") or [])
            rec["pdf_url"] = (p.get("openAccessPdf") or {}).get("url") or ""
            rec["found_by"].add("SemanticScholar")
            yield rec
            got += 1
        offset += len(items)
        if not key:
            time.sleep(3.2)  # unauthenticated limit is strict
        else:
            time.sleep(1.1)


CONNECTORS = {
    "openalex": search_openalex,
    "crossref": search_crossref,
    "semanticscholar": search_semanticscholar,
}

# --------------------------------------------------------------------------
# 5. MERGE / DEDUP
# --------------------------------------------------------------------------

class Store:
    def __init__(self):
        self.by_doi, self.by_title, self.records = {}, {}, []

    def add(self, rec, query, tag, source_name):
        if not rec["title"]:
            return
        rec["queries"].add(query)
        rec["tags"].add(tag)
        d, t = rec["doi"], norm_title(rec["title"])
        existing = (self.by_doi.get(d) if d else None) or self.by_title.get(t)
        if existing is None:
            self.records.append(rec)
            if d:
                self.by_doi[d] = rec
            self.by_title[t] = rec
            return
        # merge into existing
        existing["found_by"] |= rec["found_by"]
        existing["queries"] |= rec["queries"]
        existing["tags"] |= rec["tags"]
        for f in ("authors", "source", "doi", "url", "abstract", "year", "type", "pdf_url", "oa_url", "license"):
            if not existing[f] and rec[f]:
                existing[f] = rec[f]
        if len(rec["abstract"]) > len(existing["abstract"]):
            existing["abstract"] = rec["abstract"]
        existing["cited_by"] = max(existing["cited_by"], rec["cited_by"])
        if existing["doi"]:
            self.by_doi[existing["doi"]] = existing


# --------------------------------------------------------------------------
# 6. ANNOTATION / CLASSIFICATION (heuristic)
# --------------------------------------------------------------------------

def first_hits(vocab, text, limit=3):
    hits = [name for name, r in vocab.items() if r.search(text)]
    return "; ".join(hits[:limit])


def annotate(rec):
    title, abs_ = rec["title"], rec["abstract"]
    text = f"{title}. {abs_}"
    has_ai = bool(AI_RX.search(text))
    has_fin = bool(FIN_RX.search(text))
    has_firm = bool(FIRM_RX.search(text))
    has_africa = bool(AFRICA_REGION_RX.search(text))
    foundation = "foundation" in rec["tags"]

    countries = [c for c, r in COUNTRY_RX.items() if r.search(text)]
    if countries:
        country = "; ".join(sorted(set(countries))[:6])
    elif has_africa:
        country = "Africa (general / unspecified)"
    else:
        country = "Non-Africa / international"

    # Category logic
    if has_ai and has_fin and has_africa:
        cat = "A"
    elif has_ai and has_africa and has_firm:
        cat = "B"
    elif (has_ai and has_fin) or (foundation and (has_fin or has_firm)):
        cat = "C"
    else:
        cat = ""  # irrelevant -> dropped

    # relevance score used only for ordering
    score = (3 if has_ai else 0) + (3 if has_fin else 0) + (4 if has_africa else 0) + (1 if has_firm else 0)
    src_l = (rec["source"] or "").lower()
    priority = any(j in src_l for j in PRIORITY_JOURNALS)
    inst = any(i in src_l for i in INSTITUTIONS)
    if priority:
        score += 2

    # verification flags
    flags = []
    if not rec["doi"]:
        flags.append("no DOI")
    if not rec["abstract"]:
        flags.append("no abstract (classification weak)")
    if not rec["authors"]:
        flags.append("no authors in metadata")
    if len(rec["found_by"]) == 1:
        flags.append("single-source record")
    status = "Metadata verified via API" + (" (check: " + ", ".join(flags) + ")" if flags else " (DOI present, multi-field)")

    excerpt = (abs_[:450] + "...") if len(abs_) > 450 else abs_

    return dict(
        Category=cat,
        Publication_year=rec["year"],
        Title=title,
        Authors=rec["authors"],
        Journal_source=rec["source"],
        DOI=rec["doi"],
        URL=rec["url"],
        Country_region=country + " [auto]",
        Research_topic=first_hits(FIN_APP, text, 2) or "[TO VERIFY]",
        AI_technology=(first_hits(AI_TECH, text, 3) if has_ai else "Not AI-specific / econometric foundation") + " [auto]",
        Financial_application=(first_hits(FIN_APP, text, 3) or "[TO VERIFY]") + " [auto]",
        Data=(first_hits(DATA_HINTS, text, 2) or "[TO VERIFY]") + " [hint only - read paper]",
        Methodology=(first_hits(METHODS, text, 3) or "[TO VERIFY]") + " [auto]",
        Main_findings="[TO VERIFY - read paper]",
        Relevance_to_thesis="[TO COMPLETE]",
        Abstract_excerpt=excerpt,
        Doc_type=rec["type"],
        Cited_by=rec["cited_by"],
        PDF_URL=rec["pdf_url"],
        OA_URL=rec["oa_url"],
        License=rec["license"],
        Priority_journal="Yes" if priority else "",
        Institutional_or_WP="Yes" if (inst or rec["type"] in ("report", "preprint", "posted-content", "dissertation")) else "",
        Found_in=", ".join(sorted(rec["found_by"])),
        Verification_status=status,
        _score=score,
    )


# --------------------------------------------------------------------------
# 7. MAIN
# --------------------------------------------------------------------------

def select_top(df, total, quota):
    """Keep the best `total` papers, split across categories A/B/C by `quota` (percent)."""
    shares = [float(x) for x in quota.split(",")]
    tot = sum(shares)
    caps = {c: int(round(total * sh / tot)) for c, sh in zip("ABC", shares)}
    df = df.sort_values(["_score", "Cited_by"], ascending=False)
    kept = pd.concat([df[df["Category"] == c].head(caps[c]) for c in "ABC"])
    if len(kept) < total:  # refill unused slots with the best remaining papers
        kept = pd.concat([kept, df.drop(kept.index).head(total - len(kept))])
    return kept.head(total)


# ---------------------------- full text (PDF) -----------------------------

def unpaywall_lookup(doi, email):
    """Legal open-access copy lookup. Returns (pdf_url, license)."""
    data = get_json(f"https://api.unpaywall.org/v2/{doi}", {"email": email}, retries=2)
    best = (data or {}).get("best_oa_location") or {}
    return best.get("url_for_pdf") or "", best.get("license") or ""


def download_pdf(url, dest, max_mb=40):
    try:
        r = requests.get(url, headers={"User-Agent": UA, "Accept": "application/pdf"},
                         timeout=60, stream=True, allow_redirects=True)
        if r.status_code != 200:
            return f"HTTP {r.status_code}"
        buf, size = bytearray(), 0
        for chunk in r.iter_content(65536):
            buf += chunk
            size += len(chunk)
            if size > max_mb * 1024 * 1024:
                return "too large"
        if bytes(buf[:5]) != b"%PDF-":
            return "not a PDF (landing page / paywall)"
        with open(dest, "wb") as f:
            f.write(buf)
        return "ok"
    except requests.RequestException as e:
        return f"error: {type(e).__name__}"


def extract_text(path):
    """PyMuPDF if installed (better), otherwise pypdf."""
    text = ""
    try:
        import fitz  # PyMuPDF
        with fitz.open(path) as doc:
            text = "\n".join(page.get_text() for page in doc)
    except ImportError:
        try:
            from pypdf import PdfReader
            text = "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
        except Exception:
            text = ""
    except Exception:
        text = ""
    text = text.replace("\x00", "")
    text = re.sub(r"-\n(?=[a-z])", "", text)          # join hyphenated line breaks
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def training_note(lic):
    l = (lic or "").lower()
    if l.startswith("cc-by") or l.startswith("cc0") or "public-domain" in l:
        return "Open licence - still verify exact terms (attribution, NC/ND clauses)"
    if l:
        return f"Licence '{lic}' - check that it allows text/data mining and model training"
    return "No licence info - rights unclear; confirm before using for training"


def fetch_fulltext(df, base_dir, email, min_chars, use_unpaywall):
    pdf_dir = os.path.join(base_dir, "pdfs")
    txt_dir = os.path.join(base_dir, "texts")
    os.makedirs(pdf_dir, exist_ok=True)
    os.makedirs(txt_dir, exist_ok=True)
    pdf_files, txt_files, chars, status, lic_out, url_out, notes = [], [], [], [], [], [], []
    n = len(df)
    for i, (_, row) in enumerate(df.iterrows(), 1):
        pid, url, lic = row["Paper_ID"], row.get("PDF_URL") or "", row.get("License") or ""
        if not url and use_unpaywall and row.get("DOI"):
            url, lic2 = unpaywall_lookup(row["DOI"], email)
            lic = lic or lic2
            time.sleep(0.1)
        pdf_path, txt_path, nchar, st = "", "", 0, ""
        if not url:
            st = "no open-access PDF found (paywalled / not indexed) - add manually if you have rights"
        else:
            dest = os.path.join(pdf_dir, f"{pid}.pdf")
            res = download_pdf(url, dest)
            if res != "ok":
                st = f"download failed: {res}"
            else:
                pdf_path = dest
                text = extract_text(dest)
                nchar = len(text)
                if nchar < min_chars:
                    st = f"PDF saved, little text ({nchar} chars) - probably scanned, needs OCR"
                else:
                    txt_path = os.path.join(txt_dir, f"{pid}.txt")
                    with open(txt_path, "w", encoding="utf-8") as f:
                        f.write(text)
                    st = "ok"
            time.sleep(1.0)
        pdf_files.append(pdf_path); txt_files.append(txt_path); chars.append(nchar)
        status.append(st); lic_out.append(lic); url_out.append(url); notes.append(training_note(lic))
        print(f"  [{i}/{n}] {pid}: {st}")
    df = df.copy()
    df["PDF_URL"], df["License"] = url_out, lic_out
    df["PDF_file"], df["Text_file"], df["Text_chars"] = pdf_files, txt_files, chars
    df["FullText_status"], df["Training_use_note"] = status, notes
    return df


def write_jsonl(df, path):
    import json
    n = 0
    with open(path, "w", encoding="utf-8") as out:
        for _, r in df.iterrows():
            if not r.get("Text_file"):
                continue
            with open(r["Text_file"], encoding="utf-8") as f:
                text = f.read()
            out.write(json.dumps({
                "paper_id": r["Paper_ID"], "category": r["Category"], "title": r["Title"],
                "authors": r["Authors"], "year": None if pd.isna(r["Publication_year"]) else int(r["Publication_year"]),
                "journal": r["Journal_source"], "doi": r["DOI"], "url": r["URL"],
                "country_region": r["Country_region"], "license": r["License"],
                "source_pdf_url": r["PDF_URL"], "text": text,
            }, ensure_ascii=False) + "\n")
            n += 1
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--email", required=True, help="Your email (OpenAlex/Crossref polite pool)")
    ap.add_argument("--from-year", type=int, default=2015, help="Earliest publication year (default 2015)")
    ap.add_argument("--per-query", type=int, default=100, help="Max results per query per source")
    ap.add_argument("--sources", nargs="+", default=["openalex", "crossref", "semanticscholar"],
                    choices=list(CONNECTORS))
    ap.add_argument("--max-queries", type=int, default=0, help="Limit number of queries (0 = all; useful for tests)")
    ap.add_argument("--max-total", type=int, default=0,
                    help="Keep only the best N papers overall (0 = keep everything), e.g. 300")
    ap.add_argument("--quota", default="50,25,25",
                    help="Share of --max-total for categories A,B,C in percent (default 50,25,25). "
                         "Unused slots in one category are refilled with the best remaining papers.")
    ap.add_argument("--download-pdfs", action="store_true",
                    help="Download open-access PDFs (OpenAlex/Semantic Scholar/Unpaywall) and extract text")
    ap.add_argument("--pdf-dir", default="fulltext", help="Folder for pdfs/ and texts/ (default: fulltext)")
    ap.add_argument("--min-chars", type=int, default=1500, help="Min extracted characters to keep a text")
    ap.add_argument("--no-unpaywall", action="store_true", help="Do not query Unpaywall for missing PDFs")
    ap.add_argument("--out", default="literature_db", help="Output file prefix")
    ap.add_argument("--include-unclassified", action="store_true", help="Keep records that match no category")
    args = ap.parse_args()

    queries = build_queries()
    items = list(queries.items())
    if args.max_queries:
        items = items[: args.max_queries]
    print(f"{len(items)} queries x {len(args.sources)} sources (per-query cap {args.per_query})")

    store, log = Store(), []
    for qi, (q, tag) in enumerate(items, 1):
        for sname in args.sources:
            n = 0
            try:
                for rec in CONNECTORS[sname](q, args.per_query, args.from_year, args.email):
                    store.add(rec, q, tag, sname)
                    n += 1
            except Exception as e:  # keep going on any single failure
                print(f"  ! {sname} failed on '{q}': {e}", file=sys.stderr)
            log.append(dict(Query=q, Tag=tag, Source=sname, Records_returned=n))
        print(f"[{qi}/{len(items)}] {q[:70]:70s} unique so far: {len(store.records)}")

    rows = [annotate(r) for r in store.records]
    df = pd.DataFrame(rows)
    if df.empty:
        print("No records retrieved. Check your internet connection / API access.")
        return
    if not args.include_unclassified:
        df = df[df["Category"] != ""]

    if args.max_total and len(df) > args.max_total:
        df = select_top(df, args.max_total, args.quota)
        print(f"Kept the best {len(df)} papers (cap --max-total {args.max_total}).")

    df = df.sort_values(["Category", "_score", "Cited_by"], ascending=[True, False, False]).reset_index(drop=True)
    df.insert(0, "Paper_ID", [f"P{i:04d}" for i in range(1, len(df) + 1)])
    df = df.drop(columns=["_score"])

    if args.download_pdfs:
        print(f"\nDownloading open-access PDFs for {len(df)} papers ...")
        df = fetch_fulltext(df, args.pdf_dir, args.email, args.min_chars, not args.no_unpaywall)
        n_ok = write_jsonl(df, f"{args.out}_fulltext.jsonl")
        print(f"Full text obtained for {n_ok}/{len(df)} papers -> {args.out}_fulltext.jsonl")

    cat_names = {"A": "A_Direct", "B": "B_Indirect", "C": "C_Foundations"}
    with pd.ExcelWriter(f"{args.out}.xlsx", engine="openpyxl") as xw:
        df.to_excel(xw, sheet_name="All", index=False)
        for c, sheet in cat_names.items():
            df[df["Category"] == c].to_excel(xw, sheet_name=sheet, index=False)
        pd.DataFrame(log).to_excel(xw, sheet_name="Queries_log", index=False)
        for ws in xw.book.worksheets:
            ws.freeze_panes = "A2"
            for col, width in zip("ABCDEFGHIJ", (9, 9, 12, 60, 40, 35, 28, 45, 24, 24)):
                ws.column_dimensions[col].width = width
    df.to_csv(f"{args.out}.csv", index=False, encoding="utf-8-sig")

    print("\nDone.")
    print(df["Category"].value_counts().to_string())
    print(f"Total unique records: {len(df)}  ->  {args.out}.xlsx / {args.out}.csv")
    print("Reminder: fields tagged [auto]/[TO VERIFY] are heuristics - confirm by reading each paper.")


if __name__ == "__main__":
    main()