#!/usr/bin/env python3
"""
Download Companies House "Accounts Monthly Data" ZIP file(s), with a live
progress counter so you can see exactly where the download is.

Usage:
    # Single file (archive month, e.g. January 2010)
    python download_ch_monthly_accounts.py --month January2010 --archive

    # Single file (current-year month, no --archive)
    python download_ch_monthly_accounts.py --month August2025

    # A whole range of archive months in one go
    python download_ch_monthly_accounts.py --from January2010 --to December2010 --archive

    # Custom output directory
    python download_ch_monthly_accounts.py --month January2010 --archive -o ./data/companies_house
"""

import argparse
import calendar
import os
import sys
import time
import requests

BASE_URL = "https://download.companieshouse.gov.uk"
ARCHIVE_PATH = "/archive"
CHUNK_SIZE = 1024 * 1024  # 1 MiB per chunk


def build_url(month_label: str, archive: bool) -> str:
    filename = f"Accounts_Monthly_Data-{month_label}.zip"
    if archive:
        return f"{BASE_URL}{ARCHIVE_PATH}/{filename}", filename
    return f"{BASE_URL}/{filename}", filename


def month_range(start_label: str, end_label: str):
    """Yield 'MonthYYYY' labels from start_label to end_label inclusive."""
    months = list(calendar.month_name)[1:]  # January..December

    def parse(label):
        for i, name in enumerate(months, start=1):
            if label.startswith(name):
                year = int(label[len(name):])
                return year, i
        raise ValueError(f"Could not parse month label: {label}")

    start_year, start_month = parse(start_label)
    end_year, end_month = parse(end_label)

    y, m = start_year, start_month
    while (y, m) <= (end_year, end_month):
        yield f"{months[m - 1]}{y}"
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1


def human(n_bytes: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n_bytes < 1024:
            return f"{n_bytes:.1f}{unit}"
        n_bytes /= 1024
    return f"{n_bytes:.1f}TiB"


def download_one(url: str, dest_path: str, file_no: int, total_files: int):
    if os.path.exists(dest_path):
        print(f"[{file_no}/{total_files}] {os.path.basename(dest_path)} already exists, skipping.")
        return True

    tmp_path = dest_path + ".part"
    headers = {}
    resume_from = 0
    if os.path.exists(tmp_path):
        resume_from = os.path.getsize(tmp_path)
        headers["Range"] = f"bytes={resume_from}-"

    try:
        with requests.get(url, stream=True, headers=headers, timeout=60) as r:
            if r.status_code == 416:
                # Already fully downloaded from a previous run
                os.rename(tmp_path, dest_path)
                print(f"[{file_no}/{total_files}] {os.path.basename(dest_path)} complete (resumed).")
                return True
            r.raise_for_status()

            total = r.headers.get("Content-Length")
            total = int(total) + resume_from if total is not None else None

            downloaded = resume_from
            mode = "ab" if resume_from else "wb"
            start_time = time.time()

            with open(tmp_path, mode) as f:
                for chunk in r.iter_content(chunk_size=CHUNK_SIZE):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)

                    elapsed = max(time.time() - start_time, 1e-6)
                    speed = (downloaded - resume_from) / elapsed

                    if total:
                        pct = downloaded / total * 100
                        bar_len = 30
                        filled = int(bar_len * downloaded / total)
                        bar = "#" * filled + "-" * (bar_len - filled)
                        sys.stdout.write(
                            f"\r[{file_no}/{total_files}] {os.path.basename(dest_path)} "
                            f"[{bar}] {pct:5.1f}%  {human(downloaded)}/{human(total)}  "
                            f"({human(speed)}/s)"
                        )
                    else:
                        sys.stdout.write(
                            f"\r[{file_no}/{total_files}] {os.path.basename(dest_path)} "
                            f"{human(downloaded)} downloaded  ({human(speed)}/s)"
                        )
                    sys.stdout.flush()

        os.rename(tmp_path, dest_path)
        print()  # newline after progress bar
        return True

    except requests.exceptions.RequestException as e:
        print(f"\n[{file_no}/{total_files}] FAILED: {url} -> {e}")
        return False


def main():
    ap = argparse.ArgumentParser(description="Download Companies House monthly accounts data ZIP(s).")
    ap.add_argument("--month", help="Single month label, e.g. January2010")
    ap.add_argument("--from", dest="from_month", help="Start month label for a range, e.g. January2010")
    ap.add_argument("--to", dest="to_month", help="End month label for a range, e.g. December2010")
    ap.add_argument("--archive", action="store_true",
                     help="Use the /archive/ path (needed for files older than the last 12 months)")
    ap.add_argument("-o", "--output-dir", default="./companies_house_accounts",
                     help="Directory to save ZIP files into (default: ./companies_house_accounts)")
    args = ap.parse_args()

    if args.month:
        month_labels = [args.month]
    elif args.from_month and args.to_month:
        month_labels = list(month_range(args.from_month, args.to_month))
    else:
        ap.error("Provide either --month, or both --from and --to")

    os.makedirs(args.output_dir, exist_ok=True)

    total = len(month_labels)
    ok, failed = 0, []

    print(f"Preparing to download {total} file(s) into {os.path.abspath(args.output_dir)}\n")

    for i, label in enumerate(month_labels, start=1):
        url, filename = build_url(label, args.archive)
        dest_path = os.path.join(args.output_dir, filename)
        success = download_one(url, dest_path, i, total)
        if success:
            ok += 1
        else:
            failed.append(label)

    print(f"\nDone: {ok}/{total} file(s) downloaded successfully.")
    if failed:
        print(f"Failed ({len(failed)}): {', '.join(failed)}")
        print("Tip: files older than the current rolling 12 months need --archive; "
              "some very old files 404 if Companies House hasn't restored them yet.")


if __name__ == "__main__":
    main()
