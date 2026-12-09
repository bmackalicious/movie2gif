from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import media
from movie2gif import MovieApp


class QuoteEditorTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        with patch("movie2gif.EXPORTS", root / "exports"):
            self.app = MovieApp(root / "data")
        self.addCleanup(self.app.indexing.close)
        self.addCleanup(self.app.history.close)
        self.addCleanup(self.app.jobs.pool.shutdown)
        for name, captions in (("alpha", [
            {"text": "First quote", "start": 1000, "end": 1600},
            {"text": "Unselected line", "start": 2300, "end": 2600},
            {"text": "Last quote", "start": 3100, "end": 3600},
        ]), ("beta", [{"text": "Other video", "start": 200, "end": 900}])):
            info = {"path": str(root / f"{name}.mkv"), "title": name, "size": 10,
                    "modified": 1, "duration": 10, "picture": 0}
            self.app.library.index_video(info, {}, [[cue] for cue in captions])

    def cue(self, phrase):
        hit, = self.app.library.search(phrase)
        return {"id": hit["cue_id"]}

    def test_order_and_overrides_are_independent_of_source_captions(self):
        search = self.cue("first quote")
        parts = self.app.quote_parts([[self.cue("other video")], [search | {"text": "My line"}]], 0, 0)
        self.assertEqual([part["title"] for part in parts], ["beta", "alpha"])
        self.assertEqual(parts[1]["captions"][0]["text"], "My line")
        self.assertEqual(self.cue("first quote"), search)
        self.assertFalse(self.app.library.search("my line"))

    def test_group_keeps_between_footage_and_padding_stops_at_neighbors(self):
        first, last = self.cue("first quote"), self.cue("last quote")
        parts = self.app.quote_parts([[first], [last]], 1000, 1000)
        self.assertEqual([part["ranges"] for part in parts], [[(0, 2300)], [(2600, 4600)]])
        group, = self.app.quote_parts([[first, last]], 0, 0)
        self.assertEqual(group["ranges"], [(1000, 3600)])
        self.assertEqual(len(group["captions"]), 2)
        with self.assertRaisesRegex(media.MediaError, "one video"):
            self.app.quote_parts([[first, self.cue("other video")]], 0, 0)
