"""Entry points, run as separate systemd services so each gets only the secrets it needs.

  fetch       find new videos and download their audio
  transcribe  rent a GPU if there is audio waiting, then publish the results
  status      print the queue
  probe ID    download one video and throw it away, to test access to YouTube
"""

import argparse
import datetime
import json
import logging
import os
import shutil
import signal
import sys

import requests

from . import config, gpu, store
from .api import Api, ApiError, LeaseRefused, is_available
from .vast import Vast, VastError

logger = logging.getLogger("sps_transcribe")


class Run:
    """One invocation. `problems` are the things a person should look at."""

    def __init__(self, api, root=None):
        self.api = api
        self.root = root or config.STATE_DIR
        self.problems = []

    def problem(self, message):
        logger.error(message)
        self.problems.append(message)

    def fail(self, item, error, permanent=False):
        logger.warning("%s failed: %s", item, error)
        if self.api.fail(item.category, item.video_id, str(error), permanent):
            self.problem(f"gave up on {item}: {error}")
            item.discard()


def wanted(video_id):
    only = os.environ.get("SPS_ONLY")
    return not only or video_id in only.split(",")


def fetch(run):
    from . import youtube  # Only this command needs yt-dlp.

    blocked = False
    for category, url in config.CATEGORY_URLS.items():
        try:
            videos = youtube.list_videos(url)
            added = run.api.enqueue(category, videos)
            logger.info("%s: %d videos, %d new: %s", category, len(videos), len(added), added)
            if not videos:
                run.problem(f"{category}: YouTube listed no videos")
        except youtube.Blocked as e:
            run.problem(f"blocked by YouTube: {e}")
            blocked = True
            break
        except (youtube.DownloadFailed, youtube.NotReady, ApiError) as e:
            run.problem(f"could not update {category}: {e}")

    queue = run.api.queue()
    for item in store.items(run.root):
        entry = queue.get(item.category, {}).get(item.video_id)
        if not entry or entry.get("parked"):
            logger.info("%s is no longer queued, deleting its files", item)
            item.discard()

    if blocked:
        return

    ready = sum(i.downloaded for i in store.items(run.root))
    for category in [*config.CATEGORY_URLS, *(queue.keys() - config.CATEGORY_URLS.keys())]:
        entries = queue.get(category, {})
        for video_id in sorted(entries, key=lambda v: entries[v].get("add", "")):
            item = store.WorkItem(run.root, category, video_id)
            if item.downloaded or not wanted(video_id) or not is_available(entries[video_id], run.api.user_id):
                continue
            if ready >= config.MAX_VIDEOS_PER_RUN:
                logger.info("enough for this run, leaving the rest queued")
                return
            if shutil.disk_usage(run.root).free < config.MIN_FREE_BYTES:
                run.problem("disk is nearly full, not downloading more")
                return
            try:
                run.api.lease(category, video_id)
            except LeaseRefused as e:
                logger.info("skipping %s: %s", item, e)
                continue
            try:
                youtube.download(item)
                ready += 1
            except youtube.NotReady as e:
                logger.info("%s is not ready: %s", item, e)
                item.discard()
                run.api.release(category, video_id)
            except youtube.Blocked as e:
                run.problem(f"blocked by YouTube: {e}")
                item.discard()
                run.api.release(category, video_id)
                return
            except youtube.DownloadFailed as e:
                item.discard()
                run.fail(item, e, permanent=isinstance(e, youtube.Unavailable))
            except BaseException:
                item.discard()
                run.api.release(category, video_id)
                raise


def publish(run, item):
    """Uploads a finished transcript. If this fails the files stay, and the next run retries it."""
    try:
        run.api.publish(item.category, item.video_id,
                        json.loads(item.transcript.read_text()), item.metadata)
        run.api.dequeue(item.category, item.video_id)
    except ApiError as e:
        run.problem(f"could not publish {item}: {e}")
        return
    item.discard()
    logger.info("published %s", item)


