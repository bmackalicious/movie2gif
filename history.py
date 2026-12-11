"""Saved export recipes, source verification, and retained media files."""

from bisect import bisect_right
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Event, Lock, Thread
from time import time_ns

import media


HISTORY_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS export_history (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, format TEXT NOT NULL,
    caption TEXT NOT NULL, rendered INTEGER NOT NULL, seconds REAL NOT NULL,
    favorite INTEGER NOT NULL DEFAULT 0, filename TEXT, thumbnail TEXT, recipe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS export_history_recent ON export_history (format, rendered DESC);
CREATE TABLE IF NOT EXISTS export_source_hashes (
    path TEXT NOT NULL, stamp TEXT NOT NULL, sha256 TEXT NOT NULL, PRIMARY KEY (path, stamp)
);
PRAGMA user_version = 4;
COMMIT;
"""
HISTORY_HASH_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS pending_source_hashes (
    path TEXT NOT NULL, stamp TEXT NOT NULL, PRIMARY KEY (path, stamp)
);
PRAGMA user_version = 5;
COMMIT;
"""

RECENT_PER_FORMAT = 10
PAGE_SIZE = 25


def stat_stamp(stat):
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_dev, stat.st_ino]


def source_versions(recipe):
    return list({part["path"]: part for part in recipe["parts"]}.values())


def saved_cuts(recipe):
    for part_index, part in enumerate(recipe["parts"]):
        ranges = part["ranges"]
        starts = [start for start, _ in ranges]
        selected = [[] for _ in ranges]
        for cue_index, cue in enumerate(part["captions"]):
            index = bisect_right(starts, cue["start"]) - 1
            if index >= 0 and cue["start"] < ranges[index][1]:
                selected[index].append(cue_index)
        for index, cues in enumerate(selected):
            if cues:
                yield part_index, index, cues


