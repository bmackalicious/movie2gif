"""Local caption library and clip editor. Start with: python movie2gif.py"""

from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
import json
import os
import mimetypes
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from threading import BoundedSemaphore, Event, Lock
from time import monotonic
from unicodedata import combining, normalize
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
import webbrowser

from history import ExportHistory, HISTORY_HASH_MIGRATION, HISTORY_MIGRATION, stat_stamp
from indexing import IndexQueue, QUEUE_MIGRATION, TRANSCRIPTION_MIGRATION
import media
from transcription_client import TranscriptionClient


STATIC = media.ROOT / "web"
DATA = Path(os.environ.get("MOVIE2GIF_DATA_DIR", media.ROOT / ".movie2gif"))
EXPORTS = Path(os.environ.get("MOVIE2GIF_EXPORT_DIR", media.ROOT / "exports"))
CHANGELOG = media.ROOT / "CHANGELOG.md"
RELEASE_HEADING = re.compile(r"## \[(\d+\.\d+\.\d+)\] - (\S+)")
LONG_CLIP_MS = 20_000
SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
    size INTEGER NOT NULL, modified INTEGER NOT NULL, duration REAL NOT NULL,
    picture INTEGER NOT NULL, track TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS captions (
    id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    start INTEGER NOT NULL, end INTEGER NOT NULL, text TEXT NOT NULL, fragments TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS captions_timeline ON captions (video_id, start, id);
CREATE VIRTUAL TABLE IF NOT EXISTS caption_search USING fts5(
    text, content='captions', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS captions_insert AFTER INSERT ON captions BEGIN
    INSERT INTO caption_search(rowid,text) VALUES (new.id,new.text);
END;
CREATE TRIGGER IF NOT EXISTS captions_delete AFTER DELETE ON captions BEGIN
    INSERT INTO caption_search(caption_search,rowid,text) VALUES ('delete',old.id,old.text);
END;
"""
SOURCE_CUE_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS source_cues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    caption_id INTEGER NOT NULL REFERENCES captions(id) ON DELETE CASCADE,
    video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL, text TEXT NOT NULL,
    UNIQUE (caption_id, ordinal)
);
CREATE INDEX IF NOT EXISTS source_cue_revision ON source_cues (video_id, id);
CREATE VIRTUAL TABLE IF NOT EXISTS source_cue_search USING fts5(
    text, content='source_cues', content_rowid='id', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS source_cues_insert AFTER INSERT ON source_cues BEGIN
    INSERT INTO source_cue_search(rowid,text) VALUES (new.id,new.text);
END;
CREATE TRIGGER IF NOT EXISTS source_cues_delete AFTER DELETE ON source_cues BEGIN
    INSERT INTO source_cue_search(source_cue_search,rowid,text) VALUES ('delete',old.id,old.text);
END;
CREATE TRIGGER IF NOT EXISTS captions_insert_source_cues AFTER INSERT ON captions BEGIN
    INSERT INTO source_cues(caption_id,video_id,ordinal,start,end,text)
    SELECT new.id,new.video_id,f.key,f.value->>'start',f.value->>'end',f.value->>'text'
    FROM json_each(new.fragments) AS f;
END;
INSERT OR IGNORE INTO source_cues(caption_id,video_id,ordinal,start,end,text)
SELECT c.id,c.video_id,f.key,f.value->>'start',f.value->>'end',f.value->>'text'
FROM captions c, json_each(c.fragments) AS f;
PRAGMA user_version = 1;
COMMIT;
"""
SIMILAR_SEARCH_MIGRATION = """
BEGIN IMMEDIATE;
CREATE VIRTUAL TABLE IF NOT EXISTS source_cue_trigrams USING fts5(
    text, content='source_cues', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS source_cues_insert_trigrams AFTER INSERT ON source_cues BEGIN
    INSERT INTO source_cue_trigrams(rowid,text) VALUES (new.id,new.text);
END;
CREATE TRIGGER IF NOT EXISTS source_cues_delete_trigrams AFTER DELETE ON source_cues BEGIN
    INSERT INTO source_cue_trigrams(source_cue_trigrams,rowid,text) VALUES ('delete',old.id,old.text);
END;
INSERT INTO source_cue_trigrams(source_cue_trigrams) VALUES ('rebuild');
PRAGMA user_version = 2;
COMMIT;
"""


def caption_words(text):
    return re.findall(r"[^\W_]+", text)


def folded_words(text):
    return caption_words("".join(char for char in normalize("NFD", text.casefold()) if not combining(char)))


def similar_word(expected, candidate):
    if max(len(expected), len(candidate)) < 4:
        return False
    while expected and candidate and expected[0] == candidate[0]:
        expected, candidate = expected[1:], candidate[1:]
    while expected and candidate and expected[-1] == candidate[-1]:
        expected, candidate = expected[:-1], candidate[:-1]
    return (max(len(expected), len(candidate)) <= 1 or
            len(expected) == 2 and expected == candidate[::-1] or
            {expected, candidate} in ({"rn", "m"}, {"cl", "d"}))


def similar_phrase(words, text):
    candidate = folded_words(text)
    for offset in range(len(candidate) - len(words) + 1):
        differences = [(expected, actual) for expected, actual in zip(words, candidate[offset:])
                       if expected != actual]
        if len(differences) == 1 and similar_word(*differences[0]):
            return True
    return False


def release_history():
    releases = []
    for line in CHANGELOG.read_text(encoding="utf-8").splitlines():
        if heading := RELEASE_HEADING.fullmatch(line):
            version, timestamp = heading.groups()
            releases.append({"version": version, "timestamp": timestamp, "changes": []})
        elif releases and line.startswith("- "):
            releases[-1]["changes"].append(line[2:])
    return releases


class Library:
    def __init__(self, folder):
        self.path = folder / "library.sqlite3"
        folder.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(SCHEMA)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            migrations = (SOURCE_CUE_MIGRATION, SIMILAR_SEARCH_MIGRATION, QUEUE_MIGRATION,
                          HISTORY_MIGRATION, HISTORY_HASH_MIGRATION, TRANSCRIPTION_MIGRATION)
            for migration in migrations[version:]:
                db.executescript(migration)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def listing(self):
        with self.connection() as db:
            rows = db.execute("""
                SELECT v.id, v.title, v.path, v.size, v.duration, v.track,
                    (SELECT count(*) FROM captions WHERE video_id=v.id) AS cue_count,
                    (SELECT count(*) FROM source_cues WHERE video_id=v.id) AS caption_count,
                    (SELECT max(id) FROM source_cues WHERE video_id=v.id) AS caption_revision
                FROM videos v ORDER BY v.title COLLATE NOCASE, v.id
            """).fetchall()
        return [dict(row) | {"track": json.loads(row["track"])} for row in rows]

    def indexed_source(self, path):
        with self.connection() as db:
            row = db.execute("""
                SELECT id,size,modified,track,(SELECT count(*) FROM captions WHERE video_id=v.id) AS cue_count
                FROM videos v WHERE path=?
            """, (path,)).fetchone()
        return dict(row) | {"track": json.loads(row["track"])} if row else None

    def index_video(self, info, track, groups):
        with self.connection() as db:
            row = db.execute("""
                INSERT INTO videos (path,title,size,modified,duration,picture,track)
                VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET title=excluded.title,size=excluded.size,
                    modified=excluded.modified,duration=excluded.duration,
                    picture=excluded.picture,track=excluded.track
                RETURNING id
            """, (info["path"], info["title"], info["size"], info["modified"],
                  info["duration"], info["picture"], json.dumps(track))).fetchone()
            video_id = row["id"]
            db.execute("DELETE FROM captions WHERE video_id=?", (video_id,))
            db.executemany("""
                INSERT INTO captions (video_id,start,end,text,fragments) VALUES (?,?,?,?,?)
            """, [(video_id, group[0]["start"], max(cue["end"] for cue in group),
                   " ".join(" ".join(cue["text"].split()) for cue in group),
                   json.dumps(group, ensure_ascii=False)) for group in groups])
        return {"video_id": video_id, "cue_count": len(groups)}

    def search(self, query):
        words = caption_words(query[:240])
        if not words:
            return []
        phrase = '"' + " ".join(words) + '"'
        with self.connection() as db:
            rows = db.execute("""
                SELECT c.caption_id AS id, c.id AS cue_id, c.video_id, c.start, c.end, c.text, v.title,
                    coalesce(v.track->>'kind'='generated', 0) AS generated
                FROM source_cue_search
                JOIN source_cues c ON c.id=source_cue_search.rowid JOIN videos v ON v.id=c.video_id
                WHERE source_cue_search MATCH ? ORDER BY rank, v.id, c.start, c.id LIMIT 200
            """, (phrase,)).fetchall()
        return [dict(row) for row in rows]

    def similar_search(self, query):
        words = folded_words(query[:240])
        if not any(len(word) >= 4 for word in words):
            return []
        terms = caption_words(query[:240])
        trigrams = sorted({word[pos:pos + 3] for word in terms for pos in range(len(word) - 2)})
        # A short typo can destroy every trigram. The prefix pass also finds those candidates.
        prefixes = sorted({f'"{word[:2]}"*' for word in words if len(word) >= 3})
        results = {}
        with self.connection() as db:
            db.execute("BEGIN")
            for table, phrase in (
                ("source_cue_trigrams", " OR ".join(f'"{token}"' for token in trigrams)),
                ("source_cue_search", " OR ".join(prefixes)),
            ):
                if not phrase:
                    continue
                rows = db.execute(f"""
                    SELECT c.caption_id AS id, c.id AS cue_id, c.video_id, c.start, c.end, c.text, v.title,
                        coalesce(v.track->>'kind'='generated', 0) AS generated
                    FROM {table} JOIN source_cues c ON c.id={table}.rowid JOIN videos v ON v.id=c.video_id
                    WHERE {table} MATCH ? ORDER BY rank, c.id LIMIT 500
                """, (phrase,))
                for row in rows:
                    if row["cue_id"] not in results and similar_phrase(words, row["text"]):
                        results[row["cue_id"]] = dict(row)
                        if len(results) == 200:
                            return list(results.values())
        return list(results.values())

    def timeline(self, video_id, offset, focus, cue_id=None):
        with self.connection() as db:
            db.execute("BEGIN")
            revision = db.execute("SELECT max(id) FROM source_cues WHERE video_id=?", (video_id,)).fetchone()[0]
            match = None
            if cue_id is not None:
                match = db.execute("""
                    SELECT caption_id, start, end, text FROM source_cues WHERE video_id=? AND id=?
                """, (video_id, cue_id)).fetchone()
                if match is None:
                    raise media.MediaError("This caption changed. Search again to see the latest captions.")
                focus = match["caption_id"]
            if focus is not None:
                row = db.execute("SELECT start,id FROM captions WHERE video_id=? AND id=?", (video_id, focus)).fetchone()
                if row:
                    previous = db.execute("""
                        SELECT COUNT(*) FROM captions WHERE video_id=? AND (start,id)<(?,?)
                    """, (video_id, row["start"], row["id"])).fetchone()[0]
                    offset = (previous // 100) * 100
            rows = db.execute("""
                SELECT id, start, end, text FROM captions WHERE video_id=?
                ORDER BY start,id LIMIT 100 OFFSET ?
            """, (video_id, offset)).fetchall()
            count = db.execute("SELECT COUNT(*) FROM captions WHERE video_id=?", (video_id,)).fetchone()[0]
        return {"offset": offset, "count": count, "captions": [dict(row) for row in rows],
                "revision": revision, "focus": focus, "match": dict(match) if match else None}

    def cue_timeline(self, video_id, offset, focus=None):
        with self.connection() as db:
            db.execute("BEGIN")
            if focus is not None:
                match = db.execute("SELECT start FROM source_cues WHERE video_id=? AND id=?", (video_id, focus)).fetchone()
                if match is None:
                    raise media.MediaError("This caption changed. Search again to see the latest captions.")
                previous = db.execute("""
                    SELECT count(*) FROM source_cues WHERE video_id=? AND (start,id)<(?,?)
                """, (video_id, match["start"], focus)).fetchone()[0]
                offset = (previous // 100) * 100
            rows = db.execute("""
                SELECT id AS cue_id, start, end, text FROM source_cues WHERE video_id=?
                ORDER BY start, id LIMIT 100 OFFSET ?
            """, (video_id, offset)).fetchall()
            count = db.execute("SELECT count(*) FROM source_cues WHERE video_id=?", (video_id,)).fetchone()[0]
        return {"offset": offset, "count": count, "captions": [dict(row) for row in rows], "focus": focus}

    def selection(self, video_id, ids, include_neighbors=False, revision=None):
        selected_ids = json.dumps(ids)
        with self.connection() as db:
            db.execute("BEGIN")
            video = db.execute("""
                SELECT *, CASE WHEN track->>'kind'='generated' THEN track->>'index' END AS audio_track
                FROM videos WHERE id=?
            """, (video_id,)).fetchone()
            if revision is not None and revision != db.execute(
                "SELECT max(id) FROM source_cues WHERE video_id=?", (video_id,)
            ).fetchone()[0]:
                raise media.MediaError("This video was re-indexed. Reopen it and select the captions again.")
            rows = db.execute("""
                SELECT c.fragments FROM captions c JOIN json_each(?) a ON c.id=a.value
                WHERE c.video_id=? ORDER BY c.start, c.id
            """, (selected_ids, video_id)).fetchall()
            neighbors = db.execute("""
                SELECT fragments FROM captions WHERE video_id=?
                AND id NOT IN (SELECT value FROM json_each(?))
            """, (video_id, selected_ids)).fetchall() if include_neighbors else []
        if not video or len(rows) != len(ids):
            raise media.MediaError("Some selected captions are no longer available. Reopen this video and select them again.")
        captions = [cue for row in rows for cue in json.loads(row["fragments"])]
        excluded = [cue for row in neighbors for cue in json.loads(row["fragments"])]
        return dict(video), captions, excluded

    def quote_sources(self, cue_ids, include_neighbors=False, saved_paths=()):
        ids = json.dumps(sorted(set(cue_ids)))
        with self.connection() as db:
            db.execute("BEGIN")
            rows = db.execute("""
                SELECT c.id AS cue_id, c.video_id, c.start, c.end, c.text,
                       v.path, v.title, v.size, v.modified, v.duration, v.picture,
                       CASE WHEN v.track->>'kind'='generated' THEN v.track->>'index' END AS audio_track
                FROM source_cues c JOIN videos v ON v.id=c.video_id
                WHERE c.id IN (SELECT value FROM json_each(?))
            """, (ids,)).fetchall()
            if len(rows) != len(set(cue_ids)):
                raise media.MediaError("Some quotes changed after indexing. Search for those quotes again.")
            neighbors = {}
            if include_neighbors:
                paths = json.dumps(sorted({row["path"] for row in rows}.union(saved_paths)))
                for cue in db.execute("""
                    SELECT c.id AS cue_id,c.start,c.end,v.path FROM source_cues c JOIN videos v ON v.id=c.video_id
                    WHERE v.path IN (SELECT value FROM json_each(?))
                """, (paths,)):
                    neighbors.setdefault(cue["path"], []).append(dict(cue))
        return {row["cue_id"]: dict(row) for row in rows}, neighbors


class Jobs:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="movie")
        self.lock = Lock()
        self.items = {}

    def pending_render(self):
        return any(job["cancel"] is not None and job["state"] in {"queued", "running", "cancelling"}
                   for job in self.items.values())

    def render_busy(self):
        with self.lock:
            return self.pending_render()

    def between_renders(self, claim):
        with self.lock:
            if not self.pending_render():
                return claim()
        return None

    def start(self, key, target, *, discard=None, complete=None):
        with self.lock:
            for job_id, job in list(self.items.items()):
                if monotonic() - job["updated"] > 3600 and job["state"] in {"done", "error", "cancelled"}:
                    del self.items[job_id]
                elif key == job["key"] and job["state"] in {"queued", "running"}:
                    return job_id
            job_id = uuid4().hex
            self.items[job_id] = {"state": "queued", "message": "Queued…", "key": key, "updated": monotonic(),
                                  "cancel": Event() if discard else None}
        self.pool.submit(self.run, job_id, target, discard, complete)
        return job_id

    def cancel_render(self, job_id):
        with self.lock:
            job = self.items.get(job_id)
            if not job or job["cancel"] is None:
                return None
            if job["state"] == "queued":
                job["cancel"].set()
                job.update(state="cancelled", message="Clip cancelled.", updated=monotonic())
            elif job["state"] == "running":
                job["cancel"].set()
                job.update(state="cancelling", message="Cancelling clip…", updated=monotonic())
            return {"state": job["state"]}

    def run(self, job_id, target, discard, complete):
        with self.lock:
            job = self.items.get(job_id)
            if not job or job["state"] == "cancelled":
                return
            cancel = job["cancel"]
            job.update(state="running", message="Starting…", updated=monotonic())

        def progress(message, percent=None):
            with self.lock:
                if job["state"] == "running":
                    job.update(message=message, percent=percent, updated=monotonic())

        result = None
        try:
            result = target(job_id, progress, cancel)
        except media.RenderCancelled:
            outcome = {"state": "cancelled", "message": "Clip cancelled."}
        except (media.MediaError, OSError, ValueError) as error:
            outcome = {"state": "error", "message": str(error)}
        except Exception:
            import traceback
            traceback.print_exc()
            outcome = {"state": "error", "message": "The operation failed. See the app terminal for details."}
        else:
            outcome = {"state": "done", "message": "Ready", "percent": 100, "result": result}

        with self.lock:
            if cancel is None or not cancel.is_set():
                if outcome["state"] == "done" and complete:
                    try:
                        complete(job_id, result)
                    except Exception:
                        import traceback
                        traceback.print_exc()
                        if discard:
                            try:
                                discard(result)
                            except OSError:
                                traceback.print_exc()
                        outcome = {"state": "error", "message": "Could not save this export in History. See the app terminal for details."}
                job.update(outcome, updated=monotonic())
                return
        outcome = {"state": "cancelled", "message": "Clip cancelled."}
        try:
            if result is not None:
                discard(result)
        except OSError as error:
            outcome = {"state": "error", "message": f"Could not remove the cancelled clip. {error}"}
        with self.lock:
            job.update(outcome, updated=monotonic())

    def read(self, job_id):
        with self.lock:
            job = self.items.get(job_id)
            return {name: job[name] for name in ("state", "message", "percent", "result") if name in job} if job else None


def assert_same_file(path, info):
    stat = path.stat()
    if "stamp" in info and stat_stamp(stat) != info["stamp"]:
        raise media.MediaError(f"{info['title']} changed. Relink the original video from History.")
    if (stat.st_size, stat.st_mtime_ns) != (info["size"], info["modified"]):
        raise media.MediaError("The source video changed. Add it again to update its captions.")


class MovieApp:
    def __init__(self, folder):
        transcription_url = os.environ.get("MOVIE2GIF_TRANSCRIPTION_URL", "").strip()
        self.transcription = TranscriptionClient(transcription_url) if transcription_url else None
        self.library = Library(folder)
        self.jobs = Jobs()
        self.previews = folder / "previews"
        self.scratch = folder / "work"
        self.exports = EXPORTS
        self.frame_slots = BoundedSemaphore(2)
        for path in (self.previews, self.scratch, self.exports):
            path.mkdir(parents=True, exist_ok=True)
        self.history = ExportHistory(self.library, self.exports, self.previews)
        self.indexing = IndexQueue(self.library, self.index_video, self.jobs.between_renders,
                                   self.transcribe_video if self.transcription else None)
        self.history.start(self.jobs.render_busy)

    def videos(self):
        videos = self.library.listing()
        for video in videos:
            name = f"video-{video['id']}.jpg"
            video["poster"] = f"/files/preview/{name}" if (self.previews / name).is_file() else None
        return videos

    def quote_frame(self, cue_id, position):
        rows, _ = self.library.quote_sources([cue_id])
        cue = rows[cue_id]
        return self.reference_frame(cue, cue, f"cue-{cue_id}", position)

    def saved_frame(self, entry_id, part_index, cue_index, position):
        recipe = self.history.recipe(entry_id)
        try:
            part = recipe["parts"][part_index]
            cue = part["captions"][cue_index]
        except IndexError:
            raise media.MediaError("This saved caption is unavailable.") from None
        return self.reference_frame(part, cue, f"saved-{entry_id}-{part_index}-{cue_index}", position)

    def reference_frame(self, source, cue, prefix, position):
        output = self.previews / f"{prefix}-{position}.jpg"
        with self.frame_slots:
            path = media.source_path(source["path"])
            assert_same_file(path, source)
            if output.is_file():
                return output
            start, end = cue["start"], cue["end"]
            milliseconds = {"start": start, "middle": (start + end) // 2, "end": max(start, end - 40)}[position]
            with TemporaryDirectory(dir=self.previews) as scratch:
                frame = Path(scratch) / "frame.jpg"
                media.still_frame(path, source["picture"], milliseconds, frame)
                assert_same_file(path, source)
                frame.replace(output)
        return output

    def begin_import(self, body):
        path = media.source_path(body.get("path"))
        track_index = body.get("track")
        if type(track_index) is not int:
            raise media.MediaError("Choose a subtitle track to index.")
        return self.indexing.add_video(path, track_index)

    def begin_transcription(self, body):
        if self.transcription is None:
            raise media.MediaError("The transcription service is not configured.")
        path = media.source_path(body.get("path"))
        track, revision = body.get("track"), body.get("source_revision")
        if (type(track) is not int or track < 0 or not isinstance(revision, str)
                or not re.fullmatch(r"[0-9]{1,19}:-?[0-9]{1,19}", revision)):
            raise media.MediaError("Open the video and choose an audio track to transcribe.")
        fingerprint = tuple(map(int, revision.split(":")))
        stat = path.stat()
        if fingerprint != (stat.st_size, stat.st_mtime_ns):
            raise media.MediaError("The video changed. Open it again before choosing an audio track.")
        return self.indexing.add_video(path, track, kind="transcription", fingerprint=fingerprint)

    def transcribe_video(self, path, info, track, progress, cancel):
        return self.index_video(path, info, track, progress, cancel, generated=True)

    def index_video(self, path, info, track, progress, cancel, *, generated=False):
        with TemporaryDirectory(dir=self.scratch) as folder:
            scratch = Path(folder)
            if generated:
                groups, track = self.transcription.captions(path, info, track, scratch, progress, cancel,
                                                            self.jobs.render_busy)
            else:
                groups = media.extract_captions(path, track, scratch, info["duration"], progress, cancel=cancel)
            assert_same_file(path, info)
            progress("Creating a preview image…")
            poster = scratch / "poster.jpg"
            try:
                media.run("ffmpeg", ["-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                                    "-ss", min(60, info["duration"] * 0.15), "-protocol_whitelist", "file,crypto,data",
                                    "-i", path, "-map", f"0:{info['picture']}", "-frames:v", "1",
                                    "-vf", "scale=960:-2", "-q:v", "3", poster], timeout=45, cancel=cancel)
            except media.MediaError:
                pass
            assert_same_file(path, info)
            media.check_cancelled(cancel)
            progress("Saving the searchable captions…")
            indexed = self.library.index_video(info, track, groups)
            if poster.is_file():
                try:
                    poster.replace(self.previews / f"video-{indexed['video_id']}.jpg")
                except OSError:
                    pass
        return indexed

    def begin_render(self, body):
        legacy_padding = body.get("padding", 0)
        padding = [body.get(f"padding_{side}", legacy_padding) for side in ("before", "after")]
        if any(type(seconds) not in (int, float) or not 0 <= seconds < 1e12 for seconds in padding):
            raise media.MediaError("Enter nonnegative numbers of seconds for before and after padding.")
        before_ms, after_ms = (round(seconds * 1000) for seconds in padding)
        scene_padding = body.get("scene_padding") is True
        if "cuts" in body:
            parts = self.quote_parts(body["cuts"], before_ms, after_ms, scene_padding=scene_padding)
        else:
            parts = [self.timeline_part(body, before_ms, after_ms, scene_padding=scene_padding)]
        aspect = body.get("aspect", "source")
        if not isinstance(aspect, str) or aspect not in media.ASPECT_RATIOS:
            raise media.MediaError("Choose one of the listed aspect ratios.")
        remove_bars = body.get("remove_bars") is True
        preview = body.get("preview") is True
        extension = "mp4" if preview else body.get("format")
        if extension not in ("mp4", "gif"):
            raise media.MediaError("Choose GIF or MP4.")
        limit = None if preview else body.get("limit_kb")
        profile = "standard" if preview else body.get("profile", "mms" if limit is not None else "standard")
        if not isinstance(profile, str) or profile not in media.EXPORT_PROFILES:
            raise media.MediaError("Choose the Standard or MMS export profile.")
        if profile == "mms" and limit is None:
            limit = media.EXPORT_PROFILES[profile]["limit_kb"]
        elif profile == "standard":
            limit = None
        if limit is not None and (type(limit) not in (int, float) or not 1 <= limit <= 100000):
            raise media.MediaError("The MMS limit must be between 1 and 100,000 KB.")
        gif = media.gif_settings(profile, body.get("gif_settings")) if extension == "gif" else None
        font, size, position = (body.get(key) for key in ("font", "size", "position"))
        if font not in media.FONTS or type(size) is not int or not 14 <= size <= 72 or not isinstance(position, str) or position not in media.ALIGNMENT:
            raise media.MediaError("Choose a font, size from 14 to 72, and caption placement.")
        style = {"font": font, "size": size, "position": position}
        options = {"format": extension, "cap": round(limit * 1000) if limit else None, "preview": preview, "gif_settings": gif,
                   "aspect": aspect, "remove_bars": remove_bars, "scene_padding": scene_padding}
        title = parts[0]["title"] if len({part["path"] for part in parts}) == 1 else parts[0]["title"] + " montage"
        recipe = {"version": 1, "title": title, "parts": parts, "style": style, "options": options}
        return self.start_render(recipe, body.get("confirmed_duration_ms"))

    def timeline_part(self, body, before, after, *, scene_padding=False):
        ids = body.get("captions")
        video_id = body.get("video_id")
        if type(video_id) is not int or not isinstance(ids, list) or not ids or len(ids) > 10000 or any(type(item) is not int for item in ids):
            raise media.MediaError("Select at least one caption from the open video.")
        cut_mode = body.get("cut_mode", "continuous")
        if cut_mode not in ("continuous", "selected"):
            raise media.MediaError("Choose continuous footage or selected moments.")
        video, captions, excluded = self.library.selection(
            video_id, sorted(set(ids)), include_neighbors=bool(before or after), revision=body.get("revision"),
        )
        return self.render_part(video, captions, excluded, before, after, cut_mode, scene_padding=scene_padding)

    def quote_parts(self, cuts, before, after, *, scene_padding=False):
        if not isinstance(cuts, list) or not 1 <= len(cuts) <= 10000:
            raise media.MediaError("Choose at least one cut to render.")
        chosen = []
        live_ids = set()
        history_ids = set()
        for cut in cuts:
            if not isinstance(cut, list) or not cut:
                raise media.MediaError("Choose at least one caption for each cut.")
            refs = []
            for quote in cut:
                if not isinstance(quote, dict) or (
                    "text" in quote and (not isinstance(quote["text"], str) or len(quote["text"]) > 4000)
                ):
                    raise media.MediaError("Enter up to 4,000 characters per caption.")
                saved = quote.get("saved")
                if type(quote.get("id")) is int and saved is None:
                    key = quote["id"]
                    live_ids.add(key)
                elif (isinstance(saved, list) and len(saved) == 3 and isinstance(saved[0], str)
                      and re.fullmatch(r"[0-9a-f]{32}", saved[0])
                      and all(type(item) is int and item >= 0 for item in saved[1:])):
                    key = tuple(saved)
                    history_ids.add(saved[0])
                else:
                    raise media.MediaError("Choose a valid caption for each cut.")
                refs.append((key, quote.get("text")))
            if len({key for key, _ in refs}) != len(cut):
                raise media.MediaError("A group can include each source caption once.")
            chosen.append(refs)
        if sum(map(len, chosen)) > (10000 if history_ids else 500) or (not history_ids and len(chosen) > 250):
            raise media.MediaError("The quote list is too large to render as one clip.")
        saved_quotes = {}
        for entry_id in history_ids:
            saved_quotes.update(self.history.draft_quotes(entry_id))
        sources, nearby = self.library.quote_sources(live_ids, bool(before or after),
                                                    {row[0]["path"] for row in saved_quotes.values()})
        parts = []
        durations = {}
        for cut in chosen:
            captions, metadata, saved_ranges = [], [], []
            for key, text in cut:
                if isinstance(key, int):
                    cue = source = sources[key]
                else:
                    if key not in saved_quotes:
                        raise media.MediaError("This saved caption is unavailable. Load the export from History again.")
                    source, cue, identity, bounds, count = saved_quotes[key]
                    saved_ranges.append((identity, bounds, count))
                metadata.append(source)
                caption = cue["text"] if text is None else text
                captions.append({"start": cue["start"], "end": cue["end"],
                                 "text": caption.replace("\r\n", "\n").replace("\r", "\n")})
            source = next((item for item in metadata if "stamp" in item), metadata[0])
            if any((item["path"], item["size"], item["modified"], item["picture"], item.get("audio_track")) !=
                   (source["path"], source["size"], source["modified"], source["picture"], source.get("audio_track"))
                   or ("stamp" in item and item["stamp"] != source.get("stamp")) for item in metadata):
                raise media.MediaError("Group quotes from one video with the same source version and audio track.")
            matching = saved_ranges and len(saved_ranges) == len(cut) == saved_ranges[0][2] and all(
                item[0] == saved_ranges[0][0] for item in saved_ranges)
            original_bounds = [saved_ranges[0][1]] if matching else None
            timing = {(cue["start"], cue["end"]) for cue in captions}
            keep = {key for key, _ in cut if isinstance(key, int)}
            excluded = [cue for cue in nearby.get(source["path"], []) if cue["cue_id"] not in keep
                        and (not saved_ranges or (cue["start"], cue["end"]) not in timing)]
            if "duration" not in source and (before or after):
                path = media.source_path(source["path"])
                if path not in durations:
                    assert_same_file(path, source)
                    durations[path] = media.probe(path)["duration"]
                source = source | {"duration": durations[path]}
            parts.append(self.render_part(source, captions, excluded, before, after, "continuous",
                                          original_bounds, scene_padding=scene_padding))
        return parts

    @staticmethod
    def render_part(source, captions, excluded, before, after, cut_mode, saved_ranges=None, *, scene_padding=False):
        bounds = [{"start": start, "end": end} for start, end in saved_ranges] if saved_ranges else captions
        padded = media.clip_bounds(bounds, excluded, before, after, cut_mode, round(source.get("duration", 0) * 1000))
        ranges = media.merge_ranges((left, right) for left, _, _, right in padded)
        if not ranges:
            raise media.MediaError("The selected captions are outside the video.")
        part = {key: source[key] for key in ("path", "title", "size", "modified", "picture", "duration", "stamp", "sha256",
                                             "audio_track") if source.get(key) is not None}
        part.update(captions=captions, ranges=ranges)
        if scene_padding and any(left < start or end < right for left, start, end, right in padded):
            part["padding_bounds"] = padded
        return part

    def start_render(self, recipe, confirmed=None, history_id=None):
        options = recipe["options"]
        preview, extension = options["preview"], options["format"]
        original_parts = recipe["parts"]
        paths = {}
        for part in original_parts:
            if part["path"] not in paths:
                try:
                    paths[part["path"]] = media.source_path(part["path"])
                except media.MediaError as error:
                    if history_id or "stamp" in part:
                        raise media.MediaError(f"{part['title']} is unavailable. Relink the original video from History.") from error
                    raise
            assert_same_file(paths[part["path"]], part)
        def confirmation(parts):
            duration_ms = sum(end - start for part in parts for start, end in part["ranges"])
            return {"confirm_duration_ms": duration_ms} if duration_ms > LONG_CLIP_MS and confirmed != duration_ms else None

        scan_padding = any("padding_bounds" in part for part in original_parts)
        if not scan_padding and (notice := confirmation(original_parts)):
            return notice

        group = "preview" if preview else "export"
        folder = self.previews if preview else self.exports

        def render(job_id, progress, cancel):
            effective = recipe
            if scan_padding:
                progress("Checking padding for scene changes…")
                adjusted = []
                for original in original_parts:
                    part = original.copy()
                    if bounds := part.pop("padding_bounds", None):
                        path = paths[part["path"]]
                        assert_same_file(path, part)
                        part["ranges"] = media.limit_padding_at_scenes(path, part["picture"], bounds, cancel=cancel)
                        assert_same_file(path, part)
                    adjusted.append(part)
                if notice := confirmation(adjusted):
                    return notice
                effective = recipe | {"parts": adjusted}
            signed = effective if preview else self.history.snapshot_recipe(effective)
            parts = [part | {"path": paths[original["path"]]} for part, original in zip(signed["parts"], original_parts)]
            for part in parts:
                assert_same_file(part["path"], part)
            stem = re.sub(r"[^\w-]+", "-", recipe["title"], flags=re.ASCII).strip("-")[:50] or "clip"
            name = f"{stem}-{job_id[:12]}.{extension}"
            output = folder / name
            thumbnail = None if preview else f"history-{job_id}.jpg"
            try:
                data = media.render_sequence(parts, recipe["style"], options, output, progress, cancel=cancel)
                for part in parts:
                    assert_same_file(part["path"], part)
                if thumbnail:
                    try:
                        progress("Saving a preview for History…")
                        media.still_frame(output, 0, round(data["seconds"] * 500), self.previews / thumbnail, cancel=cancel)
                    except (media.MediaError, OSError):
                        (self.previews / thumbnail).unlink(missing_ok=True)
                        thumbnail = None
            except Exception:
                output.unlink(missing_ok=True)
                if thumbnail:
                    (self.previews / thumbnail).unlink(missing_ok=True)
                raise
            return data | {"url": f"/files/{group}/{name}", "filename": name, "format": extension,
                           "thumbnail": thumbnail, "saved_recipe": signed if not preview else None}

        def discard(result):
            if "confirm_duration_ms" in result:
                return
            (folder / result["filename"]).unlink(missing_ok=True)
            if result.get("thumbnail"):
                (self.previews / result["thumbnail"]).unlink(missing_ok=True)

        def complete(job_id, result):
            if "confirm_duration_ms" in result:
                return
            if not preview:
                entry_id = history_id or job_id
                self.history.save(entry_id, result["saved_recipe"], result["filename"], result["seconds"], result["thumbnail"])
                result["history_id"] = entry_id
            result.pop("saved_recipe")
            result.pop("thumbnail")

        key = ("render", history_id, confirmed if scan_padding else None, json.dumps(recipe, ensure_ascii=False, sort_keys=True))
        return {"job": self.jobs.start(key, render, discard=discard, complete=complete)}

    def begin_relink(self, entry_id, body):
        source_index, original = body.get("source"), body.get("original")
        if type(source_index) is not int or not isinstance(original, str):
            raise media.MediaError("Choose which source video to relink.")
        path = media.source_path(body.get("path"))

        def relink(job_id, progress, cancel):
            progress("Verifying the replacement video…")
            return self.history.relink(entry_id, source_index, path, progress, cancel, original)

        return {"job": self.jobs.start(("relink", entry_id, source_index, original, str(path)), relink)}


class LocalHandler(BaseHTTPRequestHandler):
    server_version = "Movie2GIF"

    @property
    def app(self):
        return self.server.app

    def valid_request(self):
        allowed = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if published_host := getattr(self.server, "published_host", None):
            allowed.add(f"{published_host}:{self.server.server_port}")
        host = self.headers.get("Host")
        origin = self.headers.get("Origin")
        return host in allowed and (not origin or origin == f"http://{host}")

    def require_media_root(self):
        if self.server.server_address[0] != "127.0.0.1" and not os.environ.get("MOVIE2GIF_MEDIA_ROOT"):
            raise media.MediaError("Set MOVIE2GIF_MEDIA_ROOT to browse folders on a network server.")

    def json_response(self, value, status=HTTPStatus.OK):
        content = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def send_file(self, path):
        if not path.is_file():
            self.json_response({"error": "File not found."}, HTTPStatus.NOT_FOUND)
            return
        with path.open("rb") as content:
            total = path.stat().st_size
            start, end = 0, total - 1
            requested = self.headers.get("Range")
            if requested:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested)
                if match and (match[1] or match[2]):
                    start = int(match[1]) if match[1] else max(0, total - int(match[2]))
                    if match[1] and match[2]:
                        end = min(end, int(match[2]))
                if not match or not (match[1] or match[2]) or start > end:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{total}")
                    self.end_headers()
                    return
            self.send_response(HTTPStatus.PARTIAL_CONTENT if requested else HTTPStatus.OK)
            if requested:
                self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            content.seek(start)
            remaining = end - start + 1
            while remaining:
                chunk = content.read(min(remaining, 1024 * 256))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_GET(self):
        try:
            self.get_resource()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except (media.MediaError, ValueError, OSError) as error:
            self.json_response({"error": str(error)}, HTTPStatus.BAD_REQUEST)

    def get_resource(self):
        if not self.valid_request():
            self.json_response({"error": "Open Movie to GIF using its configured address."}, HTTPStatus.FORBIDDEN)
            return
        parsed = urlsplit(self.path)
        path = parsed.path
        args = parse_qs(parsed.query)
        if path in ("/", "/styles.css", "/app.js"):
            self.send_file(STATIC / ("index.html" if path == "/" else path[1:]))
        elif path == "/api/state":
            sample_setting = os.environ.get("MOVIE2GIF_SAMPLE")
            sample = Path(sample_setting) if sample_setting else None
            self.json_response({"videos": self.app.videos(), "tools": media.available_tools(),
                                "fonts": media.FONTS,
                                "transcription": self.app.transcription is not None,
                                "sample": str(sample) if sample and sample.is_absolute() and sample.is_file() else None,
                                "video_types": sorted(media.VIDEO_EXTENSIONS),
                                "export_profiles": media.EXPORT_PROFILES,
                                "releases": release_history()})
        elif path == "/api/video-files":
            self.require_media_root()
            self.json_response(media.browse_videos(args.get("folder", [""])[0], args.get("type", [""])[0]))
        elif path == "/api/videos":
            self.json_response(self.app.videos())
        elif path == "/api/indexing":
            self.json_response(self.app.indexing.status(all_files=args.get("all_files") == ["1"]))
        elif path == "/api/history":
            before = int(args["before"][0]) if "before" in args else None
            self.json_response(self.app.history.listing(before, args.get("favorites") == ["1"]))
        elif match := re.fullmatch(r"/api/history/([0-9a-f]{32})", path):
            self.json_response({"sources": self.app.history.sources(match[1])})
        elif match := re.fullmatch(r"/api/history/([0-9a-f]{32})/draft", path):
            self.json_response(self.app.history.draft(match[1]))
        elif match := re.fullmatch(r"/api/history/([0-9a-f]{32})/frame/(\d+)/(\d+)/(start|middle|end)", path):
            self.send_file(self.app.saved_frame(match[1], int(match[2]), int(match[3]), match[4]))
        elif path == "/api/search":
            query = args.get("q", [""])[0]
            search = self.app.library.similar_search if args.get("similar") == ["1"] else self.app.library.search
            self.json_response(search(query))
        elif match := re.fullmatch(r"/api/cues/(\d+)/frame/(start|middle|end)", path):
            self.send_file(self.app.quote_frame(int(match[1]), match[2]))
        elif match := re.fullmatch(r"/api/videos/(\d+)/captions", path):
            offset = max(0, int(args.get("offset", [0])[0]))
            focus = int(args["focus"][0]) if "focus" in args else None
            cue = int(args["cue"][0]) if "cue" in args else None
            if args.get("individual") == ["1"]:
                self.json_response(self.app.library.cue_timeline(int(match[1]), offset, cue))
            else:
                self.json_response(self.app.library.timeline(int(match[1]), offset, focus, cue))
        elif match := re.fullmatch(r"/api/jobs/([0-9a-f]{32})", path):
            job = self.app.jobs.read(match[1]) or self.app.indexing.read(match[1])
            self.json_response(job or {"error": "This job has expired."}, HTTPStatus.OK if job else HTTPStatus.NOT_FOUND)
        elif match := re.fullmatch(r"/files/(preview|export)/([\w-]+\.(?:mp4|gif|jpg))", path, flags=re.ASCII):
            folder = self.app.previews if match[1] == "preview" else self.app.exports
            self.send_file(folder / match[2])
        else:
            self.json_response({"error": "Page not found."}, HTTPStatus.NOT_FOUND)

    def do_POST(self):
        if not self.valid_request():
            self.json_response({"error": "Open Movie to GIF using its configured address."}, HTTPStatus.FORBIDDEN)
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            maximum = 8_500_000 if self.path == "/api/render" else 150_000
            if not 0 < size <= maximum or self.headers.get_content_type() != "application/json":
                raise media.MediaError("The request should specify a video or a caption selection.")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise media.MediaError("Invalid request.")
            if self.path == "/api/probe":
                self.json_response(media.probe(media.source_path(body.get("path"))))
            elif self.path == "/api/import":
                self.json_response({"job": self.app.begin_import(body)}, HTTPStatus.ACCEPTED)
            elif self.path == "/api/transcribe":
                self.json_response({"job": self.app.begin_transcription(body)}, HTTPStatus.ACCEPTED)
            elif self.path == "/api/indexing/folders":
                self.require_media_root()
                folder = media.folder_path(body.get("folder"))
                extension = body.get("type", "")
                if not isinstance(extension, str) or extension and extension not in media.VIDEO_EXTENSIONS:
                    raise media.MediaError("Choose a supported video file type.")
                self.app.indexing.add_folder(folder, extension, body.get("recursive") is not False)
                self.json_response({}, HTTPStatus.ACCEPTED)
            elif match := re.fullmatch(r"/api/indexing/files/([0-9a-f]{32})/retry", self.path):
                track = body.get("track")
                if track is not None and type(track) is not int:
                    raise media.MediaError("Choose a subtitle track to index.")
                self.app.indexing.retry(match[1], track)
                self.json_response({}, HTTPStatus.ACCEPTED)
            elif match := re.fullmatch(r"/api/indexing/files/([0-9a-f]{32})/cancel", self.path):
                self.app.indexing.cancel_transcription(match[1])
                self.json_response({}, HTTPStatus.ACCEPTED)
            elif self.path == "/api/render":
                result = self.app.begin_render(body)
                self.json_response(result, HTTPStatus.ACCEPTED if "job" in result else HTTPStatus.OK)
            elif match := re.fullmatch(r"/api/history/([0-9a-f]{32})/(favorite|render|relink)", self.path):
                entry_id, action = match.groups()
                if action == "favorite":
                    if type(body.get("favorite")) is not bool:
                        raise media.MediaError("Choose whether this export is a favorite.")
                    self.app.history.favorite(entry_id, body["favorite"])
                    self.json_response({})
                elif action == "relink":
                    self.json_response(self.app.begin_relink(entry_id, body), HTTPStatus.ACCEPTED)
                else:
                    recipe = self.app.history.recipe(entry_id)
                    result = self.app.start_render(recipe, body.get("confirmed_duration_ms"), entry_id)
                    self.json_response(result, HTTPStatus.ACCEPTED if "job" in result else HTTPStatus.OK)
            elif match := re.fullmatch(r"/api/jobs/([0-9a-f]{32})/cancel", self.path):
                result = self.app.jobs.cancel_render(match[1])
                self.json_response(result or {"error": "This render is unavailable."},
                                   HTTPStatus.OK if result else HTTPStatus.NOT_FOUND)
            else:
                self.json_response({"error": "Page not found."}, HTTPStatus.NOT_FOUND)
        except (media.MediaError, ValueError, OSError) as error:
            self.json_response({"error": str(error)}, HTTPStatus.BAD_REQUEST)

    def log_message(self, format, *args):
        # Job polling and video seeks are routine. Report request errors only.
        status = str(args[1]) if len(args) > 1 else ""
        if status.startswith("5"):
            super().log_message(format, *args)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bind", choices=["127.0.0.1", "0.0.0.0"], default="127.0.0.1",
                        help="Listen on loopback by default, or all container interfaces for Docker")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--open", action="store_true", help="Open the app in the default browser")
    settings = parser.parse_args()
    published_host = os.environ.get("MOVIE2GIF_HOST_IP") if settings.bind == "0.0.0.0" else None
    if published_host:
        try:
            address = IPv4Address(published_host)
            if address.is_unspecified or address.is_multicast:
                raise ValueError
        except ValueError:
            parser.error("Set MOVIE2GIF_HOST_IP to a specific IPv4 address on the Docker host.")
    with ThreadingHTTPServer((settings.bind, settings.port), LocalHandler) as server:
        server.published_host = published_host
        server.app = MovieApp(DATA)
        url = f"http://{published_host or '127.0.0.1'}:{server.server_port}"
        if settings.bind == "0.0.0.0" and not published_host:
            print(f"Movie to GIF is listening on port {server.server_port}. Open the address published by Docker.",
                  flush=True)
        else:
            print(f"Movie to GIF is available at {url}", flush=True)
        if settings.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.app.indexing.close()
            server.app.history.close()
            server.app.jobs.pool.shutdown(cancel_futures=True)


if __name__ == "__main__":
    main()