def transcribe(run, vast, hf_token=None, rent=gpu.rent):
    queue = run.api.queue()
    pending = []
    for item in store.items(run.root):
        entry = queue.get(item.category, {}).get(item.video_id)
        if not entry or not wanted(item.video_id):
            continue
        if item.transcribed:
            publish(run, item)
        elif item.downloaded and is_available(entry, run.api.user_id):
            try:
                run.api.lease(item.category, item.video_id)
                pending.append(item)
            except LeaseRefused as e:
                logger.info("skipping %s: %s", item, e)

    if not pending:
        logger.info("nothing to transcribe")
        gpu.reap(vast)
        return

    # Short ones first, so one huge video cannot hold up everything else.
    pending.sort(key=lambda i: (list(config.CATEGORY_URLS).index(i.category)
                                if i.category in config.CATEGORY_URLS else 99, i.duration))
    unfinished = list(pending)
    try:
        with rent(vast, [i.duration for i in pending], hf_token) as session:
            for item in pending:
                if not session.has_time_for(item):
                    logger.info("no time left for %s", item)
                    continue
                try:
                    session.transcribe(item)
                except gpu.TranscriptionFailed as e:
                    unfinished.remove(item)
                    run.fail(item, e)
                except gpu.HostLost as e:
                    # Counts against the video, in case it is what takes machines down.
                    unfinished.remove(item)
                    run.fail(item, f"machine lost: {e}")
                    run.problem(f"lost the machine during {item}: {e}")
                    break
                else:
                    unfinished.remove(item)
                    publish(run, item)
    except (gpu.NoMachine, VastError) as e:
        run.problem(f"vast.ai: {e}")
    finally:
        for item in unfinished:
            try:
                run.api.release(item.category, item.video_id)
            except ApiError as e:
                logger.warning("could not release %s: %s", item, e)


def probe(root, video_id):
    from . import youtube
    item = store.WorkItem(root / "probe", "probe", video_id)
    try:
        for category, url in config.CATEGORY_URLS.items():
            print(f"{category}: {len(youtube.list_videos(url))} videos listed")
        youtube.download(item)
        print(f"{item.metadata['title']}: {item.duration:.0f}s, {item.audio.stat().st_size} bytes")
    finally:
        shutil.rmtree(root / "probe", ignore_errors=True)


def print_status(run):
    for category, entries in run.api.queue().items():
        for video_id, entry in entries.items():
            state = "parked" if entry.get("parked") else (
                "available" if is_available(entry, run.api.user_id) else "waiting")
            print(f"{category}/{video_id}  {state}  attempts={entry.get('attempts', 0)}  "
                  f"{entry.get('last_error', '')[:120]}")


def record_fetch(run):
    store.write_atomic(run.root / "last_fetch.json", json.dumps({
        "time": datetime.datetime.now(datetime.UTC).isoformat(), "problems": run.problems}).encode())


def fetch_problems(root):
    try:
        last = json.loads((root / "last_fetch.json").read_text())
        age = datetime.datetime.now(datetime.UTC) - datetime.datetime.fromisoformat(last["time"])
    except (OSError, ValueError):
        return ["fetch has never finished"]
    if age > datetime.timedelta(hours=6):
        return [f"fetch last finished {age.total_seconds() / 3600:.0f}h ago"]
    return last["problems"]


def report(problems, url):
    """Pings a dead man's switch, which alerts if pings report failure or stop coming."""
    if not url:
        return
    try:
        # No details are sent. They are in the journal.
        requests.get(url + ("/fail" if problems else ""), timeout=20)
    except requests.RequestException as e:
        logger.warning("health check ping failed: %s", type(e).__name__)


def main():
    parser = argparse.ArgumentParser(prog="sps_transcribe", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["fetch", "transcribe", "status", "probe"])
    parser.add_argument("video_id", nargs="?")
    args = parser.parse_args()
    command = args.command
    if (command == "probe") != bool(args.video_id):
        parser.error("probe needs a video ID, and nothing else takes one")

    # The journal adds timestamps.
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # systemd stops us with SIGTERM. Unwind normally so the machine gets destroyed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))

    if command == "probe":
        probe(config.STATE_DIR, args.video_id)
        return 0

    run = Run(Api(config.API_BASE, config.API_USER_ID, config.secret("api_auth_code")))
    if command == "status":
        print_status(run)
        return 0

    health_url = None
    try:
        if command == "fetch":
            try:
                fetch(run)
            finally:
                record_fetch(run)
        else:
            health_url = config.secret("healthcheck_url", required=False)
            run.problems += fetch_problems(run.root)
            store.prune_logs(run.root)
            transcribe(run, Vast(config.secret("vast_api_key")),
                       config.secret("hf_token", required=False))
    except Exception as e:
        logger.exception("run failed")
        run.problems.append(type(e).__name__)
    if command == "transcribe":
        report(run.problems, health_url)
    return 1 if run.problems else 0


if __name__ == "__main__":
    sys.exit(main())
