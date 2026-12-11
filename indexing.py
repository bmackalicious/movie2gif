"""Persistent folder scans and sequential caption indexing."""

import json
from pathlib import Path
from threading import Event, Lock, Thread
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

TRANSCRIPTION_MIGRATION = """
BEGIN IMMEDIATE;
ALTER TABLE index_files ADD COLUMN request_kind TEXT NOT NULL DEFAULT 'subtitle';
PRAGMA user_version = 6;
COMMIT;
"""


def automatic_track(tracks):
    full = [track for track in tracks if not track["forced"]
            and not any(word in track["title"].casefold() for word in ("commentary", "forced"))]
    return full[0] if len(full) == 1 else None


class IndexQueue:
    def __init__(self, library, index_video, between_renders, transcribe_video=None):
        self.library = library
        self.index_video = index_video
        self.between_renders = between_renders
        self.transcribe_video = transcribe_video
        self.stop = Event()
        self.wake = Event()
        self.active_lock = Lock()
        self.active = None
        with self.library.connection() as db:
            for table in ("index_scans", "index_files"):
                db.execute(f"UPDATE {table} SET state='queued', message='Queued after restart…' WHERE state='running'")
            db.execute("""UPDATE index_files SET state='cancelled', message='Transcription cancelled.', percent=NULL
                WHERE state='cancelling'""")
        self.worker = Thread(target=self.run, name="caption-index", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        self.wake.set()
        with self.active_lock:
            if self.active:
                self.active[1].set()
        self.worker.join(timeout=5)

    def add_folder(self, path, extension, recursive):
        with self.library.connection() as db:
            scan_id = uuid4().hex
            db.execute("""
                INSERT OR IGNORE INTO index_scans VALUES (?, ?, ?, ?, 'queued', 'Waiting to scan…', 0)
            """, (scan_id, str(path), extension, recursive))
        self.wake.set()

    def add_video(self, path, track, *, kind="subtitle", fingerprint=(None, None)):
        with self.library.connection() as db:
            row = db.execute("""
                INSERT INTO index_files(id,path,state,message,queued_at,requested_track,request_kind,
                    observed_size,observed_modified)
                VALUES (?,?,'queued','Waiting to index…',?,?,?,?,?)
                ON CONFLICT(path) DO UPDATE SET state='queued', message=excluded.message, queued_at=excluded.queued_at,
                    requested_track=excluded.requested_track, request_kind=excluded.request_kind,
                    tracks=NULL, percent=NULL, result=NULL,
                    observed_size=excluded.observed_size, observed_modified=excluded.observed_modified
                WHERE state NOT IN ('running','cancelling') RETURNING id
            """, (uuid4().hex, str(path), time_ns(), track, kind, *fingerprint)).fetchone()
            if row is None:
                row = db.execute("""SELECT id,state,requested_track,request_kind,observed_size,observed_modified
                    FROM index_files WHERE path=?""", (str(path),)).fetchone()
                if row["state"] == "cancelling" or (row["requested_track"], row["request_kind"]) != (track, kind) or (
                    kind == "transcription" and (row["observed_size"], row["observed_modified"]) != fingerprint
                ):
                    raise media.MediaError("This video is already being indexed. Wait for it to finish before changing tracks.")
        self.wake.set()
        return row["id"]

    def retry(self, file_id, track):
        with self.library.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            item = db.execute("SELECT state,tracks,request_kind FROM index_files WHERE id=?", (file_id,)).fetchone()
            if item is None or item["state"] not in ("error", "review", "cancelled"):
                raise media.MediaError("This indexing job is not awaiting review or retry.")
            if item["state"] == "review" and not any(
                option["index"] == track for option in json.loads(item["tracks"])
            ):
                raise media.MediaError("Choose one of the available subtitle tracks.")
            if item["request_kind"] == "transcription" and track is not None:
                raise media.MediaError("Choose the audio track using Transcribe.")
            db.execute("""
                UPDATE index_files SET state='queued', message='Waiting to index…', queued_at=?,
                    requested_track=coalesce(?,requested_track), tracks=NULL, percent=NULL, result=NULL WHERE id=?
            """, (time_ns(), track, file_id))
        self.wake.set()

    def cancel_transcription(self, file_id):
        with self.active_lock, self.library.connection() as db:
            item = db.execute("""
                UPDATE index_files SET state=CASE state WHEN 'running' THEN 'cancelling' ELSE 'cancelled' END,
                    message=CASE state WHEN 'running' THEN 'Stopping after the current audio window…'
                        ELSE 'Transcription cancelled.' END,
                    percent=NULL
                WHERE id=? AND request_kind='transcription' AND state IN ('queued','running') RETURNING state
            """, (file_id,)).fetchone()
            if item is None:
                raise media.MediaError("This transcription job is no longer pending.")
            if item["state"] == "cancelling" and self.active and self.active[0] == file_id:
                self.active[1].set()

    def status(self, *, all_files=False):
        with self.library.connection() as db:
            db.execute("BEGIN")
            counts = dict(db.execute("SELECT state,count(*) FROM index_files GROUP BY state").fetchall())
            files = db.execute("""
                SELECT id,path,state,message,tracks,percent,request_kind,observed_size AS size,
                    observed_size || ':' || observed_modified AS source_revision FROM index_files
                WHERE state IN ('running','cancelling','queued','review','needs_captions','error','cancelled')
                ORDER BY CASE WHEN state IN ('running','cancelling') THEN 0
                    WHEN state='queued' AND request_kind='transcription' THEN 1
                    WHEN state='review' THEN 2 WHEN state='needs_captions' THEN 3
                    WHEN state='error' THEN 4 WHEN state='cancelled' THEN 5 ELSE 6 END,
                    queued_at LIMIT ?
            """, (-1 if all_files else 50,)).fetchall()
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
        result["state"] = {"indexed": "done", "skipped": "done", "review": "error",
                           "needs_captions": "error"}.get(item["state"], item["state"])
        return result

    def claim(self, table):
        order = "rowid" if table == "index_scans" else "queued_at,rowid"
        with self.library.connection() as db:
            return db.execute(f"""
                UPDATE {table} SET state='running', message='Starting…'
                WHERE id=(SELECT id FROM {table} WHERE state='queued' ORDER BY {order} LIMIT 1)
                RETURNING *
            """).fetchone()

    def claim_file(self):
        with self.active_lock:
            if not self.stop.is_set() and (item := self.claim("index_files")):
                self.active = (item["id"], Event())
                return item
            return None

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            try:
                if scan := self.claim("index_scans"):
                    self.scan(scan)
                elif item := self.between_renders(self.claim_file):
                    try:
                        self.process(item, self.active[1])
                    finally:
                        with self.active_lock:
                            self.active = None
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
                        queued_at=excluded.queued_at, requested_track=NULL, request_kind='subtitle',
                        percent=NULL, result=NULL
                    WHERE state IN ('indexed','skipped','needs_captions') OR
                        (state='error' AND request_kind='subtitle' AND message='No subtitle tracks were found in this video.')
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

    def process(self, item, cancel):
        last_update = 0

        def progress(message, percent=None):
            nonlocal last_update
            if monotonic() - last_update >= 0.35:
                with self.library.connection() as db:
                    db.execute("UPDATE index_files SET message=?,percent=? WHERE id=? AND state='running'",
                               (message, percent, item["id"]))
                last_update = monotonic()

        try:
            media.check_cancelled(cancel)
            progress("Checking the video…")
            path = media.source_path(item["path"])
            stat = path.stat()
            existing = self.library.indexed_source(str(path))
            requested = item["requested_track"]
            fingerprint = (stat.st_size, stat.st_mtime_ns)
            changed = item["observed_size"] is not None and fingerprint != (item["observed_size"], item["observed_modified"])
            transcribe = item["request_kind"] == "transcription"
            if changed and not transcribe:
                requested = None
            if (not transcribe and existing and fingerprint == (existing["size"], existing["modified"])
                    and (requested is None or (
                        existing["track"].get("kind") != "generated" and requested == existing["track"]["index"]
                    ))):
                self.finish(item, "skipped", "Already indexed. The video is unchanged.",
                            {"video_id": existing["id"], "cue_count": existing["cue_count"]})
                return
            info = media.probe(path, cancel=cancel)
            if fingerprint != (info["size"], info["modified"]):
                raise media.MediaError("The file changed while it was being checked. Retry after it finishes copying.")
            tracks = info["tracks"]
            if transcribe:
                if tracks:
                    raise media.MediaError("This video has a subtitle track. Use Add video to index its captions.")
                audio = info["audio_tracks"]
                if changed and audio:
                    self.finish(item, "needs_captions", "The video changed. Choose an audio track again.",
                                tracks=audio, info=info)
                    return
                track = next((option for option in audio if option["index"] == requested), None)
                if track is None:
                    raise media.MediaError("This audio track is unavailable. Open the video again to choose a track.")
                if self.transcribe_video is None:
                    raise media.MediaError("The transcription service is not configured.")
                indexed = self.transcribe_video(path, info, track, progress, cancel)
                self.finish(item, "indexed", "Generated captions indexed.", indexed)
                return
            if not tracks:
                if audio := info.get("audio_tracks"):
                    self.finish(item, "needs_captions", "No subtitle track. Choose Transcribe to generate captions.",
                                tracks=audio, info=info)
                    return
                raise media.MediaError("No audio or subtitle tracks were found in this video.")
            track = automatic_track(tracks) if requested is None else next(
                (option for option in tracks if option["index"] == requested), None)
            if track is None:
                self.finish(item, "review", "Choose a subtitle track to index this video.", tracks=tracks, info=info)
                return
            indexed = self.index_video(path, info, track, progress, cancel)
            self.finish(item, "indexed", "Captions indexed.", indexed)
        except media.RenderCancelled:
            if not self.stop.is_set():
                self.finish(item, "cancelled", "Transcription cancelled.")
            return
        except (media.MediaError, OSError, ValueError, RuntimeError) as error:
            if cancel.is_set():
                if not self.stop.is_set():
                    self.finish(item, "cancelled", "Transcription cancelled.")
            else:
                self.finish(item, "error", str(error))
        except Exception:
            traceback.print_exc()
            self.finish(item, "error", "Indexing failed. See the app terminal for details.")

    def finish(self, item, state, message, result=None, *, tracks=None, info=None):
        fingerprint = (None, None)
        if info:
            fingerprint = (info["size"], info["modified"])
        elif state in ("error", "cancelled") and item["request_kind"] == "transcription":
            fingerprint = (item["observed_size"], item["observed_modified"])
        with self.library.connection() as db:
            db.execute("""
                UPDATE index_files SET state=?, message=?, tracks=?, result=?, percent=?,
                    observed_size=?, observed_modified=?, completed_at=coalesce(?,completed_at) WHERE id=?
            """, (state, message, json.dumps(tracks) if tracks is not None else None,
                  json.dumps(result) if result is not None else None, 100 if result else None,
                  *fingerprint,
                  time_ns() if state == "indexed" else None, item["id"]))
