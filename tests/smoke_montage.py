"""Exercise the quote editor and saved exports with generated source videos."""

from argparse import ArgumentParser
import json
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("alpha")
    parser.add_argument("beta")
    parser.add_argument("replacement")
    args = parser.parse_args()

    def api(path, body=None):
        payload = json.dumps(body).encode() if body is not None else None
        request = Request(args.base + path, data=payload,
                          headers={"Content-Type": "application/json", "Origin": args.base})
        with urlopen(request, timeout=10) as response:
            return json.load(response)

    def download(path, count=12):
        with urlopen(args.base + path, timeout=10) as response:
            return response.read(count)

    def completed(request, error=None, export=False):
        job = request["job"]
        deadline = monotonic() + 45
        while monotonic() < deadline:
            state = api("/api/jobs/" + job)
            if export:
                assert not state["message"].startswith("Verifying"), state
            if state["state"] == "done" and error is None:
                return state["result"]
            if state["state"] == "error" and error and error in state["message"]:
                return None
            assert state["state"] not in ("done", "error", "cancelled"), state
            sleep(0.15)
        raise AssertionError("The render or verification job did not finish.")

    def search(phrase):
        return api("/api/search?" + urlencode({"q": phrase}))

    settings = api("/api/state")
    for source in (args.alpha, args.beta):
        track = api("/api/probe", {"path": source})["tracks"][0]
        completed(api("/api/import", {"path": source, "track": track["index"]}))
    alpha_first, = search("first quote from alpha")
    alpha_second, = search("second quote from alpha")
    beta_first, = search("first quote from beta")
    for frame in ("start", "middle", "end"):
        assert download(f"/api/cues/{alpha_first['cue_id']}/frame/{frame}", 3) == b"\xff\xd8\xff"

    body = {"cuts": [[{"id": beta_first["cue_id"], "text": "Edited opening line"}],
                     [{"id": alpha_first["cue_id"]}, {"id": alpha_second["cue_id"]}]],
            "font": settings["fonts"][0], "size": 30, "position": "bottom", "format": "mp4", "profile": "mms"}
    prior = api("/api/history")["entries"]
    preview = completed(api("/api/render", body | {"preview": True}))
    assert preview["segments"] == 2 and preview["seconds"] > 2.5, preview
    assert api("/api/history")["entries"] == prior
    rendered = {}
    for format_ in ("gif", "mp4"):
        exported = completed(api("/api/render", body | {"format": format_}), export=True)
        signature = download(exported["url"])
        assert signature.startswith(b"GIF") if format_ == "gif" else signature[4:8] == b"ftyp"
        assert exported["bytes"] <= 300_000, exported
        rendered[format_] = exported
    assert not search("edited opening line"), "Editing the rendered text modified the caption library."

    export_id = rendered["mp4"]["history_id"]
    entry = next(clip for clip in api("/api/history")["entries"] if clip["id"] == export_id)
    assert entry["caption"] == "Edited opening line", entry
    assert download(entry["thumbnail"], 3) == b"\xff\xd8\xff"
    api(f"/api/history/{export_id}/favorite", {"favorite": True})
    assert any(clip["id"] == export_id for clip in api("/api/history?favorites=1")["entries"])

    sources = api(f"/api/history/{export_id}")["sources"]
    assert [source["title"] for source in sources] == ["beta", "alpha"], sources
    original = sources[1]["path"]
    route = f"/api/history/{export_id}/relink"
    completed(api(route, {"source": 1, "original": original, "path": args.beta}), error="does not match")
    completed(api(route, {"source": 1, "original": original, "path": args.replacement}))
    changed = api(f"/api/history/{export_id}")["sources"][1]
    assert changed["status"] == "ready" and Path(changed["path"]) == Path(args.replacement), changed
    restored = completed(api(f"/api/history/{export_id}/render", {}), export=True)
    assert restored["history_id"] == export_id and restored["url"] != rendered["mp4"]["url"], restored
    assert restored["segments"] == rendered["mp4"]["segments"], restored
    draft = api(f"/api/history/{export_id}/draft")
    assert draft["settings"]["format"] == "mp4" and draft["settings"]["limit_kb"] == 300, draft
    saved = draft["cuts"][0][0]["saved"]
    assert download(f"/api/history/{saved[0]}/frame/{saved[1]}/{saved[2]}/middle", 3) == b"\xff\xd8\xff"
    altered = [[{"saved": quote["saved"]} for quote in cut] for cut in draft["cuts"]]
    altered[0][0]["text"] = "Edited alternative"
    alternative = completed(api("/api/render", body | {"cuts": altered}), export=True)
    assert alternative["history_id"] != export_id and alternative["seconds"] == restored["seconds"], alternative
    alternatives = {clip["id"]: clip for clip in api("/api/history")["entries"]}
    assert alternatives[alternative["history_id"]]["caption"] == "Edited alternative"
    assert alternatives[export_id]["caption"] == "Edited opening line"
    print("Reference frames, edited multi-source GIF and MP4, History, and verified relink passed.")


if __name__ == "__main__":
    main()