class ExportHistory:
    def __init__(self, library, exports, previews):
        self.library = library
        self.exports = exports
        self.previews = previews
        self.lock = Lock()
        self.stop = Event()
        self.wake = Event()
        self.worker = None
        for extension in ("gif", "mp4"):
            self.prune(extension)

    def start(self, render_busy):
        self.worker = Thread(target=self.verify_sources, args=(render_busy,), name="history-checksums", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        if self.worker:
            self.worker.join(timeout=2)

    def stored_hash(self, path, stamp):
        with self.library.connection() as db:
            row = db.execute("SELECT sha256 FROM export_source_hashes WHERE path=? AND stamp=?",
                             (str(path), json.dumps(stamp))).fetchone()
        return row["sha256"] if row else None

    def sign_source(self, path, progress, cancel, *, fresh=False, yield_to_render=None):
        media.check_cancelled(cancel)
        stamp = stat_stamp(path.stat())
        encoded = json.dumps(stamp)
        if not fresh and (digest := self.stored_hash(path, stamp)):
            return stamp, digest

        digest = sha256()
        total = 0
        last_percent = -1
        with path.open("rb") as source:
            # Windows reports different change times for path and handle stats after a rename.
            opened = stat_stamp(os.fstat(source.fileno()))
            if stamp[:2] + stamp[3:] != opened[:2] + opened[3:]:
                raise media.MediaError("The source video changed during verification.")
            while chunk := source.read(8 * 1024 * 1024):
                media.check_cancelled(cancel)
                if yield_to_render and yield_to_render():
                    raise InterruptedError
                digest.update(chunk)
                total += len(chunk)
                percent = min(99, total * 100 // max(1, stamp[0]))
                if percent > last_percent:
                    progress(f"Verifying {path.name} for History…", percent)
                    last_percent = percent
            if opened != stat_stamp(os.fstat(source.fileno())):
                raise media.MediaError("The source video changed during verification.")
        if stamp != stat_stamp(path.stat()):
            raise media.MediaError("The source video changed during verification.")
        hashed = digest.hexdigest()
        with self.library.connection() as db:
            db.execute("""
                INSERT INTO export_source_hashes VALUES (?,?,?)
                ON CONFLICT(path,stamp) DO UPDATE SET sha256=excluded.sha256
            """, (str(path), encoded, hashed))
        return stamp, hashed

    def snapshot_recipe(self, recipe):
        snapshots = {}
        for part in source_versions(recipe):
            path = media.source_path(part["path"])
            stamp = stat_stamp(path.stat())
            if stamp[:2] != [part["size"], part["modified"]] or ("stamp" in part and part["stamp"] != stamp):
                raise media.MediaError(f"{part['title']} changed. Check the source video or relink it from History.")
            snapshots[part["path"]] = {"path": str(path), "stamp": stamp}
        return recipe | {"parts": [part | snapshots[part["path"]] for part in recipe["parts"]]}

    def verify_sources(self, render_busy):
        while not self.stop.is_set():
            self.wake.clear()
            if render_busy():
                self.stop.wait(0.5)
                continue
            with self.library.connection() as db:
                pending = db.execute("SELECT path,stamp FROM pending_source_hashes ORDER BY rowid LIMIT 1").fetchone()
            if pending is None:
                self.wake.wait(2)
                continue
            try:
                path = media.source_path(pending["path"])
                if stat_stamp(path.stat()) == json.loads(pending["stamp"]):
                    self.sign_source(path, lambda *_: None, self.stop, yield_to_render=render_busy)
            except InterruptedError:
                continue
            except media.RenderCancelled:
                return
            except (OSError, media.MediaError):
                pass
            with self.library.connection() as db:
                db.execute("DELETE FROM pending_source_hashes WHERE path=? AND stamp=?", tuple(pending))

    @staticmethod
    def queue_hash(db, part):
        if not part.get("sha256"):
            db.execute("""
                INSERT OR IGNORE INTO pending_source_hashes(path, stamp)
                SELECT ?,? WHERE NOT EXISTS (SELECT 1 FROM export_source_hashes WHERE path=? AND stamp=?)
            """, (part["path"], json.dumps(part["stamp"])) * 2)

    def save(self, entry_id, recipe, filename, seconds, thumbnail):
        extension = recipe["options"]["format"]
        excerpt = next((cue["text"] for part in recipe["parts"] for cue in part["captions"] if cue["text"].strip()), "")
        with self.lock:
            with self.library.connection() as db:
                db.execute("BEGIN IMMEDIATE")
                previous = db.execute("SELECT filename,thumbnail FROM export_history WHERE id=?", (entry_id,)).fetchone()
                db.execute("""
                    INSERT INTO export_history(id,title,format,caption,rendered,seconds,filename,thumbnail,recipe)
                    VALUES (?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET rendered=excluded.rendered, seconds=excluded.seconds,
                        filename=excluded.filename, thumbnail=coalesce(excluded.thumbnail,export_history.thumbnail)
                """, (entry_id, recipe["title"], extension, " ".join(excerpt.split())[:145], time_ns(), seconds,
                      filename, thumbnail, json.dumps(recipe, ensure_ascii=False)))
                for part in source_versions(recipe):
                    if "stamp" in part:
                        self.queue_hash(db, part)
            self.wake.set()
            if previous and previous["filename"] and previous["filename"] != filename:
                self.remove_file(self.exports / previous["filename"])
            if previous and thumbnail and previous["thumbnail"] and previous["thumbnail"] != thumbnail:
                self.remove_file(self.previews / previous["thumbnail"])
            self.prune(extension)

    @staticmethod
    def remove_file(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        return True

    def prune(self, extension):
        with self.library.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            expired = db.execute("""
                SELECT id,filename FROM export_history
                WHERE format=? AND NOT favorite AND filename IS NOT NULL AND id NOT IN (
                    SELECT id FROM export_history WHERE format=? ORDER BY rendered DESC, rowid DESC LIMIT ?
                )
            """, (extension, extension, RECENT_PER_FORMAT)).fetchall()
            db.executemany("UPDATE export_history SET filename=NULL WHERE id=?",
                           [(row["id"],) for row in expired if self.remove_file(self.exports / row["filename"])])

    def listing(self, before=None, favorites=False):
        with self.library.connection() as db:
            rows = db.execute("""
                SELECT rowid,id,title,format,caption,rendered,seconds,favorite,filename,thumbnail FROM export_history
                WHERE (? IS NULL OR rowid < ?) AND (NOT ? OR favorite) ORDER BY rowid DESC LIMIT ?
            """, (before, before, favorites, PAGE_SIZE + 1)).fetchall()
        entries = []
        for row in rows[:PAGE_SIZE]:
            item = {key: row[key] for key in ("id", "title", "format", "caption", "seconds", "favorite")}
            item["rendered"] = row["rendered"] // 1_000_000
            filename, thumbnail = row["filename"], row["thumbnail"]
            item["download"] = f"/files/export/{filename}" if filename and (self.exports / filename).is_file() else None
            item["filename"] = filename
            item["thumbnail"] = f"/files/preview/{thumbnail}" if thumbnail and (self.previews / thumbnail).is_file() else None
            entries.append(item)
        return {"entries": entries, "next": rows[PAGE_SIZE - 1]["rowid"] if len(rows) > PAGE_SIZE else None}

    def recipe(self, entry_id):
        with self.library.connection() as db:
            row = db.execute("SELECT recipe FROM export_history WHERE id=?", (entry_id,)).fetchone()
        if row is None:
            raise media.MediaError("This export is no longer in History.")
        recipe = json.loads(row["recipe"])
        if recipe["version"] != 1:
            raise media.MediaError("This saved export needs a newer version of Movie to GIF.")
        return recipe

    def draft(self, entry_id):
        recipe = self.recipe(entry_id)
        cuts = []
        for part_index, _, cues in saved_cuts(recipe):
            part = recipe["parts"][part_index]
            cuts.append([part["captions"][cue] | {"saved": [entry_id, part_index, cue],
                                                  "title": part["title"], "path": part["path"]} for cue in cues])
        options = recipe["options"]
        return {"title": recipe["title"], "cuts": cuts, "style": recipe["style"], "settings": {
            "format": options["format"], "limit_kb": options["cap"] / 1000 if options["cap"] is not None else None,
            "gif_settings": options["gif_settings"], "aspect": options["aspect"], "remove_bars": options["remove_bars"],
            "scene_padding": options.get("scene_padding", False),
        }}

    def draft_quotes(self, entry_id):
        recipe = self.recipe(entry_id)
        result = {}
        for part_index, range_index, cues in saved_cuts(recipe):
            part = recipe["parts"][part_index]
            for index in cues:
                result[(entry_id, part_index, index)] = (part, part["captions"][index],
                    (entry_id, part_index, range_index), part["ranges"][range_index], len(cues))
        return result

    def favorite(self, entry_id, favorite):
        with self.lock:
            with self.library.connection() as db:
                row = db.execute("UPDATE export_history SET favorite=? WHERE id=? RETURNING format",
                                 (favorite, entry_id)).fetchone()
            if row is None:
                raise media.MediaError("This export is no longer in History.")
            if not favorite:
                self.prune(row["format"])

    def sources(self, entry_id):
        sources = []
        for index, part in enumerate(source_versions(self.recipe(entry_id))):
            status = "ready"
            try:
                path = media.source_path(part["path"])
                if stat_stamp(path.stat()) != part["stamp"]:
                    status = "changed"
            except (OSError, media.MediaError):
                status = "unavailable"
            sources.append({"index": index, "title": part["title"], "path": part["path"], "status": status})
        return sources

    def relink(self, entry_id, source_index, path, progress, cancel, original_path):
        original = source_versions(self.recipe(entry_id))
        if not 0 <= source_index < len(original):
            raise media.MediaError("Choose one of the source videos in this export.")
        expected = original[source_index]
        if expected["path"] != original_path:
            raise media.MediaError("The source was already relinked. Refresh History and try again.")
        if path.stat().st_size != expected["size"]:
            raise media.MediaError("This file does not match the original video.")
        stamp = stat_stamp(path.stat())
        digest = expected.get("sha256") or self.stored_hash(expected["path"], expected["stamp"])
        same_file = stamp[4] and (stamp[:2], stamp[3:]) == (expected["stamp"][:2], expected["stamp"][3:])
        if not digest and not same_file:
            try:
                current = media.source_path(expected["path"])
                if stat_stamp(current.stat()) == expected["stamp"]:
                    current_stamp, current_digest = self.sign_source(current, progress, cancel)
                    if current_stamp == expected["stamp"]:
                        digest = current_digest
            except (OSError, media.MediaError):
                pass
            if not digest:
                raise media.MediaError("The original checksum is unavailable. Restore the original file or select the same file on its original drive.")
        if digest:
            stamp, replacement_hash = self.sign_source(path, progress, cancel, fresh=True)
            if replacement_hash != digest:
                raise media.MediaError("This file does not match the original video.")
        previous_path = expected["path"]
        with self.lock, self.library.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            recipe = json.loads(db.execute("SELECT recipe FROM export_history WHERE id=?", (entry_id,)).fetchone()["recipe"])
            if not any(part["path"] == previous_path and part["stamp"] == expected["stamp"] for part in recipe["parts"]):
                raise media.MediaError("The source was relinked while this file was checked. Refresh History and try again.")
            for part in recipe["parts"]:
                if part["path"] == previous_path and part["stamp"] == expected["stamp"]:
                    part.update(path=str(path), stamp=stamp, size=stamp[0], modified=stamp[1])
                    if digest:
                        part["sha256"] = digest
                    self.queue_hash(db, part)
            db.execute("UPDATE export_history SET recipe=? WHERE id=?", (json.dumps(recipe, ensure_ascii=False), entry_id))
        self.wake.set()
        return {"entry_id": entry_id, "name": Path(path).name}
