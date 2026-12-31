#!/usr/bin/env python3
"""
download_pdfs_from_urls.py
==========================
Reads one or more CSV / Excel files that contain a URL column (and optionally a
DOI column), visits every URL and downloads the PDF.

For each row it tries, in this order:
  1. The URL itself (if it already points to a PDF).
  2. If the URL is a landing page (HTML): the PDF link published by the page
     itself (<meta name="citation_pdf_url">, <link type="application/pdf">,
     links ending in .pdf or containing /pdf/). arXiv /abs/ links are rewritten
     to /pdf/.
  3. Unpaywall (legal open-access copies) using the DOI.

It does NOT bypass paywalls, logins or CAPTCHAs. Papers that are not openly
available are logged as "no accessible PDF" - for those, download manually
through your university access and drop the file in the output folder.

USAGE
-----
    pip install requests pandas openpyxl
    pip install pypdf pymupdf          # optional, only for --text

    python download_pdfs_from_urls.py literature_db.xlsx literature_db.csv --email you@university.edu
    python download_pdfs_from_urls.py file1.csv file2.csv --email you@uni.edu --text
    python download_pdfs_from_urls.py file1.csv --column PDF_URL --doi-column DOI --limit 5

OUTPUT (in --outdir, default "downloaded_pdfs")
    pdfs/<file>_<id>.pdf        downloaded PDFs
    texts/<file>_<id>.txt       extracted text (only with --text)
    download_log.csv            one row per input row: status, final PDF URL, file path
    <inputfile>_with_pdf.csv    copy of each input file + status/pdf columns

RESUME: progress is saved after EVERY row in progress.jsonl. If the run crashes or you
press Ctrl+C, just run the same command again: finished rows (success or confirmed
'no accessible PDF') are skipped instantly. Add --retry-failed to retry the failures.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 thesis-literature-downloader/1.0")

URL_CANDIDATES = ["url", "pdf_url", "link", "links", "paper_url", "doi_url", "oa_url", "pdf"]
DOI_CANDIDATES = ["doi"]
ID_CANDIDATES = ["paper_id", "id"]
TITLE_CANDIDATES = ["title"]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def find_col(df, wanted, candidates):
    cols = {str(c).strip().lower(): c for c in df.columns}
    if wanted:
        if wanted.strip().lower() in cols:
            return cols[wanted.strip().lower()]
        sys.exit(f"Column '{wanted}' not found. Available: {list(df.columns)}")
    for cand in candidates:
        if cand in cols:
            return cols[cand]
    return None


def read_table(path, sheet):
    ext = os.path.splitext(path)[1].lower()
    if ext in (".xlsx", ".xlsm", ".xls"):
        xl = pd.ExcelFile(path)
        name = sheet or ("All" if "All" in xl.sheet_names else xl.sheet_names[0])
        return xl.parse(name, dtype=str).fillna("")
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return pd.read_csv(path, dtype=str, encoding=enc, sep=None, engine="python").fillna("")
        except UnicodeDecodeError:
            continue
    sys.exit(f"Cannot read {path}")


def safe(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s)).strip("_")[:60]


def doi_from_text(text):
    m = re.search(r"10\.\d{4,9}/[^\s\"'<>]+", text or "")
    return m.group(0).rstrip(".,;)") if m else ""


def norm_doi(doi):
    d = (doi or "").strip().lower()
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", d)


def rewrite_known(url):
    """Direct PDF URLs for sites with predictable patterns."""
    u = url.strip()
    m = re.match(r"https?://arxiv\.org/abs/(.+)$", u)
    if m:
        return f"https://arxiv.org/pdf/{m.group(1)}.pdf"
    return u


# ---------------------------------------------------------------------------
# network
# ---------------------------------------------------------------------------

def fetch(session, url, max_mb=60, retries=2):
    """Returns (kind, payload, final_url). kind in {'pdf','html','error'}."""
    last = ("error", "unknown", url)
    for attempt in range(retries + 1):
        try:
            r = session.get(url, timeout=60, stream=True, allow_redirects=True)
        except requests.RequestException as e:
            last = ("error", type(e).__name__, url)
            time.sleep(1.5 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            last = ("error", f"HTTP {r.status_code}", r.url)
            time.sleep(3 * (attempt + 1))
            continue
        if r.status_code != 200:
            return ("error", f"HTTP {r.status_code}", r.url)
        ctype = r.headers.get("Content-Type", "").lower()
        limit = max_mb * 1024 * 1024
        buf = bytearray()
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) > limit:
                return ("error", "file too large", r.url)
            if bytes(buf[:5]) != b"%PDF-" and len(buf) > 3_000_000:
                break  # a huge non-PDF page; stop reading
        data = bytes(buf)
        if data[:5] == b"%PDF-":
            return ("pdf", data, r.url)
        if "html" in ctype or b"<html" in data[:3000].lower() or b"<!doctype" in data[:300].lower():
            return ("html", data.decode(r.encoding or "utf-8", "replace"), r.url)
        return ("error", "unrecognised content type: " + ctype[:40], r.url)
    return last


def pdf_links_from_html(html, base_url):
    """Candidate PDF links found in a landing page, best first."""
    found = []

    def add(u):
        if u:
            full = urljoin(base_url, u.replace("&amp;", "&"))
            if full not in found and full != base_url:
                found.append(full)

    # <meta name="citation_pdf_url" content="..."> (attribute order may vary)
    for tag in re.findall(r"<meta\b[^>]*>", html, flags=re.I):
        if re.search(r'name=["\'](?:citation_pdf_url|eprints\.document_url|bepress_citation_pdf_url)["\']', tag, re.I):
            m = re.search(r'content=["\']([^"\']+)["\']', tag, re.I)
            if m:
                add(m.group(1))
    # <link rel="alternate" type="application/pdf" href="...">
    for tag in re.findall(r"<link\b[^>]*>", html, flags=re.I):
        if "application/pdf" in tag.lower():
            m = re.search(r'href=["\']([^"\']+)["\']', tag, re.I)
            if m:
                add(m.group(1))
    # anchors: .pdf or /pdf/
    for m in re.finditer(r'href=["\']([^"\']+?\.pdf(?:\?[^"\']*)?)["\']', html, re.I):
        add(m.group(1))
    for m in re.finditer(r'href=["\']([^"\']*/(?:pdf|download|fulltext)/[^"\']*)["\']', html, re.I):
        add(m.group(1))
    return found[:6]


def unpaywall_pdfs(doi, email):
    if not doi or not email:
        return []
    try:
        r = requests.get(f"https://api.unpaywall.org/v2/{doi}", params={"email": email},
                         headers={"User-Agent": UA}, timeout=30)
        if r.status_code != 200:
            return []
        data = r.json()
    except (requests.RequestException, ValueError):
        return []
    urls = []
    for loc in [data.get("best_oa_location")] + (data.get("oa_locations") or []):
        if loc and loc.get("url_for_pdf") and loc["url_for_pdf"] not in urls:
            urls.append(loc["url_for_pdf"])
    return urls


# ---------------------------------------------------------------------------
# text extraction (optional)
# ---------------------------------------------------------------------------

def extract_text(path):
    text = ""
    try:
        import fitz  # PyMuPDF
        with fitz.open(path) as doc:
            text = "\n".join(p.get_text() for p in doc)
    except ImportError:
        try:
            from pypdf import PdfReader
            text = "\n".join((p.extract_text() or "") for p in PdfReader(path).pages)
        except Exception:
            text = ""
    except Exception:
        text = ""
    text = text.replace("\x00", "")
    text = re.sub(r"-\n(?=[a-z])", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# core
# ---------------------------------------------------------------------------

def obtain_pdf(session, url, doi, email, delay):
    """Try every route. Returns (pdf_bytes or None, final_pdf_url, status)."""
    tried = set()
    notes = []

    def try_url(u, label):
        if not u or u in tried:
            return None, None
        tried.add(u)
        kind, payload, final = fetch(session, u)
        time.sleep(delay)
        if kind == "pdf":
            return payload, final
        if kind == "html":
            for cand in pdf_links_from_html(payload, final):
                if cand in tried:
                    continue
                tried.add(cand)
                k2, p2, f2 = fetch(session, cand)
                time.sleep(delay)
                if k2 == "pdf":
                    return p2, f2
            notes.append(f"{label}: landing page, no open PDF link")
        else:
            notes.append(f"{label}: {payload}")
        return None, None

    # 1 + 2: the URL itself, then PDF link inside the page
    data, final = try_url(rewrite_known(url), "url") if url else (None, None)
    if data:
        return data, final, "ok"

    # DOI resolver as a second landing page (if URL was something else)
    doi = norm_doi(doi) or norm_doi(doi_from_text(url))
    if doi:
        data, final = try_url(f"https://doi.org/{doi}", "doi.org")
        if data:
            return data, final, "ok"
        # 3: Unpaywall
        for u in unpaywall_pdfs(doi, email):
            data, final = try_url(u, "unpaywall")
            if data:
                return data, final, "ok (via Unpaywall)"

    msg = "no accessible PDF (likely paywalled / login required)"
    if notes:
        msg += " | " + "; ".join(notes[:3])
    return None, "", msg


def pdf_ok(path):
    """True if the file exists and really is a (non-truncated-looking) PDF."""
    try:
        if not path or os.path.getsize(path) < 1024:
            return False
        with open(path, "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def save_pdf_atomic(path, data):
    tmp = path + ".part"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)       # a crash can never leave a half-written .pdf behind


def load_state(path):
    state = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                    state[rec["base"]] = rec     # later lines override earlier ones
                except (ValueError, KeyError):
                    continue                     # ignore a line cut by a crash
    return state


def save_state(path, rec):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="+", help="CSV / Excel files containing a URL column")
    ap.add_argument("--column", help="Name of the URL column (auto-detects URL, PDF_URL, link ...)")
    ap.add_argument("--doi-column", help="Name of the DOI column (auto-detects DOI)")
    ap.add_argument("--sheet", help="Excel sheet name (default: 'All' if present, else first sheet)")
    ap.add_argument("--outdir", default="downloaded_pdfs")
    ap.add_argument("--email", default="", help="Your email, used for Unpaywall lookups (recommended)")
    ap.add_argument("--text", action="store_true", help="Also extract text from each PDF into texts/*.txt")
    ap.add_argument("--min-chars", type=int, default=1500, help="Below this, a PDF is flagged as scanned / needs OCR")
    ap.add_argument("--delay", type=float, default=1.0, help="Seconds to wait between requests (be polite)")
    ap.add_argument("--limit", type=int, default=0, help="Only process the first N rows per file (for testing)")
    ap.add_argument("--retry-failed", action="store_true",
                    help="Retry rows that previously ended with 'no accessible PDF' (default: skip them)")
    args = ap.parse_args()

    pdf_dir = os.path.join(args.outdir, "pdfs")
    txt_dir = os.path.join(args.outdir, "texts")
    os.makedirs(pdf_dir, exist_ok=True)
    if args.text:
        os.makedirs(txt_dir, exist_ok=True)
    state_path = os.path.join(args.outdir, "progress.jsonl")

    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8"})

    state = load_state(state_path)
    seen = {r.get("key"): r["pdf_file"] for r in state.values()
            if r.get("pdf_file") and r.get("key") and pdf_ok(r["pdf_file"])}
    n_prev = sum(1 for r in state.values() if pdf_ok(r.get("pdf_file", "")))
    print(f"Resume info: {len(state)} rows already recorded, {n_prev} PDFs on disk.")

    processed = []              # (stem, rows_df, bases)
    stats = dict(new_ok=0, skipped=0, failed=0)
    interrupted = False

    try:
        for path in args.files:
            df = read_table(path, args.sheet)
            ucol = find_col(df, args.column, URL_CANDIDATES)
            dcol = find_col(df, args.doi_column, DOI_CANDIDATES)
            icol = find_col(df, None, ID_CANDIDATES)
            tcol = find_col(df, None, TITLE_CANDIDATES)
            if ucol is None and dcol is None:
                sys.exit(f"{path}: no URL or DOI column found. Columns: {list(df.columns)}. Use --column.")
            stem = safe(os.path.splitext(os.path.basename(path))[0])
            rows = df.head(args.limit) if args.limit else df
            bases = {}
            processed.append((stem, rows, bases))
            print(f"\n=== {path}: {len(rows)} rows | URL column: {ucol} | DOI column: {dcol}")

            for n, (idx, row) in enumerate(rows.iterrows(), 1):
                url = (row[ucol] if ucol else "").strip()
                doi = (row[dcol] if dcol else "").strip()
                rid = safe(row[icol]) if icol and row[icol] else f"row{idx + 1}"
                title = row[tcol] if tcol else ""
                base = f"{stem}_{rid}"
                bases[idx] = base
                pdf_path = os.path.join(pdf_dir, base + ".pdf")
                key = norm_doi(doi) or norm_doi(doi_from_text(url)) or url or hashlib.md5(title.encode()).hexdigest()

                rec = state.get(base)
                if rec is None and pdf_ok(pdf_path):      # PDF from an older run with no record
                    rec = dict(base=base, key=key, status="ok (already downloaded)", pdf_file=pdf_path,
                               final_pdf_url="", final=True)
                    state[base] = rec
                    save_state(state_path, rec)

                reusable = bool(rec) and (pdf_ok(rec.get("pdf_file", "")) or
                                          (rec.get("final") and not args.retry_failed))
                if reusable:
                    stats["skipped"] += 1
                else:
                    try:
                        if not url and not doi:
                            rec = dict(status="empty URL and DOI", pdf_file="", final_pdf_url="", final=True)
                        elif key in seen:
                            rec = dict(status=f"duplicate of {os.path.basename(seen[key])}",
                                       pdf_file=seen[key], final_pdf_url="", final=True)
                        else:
                            data, final, st = obtain_pdf(session, url, doi, args.email, args.delay)
                            if data:
                                save_pdf_atomic(pdf_path, data)
                                rec = dict(status=st, pdf_file=pdf_path, final_pdf_url=final, final=True)
                            else:
                                # network-type problems may be temporary -> retried on next run
                                temporary = bool(re.search(r"HTTP (429|5\d\d)|Error|Timeout|Connection", st))
                                rec = dict(status=st, pdf_file="", final_pdf_url="", final=not temporary)
                    except Exception as e:      # never let one bad row kill the run
                        rec = dict(status=f"error: {type(e).__name__}: {str(e)[:100]}", pdf_file="",
                                   final_pdf_url="", final=False)
                    rec.update(base=base, key=key, source_file=os.path.basename(path), row=idx + 1,
                               id=rid, title=title[:200], url=url, doi=doi)
                    state[base] = rec
                    save_state(state_path, rec)         # saved after EVERY row
                    if rec["pdf_file"] and key:
                        seen[key] = rec["pdf_file"]
                    stats["new_ok" if rec["pdf_file"] else "failed"] += 1

                # optional text extraction (only once per PDF)
                if args.text and pdf_ok(rec.get("pdf_file", "")) and not rec.get("text_checked"):
                    txt_path = os.path.join(txt_dir, os.path.splitext(os.path.basename(rec["pdf_file"]))[0] + ".txt")
                    if os.path.exists(txt_path):
                        rec["text_file"], rec["text_chars"] = txt_path, os.path.getsize(txt_path)
                    else:
                        text = extract_text(rec["pdf_file"])
                        rec["text_chars"] = len(text)
                        if len(text) >= args.min_chars:
                            with open(txt_path, "w", encoding="utf-8") as f:
                                f.write(text)
                            rec["text_file"] = txt_path
                        else:
                            rec["text_file"] = ""
                            rec["status"] += f" | little text ({len(text)} chars): scanned? needs OCR"
                    rec["text_checked"] = True
                    save_state(state_path, rec)

                tag = "SKIP" if reusable else "NEW "
                print(f"[{n}/{len(rows)}] {tag} {rid}: {rec['status'][:100]}")
    except KeyboardInterrupt:
        interrupted = True
        print("\n\nInterrupted (Ctrl+C). Progress is saved - run the same command again to resume.")
    finally:
        # rebuild the log and the per-file copies from the saved state (works after a crash too)
        log_rows = []
        for stem, rows, bases in processed:
            out = rows.copy()
            get = lambda i, k: state.get(bases.get(i, ""), {}).get(k, "")
            out["pdf_status"] = [get(i, "status") for i in rows.index]
            out["pdf_file"] = [get(i, "pdf_file") for i in rows.index]
            out["pdf_final_url"] = [get(i, "final_pdf_url") for i in rows.index]
            if args.text:
                out["text_file"] = [get(i, "text_file") for i in rows.index]
                out["text_chars"] = [get(i, "text_chars") for i in rows.index]
            out.to_csv(os.path.join(args.outdir, f"{stem}_with_pdf.csv"), index=False, encoding="utf-8-sig")
            for i in rows.index:
                r = state.get(bases.get(i, ""))
                if r:
                    log_rows.append({k: r.get(k, "") for k in
                                     ("source_file", "row", "id", "title", "url", "doi", "final_pdf_url",
                                      "status", "pdf_file", "text_file", "text_chars")})
        if log_rows:
            pd.DataFrame(log_rows).to_csv(os.path.join(args.outdir, "download_log.csv"),
                                          index=False, encoding="utf-8-sig")
        have = sum(1 for r in log_rows if pdf_ok(r["pdf_file"]))
        print(f"\nThis run: {stats['new_ok']} new PDFs, {stats['skipped']} rows skipped (already done), "
              f"{stats['failed']} not obtained.")
        print(f"Total rows with a PDF on disk: {have}/{len(log_rows)}")
        print(f"Log: {os.path.join(args.outdir, 'download_log.csv')} | state: {state_path}")
        if interrupted:
            sys.exit(130)


if __name__ == "__main__":
    main()
