import contextlib
import datetime
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from sps_transcribe import __main__ as main
from sps_transcribe import api, gpu, store, vast, youtube

CAT = "sps-board"
OTHER = "seattle-city-council"


class FakeApi:
    """In-memory queue with the server's rules, as far as these tests need them."""
    user_id = "pi"

    def __init__(self, **videos):
        self.entries = {CAT: {v: {"add": str(i)} for i, v in enumerate(videos.get("queued", []))}, OTHER: {}}
        self.published, self.log, self.fail_publish = [], [], False

    def queue(self):
        return json.loads(json.dumps(self.entries))

    def enqueue(self, category, ids):
        new = [i for i in ids if i not in self.entries[category]]
        self.entries[category].update({i: {"add": "9"} for i in new})
        return new

    def lease(self, category, video):
        self.log.append(("lease", video))

    def release(self, category, video):
        self.log.append(("release", video))

    def fail(self, category, video, error, permanent=False):
        self.log.append(("fail", video, permanent))
        if permanent:
            self.entries[category][video]["parked"] = "now"
        return permanent

    def publish(self, category, video, transcript, metadata):
        if self.fail_publish:
            raise api.ApiError("500")
        self.published.append(video)

    def report(self, problems):
        if self.fail_publish:
            raise api.ApiError("500")
        self.log.append(("report", list(problems)))

    def dequeue(self, category, video):
        del self.entries[category][video]


class PipelineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name)

    def run_with(self, *queued):
        return main.Run(FakeApi(queued=queued), self.root)

    def item(self, video, duration=600, transcribed=False, category=CAT):
        item = store.WorkItem(self.root, category, video)
        store.write_atomic(item.audio, b"audio")
        store.write_atomic(item.info, json.dumps({"duration": duration, "metadata": {"t": 1}}).encode())
        if transcribed:
            store.write_atomic(item.transcript, b'{"language": "en", "segments": [1]}')
        return item


class FetchTest(PipelineTest):
    def fetch(self, run, outcomes, listed=("x",)):
        def download(item):
            outcome = outcomes.get(item.video_id)
            if outcome:
                raise outcome
            self.item(item.video_id)
        with mock.patch.object(youtube, "list_videos", side_effect=[list(listed), ["other"]]), \
                mock.patch.object(youtube, "download", side_effect=download) as patched:
            main.fetch(run)
        return [c.args[0].video_id for c in patched.call_args_list if c.args[0].category == CAT]

    def test_outcomes_map_to_queue_actions(self):
        run = self.run_with("ok", "gone", "flaky", "live")
        self.fetch(run, {"gone": youtube.Unavailable("private"), "flaky": youtube.DownloadFailed("403"),
                         "live": youtube.NotReady("is_live")}, listed=["ok"])
        self.assertIn(("fail", "gone", True), run.api.log)
        self.assertIn(("fail", "flaky", False), run.api.log)
        self.assertIn(("release", "live"), run.api.log)
        self.assertNotIn(("release", "ok"), run.api.log)
        self.assertTrue(store.WorkItem(self.root, CAT, "ok").downloaded)
        self.assertEqual(len(run.problems), 1)  # Only the video we gave up on.

    def test_block_stops_the_run_without_blaming_videos(self):
        run = self.run_with("a", "b")
        tried = self.fetch(run, {"a": youtube.Blocked("not a bot")}, listed=["a"])
        self.assertEqual(tried, ["a"])
        self.assertEqual(run.api.log, [("lease", "a"), ("release", "a")])
        self.assertTrue(run.problems)

    def test_already_downloaded_is_not_fetched_again(self):
        run = self.run_with("a")
        self.item("a")
        self.assertEqual(self.fetch(run, {}, listed=["a"]), [])

    def test_files_of_dequeued_videos_are_deleted(self):
        run = self.run_with()
        stale = self.item("stale")
        self.fetch(run, {}, listed=[])
        self.assertFalse(stale.dir.exists())

    def test_crash_releases_the_lease(self):
        run = self.run_with("a")
        with self.assertRaises(OSError):
            self.fetch(run, {"a": OSError("disk")}, listed=["a"])
        self.assertEqual(run.api.log[-1], ("release", "a"))


