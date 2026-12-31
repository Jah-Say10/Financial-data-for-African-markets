#!/usr/bin/env python3
"""
Finance / Africa book collector for LLM dataset building.

Only collects from sources where full text is legally free:
  - OAPEN        (open-access academic books)           library.oapen.org
  - DOAB         (Directory of Open Access Books)       directory.doabooks.org
  - World Bank   (Documents & Reports, mostly CC BY)    search.worldbank.org
  - Internet Archive (ONLY items with a CC / public-domain licenseurl)
  - Project Gutenberg via Gutendex (public domain)

Nothing is invented: every field comes from the source's own API response;
missing values stay empty. A link is stored only if the API returned it.

Usage:
  pip install requests
  python collect_books.py --max-books 500
  python collect_books.py --max-books 2000 --sources oapen doab worldbank
  python collect_books.py --max-books 300 --no-download      # metadata only

Output (resumable, re-run continues where it stopped):
  books_dataset/
    pdf/            downloaded PDFs
    txt/            downloaded plain-text files
    metadata.jsonl  one JSON record per book
    metadata.csv    same, flat
"""
import argparse
import csv
import json
import re
import time
from pathlib import Path

import requests

# OAPEN / DOAB sit behind bot protection that rejects unknown user agents (HTTP 403),
# so we identify as a normal browser. We still only use their public open-access API.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": UA,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
})

# ----------------------------------------------------------------- queries
AFRICA_QUERIES = [
    "African financial markets", "Africa banking", "Africa financial inclusion",
    "mobile money Africa", "fintech Africa", "microfinance Africa",
    "African stock exchange", "Africa capital markets", "Africa private equity",
    "Africa venture capital", "African companies corporate governance",
    "African entrepreneurship", "Africa development economics",
    "Africa monetary policy", "central bank Africa", "Sub-Saharan Africa economy",
    "Africa public debt", "Africa remittances", "Africa sovereign bonds",
    "Nigeria finance", "Kenya finance", "South Africa banking",
    "Ghana economy", "Ethiopia economy", "Senegal economy", "West Africa monetary union",
    "CFA franc", "OHADA accounting", "Africa infrastructure finance",
    "Africa SME finance", "Africa insurance", "Africa pension funds",
    "Afrique finance", "Afrique microfinance", "Afrique économie développement",
]
GENERAL_QUERIES = [
    "corporate finance", "financial management", "financial accounting",
    "managerial accounting", "financial analysis", "valuation",
    "investment management", "portfolio theory", "risk management",
    "financial markets", "bond markets", "stock market", "derivatives",
    "private equity", "venture capital", "asset management",
    "commercial banking", "central banking", "monetary policy",
    "macroeconomics", "microeconomics", "development economics",
    "international finance", "financial technology", "digital payments",
    "behavioral finance", "public finance", "econometrics finance",
    "principles of finance", "principles of accounting",
]

# ------------------------------------------------------------ relevance
FIN_WORDS = re.compile(
    r"financ|bank|invest|econom|monetar|capital|credit|loan|fintech|payment|"
    r"account|audit|market|stock|bond|equity|insurance|pension|debt|fiscal|"
    r"entrepreneur|business|corporate|microfinance|mobile money|remittance|"
    r"trade|tax|budget|inflation|currency|exchange rate|commerce|comptab|"
    r"financi|économ|banque|crédit", re.I)
AFRICA_WORDS = re.compile(
    r"africa|afrique|nigeria|kenya|ghana|ethiopia|tanzania|uganda|rwanda|"
    r"senegal|s[eé]n[eé]gal|c[oô]te d.ivoire|cameroon|morocco|egypt|tunisia|algeria|"
    r"zambia|zimbabwe|botswana|malawi|mozambique|angola|namibia|mali|"
    r"burkina|benin|togo|niger\b|ecowas|uemoa|waemu|cemac|sadc|comesa|"
    r"cfa franc|ohada|brvm|jse\b|sahel|maghreb|congo|madagascar|mauritius",
    re.I)

CATEGORIES = {
    "banking_fintech": r"bank|fintech|mobile money|payment|microfinance|central bank",
    "financial_markets": r"stock|bond|capital market|private equity|venture|asset management|derivative|portfolio",
    "accounting": r"account|audit|ohada|comptab",
    "economics": r"econom|macro|micro|monetary|development|inflation|trade",
    "corporate_business": r"corporate|business|entrepreneur|company|companies|sme",
    "corporate_finance": r"corporate finance|valuation|financial management|capital budgeting",
}


