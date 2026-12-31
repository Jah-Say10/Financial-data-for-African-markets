#!/usr/bin/env python3
"""
Finance textbook collector for an African + global finance LLM dataset.

Collects METADATA from legitimate APIs/catalogues only, never invents missing
fields or links, deduplicates, tags licence / reuse / AI-training status, and
exports CSV, JSON, JSONL, SQLite, XLSX plus per-subject files and reports.
PDFs are downloaded only when --download is set AND the licence allows reuse.

Usage:
  pip install requests openpyxl
  python collect_finance_books.py --limit 500 --out out --email you@example.com
  python collect_finance_books.py --limit 0 --download --verify   # 0 = unlimited

Sources: OpenStax, Open Textbook Library, OAPEN/DOAB, World Bank Documents &
Reports, Crossref (commercial + OA metadata), Open Library / Internet Archive.
Optional: --email also enables Unpaywall checks for DOIs.
"""
import argparse, csv, json, re, sqlite3, sys, time
from dataclasses import dataclass, field, asdict, fields
from pathlib import Path
from collections import Counter, defaultdict
import requests

# --------------------------------------------------------------------------- #
# Topics (African first so they win when a limit is set)
# --------------------------------------------------------------------------- #
AFRICAN_QUERIES = [
    "African finance", "banking in Africa", "African financial markets",
    "African stock exchanges", "mobile money Africa", "fintech Africa",
    "financial inclusion Africa", "microfinance Africa", "African economic development",
    "corporate finance Africa", "entrepreneurship Africa", "private equity Africa",
    "venture capital Africa", "accounting Africa", "OHADA accounting SYSCOHADA",
    "comptabilité OHADA", "finance d'entreprise Afrique", "economie africaine",
    "monetary policy Africa", "insurance Africa", "development finance Africa",
    "Nigeria finance", "Kenya finance", "South Africa finance", "Ghana finance",
    "Senegal economie", "Francophone Africa banque", "WAEMU BCEAO monetary union",
    "African Development Bank", "public finance Africa", "SMEs financing Africa",
]
GLOBAL_QUERIES = [
    "corporate finance", "financial management", "financial accounting",
    "managerial accounting", "auditing", "financial reporting IFRS", "microeconomics",
    "macroeconomics", "principles of economics", "money and banking", "financial markets",
    "investments portfolio management", "fixed income bonds", "derivatives options futures",
    "private equity venture capital", "financial mathematics", "valuation",
    "risk management", "actuarial science", "insurance", "fintech", "business finance",
    "international finance", "econometrics finance", "development economics",
]

COUNTRIES = ["africa", "african", "afrique", "nigeria", "kenya", "ghana", "senegal", "south africa",
    "ethiopia", "tanzania", "uganda", "rwanda", "zambia", "zimbabwe", "botswana", "namibia", "malawi",
    "mozambique", "morocco", "maroc", "tunisia", "tunisie", "egypt", "algeria", "algérie", "cameroon",
    "cameroun", "ivory coast", "côte d'ivoire", "mali", "burkina", "niger", "benin", "bénin", "togo",
    "guinea", "guinée", "gabon", "congo", "madagascar", "mauritius", "sierra leone", "liberia",
    "sahel", "waemu", "uemoa", "ecowas", "cemac", "ohada", "sadc", "sadc", "comesa"]

