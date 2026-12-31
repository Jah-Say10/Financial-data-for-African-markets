#!/usr/bin/env python3
"""
Download the PDFs listed in out/by_subject/*.csv (or *.xlsx), keeping the taxonomy:

    out/by_subject/Accounting_Auditing.csv  ->  out/pdfs/Accounting_Auditing/<title>.pdf

Rules
- Only rows whose access_status is open_access are downloaded (commercial rows are skipped).
- A file is kept only if it really starts with %PDF (landing pages / paywall HTML are rejected).
- Resumable: existing files are skipped; every attempt is logged in download_manifest.csv.
- The manifest keeps reuse_allowed / ai_training_status, so filter on them before training.

Usage:
  pip install requests openpyxl
  python download_pdfs.py --input out/by_subject --output out/pdfs
  python download_pdfs.py --workers 6 --max-mb 200 --include-fulltext
"""
import argparse, csv, hashlib, re, sys, time, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse
import requests

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
MANIFEST_COLS = ["subject", "title", "year", "source_name", "url", "status", "http_status", "size_mb",
                 "local_file", "license", "reuse_allowed", "ai_training_status", "source_url", "note"]

def read_rows(path: Path):
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig") as f:
            yield from csv.DictReader(f)
    else:
        from openpyxl import load_workbook
        ws = load_workbook(path, read_only=True, data_only=True).active
        it = ws.iter_rows(values_only=True)
        head = [str(h or "").strip() for h in next(it, [])]
        for r in it:
            yield {h: ("" if v is None else str(v)) for h, v in zip(head, r)}

def safe_name(title, url):
    base = re.sub(r"[^\w\-]+", "_", title or "untitled", flags=re.UNICODE).strip("_")[:80] or "untitled"
    return f"{base}_{hashlib.md5(url.encode()).hexdigest()[:6]}.pdf"   # hash avoids same-title collisions

class HostLimiter:
    """Max 2 simultaneous connections and a small gap per host; stops after repeated blocks."""
    def __init__(self, gap=1.0):
        self.gap, self.locks, self.last, self.blocked, self.sem = gap, {}, {}, {}, {}
        self.g = threading.Lock()
    def _host(self, url): return urlparse(url).netloc
    def acquire(self, url):
        h = self._host(url)
        with self.g:
            self.sem.setdefault(h, threading.Semaphore(2)); self.locks.setdefault(h, threading.Lock())
        self.sem[h].acquire()
        with self.locks[h]:
            wait = self.gap - (time.time() - self.last.get(h, 0))
            if wait > 0: time.sleep(wait)
            self.last[h] = time.time()
    def release(self, url): self.sem[self._host(url)].release()
    def note(self, url, ok):
        h = self._host(url)
        with self.g: self.blocked[h] = 0 if ok else self.blocked.get(h, 0) + 1
    def is_blocked(self, url): return self.blocked.get(self._host(url), 0) >= 8