class TranscribeTest(PipelineTest):
    def transcribe(self, run, outcomes, rent=None):
        self.seen = []

        class Session:
            def has_time_for(_, item):
                return True

            def transcribe(_, item):
                self.seen.append(item.video_id)
                if outcomes.get(item.video_id):
                    raise outcomes[item.video_id]
                store.write_atomic(item.transcript, b'{"language": "en", "segments": [1]}')

        @contextlib.contextmanager
        def fake_rent(*_):
            yield Session()
        machines = mock.Mock(instances=mock.Mock(return_value=[]))
        main.transcribe(run, machines, rent=rent or fake_rent)
        return machines

    def test_publishes_and_dequeues(self):
        run = self.run_with("a", "b")
        items = [self.item("a", 9000), self.item("b", 100)]
        self.transcribe(run, {})
        self.assertEqual(run.api.published, ["b", "a"])  # Shortest first.
        self.assertEqual(run.api.entries[CAT], {})
        self.assertFalse(any(i.dir.exists() for i in items))
        self.assertEqual(run.problems, [])

    def test_no_audio_means_no_machine(self):
        rent = mock.Mock()
        self.transcribe(self.run_with("a"), {}, rent)
        rent.assert_not_called()

    def test_one_bad_video_does_not_stop_others(self):
        run = self.run_with("a", "b")
        self.item("a", 1), self.item("b", 2)
        self.transcribe(run, {"a": gpu.TranscriptionFailed("oom")})
        self.assertIn(("fail", "a", False), run.api.log)
        self.assertEqual(run.api.published, ["b"])

    def test_lost_machine_releases_the_rest(self):
        run = self.run_with("a", "b")
        self.item("a", 1), self.item("b", 2)
        self.transcribe(run, {"a": gpu.HostLost("gone")})
        self.assertEqual(self.seen, ["a"])
        self.assertIn(("fail", "a", False), run.api.log)
        self.assertIn(("release", "b"), run.api.log)
        self.assertTrue(run.problems)

    def test_no_machine_releases_everything(self):
        run = self.run_with("a")
        self.item("a")
        self.transcribe(run, {}, mock.Mock(side_effect=gpu.NoMachine("none")))
        self.assertEqual(run.api.log[-1], ("release", "a"))
        self.assertTrue(run.problems)

    def test_failed_publish_is_retried_without_a_machine(self):
        run = self.run_with("a")
        item = self.item("a", transcribed=True)
        run.api.fail_publish = True
        rent = mock.Mock()
        self.transcribe(run, {}, rent)
        self.assertTrue(item.transcribed)
        run.api.fail_publish = False
        self.transcribe(run, {}, rent)
        self.assertEqual(run.api.published, ["a"])
        rent.assert_not_called()


class ReportTest(PipelineTest):
    def test_reports_problems_and_survives_a_dead_server(self):
        run = self.run_with()
        run.problem("blocked by YouTube: 429")
        main.report(run)
        self.assertEqual(run.api.log, [("report", ["blocked by YouTube: 429"])])
        run.api.fail_publish = True
        main.report(run)

    def test_image_tag_matches_the_build(self):
        build = (pathlib.Path(__file__).parents[1] / "gpu" / "cloudbuild.yaml").read_text()
        self.assertIn(f"_TAG: {main.config.IMAGE.split(':')[1]}\n", build)


class RentTest(unittest.TestCase):
    def machines(self):
        running = {}

        class Fake:
            created = 0

            def instances(self, label):
                return [{"id": i} for i in running]

            def destroy(self, i):
                running.pop(i)

            def offers(self, **_):
                return [{"id": n, "machine_id": n, "dph_total": .1, "cpu_cores_effective": 12.5}
                        for n in range(5)]

            def create(self, offer_id, **_):
                self.created += 1
                running[self.created] = True
                return self.created
        return Fake(), running

    def test_destroyed_after_errors_and_exit(self):
        for error in (RuntimeError, SystemExit, KeyboardInterrupt):
            machines, running = self.machines()
            with mock.patch.object(gpu, "_wait_until_usable"), self.assertRaises(error):
                with gpu.rent(machines, [100]):
                    self.assertEqual(len(running), 1)
                    raise error
            self.assertEqual(running, {})

    def test_bad_machines_are_replaced_then_given_up_on(self):
        machines, running = self.machines()
        with mock.patch.object(gpu, "_wait_until_usable", side_effect=gpu.NoMachine("x")):
            with self.assertRaises(gpu.NoMachine), gpu.rent(machines, [100]):
                pass
        self.assertEqual(machines.created, gpu.MAX_BOOT_ATTEMPTS)
        self.assertEqual(running, {})

    def test_failed_listing_prevents_renting(self):
        machines, _ = self.machines()
        machines.instances = mock.Mock(side_effect=vast.VastError("410"))
        with self.assertRaises(vast.VastError), gpu.rent(machines, [100]):
            pass
        self.assertEqual(machines.created, 0)