SUBJECTS = [  # ordered: first match wins
    ("Insurance & Actuarial Science", ["insurance", "actuar", "assurance"]),
    ("Accounting & Auditing", ["accounting", "audit", "financial reporting", "ifrs", "ohada", "syscohada",
                               "bookkeeping", "comptab"]),
    ("Banking, Fintech & Mobile Money", ["bank", "banque", "fintech", "mobile money", "microfinance",
                                         "payment", "financial inclusion", "monetary", "central bank"]),
    ("Financial Markets & Investment", ["stock", "bond", "portfolio", "securities", "capital market",
                                        "derivative", "investment", "private equity", "venture capital",
                                        "bourse", "equity"]),
    ("Corporate Finance & Valuation", ["corporate finance", "financial management", "valuation",
                                       "capital budgeting", "financial mathematics", "risk management",
                                       "financial analysis", "finance d'entreprise"]),
    ("Economics", ["economics", "economic", "econom", "macro", "micro", "development", "trade", "fiscal"]),
    ("Business & Entrepreneurship", ["entrepreneur", "business", "management", "sme", "small and medium"]),
    ("General Finance", ["finance", "financial", "financ"]),
]

# --------------------------------------------------------------------------- #
@dataclass
class Book:
    title: str = ""
    authors: str = ""
    year: str = ""
    edition: str = ""
    publisher: str = ""
    isbn: str = ""
    doi: str = ""
    language: str = ""
    description: str = ""
    subject: str = ""
    subtopics: str = ""
    academic_level: str = ""
    geo_focus: str = ""
    access_status: str = "unknown"       # open_access | commercial | unknown
    license: str = ""
    license_url: str = ""
    source_name: str = ""
    source_url: str = ""
    pdf_url: str = ""
    fulltext_url: str = ""
    reuse_allowed: str = "unknown"       # yes | conditional | no | unknown
    ai_training_status: str = "unknown"  # permitted | conditional | not_permitted | unknown
    verified: str = ""                   # "" | ok | failed
    also_found_in: str = ""
    local_file: str = ""

COLS = [f.name for f in fields(Book)]

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def norm(s): return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()

def clean(s):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", s or "")).strip()

def isbn13(raw):
    d = re.sub(r"[^0-9Xx]", "", raw or "").upper()
    if len(d) == 13 and d.isdigit(): return d
    if len(d) == 10:
        core = "978" + d[:9]
        chk = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
        return core + str(chk)
    return ""

def classify(*texts):
    t = " ".join(texts).lower()
    for name, kws in SUBJECTS:
        if any(k in t for k in kws): return name
    return ""

def geo(*texts):
    t = " ".join(texts).lower()
    hits = sorted({c.title() for c in COUNTRIES if re.search(r"\b" + re.escape(c) + r"\b", t)})
    return ("Africa: " + ", ".join(hits)) if hits else "Global/unspecified"

def licence_policy(lic):
    """Heuristic only. Confirm with the licence text / a lawyer before training."""
    l = (lic or "").lower()
    if not l: return "unknown", "unknown"
    if "all rights reserved" in l:
        return "no", "not_permitted"
    if "cc0" in l or "public domain" in l or "publicdomain" in l:
        return "yes", "permitted"
    if "creativecommons" in l or "cc by" in l or "cc-by" in l:
        if any(x in l for x in ["-nc", "nc-", " nc", "by-nd", "-nd", "-sa", "by-sa"]):
            return "conditional", "conditional"
        return "yes", "permitted"
    return "unknown", "unknown"

ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

def finish(b: Book):
    for f in COLS:
        v = getattr(b, f)
        setattr(b, f, ILLEGAL.sub("", v if isinstance(v, str) else str(v)))
    b.title, b.description = clean(b.title), clean(b.description)[:2000]
    b.isbn = ";".join(filter(None, dict.fromkeys(isbn13(x) for x in re.split(r"[;,\s]+", b.isbn) if x)))
    b.doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", b.doi or "", flags=re.I).lower()
    b.subject = b.subject or classify(b.title, b.subtopics, b.description)
    b.geo_focus = geo(b.title, b.subtopics, b.description)
    b.reuse_allowed, b.ai_training_status = licence_policy(b.license or b.license_url)
    if b.access_status == "open_access" and not b.license and not b.license_url:
        b.reuse_allowed = b.ai_training_status = "unknown"
    return b

