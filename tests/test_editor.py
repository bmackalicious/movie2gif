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

    def test_scene_padding_only_limits_the_outside_of_grouped_quotes(self):
        cut = [self.cue("first quote"), self.cue("last quote")]
        part, = self.app.quote_parts([cut], 900, 900, scene_padding=True)
        with patch("media.detect_scene_changes", side_effect=[[250, 850, 1070], [3500, 3750, 4325]]) as detect:
            ranges = media.limit_padding_at_scenes(part["path"], part["picture"], part["padding_bounds"])
        self.assertEqual(ranges, [(850, 3750)])
        self.assertEqual([call.args[2:] for call in detect.call_args_list], [(0, 1250), (3350, 4750)])

        part, = self.app.quote_parts([cut], 0, 0, scene_padding=True)
        self.assertNotIn("padding_bounds", part)

    def test_legacy_history_draft_keeps_original_ranges_and_can_mix_with_live_quotes(self):
        library = self.app.library
        alpha = library.listing()[0]
        selected = [library.search(text)[0]["id"] for text in ("first quote", "last quote")]
        legacy = self.app.timeline_part({"video_id": alpha["id"], "captions": selected, "cut_mode": "selected"}, 125, 250)
        legacy.pop("duration")
        self.app.history.save("a" * 32, {
            "version": 1, "title": "Saved version", "parts": [legacy], "style": {"size": 24},
            "options": {"format": "mp4", "cap": 168_000, "gif_settings": None, "aspect": "9:16", "remove_bars": True},
        }, "saved.mp4", 1.7, None)

        draft = self.app.history.draft("a" * 32)
        self.assertEqual((draft["style"]["size"], draft["settings"]["limit_kb"]), (24, 168))
        refs = [[{"saved": quote["saved"], "text": "Alternative"} for quote in cut] for cut in draft["cuts"]]
        parts = self.app.quote_parts(refs + [[self.cue("other video")]], 0, 0)
        self.assertEqual([part["ranges"][0] for part in parts[:2]], legacy["ranges"])
        self.assertEqual(parts[-1]["title"], "beta")
        self.assertEqual(parts[0]["captions"][0]["text"], "Alternative")
        self.assertEqual(self.app.history.recipe("a" * 32)["parts"][0]["captions"][0]["text"], "First quote")
