"""Discovery and download. The only code that talks to YouTube or parses its media."""

import datetime
import json
import logging
import subprocess

import yt_dlp

from .store import write_atomic

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000  # What whisper resamples to anyway.


class DownloadFailed(Exception):
    """This video did not download, but might next time."""


class Unavailable(DownloadFailed):
    """This video will not become downloadable by retrying."""


class NotReady(Exception):
    """Live, upcoming, private, or still being processed by YouTube.

    Private counts because channels upload videos as private and publish them later.
    """


class Blocked(Exception):
    """YouTube is refusing us, so every other video would fail as well."""


# Checked in order. "This content isn't available, try again later" is YouTube's
# session rate limit and must not be mistaken for a missing video.
_ERROR_PATTERNS = [
    (Blocked, ["not a bot", "http error 429", "too many requests", "rate-limited",
               "try again later"]),
    (NotReady, ["live event will begin", "premieres in", "is upcoming",
                "live stream recording is not available", "processing this video",
                "private video", "video is private"]),
    (Unavailable, ["video unavailable", "video is unavailable", "has been removed", "been terminated",
                   "confirm your age", "members-only", "not available in your country"]),
]


def classify(message):
    lowered = message.lower().replace("\u2019", "'")
    for error, patterns in _ERROR_PATTERNS:
        if any(p in lowered for p in patterns):
            return error(message)
    return DownloadFailed(message)


def _options(**extra):
    return {"quiet": True, "no_warnings": False, "noprogress": True, "logger": logger,
            "socket_timeout": 30, "retries": 5, "cachedir": False, **extra}


def list_videos(url):
    """Returns the finished videos of a channel or playlist. Live ones are found once they end."""
    try:
        with yt_dlp.YoutubeDL(_options(extract_flat="in_playlist")) as ydl:
            entries = ydl.extract_info(url, download=False)["entries"]
            return [e["id"] for e in entries
                    if e and e.get("live_status") not in ("is_live", "is_upcoming", "post_live")]
    except yt_dlp.utils.YoutubeDLError as e:
        raise classify(str(e)) from e


def make_metadata(info):
    """The `metadata` object that PUT /transcript expects."""
    if info.get("upload_date"):
        published = datetime.datetime.strptime(info["upload_date"], "%Y%m%d")
    else:
        published = datetime.datetime.now()
    return {
        "video_id": info["id"],
        "channel_id": info.get("uploader_url") or info.get("channel_url") or "",
        "title": info.get("title") or "missing title",
        "description": info.get("description") or "",
        "publish_date": published.isoformat(),
    }


def download(item):
    """Leaves mono Opus audio and the video's metadata in the item's directory."""
    item.discard()
    item.dir.mkdir(parents=True)
    url = f"https://www.youtube.com/watch?v={item.video_id}"
    options = _options(format="bestaudio/best", noplaylist=True,
                       outtmpl=str(item.dir / "original.%(ext)s"))
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
            # Downloading a live stream would only end when the stream does.
            if info.get("live_status") in ("is_live", "is_upcoming", "post_live"):
                raise NotReady(info["live_status"])
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.YoutubeDLError as e:
        raise classify(str(e)) from e

    original = next(item.dir.glob("original.*"), None)
    if original is None:
        raise DownloadFailed("yt-dlp finished without writing a file")

    converted = item.dir / "converting.opus"
    _run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", original, "-vn",
          "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "libopus", "-b:a", "48k", converted])
    duration = float(_run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "csv=p=0", converted]))

    # A truncated download still converts cleanly, so compare with what YouTube reported.
    expected = info.get("duration")
    if expected and duration < expected * 0.98 - 5:
        raise DownloadFailed(f"got {duration:.0f}s of audio, expected {expected}s")

    original.unlink()
    write_atomic(item.info, json.dumps(
        {"duration": duration, "metadata": make_metadata(info)}).encode())
    converted.rename(item.audio)
    logger.info("%s: %.0f min of audio, %.0f MB", item, duration / 60,
                item.audio.stat().st_size / 1e6)


def _run(command):
    result = subprocess.run([str(c) for c in command], capture_output=True, text=True)
    if result.returncode != 0:
        raise DownloadFailed(f"{command[0]} failed: {result.stderr[-500:]}")
    return result.stdout
