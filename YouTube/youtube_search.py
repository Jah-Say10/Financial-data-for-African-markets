import json
import time
import requests
from datetime import datetime, timezone
from keywords import african_finance_keywords

# API_KEY = "AIzaSyASahUTOr03G74-4GcGDoHkScmoG94sIy0"
API_KEY = "AIzaSyA465qdQ9-SQpQv4RU7PTCadrv9kkKYOrM"

SEARCH_URL = "https://www.googleapis.com/youtube/v3/search"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
MAX_RESULTS = 100
KEY = "finance_africa_arabe_3"  # Change this to the desired keyword set

# ============================================================
# 1. SEARCH YOUTUBE
# ============================================================

def search_youtube(keyword, max_results=MAX_RESULTS):
    """
    Search YouTube for videos matching a keyword.

    YouTube allows a maximum of 50 results per API request,
    so pagination is used to collect up to max_results.
    """

    videos = []
    next_page_token = None

    while len(videos) < max_results:

        remaining = max_results - len(videos)
        request_size = min(50, remaining)

        params = {
            "part": "snippet",
            "q": keyword,
            "type": "video",
            "maxResults": request_size,
            "key": API_KEY
        }

        if next_page_token:
            params["pageToken"] = next_page_token

        response = requests.get(
            SEARCH_URL,
            params=params,
            timeout=30
        )

        response.raise_for_status()

        data = response.json()

        for item in data.get("items", []):

            video_id = item.get("id", {}).get("videoId")

            if not video_id:
                continue

            snippet = item.get("snippet", {})

            videos.append({
                "video_id": video_id,
                "title": snippet.get("title"),
                "description": snippet.get("description"),
                "channel": snippet.get("channelTitle"),
                "channel_id": snippet.get("channelId"),
                "published_at": snippet.get("publishedAt"),
                "thumbnail": (
                    snippet.get("thumbnails", {})
                    .get("high", {})
                    .get("url")
                ),
                "url": f"https://www.youtube.com/watch?v={video_id}"
            })

        next_page_token = data.get("nextPageToken")

        if not next_page_token:
            break

        time.sleep(0.1)

    return videos[:max_results]


# ============================================================
# 2. GET DETAILED VIDEO INFORMATION
# ============================================================

def get_video_details(video_ids):
    """
    Get additional metadata for videos.

    Includes:
    - duration
    - tags
    - category
    - views
    - likes
    - comments
    """

    if not video_ids:
        return {}

    details = {}

    # YouTube allows up to 50 IDs per request
    for i in range(0, len(video_ids), 50):

        batch = video_ids[i:i + 50]

        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ",".join(batch),
            "key": API_KEY
        }

        response = requests.get(
            VIDEOS_URL,
            params=params,
            timeout=30
        )

        response.raise_for_status()

        data = response.json()

        for item in data.get("items", []):

            video_id = item["id"]

            snippet = item.get("snippet", {})
            content = item.get("contentDetails", {})
            statistics = item.get("statistics", {})

            details[video_id] = {
                "category_id": snippet.get("categoryId"),
                "tags": snippet.get("tags", []),
                "default_language": snippet.get(
                    "defaultLanguage"
                ),
                "duration": content.get("duration"),
                "definition": content.get("definition"),

                "view_count": int(
                    statistics.get("viewCount", 0)
                ),

                "like_count": int(
                    statistics.get("likeCount", 0)
                ),

                "comment_count": int(
                    statistics.get("commentCount", 0)
                )
            }

    return details


# ============================================================
# 3. MERGE VIDEO INFORMATION
# ============================================================

def enrich_videos(videos):

    video_ids = [
        video["video_id"]
        for video in videos
    ]

    details = get_video_details(video_ids)

    enriched = []

    for video in videos:

        video_id = video["video_id"]

        video_details = details.get(
            video_id,
            {}
        )

        video.update(video_details)

        enriched.append(video)

    return enriched


# ============================================================
# 4. SAVE JSON
# ============================================================

def save_json(data, filename):

    with open(
        filename,
        "w",
        encoding="utf-8"
    ) as f:

        json.dump(
            data,
            f,
            ensure_ascii=False,
            indent=4
        )


# ============================================================
# 5. MAIN COLLECTION
# ============================================================

keyword = african_finance_keywords[KEY]

all_videos = []

for value in keyword:

    print(
        f"\nSearching YouTube for: {value}"
    )

    results = search_youtube(
        value,
        max_results=MAX_RESULTS
    )

    print(
        f"Found {len(results)} videos"
    )

    # Add the search keyword
    for video in results:

        video["search_keyword"] = value

    # Get additional metadata
    results = enrich_videos(results)

    all_videos.extend(results)


# ============================================================
# 6. REMOVE DUPLICATES
# ============================================================

unique_videos = {}

for video in all_videos:

    video_id = video["video_id"]

    if video_id not in unique_videos:

        unique_videos[video_id] = video


all_videos = list(
    unique_videos.values()
)


# ============================================================
# 7. ADD DATASET PROVENANCE
# ============================================================

collection_date = datetime.now(
    timezone.utc
).isoformat()

for video in all_videos:

    video["source"] = "youtube"

    video["collected_at"] = collection_date

    video["dataset"] = KEY


# ============================================================
# 8. SAVE
# ============================================================

output_file = f"{KEY}.json"

save_json(all_videos, output_file)

print(
    f"\nDone!"
)

print(
    f"Unique videos: {len(all_videos)}"
)

print(
    f"Saved to: {output_file}"
)