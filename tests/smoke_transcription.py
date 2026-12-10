"""Check Whisper timing through the transcription API using a short spoken WAV."""

from argparse import ArgumentParser
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.request import Request, urlopen

import media
from transcription.service import TranscriptionServer, WhisperSmall


def words(text):
    return re.findall(r"\w+", text.casefold())


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("whisper")
    parser.add_argument("model", type=Path)
    parser.add_argument("speech", type=Path)
    parser.add_argument("expected")
    args = parser.parse_args()

    engine = WhisperSmall(args.whisper, args.model, 4)
    with TemporaryDirectory(prefix="movie2gif-smoke-") as directory, TranscriptionServer(("127.0.0.1", 0), engine) as server:
        folder = Path(directory)
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            captures = {}
            for delay, window_start in ((0, 0), (2, 0), (2, 1000)):
                movie = folder / "speech.mkv"
                audio = folder / "window.wav"
                media.run("ffmpeg", [
                    "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=25:d=8",
                    "-itsoffset", str(delay), "-i", args.speech,
                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-c:a", "pcm_s16le", movie,
                ])
                info = media.probe(movie)
                track, = info["audio_tracks"]
                media.extract_transcription_audio(movie, info, track["index"], audio,
                                                  start_ms=window_start, duration_ms=8000 - window_start)
                url = f"http://127.0.0.1:{server.server_port}/v1/transcribe?offset_ms={window_start}&language=en"
                request = Request(url, data=audio.read_bytes(), headers={"Content-Type": "audio/wav"})
                with urlopen(request, timeout=310) as response:
                    result = json.load(response)
                segments = result["segments"]
                assert words(" ".join(segment["text"] for segment in segments)) == words(args.expected), result
                assert result["backend"]["device"] == "cpu", result
                captures[delay, window_start] = segments[0]["start"]
                print(f"{delay}s audio delay, {window_start}ms window offset: {segments}", flush=True)

            original = captures[0, 0]
            delayed = captures[2, 0]
            shifted_window = captures[2, 1000]
            assert abs(delayed - original - 2000) <= 250, captures
            assert abs(shifted_window - delayed) <= 250, captures
        finally:
            server.shutdown()
            worker.join()
    print("Transcription smoke test passed.")


if __name__ == "__main__":
    main()
