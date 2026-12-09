from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from indexing import IndexQueue
import media
from movie2gif import Jobs, Library


class IndexQueueTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.media = root / "videos"
        self.media.mkdir()
        self.library = Library(root / "data")
        self.operations = []
        probe = patch("media.probe", side_effect=self.probe)
        probe.start()
        self.addCleanup(probe.stop)

    def probe(self, path, *, cancel=None):
        tracks = [{"index": 1, "forced": False, "title": "English"}]
        if path.stem == "ambiguous":
            tracks.append({"index": 2, "forced": False, "title": "Spanish"})
        stat = path.stat()
        return {"path": str(path), "title": path.stem, "size": stat.st_size, "modified": stat.st_mtime_ns,
                "tracks": tracks, "duration": 10, "picture": 0}

    def index(self, path, info, track, progress, cancel):
        self.operations.append((path.name, track["index"]))
        return self.library.index_video(info, track, [[{"start": 100, "end": 500, "text": path.stem}]])

    def file(self, name, data=b"video"):
        path = self.media / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def wait_until(self, check):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if value := check():
                return value
            sleep(0.025)
        self.fail("The indexing queue did not reach the expected state")

    def test_rescan_review_retry_and_nested_paths(self):
        nested = self.file("nested/clear.mkv")
        failed = self.file("bad.mkv", b"")
        self.file("ambiguous.mkv")
        self.file("filtered.mp4")
        queue = IndexQueue(self.library, self.index, lambda claim: claim())
        self.addCleanup(queue.close)
        queue.add_folder(self.media, ".mkv", True)
        self.wait_until(lambda: queue.status()["counts"] == {"error": 1, "indexed": 1, "review": 1})
        states = {item["state"]: item for item in queue.status()["files"]}
        self.assertEqual(self.operations, [("clear.mkv", 1)])

        queue.add_folder(self.media, ".mkv", True)
        self.wait_until(lambda: queue.status()["counts"] == {"error": 1, "review": 1, "skipped": 1})
        nested.write_bytes(b"updated content")
        queue.add_folder(self.media, ".mkv", True)
        self.wait_until(lambda: self.operations.count(("clear.mkv", 1)) == 2)
        failed.write_bytes(b"readable now")
        queue.retry(states["error"]["id"], None)
        queue.retry(states["review"]["id"], 2)
        self.wait_until(lambda: queue.status()["counts"] == {"indexed": 3})
        self.assertIn(("bad.mkv", 1), self.operations)
        self.assertIn(("ambiguous.mkv", 2), self.operations)

    def test_restart_retries_interrupted_file_and_waits_for_render(self):
        self.file("a.mkv")
        self.file("b.mkv")
        interrupted = Event()

        def before_restart(path, info, track, progress, cancel):
            interrupted.set()
            cancel.wait(8)
            media.check_cancelled(cancel)

        first = IndexQueue(self.library, before_restart, lambda claim: claim())
        self.addCleanup(first.close)
        first.add_folder(self.media, "", False)
        self.assertTrue(interrupted.wait(8))
        first.close()
        self.assertEqual(first.status()["counts"], {"queued": 1, "running": 1})

        jobs = Jobs()
        release_render = Event()
        self.addCleanup(jobs.pool.shutdown)
        self.addCleanup(release_render.set)

        def render(job_id, progress, cancel):
            release_render.wait(8)
            return {}

        render_id = jobs.start(("render",), render, discard=lambda result: None)
        second = IndexQueue(self.library, self.index, jobs.between_renders)
        self.addCleanup(second.close)
        self.wait_until(lambda: jobs.read(render_id)["state"] == "running")
        self.assertEqual(second.status()["counts"], {"queued": 2})
        release_render.set()
        self.wait_until(lambda: second.status()["counts"] == {"indexed": 2})
        self.assertEqual(self.operations, [("a.mkv", 1), ("b.mkv", 1)])

    def test_switching_tracks_replaces_the_index_even_when_the_file_is_unchanged(self):
        source = self.file("ambiguous.mkv")

        def index(path, info, track, progress, cancel):
            cues = [{"start": index * 900, "end": index * 900 + 600, "text": track["title"]}
                    for index in range(track["index"])]
            return self.library.index_video(info, track, [cues])

        queue = IndexQueue(self.library, index, lambda claim: claim())
        self.addCleanup(queue.close)
        job = queue.add_video(source, 1)
        self.wait_until(lambda: queue.read(job)["state"] == "done")
        self.assertEqual(self.library.listing()[0]["caption_count"], 1)

        job = queue.add_video(source, 2)
        self.wait_until(lambda: queue.read(job)["state"] == "done")
        video, = self.library.listing()
        self.assertEqual(video["track"]["index"], 2)
        self.assertEqual(video["caption_count"], 2)
        self.assertEqual(video["cue_count"], 1)
        self.assertFalse(self.library.search("English"))
