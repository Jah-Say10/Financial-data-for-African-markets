#!/usr/bin/env python3
"""
Download company documents (PDF) listed on africanfinancials.com.

    pip install requests beautifulsoup4

    python africanfinancials_scraper.py --list-countries
    python africanfinancials_scraper.py --country ke --limit 3     # quick test
    python africanfinancials_scraper.py --country ke gh
    python africanfinancials_scraper.py --company ke-absa
    python africanfinancials_scraper.py                            # all countries
    python africanfinancials_scraper.py --country ng --types ar ir # annual + interim

Stop with Ctrl+C at any time and run the same command again to continue.
"""
import argparse, csv, html, logging, random, re, sqlite3, sys, time
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

BASE = "https://africanfinancials.com"
UA = "Mozilla/5.0 (compatible; AfricaFinanceResearchBot/1.0; personal research)"
COUNTRIES = {
    "bw": "Botswana", "sz": "Eswatini", "gh": "Ghana", "ke": "Kenya",
    "mw": "Malawi", "mu": "Mauritius", "ng": "Nigeria", "rw": "Rwanda",
    "tz": "Tanzania", "ug": "Uganda", "zm": "Zambia", "zw": "Zimbabwe",
}
DRIVE_RE = re.compile(
    r"(?:drive|docs)\.google\.com/(?:file/d/|open\?id=|uc\?[^\"'\s<>]*?id=|"
    r"viewer[^\"'\s<>]*?id=)([A-Za-z0-9_-]{20,})")
log = logging.getLogger("af")


class Blocked(Exception):
    """The site is refusing us: stop instead of insisting."""


class Client:
    def __init__(self, delay):
        self.delay, self.last = delay, 0.0
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept-Language": "en"})

    def get(self, url, **kw):
        for attempt in range(1, 6):
            wait = self.delay * random.uniform(1.0, 2.0) - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.s.get(url, timeout=90, **kw)
            except requests.RequestException as e:
                log.warning("Network error (%s), try %d/5", e, attempt)
                time.sleep(15 * attempt)
                continue
            finally:
                self.last = time.time()
            if r.status_code == 403:
                raise Blocked(f"403 Forbidden: {url}")
            if r.status_code == 429 or r.status_code >= 500:
                retry = r.headers.get("Retry-After", "")
                pause = int(retry) if retry.isdigit() else 60 * attempt
                log.warning("HTTP %s, pausing %ss", r.status_code, pause)
                time.sleep(pause)
                if r.status_code == 429 and attempt == 5:
                    raise Blocked(f"Still rate limited: {url}")
                continue
            return r
        raise requests.RequestException(f"Gave up on {url}")

    def soup(self, url):
        r = self.get(url)
        r.raise_for_status()
        if "<title>Just a moment" in r.text:
            raise Blocked(f"Anti-bot challenge page: {url}")
        return BeautifulSoup(r.text, "html.parser"), r.text


def safe(name):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    return re.sub(r"\s+", " ", name).strip(" .")[:120] or "unknown"


