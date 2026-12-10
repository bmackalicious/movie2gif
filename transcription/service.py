"""Internal HTTP service for CPU transcription of bounded PCM audio windows."""

from argparse import ArgumentParser
from hashlib import file_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from urllib.parse import parse_qs, urlsplit
import wave


MODEL_SHA256 = "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b"
VAD_SHA256 = "2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987"
SAMPLE_RATE = 16000
MAX_AUDIO_SECONDS = 60
MAX_WAV_BYTES = MAX_AUDIO_SECONDS * SAMPLE_RATE * 2 + 4096
INFERENCE_TIMEOUT = 300


class ServiceError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def read_audio(payload):
    try:
        with wave.open(BytesIO(payload)) as stream:
            frames = stream.getnframes()
            if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) != (1, 2, SAMPLE_RATE):
                raise ValueError
            if frames > MAX_AUDIO_SECONDS * SAMPLE_RATE:
                raise ServiceError(413, "audio_too_long", "Send at most 60 seconds of audio.")
            samples = stream.readframes(frames)
            if len(samples) != frames * 2:
                raise ValueError
    except (EOFError, ValueError, wave.Error) as error:
        raise ServiceError(422, "invalid_audio", "Send a complete 16 kHz mono 16-bit PCM WAV.") from error
    return frames * 1000 // SAMPLE_RATE, any(samples)


class WhisperSmall:
    def __init__(self, executable, model, threads):
        self.executable = executable
        self.model = model.resolve()
        self.vad = self.model.with_name("ggml-silero-v6.2.0.bin")
        self.threads = threads
        for path, digest in ((self.model, MODEL_SHA256), (self.vad, VAD_SHA256)):
            with path.open("rb") as source:
                if file_digest(source, "sha256").hexdigest() != digest:
                    raise ValueError(f"{path.name} failed its SHA-256 check.")
        version = subprocess.run([executable, "--version"], capture_output=True, text=True, check=True, timeout=10)
        self.backend = {
            "engine": "whisper.cpp", "version": version.stdout.strip().removeprefix("whisper.cpp version: "),
            "model": "whisper-small", "model_sha256": MODEL_SHA256, "device": "cpu",
            "vad": "silero-v6.2.0", "vad_sha256": VAD_SHA256,
        }

    def transcribe(self, audio, language, offset_ms):
        duration_ms, has_signal = read_audio(audio)
        if not has_signal:
            return {"language": None, "segments": [], "backend": self.backend}

        try:
            with TemporaryDirectory(prefix="movie2gif-asr-") as directory:
                wav_path = Path(directory) / "input.wav"
                wav_path.write_bytes(audio)
                output = Path(directory) / "transcript"
                subprocess.run([
                    self.executable, "-m", str(self.model), "-f", str(wav_path), "-l", language,
                    "-t", str(self.threads), "-ng", "--vad", "-vm", str(self.vad), "-oj", "-of", str(output),
                ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=True, timeout=INFERENCE_TIMEOUT)
                result = json.loads(output.with_suffix(".json").read_text(encoding="utf-8"))
            segments = []
            for segment in result["transcription"]:
                start = max(0, segment["offsets"]["from"])
                end = min(duration_ms, segment["offsets"]["to"])
                text = segment["text"].strip()
                if text and end > start:
                    segments.append({"start": offset_ms + start, "end": offset_ms + end, "text": text})
            return {"language": result["result"]["language"], "segments": segments, "backend": self.backend}
        except subprocess.TimeoutExpired as error:
            raise ServiceError(504, "inference_timeout", "Whisper did not finish the audio window in time.") from error
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            raise ServiceError(502, "inference_failed", "Whisper could not transcribe the audio window.") from error


class TranscriptionServer(ThreadingHTTPServer):
    def __init__(self, address, engine):
        super().__init__(address, Handler)
        self.engine = engine
        self.inference = Lock()


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, status, code, message):
        self.reply(status, {"error": {"code": code, "message": message}})

    def do_GET(self):
        if self.path == "/v1/capabilities":
            self.reply(200, {
                "backend": self.server.engine.backend,
                "audio": {"sample_rate": SAMPLE_RATE, "channels": 1, "sample_bits": 16,
                          "max_seconds": MAX_AUDIO_SECONDS},
            })
        else:
            self.fail(404, "not_found", "Unknown transcription endpoint.")

    def do_POST(self):
        try:
            route = urlsplit(self.path)
        except ValueError:
            self.fail(400, "invalid_request", "Send a valid request path.")
            return
        if route.path != "/v1/transcribe":
            self.fail(404, "not_found", "Unknown transcription endpoint.")
            return
        if self.headers.get_content_type() != "audio/wav":
            self.fail(415, "unsupported_media_type", "Send audio/wav.")
            return
        try:
            size = int(self.headers.get("Content-Length", ""))
            if size <= 0 or self.headers.get("Transfer-Encoding"):
                raise ValueError
        except ValueError:
            self.fail(411, "length_required", "Send the audio byte length in Content-Length.")
            return
        if size > MAX_WAV_BYTES:
            self.fail(413, "audio_too_long", "Send at most 60 seconds of audio.")
            return
        try:
            params = parse_qs(route.query, keep_blank_values=True, max_num_fields=2)
            offset, = params.pop("offset_ms", ["0"])
            language, = params.pop("language", ["auto"])
            offset_ms = int(offset)
            if (params or not 0 <= offset_ms <= 2**53 - 1 - MAX_AUDIO_SECONDS * 1000
                    or not re.fullmatch(r"auto|[a-z]{2,3}", language)):
                raise ValueError
        except ValueError:
            self.fail(400, "invalid_parameters", "Choose a non-negative offset_ms and a supported language code.")
            return
        if not self.server.inference.acquire(blocking=False):
            self.fail(503, "busy", "The transcription service is processing another audio window.")
            return

        try:
            audio = self.rfile.read(size)
            if len(audio) != size:
                raise ServiceError(400, "incomplete_request", "The request ended before all audio bytes arrived.")
            result = self.server.engine.transcribe(audio, language, offset_ms)
        except TimeoutError:
            self.fail(408, "request_timeout", "The request did not send all audio bytes in time.")
        except ServiceError as error:
            self.fail(error.status, error.code, str(error))
        else:
            self.reply(200, result)
        finally:
            self.server.inference.release()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--model", type=Path, default=Path("/models/ggml-small.bin"))
    parser.add_argument("--whisper", default="whisper-cli")
    parser.add_argument("--threads", type=int, default=min(4, os.cpu_count() or 1))
    args = parser.parse_args()
    if args.threads < 1:
        parser.error("Set --threads to a positive number.")
    try:
        engine = WhisperSmall(args.whisper, args.model, args.threads)
        with TranscriptionServer((args.bind, args.port), engine) as server:
            print(f"CPU transcription service ready on port {server.server_port}.", flush=True)
            server.serve_forever()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Could not start CPU transcription service: {error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
