"""Exercise transcription through the optional Compose service with synthetic speech."""

from pathlib import PurePosixPath
import json
import subprocess
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


BASE = "http://127.0.0.1:8765"
COMPOSE = ["docker", "compose", "-f", "compose.yaml", "-f", "compose.transcription.yaml"]


def api(path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    request = Request(BASE + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=4) as response:
            return json.load(response)
    except HTTPError as error:
        raise AssertionError(f"{path}: {error.read().decode()}") from error


def wait_for(check, timeout=60):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        try:
            if result := check():
                return result
        except (URLError, ConnectionError):
            pass
        sleep(0.1)
    raise AssertionError("The application did not reach the expected state.")


def finish(job):
    def finished():
        item = api("/api/jobs/" + job)
        assert item["state"] != "error", item
        return item if item["state"] in ("done", "cancelled") else None

    return wait_for(finished, timeout=140)


def transcribe(file):
    return api("/api/transcribe", {
        "path": file["path"], "track": file["tracks"][0]["index"], "source_revision": file["source_revision"],
    })["job"]


def main():
    state = wait_for(lambda: api("/api/state"))
    assert state["transcription"] is True
    api("/api/indexing/folders", {"folder": "/media", "type": ".mkv"})

    def flagged():
        queue = api("/api/indexing")
        assert not queue["counts"].get("error"), queue
        if queue["counts"].get("needs_captions") == 2:
            return {PurePosixPath(file["path"]).stem: file for file in queue["files"]}
        return None

    files = wait_for(flagged)
    assert not api("/api/videos")
    assert finish(transcribe(files["lantern"]))["state"] == "done"
    search = "/api/search?" + urlencode({"q": "copper lantern"})
    hit, = api(search)
    assert hit["generated"] and 1500 <= hit["start"] <= 2800, hit

    job = transcribe(files["recovery"])
    preview = api("/api/render", {
        "cuts": [[{"id": hit["cue_id"]}]], "font": state["fonts"][0], "size": 34,
        "position": "bottom", "preview": True,
    })["job"]
    assert finish(preview)["state"] == "done"
    assert finish(job)["state"] == "done"

    subprocess.run([*COMPOSE, "pause", "transcription"], check=True)
    try:
        job = transcribe(files["recovery"])
        wait_for(lambda: api("/api/jobs/" + job)["state"] == "running")
        subprocess.run([*COMPOSE, "restart", "--no-deps", "-t", "0", "movie2gif"], check=True)
    finally:
        subprocess.run([*COMPOSE, "unpause", "transcription"], check=True)

    wait_for(lambda: api("/api/state"))
    assert finish(job)["state"] == "done"
    matches = api(search)
    assert len(matches) == 2 and all(match["generated"] for match in matches), matches

    rollback = transcribe(files["lantern"])
    api("/api/indexing/files/" + rollback + "/cancel", {})
    assert finish(rollback)["state"] == "cancelled"
    assert api(search) == matches
    print("Compose transcription smoke test passed.")


if __name__ == "__main__":
    main()