def open_db(path):
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE IF NOT EXISTS docs(
        url TEXT PRIMARY KEY, country TEXT, company TEXT, slug TEXT, type TEXT,
        year TEXT, period TEXT, date TEXT, status TEXT DEFAULT 'pending',
        files TEXT, source TEXT, error TEXT)""")
    db.commit()
    return db


def sitemap_companies(client, robots):
    """All company page URLs published in the site's XML sitemap."""
    queue = list(robots.site_maps() or []) or [f"{BASE}/sitemap_index.xml",
                                               f"{BASE}/wp-sitemap.xml"]
    seen, slugs = set(), set()
    while queue:
        url = queue.pop(0)
        if url in seen or not url.startswith(BASE) or not robots.can_fetch(UA, url):
            continue
        seen.add(url)
        r = client.get(url)
        if not r.ok:
            continue
        locs = [html.unescape(x) for x in
                re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", r.text)]
        if "<sitemapindex" in r.text:
            named = [x for x in locs if "company" in x]
            queue += named or locs
        else:
            for x in locs:
                m = re.match(rf"{BASE}/company/([a-z]{{2}}-[^/?]+)/?$", x)
                if m:
                    slugs.add(m.group(1))
    log.info("Sitemap: %d companies found", len(slugs))
    return slugs


def list_companies(client, robots, code):
    """Public listing pages: page 1, 2, 3... until nothing new appears."""
    start = f"{BASE}/african-listed-companies/?wpv-tax-country={code}"
    found = set()
    for n in range(1, 51):
        page = start if n == 1 else f"{start}&wpv_paged={n}"
        if not robots.can_fetch(UA, page):
            break
        try:
            soup, _ = client.soup(page)
        except requests.HTTPError:
            break
        new = set()
        for a in soup.find_all("a", href=True):
            url = urljoin(page, a["href"]).split("#")[0]
            m = re.match(rf"{BASE}/company/({code}-[^/?]+)/?$", url)
            if m and m.group(1) not in found:
                new.add(m.group(1))
        if not new:
            break
        found |= new
    return found


def company_documents(client, slug):
    url = f"{BASE}/company/{slug}/"
    soup, _ = client.soup(url)
    h1 = soup.find("h1")
    name = h1.get_text(" ", strip=True) if h1 else slug
    docs = {}
    for row in soup.select("table tr"):
        a = row.find("a", href=re.compile(r"/document/"))
        if a:
            cells = [td.get_text(" ", strip=True) for td in row.find_all("td")]
            cells += [""] * (4 - len(cells))
            docs[urljoin(url, a["href"])] = cells[:4]
    return name, docs


def find_sources(client, doc_url, debug_dir):
    """Return Google Drive IDs and/or direct PDF URLs for one document page."""
    def scan(text):
        text = unquote(html.unescape(text)).replace("\\/", "/")
        return list(dict.fromkeys("drive:" + i for i in DRIVE_RE.findall(text)))

    soup, raw = client.soup(doc_url)
    found = scan(raw)
    if found:
        return found
    host = urlparse(BASE).netloc
    for a in soup.find_all("a", href=True):
        url = urljoin(doc_url, a["href"])
        label = f"{a.get_text(' ', strip=True)} {' '.join(a.get('class', []))}".lower()
        if urlparse(url).path.lower().endswith(".pdf"):
            found.append(url)
        elif (re.search(r"download|view|open|read", label)
              and urlparse(url).netloc.endswith(host)
              and url.split("#")[0] != doc_url
              and "/document/" not in url and "/company/" not in url):
            r = client.get(url, stream=True)          # follow redirect buttons
            found += scan(r.url)
            if "pdf" in r.headers.get("Content-Type", "").lower():
                found.append(r.url)
            elif not found and "text/html" in r.headers.get("Content-Type", ""):
                found += scan(r.text)
            r.close()
        if found:
            return list(dict.fromkeys(found))
    debug_dir.mkdir(parents=True, exist_ok=True)
    (debug_dir / (doc_url.rstrip("/").split("/")[-1] + ".html")).write_text(raw, encoding="utf-8")
    return []


def save_pdf(response, target):
    """Stream to .part, check it really is a PDF, then rename."""
    part = target.with_suffix(".part")
    chunks = response.iter_content(1 << 16)
    first = next(chunks, b"")
    if not first.startswith(b"%PDF"):
        raise ValueError("not a PDF")
    with open(part, "wb") as f:
        f.write(first)
        for c in chunks:
            f.write(c)
    part.replace(target)


def download(client, source, target):
    if not source.startswith("drive:"):
        with client.get(source, stream=True) as r:
            r.raise_for_status()
            save_pdf(r, target)
        return
    url = "https://drive.usercontent.google.com/download"
    params = {"id": source[6:], "export": "download", "confirm": "t"}
    for _ in range(2):
        with client.get(url, params=params, stream=True) as r:
            if r.status_code in (401, 404):
                raise ValueError(f"Drive file private or deleted ({r.status_code})")
            r.raise_for_status()
            if "text/html" not in r.headers.get("Content-Type", ""):
                save_pdf(r, target)
                return
            page = r.text
        if "Quota exceeded" in page or "Too many users" in page:
            raise Blocked("Google Drive download quota reached, try again in some hours")
        form = BeautifulSoup(page, "html.parser").find("form", id="download-form")
        if not form:
            raise ValueError("Drive returned a web page (private file or login needed)")
        url = form["action"]
        params = {i["name"]: i.get("value", "") for i in form.find_all("input") if i.get("name")}
    raise ValueError("Drive confirmation failed")


def process(db, site, drive, out, country, slug, args):
    name, docs = company_documents(site, slug)
    folder = out / country / safe(f"{name} [{slug}]") / "docs"
    log.info("%s: %d documents", name, len(docs))
    done_now = 0
    for url, (dtype, year, period, date) in docs.items():
        doc = url.rstrip("/").split("/")[-1]
        if args.types:
            m = re.search(r"-\d{4}-([a-z]{2})-", doc)
            if not m or m.group(1) not in args.types:
                continue
        row = db.execute("SELECT status, files FROM docs WHERE url=?", (url,)).fetchone()
        if row and row[0] == "done" and all((out / f).exists() for f in row[1].split("|")):
            continue
        if args.limit and done_now >= args.limit:
            break
        done_now += 1
        db.execute("INSERT OR IGNORE INTO docs(url,country,company,slug,type,year,period,date) "
                   "VALUES(?,?,?,?,?,?,?,?)", (url, country, name, slug, dtype, year, period, date))
        try:
            sources = find_sources(site, url, out / "_debug")
            if not sources:
                raise ValueError("no PDF link found (page saved in _debug/)")
            folder.mkdir(parents=True, exist_ok=True)
            files = []
            for n, src in enumerate(sources, 1):
                target = folder / f"{safe(doc)}{'' if n == 1 else f'_{n}'}.pdf"
                if not target.exists():
                    download(drive, src, target)
                files.append(target.relative_to(out).as_posix())
            db.execute("UPDATE docs SET status='done', files=?, source=?, error=NULL WHERE url=?",
                       ("|".join(files), "|".join(sources), url))
            log.info("  OK   %s", doc)
        except (ValueError, requests.RequestException, OSError) as e:
            db.execute("UPDATE docs SET status='failed', error=? WHERE url=?", (str(e), url))
            log.warning("  FAIL %s: %s", doc, e)
        db.commit()


def export_manifest(db, out):
    cur = db.execute("SELECT * FROM docs ORDER BY country, company, date")
    with open(out / "manifest.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([c[0] for c in cur.description])
        w.writerows(cur)


def main():
    p = argparse.ArgumentParser(description="AfricanFinancials document downloader")
    p.add_argument("--country", nargs="+", help="codes or names, e.g. ke ghana")
    p.add_argument("--company", nargs="+", help="company slugs, e.g. ke-absa")
    p.add_argument("--types", nargs="+", help="ar=annual ir=interim ab=abridged pr=presentation")
    p.add_argument("--limit", type=int, help="max new documents per company (testing)")
    p.add_argument("--delay", type=float, default=4.0, help="min seconds between requests")
    p.add_argument("--output", default="downloads")
    p.add_argument("--list-countries", action="store_true")
    args = p.parse_args()

    if args.list_countries:
        print("\n".join(f"{k}  {v}" for k, v in COUNTRIES.items()))
        return
    by_name = {v.lower(): k for k, v in COUNTRIES.items()}
    wanted = [by_name.get(c.lower(), c.lower()) for c in (args.country or [])]
    if args.company:
        wanted = sorted({c.split("-")[0] for c in args.company})
    wanted = wanted or list(COUNTRIES)
    bad = [c for c in wanted if c not in COUNTRIES]
    if bad:
        p.error(f"unknown country: {bad}")

    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(out / "scraper.log", encoding="utf-8")])
    db = open_db(out / "state.db")
    site, drive = Client(args.delay), Client(args.delay)
    try:
        robots = RobotFileParser()
        r = site.get(f"{BASE}/robots.txt")
        robots.parse(r.text.splitlines() if r.ok else [])
        for path in ("/african-listed-companies/", "/company/x/", "/document/x/"):
            if not robots.can_fetch(UA, BASE + path):
                sys.exit(f"robots.txt disallows {path}; stopping.")
        everything = set() if args.company else sitemap_companies(site, robots)
        for code in wanted:
            country = COUNTRIES[code]
            if args.company:
                companies = [c for c in args.company if c.startswith(code + "-")]
            else:
                in_sitemap = {c for c in everything if c.startswith(code + "-")}
                companies = sorted(in_sitemap | list_companies(site, robots, code))
            log.info("=== %s: %d companies ===", country, len(companies))
            for slug in companies:
                try:
                    process(db, site, drive, out, country, slug, args)
                except requests.RequestException as e:
                    log.warning("Skipping %s for now: %s", slug, e)
    except Blocked as e:
        log.error("STOPPED: %s. Wait a few hours, then run again (try --delay 10).", e)
    except KeyboardInterrupt:
        log.info("Interrupted. Run the same command to continue.")
    finally:
        db.commit()
        export_manifest(db, out)


if __name__ == "__main__":
    main()