def fetch(job, out_root, session, lim, max_bytes, retries):
    subject, row, url = job
    dest_dir = out_root / subject
    dest = dest_dir / safe_name(row.get("title", ""), url)
    res = {"subject": subject, "title": row.get("title", ""), "year": row.get("year", ""), "source_name": row.get("source_name", ""),
           "url": url, "license": row.get("license", ""), "reuse_allowed": row.get("reuse_allowed", ""),
           "ai_training_status": row.get("ai_training_status", ""), "source_url": row.get("source_url", ""),
           "status": "", "http_status": "", "size_mb": "", "local_file": "", "note": ""}
    if dest.exists() and dest.stat().st_size > 1024:
        res.update(status="exists", local_file=str(dest), size_mb=round(dest.stat().st_size / 1e6, 2)); return res
    if lim.is_blocked(url):
        res.update(status="skipped_host_blocked", note="host returned repeated errors"); return res
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    for attempt in range(retries):
        lim.acquire(url)
        try:
            with session.get(url, stream=True, timeout=(15, 60), allow_redirects=True) as r:
                res["http_status"] = r.status_code
                if r.status_code in (401, 403, 404, 410):
                    lim.note(url, False); res.update(status="failed", note=f"HTTP {r.status_code}"); return res
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(5 * (attempt + 1)); res.update(status="failed", note=f"HTTP {r.status_code}"); continue
                it = r.iter_content(1 << 16)
                head = next(it, b"")
                if not head.lstrip()[:5].startswith(b"%PDF"):
                    lim.note(url, True)
                    res.update(status="not_pdf", note=f"content-type={r.headers.get('Content-Type','')[:40]}"); return res
                size = 0
                with open(tmp, "wb") as f:
                    f.write(head); size += len(head)
                    for chunk in it:
                        size += len(chunk)
                        if size > max_bytes:
                            raise ValueError(f"over {max_bytes/1e6:.0f} MB limit")
                        f.write(chunk)
            tmp.replace(dest); lim.note(url, True)
            res.update(status="downloaded", local_file=str(dest), size_mb=round(size / 1e6, 2), note=""); return res
        except ValueError as e:
            res.update(status="skipped_too_large", note=str(e)); break
        except (requests.RequestException, OSError) as e:
            lim.note(url, False); res.update(status="failed", note=str(e)[:150]); time.sleep(2 * (attempt + 1))
        finally:
            lim.release(url)
    if tmp.exists(): tmp.unlink(missing_ok=True)
    return res

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="out/by_subject"); ap.add_argument("--output", default="out/pdfs")
    ap.add_argument("--workers", type=int, default=6); ap.add_argument("--retries", type=int, default=2)
    ap.add_argument("--max-mb", type=float, default=300)
    ap.add_argument("--include-fulltext", action="store_true", help="also try fulltext_url (kept only if it is a real PDF)")
    ap.add_argument("--include-commercial", action="store_true", help="NOT recommended: ignore access_status")
    ap.add_argument("--limit", type=int, default=0, help="max downloads this run (0 = all)")
    a = ap.parse_args()

    inp, out = Path(a.input), Path(a.output); out.mkdir(parents=True, exist_ok=True)
    files = sorted(p for p in inp.iterdir() if p.suffix.lower() in (".csv", ".xlsx"))
    if not files: sys.exit(f"No .csv/.xlsx files in {inp}")

    jobs, seen, skipped_comm, no_link = [], set(), 0, 0
    for p in files:
        subject = p.stem                      # file name == taxonomy folder name
        for row in read_rows(p):
            if row.get("access_status") != "open_access" and not a.include_commercial:
                skipped_comm += 1; continue
            cands = [row.get("pdf_url", "")] + ([row.get("fulltext_url", "")] if a.include_fulltext else [])
            url = next((u.strip() for u in cands if u and u.strip().startswith("http")), "")
            if not url: no_link += 1; continue
            if url in seen: continue
            seen.add(url); jobs.append((subject, row, url))
    if a.limit: jobs = jobs[:a.limit]
    print(f"{len(files)} subject files | {len(jobs)} PDF links to try | {skipped_comm} commercial/non-open rows skipped | {no_link} open rows without a PDF link")

    sess = requests.Session(); sess.headers.update({"User-Agent": UA, "Accept": "application/pdf,*/*"})
    lim, results, counts = HostLimiter(), [], {}
    mpath = out / "download_manifest.csv"
    try:
        with ThreadPoolExecutor(a.workers) as ex:
            futs = [ex.submit(fetch, j, out, sess, lim, int(a.max_mb * 1e6), a.retries) for j in jobs]
            for i, f in enumerate(as_completed(futs), 1):
                r = f.result(); results.append(r); counts[r["status"]] = counts.get(r["status"], 0) + 1
                if i % 25 == 0 or i == len(futs):
                    print(f"[{i}/{len(futs)}] " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    except KeyboardInterrupt:
        print("Interrupted: writing manifest; rerun to resume.")
    with open(mpath, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=MANIFEST_COLS); w.writeheader(); w.writerows(results)
    print(f"Manifest: {mpath}")

if __name__ == "__main__":
    main()
