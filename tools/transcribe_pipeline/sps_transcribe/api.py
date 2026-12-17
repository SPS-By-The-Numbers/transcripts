"""Client for the Firebase functions that own the queue and the published data."""

import datetime

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Long enough to cover a whole run. Re-leasing our own entries always succeeds,
# so a crash does not lock us out.
LEASE_MINUTES = 10 * 60


class ApiError(Exception):
    pass


class LeaseRefused(ApiError):
    pass


class Api:
    def __init__(self, base, user_id, auth_code):
        self.base = base
        self.user_id = user_id
        self.auth = {"user_id": user_id, "auth_code": auth_code}
        self.session = requests.Session()
        # Every call is idempotent, so retrying any method is safe.
        self.session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=4, backoff_factor=2, allowed_methods=None,
            status_forcelist=[429, 502, 503, 504], raise_on_status=False)))

    def _call(self, method, endpoint, timeout=60, **params):
        url = f"https://{endpoint}-{self.base}"
        body = {**self.auth, **params}
        try:
            if method == "GET":
                response = self.session.get(url, params=body, timeout=timeout)
            else:
                response = self.session.request(method, url, json=body, timeout=timeout)
        except requests.RequestException as e:
            # The text of these includes the URL, which for GET includes the auth code.
            raise ApiError(f"{method} {endpoint}: {type(e).__name__}") from None
        if response.status_code != 200:
            error = LeaseRefused if (method == "PATCH" and response.status_code in (403, 404)) else ApiError
            raise error(f"{method} {endpoint}: {response.status_code} {response.text[:300]}")
        return response.json()["data"]

    def queue(self):
        """Returns {category: {video_id: entry}}."""
        # The server sends [] for an empty category.
        return {c: dict(v) if v else {} for c, v in self._call("GET", "video-queue").items()}

    def enqueue(self, category, video_ids):
        return self._call("POST", "video-queue", category=category, video_ids=video_ids)

    def lease(self, category, video_id):
        self._call("PATCH", "video-queue", category=category, video_ids=[video_id],
                   action="lease", lease_minutes=LEASE_MINUTES)

    def release(self, category, video_id):
        self._call("PATCH", "video-queue", category=category, video_ids=[video_id],
                   action="release")

    def fail(self, category, video_id, error, permanent=False):
        """Returns True if the video is now parked."""
        data = self._call("PATCH", "video-queue", category=category, video_ids=[video_id],
                          action="fail", error=error[:1000], permanent=permanent)
        return bool(data["entry"].get("parked"))

    def publish(self, category, video_id, transcript, metadata):
        self._call("PUT", "transcript", timeout=300, category=category, video_id=video_id,
                   transcripts={transcript["language"]: transcript}, metadata=metadata)

    def report(self, problems):
        self._call("POST", "pipeline-report", problems=[p[:1000] for p in problems[:100]])

    def dequeue(self, category, video_id):
        self._call("DELETE", "video-queue", category=category, video_ids=[video_id])


def is_available(entry, user_id, now=None):
    """Whether we could lease this entry. Mirrors lease() in functions/src/utils/queue.ts."""
    now = now or datetime.datetime.now(datetime.UTC)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if entry.get("parked") or entry.get("not_before", "") > stamp:
        return False
    return entry.get("lease_expires", "") <= stamp or entry.get("vast_instance") == user_id
