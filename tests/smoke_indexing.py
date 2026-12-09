"""Exercise the folder queue through HTTP using the generated smoke-test videos."""

from argparse import ArgumentParser
import json
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("folder")
    parser.add_argument("phase", choices=("index", "resume"))
    args = parser.parse_args()

    def api(path, body=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(args.base + path, data=payload,
                          headers={"Content-Type": "application/json", "Origin": args.base})
        try:
            with urlopen(request, timeout=5) as response:
                return json.load(response)
        except HTTPError as error:
            raise AssertionError(f"{path}: HTTP {error.code}: {error.read().decode()}") from error

    def wait_for(check):
        deadline = monotonic() + 45
        while monotonic() < deadline:
            try:
                if result := check():
                    return result
            except (URLError, ConnectionError):
                pass
            sleep(0.2)
        raise AssertionError("The indexing queue did not reach the expected state.")

    def idle():
        status = api("/api/indexing")
        pending = {"queued", "running"}
        if pending.intersection(status["counts"]) or any(scan["state"] in pending for scan in status["scans"]):
            return None
        return status

    def search(phrase, similar=False):
        return api("/api/search?" + urlencode({"q": phrase, "similar": int(similar)}))

    wait_for(lambda: api("/api/state"))
    folder = {"folder": args.folder, "type": ".mkv", "recursive": True}
    if args.phase == "index":
        api("/api/indexing/folders", folder)
        status = wait_for(idle)
        assert status["counts"].get("review") == 1 and status["counts"].get("error") == 1, status
        hit, = search("Me too!")
        assert hit["start"] == 1500 and hit["text"] == "me too friend.", hit
        assert not search("cover me"), "A match crossed two captions."
        assert not search("taek cover")
        assert len(search("taek cover", similar=True)) == 1
        timeline = api(f"/api/videos/{hit['video_id']}/captions?cue={hit['cue_id']}")
        assert timeline["match"]["start"] == hit["start"], timeline
    else:
        before = wait_for(idle)
        needs_review = next(file for file in before["files"] if file["state"] == "review")
        assert len(search("me too")) == 1
        assert before["counts"].get("error") == 1, before
        api("/api/indexing/files/" + needs_review["id"] + "/retry", {"track": needs_review["tracks"][0]["index"]})
        wait_for(idle)
        api("/api/indexing/folders", folder)
        after = wait_for(idle)
        assert after["counts"].get("skipped") == 2 and after["counts"].get("error") == 1, after
        assert not after["counts"].get("review"), after
    print(f"Indexing smoke test passed ({args.phase}).")


if __name__ == "__main__":
    main()
