"""Persistent folder scans and sequential caption indexing."""

import json
from pathlib import Path
from threading import Event, Thread
from time import monotonic, time_ns
import traceback
from uuid import uuid4

import media


QUEUE_MIGRATION = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS index_scans (
    id TEXT PRIMARY KEY, path TEXT NOT NULL, extension TEXT NOT NULL, recursive INTEGER NOT NULL,
    state TEXT NOT NULL, message TEXT NOT NULL, found INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS index_scans_pending ON index_scans(path, extension, recursive)
    WHERE state IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS index_files (
    id TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE, state TEXT NOT NULL, message TEXT NOT NULL,
    queued_at INTEGER NOT NULL, requested_track INTEGER, tracks TEXT, percent INTEGER,
    observed_size INTEGER, observed_modified INTEGER, result TEXT, completed_at INTEGER
);
CREATE INDEX IF NOT EXISTS index_files_order ON index_files (state, queued_at);
PRAGMA user_version = 3;
COMMIT;
"""


def automatic_track(tracks):
    full = [track for track in tracks if not track["forced"]
            and not any(word in track["title"].casefold() for word in ("commentary", "forced"))]
    return full[0] if len(full) == 1 else None


class IndexQueue:
    def __init__(self, library, index_video, between_renders):
        self.library = library
        self.index_video = index_video
        self.between_renders = between_renders
        self.stop = Event()
        self.wake = Event()
        with self.library.connection() as db:
            for table in ("index_scans", "index_files"):
                db.execute(f"UPDATE {table} SET state='queued', message='Queued after restart…' WHERE state='running'")
        self.worker = Thread(target=self.run, name="caption-index", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        self.worker.join(timeout=5)

    def add_folder(self, path, extension, recursive):
        with self.library.connection() as db:
            scan_id = uuid4().hex
            db.execute("""
                INSERT OR IGNORE INTO index_scans VALUES (?, ?, ?, ?, 'queued', 'Waiting to scan…', 0)
            """, (scan_id, str(path), extension, recursive))
        self.wake.set()

    def add_video(self, path, track):
        with self.library.connection() as db:
            row = db.execute("""
                INSERT INTO index_files(id,path,state,message,queued_at,requested_track)
                VALUES (?,?,'queued','Waiting to index…',?,?)
                ON CONFLICT(path) DO UPDATE SET state='queued', message=excluded.message, queued_at=excluded.queued_at,
                    requested_track=excluded.requested_track, tracks=NULL, percent=NULL, result=NULL,
                    observed_size=NULL, observed_modified=NULL
                WHERE state!='running' RETURNING id
            """, (uuid4().hex, str(path), time_ns(), track)).fetchone()
            if row is None:
                row = db.execute("SELECT id,requested_track FROM index_files WHERE path=?", (str(path),)).fetchone()
                if row["requested_track"] != track:
                    raise media.MediaError("This video is already being indexed. Wait for it to finish before changing tracks.")
        self.wake.set()
        return row["id"]

    def retry(self, file_id, track):
        with self.library.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT state,tracks FROM index_files WHERE id=?", (file_id,)).fetchone()
            if item is None or item["state"] not in ("error", "review"):
                raise media.MediaError("This indexing job is not awaiting review or retry.")
            if item["state"] == "review" and not any(
                option["index"] == track for option in json.loads(item["tracks"])
            ):
                raise media.MediaError("Choose one of the available subtitle tracks.")
            db.execute("""
                UPDATE index_files SET state='queued', message='Waiting to index…', queued_at=?,
                    requested_track=coalesce(?,requested_track), tracks=NULL, percent=NULL, result=NULL WHERE id=?
            """, (time_ns(), track, file_id))
        self.wake.set()

    def status(self):
        with self.library.connection() as db:
            db.execute("BEGIN")
            counts = dict(db.execute("SELECT state,count(*) FROM index_files GROUP BY state").fetchall())
            files = db.execute("""
                SELECT id,path,state,message,tracks,percent FROM index_files
                WHERE state IN ('running','queued','review','error')
                ORDER BY CASE state WHEN 'running' THEN 0 WHEN 'review' THEN 1 WHEN 'error' THEN 2 ELSE 3 END,
                    queued_at LIMIT 50
            """).fetchall()
            scans = db.execute("""
                SELECT path,state,message,found FROM index_scans ORDER BY
                    CASE state WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, rowid DESC LIMIT 8
            """).fetchall()
            version = db.execute("SELECT max(completed_at) FROM index_files").fetchone()[0]
        return {"counts": counts, "files": [dict(row) | {"tracks": json.loads(row["tracks"] or "[]")} for row in files],
                "scans": [dict(row) for row in scans], "library_version": str(version or 0)}

    def read(self, file_id):
        with self.library.connection() as db:
            item = db.execute("SELECT state,message,percent,result FROM index_files WHERE id=?", (file_id,)).fetchone()
        if item is None:
            return None
        result = dict(item) | {"result": json.loads(item["result"] or "null")}
        result["state"] = {"indexed": "done", "skipped": "done", "review": "error"}.get(item["state"], item["state"])
        return result

    def claim(self, table):
        order = "rowid" if table == "index_scans" else "queued_at,rowid"
        with self.library.connection() as db:
            return db.execute(f"""
                UPDATE {table} SET state='running', message='Starting…'
                WHERE id=(SELECT id FROM {table} WHERE state='queued' ORDER BY {order} LIMIT 1)
                RETURNING *
            """).fetchone()

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if scan := self.claim("index_scans"):
                    self.scan(scan)
                elif item := self.between_renders(lambda: self.claim("index_files")):
                    self.process(item)
                else:
                    self.wake.wait(0.6)
            except Exception:
                traceback.print_exc()
                self.wake.wait(2)

    def scan(self, scan):
        pending = [Path(scan["path"])]
        visited = set()
        paths = set()
        errors = []
        while pending and not self.stop.is_set():
            folder = pending.pop()
            try:
                folder = folder.resolve(strict=True)
                if folder in visited:
                    continue
                visited.add(folder)
                entries = media.browse_videos(str(folder), scan["extension"])["entries"]
            except (media.MediaError, OSError, RuntimeError) as error:
                errors.append(f"{folder}: {error}")
                continue
            batch = []
            for entry in entries:
                path = Path(entry["path"])
                if entry["directory"]:
                    if scan["recursive"]:
                        pending.append(path)
                else:
                    try:
                        path = path.resolve(strict=False)
                    except (OSError, RuntimeError) as error:
                        errors.append(f"{path}: {error}")
                        continue
                    if path not in paths:
                        paths.add(path)
                        batch.append((uuid4().hex, str(path), time_ns()))
            with self.library.connection() as db:
                db.executemany("""
                    INSERT INTO index_files(id,path,queued_at,state,message) VALUES (?,?,?,'queued','Waiting to index…')
                    ON CONFLICT(path) DO UPDATE SET state='queued', message=excluded.message,
                        queued_at=excluded.queued_at, requested_track=NULL, percent=NULL, result=NULL
                    WHERE state IN ('indexed','skipped')
                """, batch)
                db.execute("UPDATE index_scans SET found=?,message='Finding videos…' WHERE id=?", (len(paths), scan["id"]))
        if self.stop.is_set():
            return
        notice = f"Found {len(paths):,} video{'s' if len(paths) != 1 else ''}."
        if errors:
            notice += f" Could not read {len(errors):,} location(s). {errors[0]}"
        with self.library.connection() as db:
            db.execute("UPDATE index_scans SET state=?,message=?,found=? WHERE id=?",
                       ("error" if errors else "done", notice, len(paths), scan["id"]))

    def process(self, item):
        last_update = 0

        def progress(message, percent=None):
            nonlocal last_update
            if monotonic() - last_update >= 0.35:
                with self.library.connection() as db:
                    db.execute("UPDATE index_files SET message=?,percent=? WHERE id=?", (message, percent, item["id"]))
                last_update = monotonic()

        try:
            progress("Checking the video…")
            path = media.source_path(item["path"])
            stat = path.stat()
            existing = self.library.indexed_source(str(path))
            requested = item["requested_track"]
            fingerprint = (stat.st_size, stat.st_mtime_ns)
            if item["observed_size"] is not None and fingerprint != (item["observed_size"], item["observed_modified"]):
                requested = None
            if (existing and fingerprint == (existing["size"], existing["modified"])
                    and (requested is None or requested == existing["track"]["index"])):
                self.finish(item, "skipped", "Already indexed. The video is unchanged.",
                            {"video_id": existing["id"], "cue_count": existing["cue_count"]})
                return
            info = media.probe(path, cancel=self.stop)
            if fingerprint != (info["size"], info["modified"]):
                raise media.MediaError("The file changed while it was being checked. Retry after it finishes copying.")
            tracks = info["tracks"]
            if not tracks:
                raise media.MediaError("No subtitle tracks were found in this video.")
            track = automatic_track(tracks) if requested is None else next(
                (option for option in tracks if option["index"] == requested), None)
            if track is None:
                self.finish(item, "review", "Choose a subtitle track to index this video.", tracks=tracks, info=info)
                return
            indexed = self.index_video(path, info, track, progress, self.stop)
            self.finish(item, "indexed", "Captions indexed.", indexed)
        except media.RenderCancelled:
            return
        except (media.MediaError, OSError, ValueError, RuntimeError) as error:
            self.finish(item, "error", str(error))
        except Exception:
            traceback.print_exc()
            self.finish(item, "error", "Indexing failed. See the app terminal for details.")

    def finish(self, item, state, message, result=None, *, tracks=None, info=None):
        with self.library.connection() as db:
            db.execute("""
                UPDATE index_files SET state=?, message=?, tracks=?, result=?, percent=?,
                    observed_size=?, observed_modified=?, completed_at=coalesce(?,completed_at) WHERE id=?
            """, (state, message, json.dumps(tracks) if tracks is not None else None,
                  json.dumps(result) if result is not None else None, 100 if result else None,
                  info["size"] if info else None, info["modified"] if info else None,
                  time_ns() if state == "indexed" else None, item["id"]))