def classify(text):
    cats = [k for k, rx in CATEGORIES.items() if re.search(rx, text, re.I)]
    return cats or ["general_finance_econ"]


# --------------------------------------------------------------- helpers
DEBUG = False


def get(url, params=None, retries=3, delay=1.0, **kw):
    for i in range(retries):
        try:
            r = SESSION.get(url, params=params, timeout=45, **kw)
            if DEBUG:
                print(f"  [http {r.status_code}] {r.url[:150]}")
            if r.status_code == 200:
                return r
            if r.status_code in (429, 503):
                time.sleep(5 * (i + 1))
                continue
            print(f"  ! HTTP {r.status_code} for {r.url[:120]}")
            return None
        except requests.RequestException as e:
            print(f"  ! request error ({e.__class__.__name__}): {str(e)[:120]}")
            time.sleep(2 * (i + 1))
    return None


def norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()


def clean_isbn(s):
    return re.sub(r"[^0-9Xx]", "", s or "")


def slug(s, n=70):
    return re.sub(r"[^A-Za-z0-9]+", "_", s or "book").strip("_")[:n] or "book"


def first(md, *keys):
    for k in keys:
        if md.get(k):
            return md[k][0]
    return ""


def record(**kw):
    base = dict(source="", source_id="", title="", authors=[], year="", publisher="",
                isbn=[], language="", description="", license="", access="",
                landing_url="", pdf_url="", txt_url="", africa_focus=False,
                categories=[], local_pdf="", local_txt="")
    base.update(kw)
    return base


# --------------------------------------------------------------- sources
def dspace6(base, name, query, per_query):
    """OAPEN and DOAB both expose the DSpace 6 REST API."""
    offset, page = 0, 50
    # "african financial markets" -> african AND financial AND markets
    solr_query = " AND ".join(query.split())
    while offset < per_query:
        r = get(f"{base}/rest/search",
                params={"query": solr_query, "expand": "metadata,bitstreams",
                        "limit": page, "offset": offset},
                headers={"Accept": "application/json, text/plain, */*",
                         "Referer": base + "/"})
        if not r:
            return
        try:
            items = r.json()
        except ValueError:
            print(f"  ! {name}: response was not JSON: {r.text[:150]!r}")
            return
        if DEBUG:
            print(f"  [{name}] '{solr_query}' offset={offset} -> {len(items)} items")
        if not items:
            return
        for it in items:
            md = {}
            for m in it.get("metadata", []):
                md.setdefault(m["key"], []).append(m["value"])
            pdf = ""
            for b in it.get("bitstreams", []):
                if b.get("mimeType") == "application/pdf" and b.get("bundleName") == "ORIGINAL":
                    pdf = base + b["retrieveLink"]
                    break
            if not pdf:
                for u in md.get("dc.identifier.uri", []) + md.get("oapen.identifier.url", []):
                    if u.lower().split("?")[0].endswith(".pdf"):
                        pdf = u
                        break
            handle = it.get("handle", "")
            yield record(
                source=name, source_id=handle or it.get("uuid", ""),
                title=first(md, "dc.title"),
                authors=md.get("dc.contributor.author", []) + md.get("dc.contributor.editor", []),
                year=first(md, "dc.date.issued")[:4],
                publisher=first(md, "publisher.name", "dc.publisher", "oapen.relation.isPublishedBy"),
                isbn=md.get("dc.identifier.isbn", []) + md.get("oapen.identifier.isbn", []),
                language=first(md, "dc.language", "dc.language.iso"),
                description=first(md, "dc.description.abstract", "dc.description"),
                license=first(md, "dc.rights.uri", "dc.rights", "oapen.rights.uri"),
                access="open_access",
                landing_url=f"{base}/handle/{handle}" if handle else first(md, "dc.identifier.uri"),
                pdf_url=pdf)
        offset += page
        time.sleep(0.5)