class Http:
    def __init__(self, email):
        self.email, self.fails = email, Counter()
        self.s = requests.Session()
        self.s.headers["User-Agent"] = f"FinanceBookCollector/1.0 (mailto:{email or 'unset'})"
    def get(self, url, params=None, tries=3, headers=None, **kw):
        host = re.sub(r"^https?://([^/]+).*", r"\1", url)
        if self.fails[host] >= 5: return None          # host looks blocked: stop hammering it
        for i in range(tries):
            try:
                r = self.s.get(url, params=params, headers=headers, timeout=30, **kw)
                if r.status_code == 429: time.sleep(5 * (i + 1)); continue
                if r.status_code in (400, 401, 403, 404):  # not retryable
                    self.fails[host] += 1
                    print(f"   ! {r.status_code} {url[:60]}… {r.text[:150]!r}", file=sys.stderr)
                    return None
                r.raise_for_status(); time.sleep(0.4); self.fails[host] = 0; return r
            except requests.RequestException as e:
                if i == tries - 1:
                    self.fails[host] += 1; print(f"   ! {url[:70]}… {e}", file=sys.stderr)
                time.sleep(2 * (i + 1))
        return None

# --------------------------------------------------------------------------- #
# Sources. Each yields Book objects; fields that are not in the response stay empty.
# --------------------------------------------------------------------------- #
FIN_RE = re.compile(r"financ|account|audit|econom|bank|invest|insur|actuar|business|entrepreneur|"
                    r"market|monetary|fintech|ohada|comptab|banque", re.I)

def src_openstax(h, _q, cap):
    r = h.get("https://openstax.org/apps/cms/api/v2/pages/", {"type": "books.Book", "fields": "*", "limit": 200})
    for it in (r.json().get("items", []) if r else []):
        txt = " ".join(str(it.get(k, "")) for k in ("title", "description", "subjects"))
        if not FIN_RE.search(txt): continue
        yield Book(title=it.get("title", ""), authors="OpenStax", publisher="OpenStax, Rice University",
                   description=it.get("description", ""), year=str(it.get("publish_date", ""))[:4],
                   language="en", academic_level="Undergraduate (verify)", access_status="open_access",
                   license=it.get("license_name", ""), license_url=it.get("license_url", ""),
                   source_name="OpenStax", source_url=it.get("webview_link", "") or it.get("book_url", ""),
                   pdf_url=it.get("high_resolution_pdf_url", "") or it.get("low_resolution_pdf_url", "") or it.get("pdf_url", ""),
                   subtopics=str(it.get("subjects", "")))

_otl_cache = {}
def src_otl(h, q, cap):
    if "all" not in _otl_cache:
        r = h.get("https://open.umn.edu/opentextbooks/textbooks.json")
        d = r.json() if r else []
        _otl_cache["all"] = d.get("data", d) if isinstance(d, dict) else d
    words = [w for w in norm(q).split() if len(w) > 3]
    n = 0
    for it in _otl_cache["all"]:
        subs = ", ".join(s.get("name", "") if isinstance(s, dict) else str(s) for s in it.get("subjects", []) or [])
        txt = f'{it.get("title","")} {it.get("description","")} {subs}'.lower()
        if not (FIN_RE.search(txt) and any(w in txt for w in words)): continue
        fmts = it.get("formats") or []
        pdf = next((f.get("url", "") for f in fmts if isinstance(f, dict) and "pdf" in str(f.get("format", "")).lower()), "")
        lic = it.get("license") or {}
        yield Book(title=it.get("title", ""), authors="; ".join(c.get("name", "") for c in it.get("contributors", []) or [] if isinstance(c, dict)),
                   year=str(it.get("copyright_year", "") or ""), publisher=str(it.get("publisher", "") or ""),
                   isbn=str(it.get("isbn13", "") or it.get("isbn", "") or ""), description=it.get("description", ""),
                   subtopics=subs, access_status="open_access",
                   license=lic.get("name", "") if isinstance(lic, dict) else str(lic),
                   source_name="Open Textbook Library", source_url=it.get("url", ""), pdf_url=pdf)
        n += 1
        if n >= cap: return

