#!/usr/bin/env python3
"""
Fetch YouTube transcripts for every video in a JSON list and save
ONE JSON FILE PER VIDEO, plus a combined transcripts.jsonl for training.

Install:   pip install youtube-transcript-api
Run:       python fetch_transcripts.py videos.json
           python fetch_transcripts.py videos.json --delay 6 --max-blocks 3
           python fetch_transcripts.py videos.json --proxy http://user:pass@host:port
           
           python fetch_transcripts.py financial_inclusion.json --proxy socks4://130.193.123.34:5678
           python fetch_transcripts.py financial_inclusion.json --proxy socks4://212.39.114.139:5678
           python fetch_transcripts.py financial_inclusion.json --proxy socks4://96.36.50.99:39593 
           python fetch_transcripts.py financial_inclusion.json --max-blocks 5 --proxy socks4://88.247.31.164:4153
           
           

            curl -x http://103.88.234.239:40016 -I https://www.youtube.com --max-time 10
            
Resumable:
  - videos that already have an output file are skipped
  - videos with no captions (permanent failures) are remembered in _failed.json and skipped
  - videos that failed only because of an IP block are retried on the next run
  - the script stops by itself after several IP blocks in a row
"""
import argparse
import html
import json
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path

from youtube_transcript_api import (
    YouTubeTranscriptApi,
    IpBlocked,
    RequestBlocked,
    TranscriptsDisabled,
    NoTranscriptFound,
    VideoUnavailable,
)

PERMANENT = (TranscriptsDisabled, NoTranscriptFound, VideoUnavailable)
BLOCKED = (IpBlocked, RequestBlocked)


def clean_text(snippets):
    text = " ".join(s["text"].replace("\n", " ") for s in snippets)
    text = re.sub(r"\[(?:Music|Applause|Laughter|Musique|Applaudissements)\]", " ", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def get_transcript(api, video_id, langs):
    tlist = api.list(video_id)
    try:
        t = tlist.find_manually_created_transcript(langs)
    except Exception:
        try:
            t = tlist.find_generated_transcript(langs)
        except Exception:
            t = next(iter(tlist))
    fetched = t.fetch()
    return {"language": t.language_code, "is_generated": t.is_generated,
            "snippets": fetched.to_raw_data()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("--out", default="transcripts")
    ap.add_argument("--langs", nargs="+", default=["en", "fr", "pt", "ar"])
    ap.add_argument("--delay", type=float, default=5.0, help="base seconds between requests (random jitter added)")
    ap.add_argument("--max-blocks", type=int, default=3, help="stop after this many IP blocks in a row")
    ap.add_argument("--proxy", default=None, help="optional http(s) proxy URL")
    ap.add_argument("--keep-segments", action="store_true")
    args = ap.parse_args()

    input_path = Path(args.input)
    videos = json.loads(input_path.read_text(encoding="utf-8"))

    # Each input JSON gets its own output directory:
    # transcripts/<input filename without .json>/
    out = Path(args.out) / input_path.stem
    out.mkdir(parents=True, exist_ok=True)


    seen, unique = set(), []
    for v in videos:
        if v["video_id"] not in seen:
            seen.add(v["video_id"])
            unique.append(v)

    # permanent failures from earlier runs (no captions etc.) are not retried
    failed_path = out / "_failed.json"
    permanent_failed = {}
    if failed_path.exists():
        for item in json.loads(failed_path.read_text(encoding="utf-8")):
            if item.get("permanent"):
                permanent_failed[item["video_id"]] = item

    if args.proxy:
        from youtube_transcript_api.proxies import GenericProxyConfig
        api = YouTubeTranscriptApi(proxy_config=GenericProxyConfig(http_url=args.proxy, https_url=args.proxy))
    else:
        api = YouTubeTranscriptApi()

    blocked_streak = 0
    stopped_early = False
    temp_failed = {}

    for i, v in enumerate(unique, 1):
        vid = v["video_id"]
        path = out / f"{vid}.json"
        if path.exists() or vid in permanent_failed:
            continue
        try:
            tr = get_transcript(api, vid, args.langs)
            text = clean_text(tr["snippets"])
            if not text:
                raise ValueError("empty transcript")
            record = {
                "id": vid, "source": "youtube",
                "url": v.get("url") or f"https://www.youtube.com/watch?v={vid}",
                "title": html.unescape(v.get("title", "")),
                "channel": v.get("channel"),
                "published_at": v.get("published_at"),
                "language": tr["language"],
                "transcript_type": "auto" if tr["is_generated"] else "manual",
                "dataset": v.get("dataset"),
                "tags": v.get("tags", []),
                "description": html.unescape(v.get("description", "")),
                "duration": v.get("duration"),
                "num_words": len(text.split()),
                "text": text,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
            }
            if args.keep_segments:
                record["segments"] = tr["snippets"]
            path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[{i}/{len(unique)}] OK   {vid}  ({record['num_words']} words, {record['language']})")
            blocked_streak = 0
        except BLOCKED as e:
            blocked_streak += 1
            temp_failed[vid] = {"video_id": vid, "url": v.get("url"), "reason": "IpBlocked", "permanent": False}
            print(f"[{i}/{len(unique)}] BLOCKED {vid}  ({blocked_streak}/{args.max_blocks})")
            if blocked_streak >= args.max_blocks:
                print("\nToo many IP blocks in a row - stopping. Wait a few hours, change network/VPN or use --proxy, then re-run.")
                stopped_early = True
                break
            time.sleep(30 * blocked_streak)  # back off
            continue
        except Exception as e:
            perm = isinstance(e, PERMANENT)
            reason = type(e).__name__
            item = {"video_id": vid, "url": v.get("url"), "reason": reason, "permanent": perm}
            if perm:
                permanent_failed[vid] = item
            else:
                temp_failed[vid] = item
            print(f"[{i}/{len(unique)}] FAIL {vid}  {reason}")
            blocked_streak = 0
        time.sleep(args.delay + random.uniform(0, args.delay * 0.5))

    all_failed = list(permanent_failed.values()) + list(temp_failed.values())
    if all_failed:
        failed_path.write_text(json.dumps(all_failed, ensure_ascii=False, indent=2), encoding="utf-8")

    with open(out / "transcripts.jsonl", "w", encoding="utf-8") as f:
        for p in sorted(out.glob("*.json")):
            if p.name.startswith("_"):
                continue
            f.write(json.dumps(json.loads(p.read_text(encoding="utf-8")), ensure_ascii=False) + "\n")

    done = len([p for p in out.glob("*.json") if not p.name.startswith("_")])
    print(f"\n{done}/{len(unique)} transcripts saved, {len(permanent_failed)} without captions, "
          f"{len(temp_failed)} to retry{' (stopped early)' if stopped_early else ''}. Output: {out.resolve()}")


if __name__ == "__main__":
    main()