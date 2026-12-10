"""Send bounded audio windows to the optional Movie to GIF transcription service."""

from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
from urllib.parse import urlencode, urlsplit

import media


MAX_RESPONSE_BYTES = 1_048_576


class TranscriptionClient:
    def __init__(self, url):
        try:
            endpoint = urlsplit(url)
            if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
                    or endpoint.username is not None or endpoint.path not in ("", "/")
                    or endpoint.query or endpoint.fragment):
                raise ValueError
            self.host = endpoint.hostname
            self.port = endpoint.port
            self.connection = HTTPSConnection if endpoint.scheme == "https" else HTTPConnection
        except ValueError as error:
            raise media.MediaError("Set MOVIE2GIF_TRANSCRIPTION_URL to the transcription service's base URL.") from error

    def request(self, path, audio=None):
        connection = self.connection(self.host, self.port, timeout=310 if audio is not None else 5)
        try:
            if audio is None:
                connection.request("GET", path)
            else:
                connection.request("POST", path, body=audio, headers={"Content-Type": "audio/wav"})
            with connection.getresponse() as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
                status = response.status
        except (HTTPException, OSError) as error:
            raise media.MediaError("Could not reach the transcription service. Check that it is running and retry.") from error
        finally:
            connection.close()
        try:
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ValueError
            result = json.loads(payload)
            if not isinstance(result, dict):
                raise ValueError
        except ValueError as error:
            raise media.MediaError("The transcription service returned an invalid response.") from error
        if status != 200:
            detail = result.get("error")
            message = detail.get("message") if isinstance(detail, dict) else None
            raise media.MediaError(message[:300] if isinstance(message, str) and message
                                   else "The transcription service could not complete this audio window.")
        return result

    def captions(self, path, info, track, scratch, progress, cancel):
        duration = round(info["duration"] * 1000)
        if duration <= 0:
            raise media.MediaError("The video duration is unavailable.")
        capabilities = self.request("/v1/capabilities")
        try:
            backend = capabilities["backend"]
            audio = capabilities["audio"]
            if (not isinstance(backend, dict)
                    or any(not isinstance(backend.get(key), str) or not backend[key]
                           for key in ("engine", "version", "model", "model_sha256", "device"))
                    or (audio["sample_rate"], audio["channels"], audio["sample_bits"]) != (16000, 1, 16)
                    or type(audio["max_seconds"]) is not int or audio["max_seconds"] < 1):
                raise ValueError
        except (KeyError, TypeError, ValueError) as error:
            raise media.MediaError("The transcription service does not support the required audio format.") from error

        window_ms = min(audio["max_seconds"], 60) * 1000
        overlap = min(3000, window_ms // 10)
        step = window_ms - 2 * overlap
        total = (duration + step - 1) // step
        captions = []
        languages = set()
        wav = scratch / "audio.wav"
        for index, start in enumerate(range(0, duration, step), 1):
            end = min(start + step, duration)
            window_start, window_end = max(0, start - overlap), min(duration, end + overlap)
            media.check_cancelled(cancel)
            progress(f"Transcribing audio window {index:,} of {total:,}…", int(start / duration * 95))
            media.extract_transcription_audio(path, info, track["index"], wav, start_ms=window_start,
                                              duration_ms=window_end - window_start, cancel=cancel)
            result = self.request("/v1/transcribe?" + urlencode({"offset_ms": window_start}), wav.read_bytes())
            media.check_cancelled(cancel)
            if result.get("backend") != backend:
                raise media.MediaError("The transcription model changed while this video was processing. Retry the video.")
            if isinstance(result.get("language"), str):
                languages.add(result["language"])
            segments = self.read_segments(result, window_start, window_end)
            # Assign overlapping speech to the window that owns its midpoint.
            for cue in segments:
                if not 2 * start <= cue["start"] + cue["end"] < 2 * end:
                    continue
                if captions and cue["start"] < captions[-1]["end"] and cue["text"].casefold() == captions[-1]["text"].casefold():
                    captions[-1]["end"] = max(captions[-1]["end"], cue["end"])
                else:
                    captions.append(cue)
        if not captions:
            raise media.MediaError("No speech was detected on the selected audio track.")
        generated_track = track | {"kind": "generated", "backend": backend, "detected_languages": sorted(languages)}
        return media.group_captions(sorted(captions, key=lambda cue: (cue["start"], cue["end"]))), generated_track

    @staticmethod
    def read_segments(result, window_start, window_end):
        try:
            cues = []
            for segment in result["segments"]:
                start, end, text = segment["start"], segment["end"], segment["text"]
                if (type(start) is not int or type(end) is not int or not window_start <= start < end <= window_end
                        or not isinstance(text, str) or not text.strip() or len(text) > 4000):
                    raise ValueError
                cues.append({"start": start, "end": end, "text": " ".join(text.split())})
            return sorted(cues, key=lambda cue: (cue["start"], cue["end"]))
        except (KeyError, TypeError, ValueError) as error:
            raise media.MediaError("The transcription service returned invalid caption timing or text.") from error