def src_oapen(h, q, cap):
    off = 0
    while off < cap:
        r = h.get("https://library.oapen.org/rest/search", {"query": q, "expand": "metadata,bitstreams", "limit": 50, "offset": off},
                  headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
                           "Accept": "application/json"})
        items = r.json() if r else []
        if not items: return
        for it in items:
            md = defaultdict(list)
            for m in it.get("metadata", []): md[m.get("key")].append(m.get("value"))
            pdf = ""
            for b in it.get("bitstreams", []) or []:
                if b.get("bundleName") == "ORIGINAL" and "pdf" in str(b.get("mimeType", "")).lower():
                    pdf = "https://library.oapen.org" + b.get("retrieveLink", ""); break
            lic = (md.get("dc.rights.uri") or md.get("dc.rights") or [""])[0]
            yield Book(title=(md.get("dc.title") or [it.get("name", "")])[0],
                       authors="; ".join(md.get("dc.contributor.author", []) + md.get("dc.contributor.editor", [])),
                       year=(md.get("dc.date.issued") or [""])[0][:4], publisher=(md.get("publisher.name") or md.get("dc.publisher") or [""])[0],
                       isbn=";".join(md.get("oapen.relation.isbn", []) + md.get("dc.identifier.isbn", [])),
                       doi=(md.get("oapen.identifier.doi") or md.get("dc.identifier.doi") or [""])[0],
                       language=(md.get("dc.language") or [""])[0], description=(md.get("dc.description.abstract") or [""])[0],
                       subtopics="; ".join(md.get("dc.subject.other", [])), access_status="open_access",
                       license=lic, license_url=lic if lic.startswith("http") else "", source_name="OAPEN/DOAB",
                       source_url=f'https://library.oapen.org/handle/{it.get("handle","")}', pdf_url=pdf)
        off += 50

def src_worldbank(h, q, cap):
    off = 0
    while off < cap:
        r = h.get("https://search.worldbank.org/api/v3/wds", {"format": "json", "qterm": q, "rows": 50, "os": off,
                  "fl": "display_title,docdt,pdfurl,txturl,url,docty,lang_exact,authors,abstracts,count"})
        docs = (r.json().get("documents", {}) if r else {})
        docs = {k: v for k, v in docs.items() if isinstance(v, dict)}
        if not docs: return
        for v in docs.values():
            au = v.get("authors", {})
            au = "; ".join(a.get("author", "") for a in au.values()) if isinstance(au, dict) else ""
            ab = v.get("abstracts", {}); ab = ab.get("cdata!", "") if isinstance(ab, dict) else ""
            yield Book(title=v.get("display_title", ""), authors=au, year=str(v.get("docdt", ""))[:4],
                       publisher="World Bank", language=str(v.get("lang_exact", "")), description=ab,
                       subtopics=str(v.get("docty", "")), access_status="open_access",
                       source_name="World Bank Documents & Reports", source_url=v.get("url", ""),
                       pdf_url=v.get("pdfurl", ""), fulltext_url=v.get("txturl", ""))
        off += 50