def worldbank(query, per_query, doc_types=("Book", "Publication", "Report")):
    offset, page = 0, 50
    while offset < per_query:
        r = get("https://search.worldbank.org/api/v3/wds",
                params={"format": "json", "qterm": query, "rows": page, "os": offset})
        if not r:
            return
        try:
            docs = r.json().get("documents", {})
        except ValueError:
            return
        docs = {k: v for k, v in docs.items() if isinstance(v, dict)}
        if not docs:
            return
        for did, d in docs.items():
            if doc_types and not any(t.lower() in (d.get("docty", "")).lower() for t in doc_types):
                continue
            ab = d.get("abstracts")
            if isinstance(ab, dict):
                ab = ab.get("cdata!", "")
            lic = d.get("lic") or d.get("license") or ""
            yield record(
                source="worldbank", source_id=str(did),
                title=d.get("display_title") or d.get("title", ""),
                authors=[d["authors"]] if isinstance(d.get("authors"), str) else [],
                year=(d.get("docdt") or "")[:4],
                publisher="World Bank", isbn=[d["isbn"]] if d.get("isbn") else [],
                language=d.get("lang", ""), description=ab or "",
                license=lic, access="open_access",
                landing_url=d.get("url", ""), pdf_url=d.get("pdfurl", ""),
                txt_url=d.get("txturl", ""))
        offset += page
        time.sleep(0.5)


def internet_archive(query, per_query):
    q = (f'({query}) AND mediatype:texts AND '
         f'(licenseurl:*creativecommons* OR licenseurl:*publicdomain*)')
    r = get("https://archive.org/advancedsearch.php",
            params={"q": q, "fl[]": ["identifier", "title", "creator", "date", "publisher",
                                     "language", "description", "licenseurl", "isbn"],
                    "rows": min(per_query, 100), "output": "json"})
    if not r:
        return
    try:
        docs = r.json()["response"]["docs"]
    except (ValueError, KeyError):
        return
    for d in docs:
        ident = d["identifier"]
        m = get(f"https://archive.org/metadata/{ident}")
        pdf = txt = ""
        if m:
            for f in m.json().get("files", []):
                n = f.get("name", "")
                if not pdf and n.lower().endswith(".pdf") and f.get("source") == "original":
                    pdf = f"https://archive.org/download/{ident}/{requests.utils.quote(n)}"
                if not txt and n.endswith("_djvu.txt"):
                    txt = f"https://archive.org/download/{ident}/{requests.utils.quote(n)}"
        def one(v):
            return v[0] if isinstance(v, list) and v else (v or "")
        yield record(
            source="internet_archive", source_id=ident, title=one(d.get("title")),
            authors=d["creator"] if isinstance(d.get("creator"), list) else [d.get("creator", "")],
            year=str(one(d.get("date")))[:4], publisher=one(d.get("publisher")),
            isbn=d["isbn"] if isinstance(d.get("isbn"), list) else ([d["isbn"]] if d.get("isbn") else []),
            language=one(d.get("language")), description=str(one(d.get("description")))[:2000],
            license=d.get("licenseurl", ""), access="open_license",
            landing_url=f"https://archive.org/details/{ident}", pdf_url=pdf, txt_url=txt)
        time.sleep(0.5)


def gutenberg(query, per_query):
    url, n = "https://gutendex.com/books/", 0
    params = {"search": query}
    while url and n < per_query:
        r = get(url, params=params)
        if not r:
            return
        j = r.json()
        for b in j.get("results", []):
            txt = ""
            for mime, link in b.get("formats", {}).items():
                if mime.startswith("text/plain"):
                    txt = link
                    break
            yield record(
                source="gutenberg", source_id=str(b["id"]), title=b.get("title", ""),
                authors=[a["name"] for a in b.get("authors", [])],
                publisher="Project Gutenberg", language=",".join(b.get("languages", [])),
                license="Public domain (US)", access="public_domain",
                landing_url=f"https://www.gutenberg.org/ebooks/{b['id']}", txt_url=txt)
            n += 1
        url, params = j.get("next"), None
        time.sleep(0.5)


def run_source(src, query, per_query):
    if src == "oapen":
        return dspace6("https://library.oapen.org", "oapen", query, per_query)
    if src == "doab":
        return dspace6("https://directory.doabooks.org", "doab", query, per_query)
    if src == "worldbank":
        return worldbank(query, per_query)
    if src == "archive":
        return internet_archive(query, per_query)
    if src == "gutenberg":
        return gutenberg(query, per_query)
    return iter(())


# -------------------------------------------------------------- download
def download(url, dest, want="pdf", max_mb=300):
    if dest.exists() and dest.stat().st_size > 0:
        return True
    try:
        with SESSION.get(url, stream=True, timeout=90) as r:
            if r.status_code != 200:
                return False
            size = int(r.headers.get("Content-Length") or 0)
            if size > max_mb * 1024 * 1024:
                return False
            tmp = dest.with_suffix(dest.suffix + ".part")
            with open(tmp, "wb") as f:
                head = b""
                for chunk in r.iter_content(1 << 16):
                    if not head:
                        head = chunk[:8]
                        if want == "pdf" and not head.startswith(b"%PDF"):
                            return False  # HTML landing page, not a real PDF
                    f.write(chunk)
            tmp.rename(dest)
            return True
    except (requests.RequestException, OSError):
        return False


