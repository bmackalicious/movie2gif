from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
import unittest
from unittest.mock import patch

from history import ExportHistory
import media
from movie2gif import Library


class ExportHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.media = root / "videos"
        self.media.mkdir()
        environment = patch.dict("os.environ", {"MOVIE2GIF_MEDIA_ROOT": str(self.media)})
        environment.start()
        self.addCleanup(environment.stop)
        self.exports = root / "exports"
        self.exports.mkdir()
        self.previews = root / "previews"
        self.previews.mkdir()
        self.history = ExportHistory(Library(root / "data"), self.exports, self.previews)
        self.source = self.media / "original.mkv"
        self.source.write_bytes(b"original video")
        stat = self.source.stat()
        self.recipe = {"version": 1, "title": "Sample", "parts": [{
            "path": str(self.source), "title": "Sample", "size": stat.st_size,
            "modified": stat.st_mtime_ns, "picture": 0, "ranges": [[100, 2000]],
            "captions": [{"start": 100, "end": 2000, "text": "Edited caption"}],
        }], "style": {"font": "Arial", "size": 23, "position": "top"}, "options": {"format": "gif"}}
        self.recipe = self.history.snapshot_recipe(self.recipe)

    @staticmethod
    def progress(message, percent=None):
        pass

    def export(self, number, extension):
        entry_id = f"{number:032x}"
        filename = f"test-{number}.{extension}"
        (self.exports / filename).touch()
        recipe = self.recipe | {"options": {"format": extension}}
        self.history.save(entry_id, recipe, filename, 1.9, None)
        return entry_id

    def test_retention_keeps_each_format_and_favorites(self):
        unmanaged = self.exports / "previous-export.gif"
        unmanaged.touch()
        self.history.favorite(self.export(1, "gif"), True)
        pruned = self.export(2, "gif")
        for number in range(3, 13):
            self.export(number, "gif")
        for number in range(20, 32):
            self.export(number, "mp4")

        self.assertEqual(len(list(self.exports.glob("test-*.gif"))), 11)
        self.assertEqual(len(list(self.exports.glob("test-*.mp4"))), 10)
        self.assertTrue(unmanaged.is_file())
        self.assertEqual(self.history.recipe(pruned)["style"]["size"], 23)
        self.assertEqual(self.history.recipe(pruned)["parts"][0]["captions"][0]["text"], "Edited caption")
        favorite, = self.history.listing(favorites=True)["entries"]
        self.assertTrue(favorite["download"])

        (self.exports / "replacement.gif").touch()
        self.history.save(pruned, self.history.recipe(pruned), "replacement.gif", 1.9, None)
        self.assertTrue((self.exports / "replacement.gif").is_file())
        self.assertEqual(len(list(self.exports.glob("*.gif"))), 12)

    def test_relink_requires_identical_bytes_and_updates_saved_path(self):
        self.history.sign_source(self.source, self.progress, None)
        entry = self.export(1, "gif")
        moved = self.source.rename(self.media / "moved.mkv")
        wrong = self.media / "different.mkv"
        wrong.write_bytes(b"different data")
        self.assertEqual(wrong.stat().st_size, moved.stat().st_size)
        source, = self.history.sources(entry)
        self.assertEqual(source["status"], "unavailable")
        with self.assertRaisesRegex(media.MediaError, "does not match"):
            self.history.relink(entry, 0, wrong, self.progress, None, str(self.source))
        self.assertEqual(self.history.recipe(entry)["parts"][0]["path"], str(self.source))

        self.history.relink(entry, 0, moved, self.progress, None, str(self.source))
        source, = self.history.sources(entry)
        self.assertEqual((source["path"], source["status"]), (str(moved), "ready"))
        moved.write_bytes(b"now different")
        self.assertEqual(self.history.sources(entry)[0]["status"], "changed")

    def test_exports_are_saved_before_the_original_is_hashed(self):
        busy = Event()
        busy.set()
        self.history.start(busy.is_set)
        self.addCleanup(self.history.close)
        self.export(1, "mp4")
        part = self.recipe["parts"][0]
        self.assertIsNone(self.history.stored_hash(part["path"], part["stamp"]))
        self.assertTrue(self.history.listing()["entries"][0]["download"])

        busy.clear()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if self.history.stored_hash(part["path"], part["stamp"]):
                break
            sleep(0.05)
        else:
            self.fail("History did not verify the saved source in the background")