def src_crossref(h, q, cap):
    cursor, n = "*", 0
    while n < cap:
        r = h.get("https://api.crossref.org/works", {"query.bibliographic": q, "rows": 100, "cursor": cursor,
                  "filter": "type:book,type:monograph,type:edited-book,type:reference-book",
                  **({"mailto": h.email} if h.email else {})})
        m = r.json().get("message", {}) if r else {}
        items = m.get("items", [])
        if not items: return
        for it in items:
            lic = next((l.get("URL", "") for l in it.get("license", []) if "creativecommons" in l.get("URL", "")), "")
            pdf = next((l.get("URL", "") for l in it.get("link", []) if "pdf" in l.get("content-type", "")), "") if lic else ""
            au = it.get("author") or it.get("editor") or []
            yield Book(title=(it.get("title") or [""])[0],
                       authors="; ".join(f'{a.get("given","")} {a.get("family","")}'.strip() or a.get("name", "") for a in au),
                       year=str((it.get("issued", {}).get("date-parts") or [[""]])[0][0]),
                       edition=str(it.get("edition-number", "")), publisher=it.get("publisher", ""),
                       isbn=";".join(it.get("ISBN", [])), doi=it.get("DOI", ""), language=it.get("language", ""),
                       description=it.get("abstract", ""), subtopics="; ".join(it.get("subject", [])),
                       access_status="open_access" if lic else "commercial", license=lic, license_url=lic,
                       source_name="Crossref", source_url=it.get("URL", ""), pdf_url=pdf)
            n += 1
        cursor = m.get("next-cursor")
        if not cursor: return

