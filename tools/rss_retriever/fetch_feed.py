import argparse
import pathlib
import pickle
import re
from datetime import datetime, timezone
from typing import Any

import requests
import xmltodict
from yt_dlp import YoutubeDL


DEFAULT_CHANNEL_URL = "https://www.youtube.com/channel/UCea_GJg5QGvycBOrYjjkMJg"
DEFAULT_FEED_URL = (
    "https://www.youtube.com/feeds/videos.xml?channel_id=UCea_GJg5QGvycBOrYjjkMJg"
)
DEFAULT_MAX_VIDEOS = 300


def _cache_filename(feed_url: str) -> str:
    return re.sub(r"[^a-zA-Z0-9\.]", "_", feed_url) + ".dat"


def _iso_timestamp(entry: dict[str, Any]) -> str | None:
    timestamp = entry.get("timestamp")
    if timestamp is not None:
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()

    upload_date = entry.get("upload_date")
    if upload_date:
        return datetime.strptime(upload_date, "%Y%m%d").replace(
            tzinfo=timezone.utc
        ).isoformat()
    return None


def _youtube_entry(entry: dict[str, Any]) -> dict[str, Any]:
    video_id = entry["id"]
    channel_id = entry.get("channel_id")
    channel_url = entry.get("channel_url")
    channel_name = entry.get("channel") or entry.get("uploader")
    video_url = entry.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}"
    published = _iso_timestamp(entry)
    thumbnail = entry.get("thumbnail") or (
        f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    )

    result: dict[str, Any] = {
        "id": f"yt:video:{video_id}",
        "yt:videoId": video_id,
        "title": entry.get("title"),
        "link": {"@rel": "alternate", "@href": video_url},
    }
    if channel_id:
        result["yt:channelId"] = channel_id
    if channel_name or channel_url:
        result["author"] = {}
        if channel_name:
            result["author"]["name"] = channel_name
        if channel_url:
            result["author"]["uri"] = channel_url
    if published:
        result["published"] = published
        result["updated"] = published

    result["media:group"] = {
        "media:title": entry.get("title"),
        "media:content": {
            "@url": f"https://www.youtube.com/v/{video_id}?version=3",
            "@type": "application/x-shockwave-flash",
            "@width": "640",
            "@height": "390",
        },
        "media:thumbnail": {
            "@url": thumbnail,
            "@width": "480",
            "@height": "360",
        },
        "media:description": entry.get("description") or "",
    }
    if entry.get("view_count") is not None:
        result["media:group"]["media:community"] = {
            "media:statistics": {"@views": str(entry["view_count"])}
        }
    return result


def fetch_channel_entries(
    channel_url: str, max_videos: int = DEFAULT_MAX_VIDEOS
) -> list[dict[str, Any]]:
    if not channel_url.endswith(("/videos", "/streams", "/shorts")):
        channel_url = channel_url.rstrip("/") + "/videos"
    if max_videos < 1:
        raise ValueError("max_videos must be at least 1")

    options = {
        "extract_flat": False,
        "playlistend": max_videos,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
    }
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(channel_url, download=False)

    if not info:
        raise RuntimeError(f"Could not extract channel data from {channel_url}")

    entries = []
    skipped = 0
    for entry in info.get("entries", []):
        if entry:
            entries.append(entry)
        else:
            skipped += 1

    if not entries:
        raise RuntimeError(f"yt-dlp returned no usable videos for {channel_url}")
    if skipped:
        raise RuntimeError(
            f"yt-dlp could not extract {skipped} of "
            f"{len(entries) + skipped} channel entries"
        )
    return entries


def _video_id(entry: dict[str, Any]) -> str | None:
    return entry.get("yt:videoId") or entry.get("id", "").removeprefix("yt:video:")


def _merge_entries(
    live_entries: list[dict[str, Any]],
    cached_entries: list[dict[str, Any]],
    youtube_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    live_entries = (
        [live_entries] if isinstance(live_entries, dict) else live_entries
    )
    cached_entries = (
        [cached_entries] if isinstance(cached_entries, dict) else cached_entries
    )
    youtube_entries = (
        [youtube_entries] if isinstance(youtube_entries, dict) else youtube_entries
    )
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in (*live_entries, *cached_entries, *youtube_entries):
        video_id = _video_id(entry)
        if not video_id or video_id in seen:
            continue
        merged.append(entry)
        seen.add(video_id)
    return sorted(merged, key=lambda entry: entry.get("published") or "", reverse=True)


def fetch_channel_rss_dict(
    feed_url: str, channel_url: str, max_videos: int = DEFAULT_MAX_VIDEOS
) -> dict[str, Any]:
    response = requests.get(
        feed_url, timeout=10, headers={"User-Agent": "rss-retriever/1.0"}
    )
    response.raise_for_status()
    feed = xmltodict.parse(response.text)

    youtube_entries = [
        _youtube_entry(entry)
        for entry in fetch_channel_entries(channel_url, max_videos=max_videos)
    ]
    feed["feed"]["entry"] = _merge_entries(
        feed["feed"].get("entry", []), [], youtube_entries
    )
    return feed


def backfill_cache(
    feed_url: str,
    channel_url: str,
    cache_dir: pathlib.Path,
    max_videos: int = DEFAULT_MAX_VIDEOS,
) -> tuple[pathlib.Path, int]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / _cache_filename(feed_url)

    cached: dict[str, Any] | None = None
    cached_entries: list[dict[str, Any]] = []
    if cache_path.exists():
        with cache_path.open("rb") as file:
            cached = pickle.load(file)
        cached_entries = cached.get("feed", {}).get("entry", [])
        if isinstance(cached_entries, dict):
            cached_entries = [cached_entries]

    if cached is not None:
        feed = cached
        youtube_entries = [
            _youtube_entry(entry)
            for entry in fetch_channel_entries(
                channel_url, max_videos=max_videos
            )
        ]
    else:
        feed = fetch_channel_rss_dict(
            feed_url, channel_url, max_videos=max_videos
        )
        youtube_entries = []

    feed["feed"]["entry"] = _merge_entries(
        feed["feed"].get("entry", []), cached_entries, youtube_entries
    )

    temporary_path = cache_path.with_suffix(".tmp")
    with temporary_path.open("wb") as file:
        pickle.dump(feed, file, protocol=pickle.HIGHEST_PROTOCOL)
    temporary_path.replace(cache_path)
    return cache_path, len(feed["feed"]["entry"])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill an rss_retriever cache with a full YouTube channel history."
    )
    parser.add_argument("--channel-url", default=DEFAULT_CHANNEL_URL)
    parser.add_argument("--feed-url", default=DEFAULT_FEED_URL)
    parser.add_argument(
        "--cache-dir", type=pathlib.Path, default=pathlib.Path("cache")
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=DEFAULT_MAX_VIDEOS,
        help="number of most recent channel videos to look up (default: 300)",
    )
    args = parser.parse_args()

    print(
        f"Fetching the {args.max_videos} most recent videos for "
        f"{args.channel_url}..."
    )
    cache_path, count = backfill_cache(
        feed_url=args.feed_url,
        channel_url=args.channel_url,
        cache_dir=args.cache_dir,
        max_videos=args.max_videos,
    )
    print(f"Saved {count} videos to {cache_path}")


if __name__ == "__main__":
    main()