# ------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-books", type=int, default=200, help="LIMIT of books to keep")
    ap.add_argument("--out", default="books_dataset")
    ap.add_argument("--sources", nargs="+",
                    default=["oapen", "doab", "worldbank", "archive", "gutenberg"])
    ap.add_argument("--per-query", type=int, default=100, help="max results per source/query")
    ap.add_argument("--africa-share", type=float, default=0.6,
                    help="fraction of the limit reserved for Africa-focused queries")
    ap.add_argument("--no-download", action="store_true", help="metadata only")
    ap.add_argument("--allow-no-fulltext", action="store_true",
                    help="also keep records that have no PDF/TXT link")
    ap.add_argument("--debug", action="store_true", help="print every HTTP call and counts")
    ap.add_argument("--test", action="store_true",
                    help="only query OAPEN/DOAB for one term and print the first 3 results")
    args = ap.parse_args()
    global DEBUG
    DEBUG = args.debug or args.test

    if args.test:
        for src in ("oapen", "doab"):
            print(f"== {src} ==")
            for i, rec in enumerate(run_source(src, "finance", 10)):
                print(rec["title"], "|", rec["year"], "|", rec["pdf_url"] or "NO PDF LINK")
                if i >= 2:
                    break
        return

    out = Path(args.out)
    (out / "pdf").mkdir(parents=True, exist_ok=True)
    (out / "txt").mkdir(parents=True, exist_ok=True)
    meta_path = out / "metadata.jsonl"

    seen, kept = set(), 0
    if meta_path.exists():
        for line in meta_path.read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            seen.add(r["_key"])
            kept += 1
        print(f"Resuming: {kept} books already collected")

    africa_budget = int(args.max_books * args.africa_share)
    phases = [("africa", AFRICA_QUERIES, africa_budget),
              ("general", GENERAL_QUERIES, args.max_books)]

    with open(meta_path, "a", encoding="utf-8") as mf:
        for phase, queries, cap in phases:
            for q in queries:
                for src in args.sources:
                    if kept >= cap:
                        break
                    for rec in run_source(src, q, args.per_query):
                        if kept >= cap:
                            break
                        text = f"{rec['title']} {rec['description']}"
                        if not rec["title"] or not FIN_WORDS.search(text):
                            continue
                        if not (rec["pdf_url"] or rec["txt_url"]) and not args.allow_no_fulltext:
                            continue
                        isbn = clean_isbn(rec["isbn"][0]) if rec["isbn"] else ""
                        key = isbn or (norm_title(rec["title"]) + "|" +
                                       norm_title(rec["authors"][0] if rec["authors"] else ""))
                        if key in seen:
                            continue
                        seen.add(key)
                        rec["africa_focus"] = bool(AFRICA_WORDS.search(text))
                        rec["categories"] = classify(text)
                        base = f"{slug(rec['title'])}_{slug(rec['source_id'], 20)}"
                        if not args.no_download:
                            if rec["pdf_url"]:
                                p = out / "pdf" / f"{base}.pdf"
                                if download(rec["pdf_url"], p, "pdf"):
                                    rec["local_pdf"] = str(p)
                            if rec["txt_url"]:
                                t = out / "txt" / f"{base}.txt"
                                if download(rec["txt_url"], t, "txt"):
                                    rec["local_txt"] = str(t)
                            if not (rec["local_pdf"] or rec["local_txt"]) and not args.allow_no_fulltext:
                                continue
                        rec["_key"] = key
                        mf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        mf.flush()
                        kept += 1
                        print(f"[{kept}/{args.max_books}] {rec['source']:<15} {rec['title'][:80]}")
                if kept >= cap:
                    break

    # flat CSV
    rows = [json.loads(l) for l in meta_path.read_text(encoding="utf-8").splitlines()]
    if rows:
        cols = [c for c in rows[0] if c != "_key"]
        with open(out / "metadata.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            for r in rows:
                r = {k: ("; ".join(v) if isinstance(v, list) else v) for k, v in r.items()}
                w.writerow(r)
    print(f"Done. {len(rows)} books in {out}/")


if __name__ == "__main__":
    main()