def src_openlibrary(h, q, cap):
    for page in range(1, max(1, cap // 50) + 1):
        r = h.get("https://openlibrary.org/search.json", {"q": q, "limit": 50, "page": page,
                  "fields": "key,title,author_name,first_publish_year,publisher,isbn,language,ia,ebook_access,subject,edition_count"})
        docs = r.json().get("docs", []) if r else []
        if not docs: return
        for d in docs:
            public = d.get("ebook_access") == "public" and d.get("ia")
            yield Book(title=d.get("title", ""), authors="; ".join(d.get("author_name", [])[:6]),
                       year=str(d.get("first_publish_year", "")), publisher=(d.get("publisher") or [""])[0],
                       isbn=";".join((d.get("isbn") or [])[:3]), language=";".join(d.get("language", [])[:2]),
                       subtopics="; ".join(d.get("subject", [])[:8]),
                       access_status="open_access" if public else "commercial",
                       license="Public domain / publicly lendable (verify on Internet Archive)" if public else "",
                       source_name="Open Library / Internet Archive", source_url="https://openlibrary.org" + d.get("key", ""),
                       fulltext_url=f'https://archive.org/details/{d["ia"][0]}' if public else "")

SOURCES = {"openstax": src_openstax, "otl": src_otl, "oapen": src_oapen, "worldbank": src_worldbank,
           "crossref": src_crossref, "openlibrary": src_openlibrary}
GLOBAL_ONLY_FULL = {"openstax"}  # fetched once, not per query

# --------------------------------------------------------------------------- #
# Dedup / merge
# --------------------------------------------------------------------------- #
class Store:
    def __init__(self):
        self.by_key, self.books, self.dups = {}, [], []
    def keys(self, b):
        ks = [f"isbn:{i}" for i in b.isbn.split(";") if i]
        if b.doi: ks.append(f"doi:{b.doi}")
        a = norm(b.authors.split(";")[0])[:20]
        ks.append(f"t:{norm(b.title)}|{a}")
        return ks
    def add(self, b):
        ks = self.keys(b)
        hit = next((self.by_key[k] for k in ks if k in self.by_key), None)
        if hit is None:
            self.books.append(b)
            for k in ks: self.by_key[k] = b
            return True
        self.dups.append({"kept_title": hit.title, "kept_source": hit.source_name, "dup_title": b.title,
                          "dup_source": b.source_name, "dup_url": b.source_url, "match_key": ks[0]})
        for f in COLS:  # fill gaps only; never overwrite
            if not getattr(hit, f) and getattr(b, f) and f not in ("also_found_in",): setattr(hit, f, getattr(b, f))
        if hit.access_status != "open_access" and b.access_status == "open_access":
            hit.access_status, hit.license, hit.license_url = b.access_status, b.license or hit.license, b.license_url or hit.license_url
        hit.also_found_in = "; ".join(sorted((set(filter(None, hit.also_found_in.split("; "))) | {b.source_name}) - {hit.source_name}))
        for k in ks: self.by_key.setdefault(k, hit)
        return False

# --------------------------------------------------------------------------- #
# Verify / Unpaywall / Download
# --------------------------------------------------------------------------- #
def verify(h, b):
    url = b.pdf_url or b.fulltext_url or b.source_url
    if not url: return
    try:
        r = h.s.head(url, timeout=20, allow_redirects=True)
        b.verified = "ok" if r.status_code < 400 else "failed"
    except requests.RequestException:
        b.verified = "failed"

def unpaywall(h, b, email):
    if not (b.doi and email): return
    r = h.get(f"https://api.unpaywall.org/v2/{b.doi}", {"email": email}, tries=1)
    if not r: return
    loc = (r.json() or {}).get("best_oa_location") or {}
    if loc.get("url_for_pdf") and not b.pdf_url:
        b.pdf_url, b.access_status = loc["url_for_pdf"], "open_access"
        b.license = b.license or loc.get("license") or ""

def download(h, b, root):
    if not b.pdf_url or b.reuse_allowed not in ("yes", "conditional"): return
    d = root / re.sub(r"[^\w]+", "_", b.subject or "Other"); d.mkdir(parents=True, exist_ok=True)
    p = d / (re.sub(r"[^\w]+", "_", b.title)[:90] + ".pdf")
    if p.exists(): b.local_file = str(p); return
    r = h.get(b.pdf_url, stream=True, tries=2)
    if not r: return
    head = next(r.iter_content(1024), b"")
    if not head.startswith(b"%PDF"): return  # refuse landing pages / non-PDFs
    with open(p, "wb") as f:
        f.write(head)
        for chunk in r.iter_content(1 << 16): f.write(chunk)
    b.local_file = str(p)

# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #
def wcsv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(rows)

def export(store, out):
    ds, sub, rep = out / "dataset", out / "by_subject", out / "reports"
    for d in (ds, sub, rep): d.mkdir(parents=True, exist_ok=True)
    rows = [asdict(b) for b in store.books]
    wcsv(ds / "books.csv", rows, COLS)
    (ds / "books.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    (ds / "books.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    con = sqlite3.connect(ds / "books.sqlite"); con.execute("DROP TABLE IF EXISTS books")
    con.execute("CREATE TABLE books (" + ", ".join(f'"{c}" TEXT' for c in COLS) + ")")
    con.executemany(f"INSERT INTO books VALUES ({','.join('?'*len(COLS))})", [[r[c] for c in COLS] for r in rows])
    con.execute("CREATE INDEX ix_subj ON books(subject)"); con.commit(); con.close()
    write_reports(store, rows, out)
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        wb = Workbook(); ws = wb.active; ws.title = "books"; ws.append(COLS)
        for c in ws[1]: c.font = Font(name="Arial", bold=True)
        for r in rows: ws.append([ILLEGAL.sub("", str(r[c]))[:32000] for c in COLS])
        ws.freeze_panes = "A2"; wb.save(ds / "books.xlsx")
    except ImportError:
        print("openpyxl missing: skipped XLSX (pip install openpyxl)", file=sys.stderr)
    except Exception as e:
        print(f"XLSX export failed ({e}); CSV/JSON/JSONL/SQLite are still written", file=sys.stderr)

def write_reports(store, rows, out):
    ds, sub, rep = out / "dataset", out / "by_subject", out / "reports"
    bys = defaultdict(list)
    for r in rows: bys[r["subject"] or "Other"].append(r)
    for s, rs in bys.items(): wcsv(sub / (re.sub(r"[^\w]+", "_", s) + ".csv"), rs, COLS)
    # reports
    n = max(len(rows), 1)
    (rep / "metadata_report.json").write_text(json.dumps({
        "total_unique": len(rows), "by_subject": Counter(r["subject"] or "Other" for r in rows),
        "african_focused": sum(r["geo_focus"].startswith("Africa") for r in rows),
        "field_completeness_pct": {c: round(100 * sum(bool(r[c]) for r in rows) / n, 1) for c in COLS}}, indent=2))
    sc = defaultdict(Counter)
    for r in rows:
        s = sc[r["source_name"]]; s["books"] += 1; s["open_access"] += r["access_status"] == "open_access"
        s["has_pdf_url"] += bool(r["pdf_url"]); s["verified_ok"] += r["verified"] == "ok"
    wcsv(rep / "source_report.csv", [{"source": k, **v} for k, v in sc.items()], ["source", "books", "open_access", "has_pdf_url", "verified_ok"])
    lic = Counter((r["license"] or "none stated", r["reuse_allowed"], r["ai_training_status"]) for r in rows)
    wcsv(rep / "licensing_report.csv", [{"license": a, "reuse_allowed": b, "ai_training_status": c, "count": k} for (a, b, c), k in lic.most_common()],
         ["license", "reuse_allowed", "ai_training_status", "count"])
    wcsv(rep / "duplicates_report.csv", store.dups, ["kept_title", "kept_source", "dup_title", "dup_source", "dup_url", "match_key"])

# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=500, help="unique books to collect (0 = unlimited; e.g. 100/500/1000/5000)")
    ap.add_argument("--per-query", type=int, default=100, help="max results per source per query")
    ap.add_argument("--sources", default=",".join(SOURCES))
    ap.add_argument("--out", default="out"); ap.add_argument("--email", default="")
    ap.add_argument("--verify", action="store_true"); ap.add_argument("--download", action="store_true")
    ap.add_argument("--resume", action="store_true", help="reload checkpoint and skip finished (source, query) pairs")
    ap.add_argument("--keep-unclassified", action="store_true", help="keep records with no finance subject match")
    a = ap.parse_args()
    out, h, store = Path(a.out), Http(a.email), Store()
    srcs = [s for s in a.sources.split(",") if s in SOURCES]
    done_once, done = set(), set()
    ck, ckd = out / "checkpoint.jsonl", out / "checkpoint_done.json"
    out.mkdir(parents=True, exist_ok=True)
    if a.resume and ck.exists():
        for line in ck.read_text(encoding="utf-8").splitlines():
            if line.strip(): store.add(Book(**json.loads(line)))
        if ckd.exists(): done = {tuple(x) for x in json.loads(ckd.read_text())}
        print(f"Resumed: {len(store.books)} books, {len(done)} (source, query) pairs already done")
    def save_checkpoint():
        ck.write_text("\n".join(json.dumps(asdict(b), ensure_ascii=False) for b in store.books), encoding="utf-8")
        ckd.write_text(json.dumps(sorted(done)))
    try:
        for q in AFRICAN_QUERIES + GLOBAL_QUERIES:
            for s in srcs:
                if (s, q) in done: continue
                if s in GLOBAL_ONLY_FULL:
                    if s in done_once: continue
                    done_once.add(s)
                try:
                    for b in SOURCES[s](h, q, a.per_query):
                        finish(b)
                        if not b.title or (not b.subject and not a.keep_unclassified): continue
                        store.add(b)
                        if a.limit and len(store.books) >= a.limit: raise StopIteration
                except StopIteration:
                    raise
                except Exception as e:
                    print(f"[{s}] error on '{q}': {e}", file=sys.stderr)
                done.add((s, q))
            save_checkpoint()
            print(f"'{q}': {len(store.books)} unique so far, {len(store.dups)} duplicates")
    except (StopIteration, KeyboardInterrupt):
        print("Stopping early; exporting what was collected.")
    save_checkpoint()
    for b in store.books:
        unpaywall(h, b, a.email); finish(b)
        if a.verify: verify(h, b)
        if a.download: download(h, b, out / "pdfs")
    export(store, out)
    print(f"Done: {len(store.books)} unique books -> {out}/")

if __name__ == "__main__":
    main()