class VastTest(unittest.TestCase):
    def client(self, *responses):
        patcher = mock.patch.object(vast.requests, "request", side_effect=responses)
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        return vast.Vast("sekrit", sleep=lambda _: None)

    @staticmethod
    def response(status, body):
        return mock.Mock(ok=status < 400, status_code=status, content=b"x",
                         text=json.dumps(body), json=lambda: body)

    def test_lists_every_page_and_filters_by_label(self):
        client = self.client(
            self.response(200, {"instances": [{"id": 1, "label": "x"}], "next_token": "t"}),
            self.response(200, {"instances": [{"id": 2, "label": "y"}, {"id": 3, "label": None}]}))
        self.assertEqual([i["id"] for i in client.instances("y")], [2])

    def test_key_is_not_in_errors(self):
        client = self.client(self.response(410, {"error": "gone"}))
        with self.assertRaises(vast.VastError) as caught:
            client.instances("y")
        self.assertNotIn("sekrit", str(caught.exception))
        self.assertNotIn("sekrit", str(self.request.call_args.args) + str(self.request.call_args.kwargs["params"]))

    def test_create_is_not_retried_when_the_result_is_unknown(self):
        client = self.client(vast.requests.ConnectionError())
        with self.assertRaises(vast.VastError):
            client.create(1, image="i", label="l", disk_gb=1, onstart="")
        self.assertEqual(self.request.call_count, 1)


class HelpersTest(unittest.TestCase):
    def test_classify(self):
        for message, expected in [
                ("Sign in to confirm you\u2019re not a bot", youtube.Blocked),
                ("Video unavailable. This content isn't available, try again later", youtube.Blocked),
                ("[youtube] ZljNuSXi7sI: This video is unavailable", youtube.Unavailable),
                ("Private video. Sign in if you've been granted access", youtube.NotReady),
                ("This live event will begin in 3 hours", youtube.NotReady),
                ("unable to download video data: HTTP Error 403: Forbidden", youtube.DownloadFailed)]:
            self.assertIs(type(youtube.classify(message)), expected, message)

    def test_clean_transcript(self):
        raw = b'{"language": "en", "segments": [{"text": "hi", "words": [{"word": "hi", "score": NaN, "start": null}]}]}'
        cleaned = gpu.clean_transcript(raw)
        self.assertEqual(cleaned["segments"][0]["words"], [{"word": "hi"}])
        json.dumps(cleaned, allow_nan=False)
        for bad in (b'{"segments": [], "language": "en"}', b"{"):
            with self.assertRaises(gpu.TranscriptionFailed):
                gpu.clean_transcript(bad)

    def test_is_available(self):
        now = datetime.datetime(2026, 12, 17, tzinfo=datetime.UTC)
        future, past = "2026-12-18T00:00:00.000Z", "2026-12-16T00:00:00.000Z"
        for entry, expected in [
                ({}, True), ({"lease_expires": ""}, True), ({"parked": past}, False),
                ({"not_before": future}, False), ({"not_before": past}, True),
                ({"lease_expires": future, "vast_instance": "other"}, False),
                ({"lease_expires": future, "vast_instance": "pi"}, True)]:
            self.assertEqual(api.is_available(entry, "pi", now), expected, entry)

    def test_five_hour_video_gets_enough_time(self):
        # The old limit was 10 minutes per video. Observed speed is about 10x.
        self.assertGreater(gpu.timeout_seconds(18012), 18012 / 10 * 2)
        self.assertGreater(gpu.session_seconds([18012]), 18012 / 10 * 2)

    def test_secrets(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CREDENTIALS_DIRECTORY=d):
            pathlib.Path(d, "a").write_text("x\n")
            pathlib.Path(d, "empty").write_text("")
            self.assertEqual(main.config.secret("a"), "x")
            self.assertIsNone(main.config.secret("empty", required=False))
            with self.assertRaises(main.config.MissingSecret):
                main.config.secret("empty")


if __name__ == "__main__":
    unittest.main()
