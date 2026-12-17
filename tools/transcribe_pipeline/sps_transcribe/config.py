"""Settings. Plain values come from the environment, secrets from systemd credentials."""

import os
import pathlib

# Keep in sync with CATEGORY_CHANNEL_MAP in config/constants.ts. Processed in this order.
CATEGORY_URLS = {
    "sps-board":
        "https://www.youtube.com/channel/UC07MVxpRKdDJmqwWDGYqotA/videos",
    "seattle-city-council":
        "https://www.youtube.com/playlist?list=PLhfhh0Ed-ZC2d0zuuzyCf1gaPaKfH4k4f",
}

API_BASE = os.environ.get("SPS_API_BASE", "rdcihhc4la-uw.a.run.app")
API_USER_ID = os.environ.get("SPS_API_USER_ID", "orangepi")
STATE_DIR = pathlib.Path(os.environ.get("STATE_DIRECTORY", "./state"))

# More than this waits for the next run. Bounds disk use and the length of a run.
MAX_VIDEOS_PER_RUN = int(os.environ.get("SPS_MAX_VIDEOS", "20"))
# Skip downloads that would leave less than this free.
MIN_FREE_BYTES = 3 * 1024**3

IMAGE = os.environ.get("SPS_IMAGE", "ghcr.io/sps-by-the-numbers/transcribe-gpu:whisperx-3.8.6")
MODEL = "large-v3-turbo"
MAX_DOLLARS_PER_HOUR = float(os.environ.get("SPS_MAX_DPH", "0.50"))


class MissingSecret(Exception):
    pass


def secret(name, required=True):
    """Reads a secret passed with LoadCredential=, so it is never in the environment."""
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        path = pathlib.Path(directory) / name
        if path.exists():
            value = path.read_text().strip()
            if value:
                return value
    if required:
        raise MissingSecret(f"credential {name!r} is not set")
    return None
