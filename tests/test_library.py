from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import media
from movie2gif import Library, SCHEMA


class LibrarySearchTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.info = {"path": str(self.folder / "sample.mkv"), "title": "Sample", "size": 80,
                     "modified": 1, "duration": 10, "picture": 0}
        self.cues = [{"start": 500, "end": 1200, "text": "Take cover!"},
                     {"start": 1300, "end": 2100, "text": "Me, too."}]

    def test_upgrade_indexes_saved_cues_without_video(self):
        with closing(sqlite3.connect(self.folder / "library.sqlite3")) as db, db:
            db.executescript(SCHEMA)
            db.execute("""
                INSERT INTO videos VALUES (1, :path, :title, :size, :modified, :duration, :picture, '{}')
            """, self.info)
            db.execute("INSERT INTO captions VALUES (1, 1, 500, 2100, ?, ?)",
                       ("Take cover! Me, too.", json.dumps(self.cues)))

        for _ in range(2):
            library = Library(self.folder)
            self.assertEqual(library.search("cover me"), [])
            hit, = library.search("ME TOO!")
            self.assertEqual((hit["start"], hit["end"], hit["text"]), (1300, 2100, "Me, too."))
            page = library.timeline(1, 0, None, hit["cue_id"])
            self.assertEqual(page["match"]["start"], hit["start"])
            self.assertEqual(page["focus"], page["captions"][0]["id"])
            exact = library.cue_timeline(1, 0, hit["cue_id"])
            self.assertEqual(exact["focus"], hit["cue_id"])
            self.assertEqual([cue["text"] for cue in exact["captions"]], ["Take cover!", "Me, too."])

    def test_refresh_invalidates_old_caption_references(self):
        library = Library(self.folder)
        video_id = library.index_video(self.info, {}, [self.cues])["video_id"]
        hit, = library.search("take cover")
        old = library.timeline(video_id, 0, None, hit["cue_id"])
        library.index_video(self.info | {"modified": 2}, {}, [[self.cues[1]]])

        self.assertEqual(library.search("take cover"), [])
        with self.assertRaisesRegex(media.MediaError, "caption changed"):
            library.timeline(video_id, 0, None, hit["cue_id"])
        with self.assertRaisesRegex(media.MediaError, "re-indexed"):
            library.selection(video_id, [hit["id"]], revision=old["revision"])
        self.assertEqual(len(library.search("me too")), 1)

    def test_similar_search_is_explicit_and_stays_within_each_caption(self):
        library = Library(self.folder)
        library.index_video(self.info, {}, [self.cues, [
            {"start": 4000, "end": 5000, "text": "A modern classic."},
        ]])

        self.assertEqual(library.search("taek cover"), [])
        hit, = library.similar_search("taek cover")
        self.assertEqual(hit["text"], "Take cover!")
        hit, = library.similar_search("modem classic")
        self.assertEqual(hit["text"], "A modern classic.")
        self.assertEqual(library.similar_search("cover mee"), [])
        library.index_video(self.info | {"modified": 2}, {}, [[self.cues[1]]])
        self.assertEqual(library.similar_search("taek cover"), [])
