# CPU transcription service

The service accepts short audio windows and returns timed captions. Movie to GIF can use it to index speech from videos without embedded subtitles.

## Connect a local development instance

With `whisper-cli` and the verified models from the next section available locally, start the transcription service and Movie to GIF in separate terminals. For example, on Windows with PowerShell:

```powershell
python -m transcription.service --whisper 'C:\path\to\whisper-cli.exe' --model '.tools\whisper\ggml-small.bin'
```

```powershell
$env:MOVIE2GIF_TRANSCRIPTION_URL = 'http://127.0.0.1:8766'
python movie2gif.py --open
```

Choose a video without subtitles in **Add video** or from the folder scan results under **Sources**. The default audio track is preselected. Choose **Transcribe** to queue the job. Its captions appear in Search with a **Generated** label after it completes. For videos with several audio tracks, MP4 renders use the track that supplied the captions.

The service URL is set on the app host. A Movie to GIF container needs a URL it can reach from inside its own network.

## Build and run a local smoke test

From the repository root on Linux with Docker, download multilingual Whisper Small and Silero voice activity detection, check their digests, and build the CPU image.

```sh
mkdir -p .tools/whisper
curl --fail --location --output .tools/whisper/ggml-small.bin \
  https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin &&
curl --fail --location --output .tools/whisper/ggml-silero-v6.2.0.bin \
  https://huggingface.co/ggml-org/whisper-vad/resolve/main/ggml-silero-v6.2.0.bin &&
printf '%s  %s\n' \
  1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b \
  .tools/whisper/ggml-small.bin \
  2aa269b785eeb53a82983a20501ddf7c1d9c48e33ab63a41391ac6c9f7fb6987 \
  .tools/whisper/ggml-silero-v6.2.0.bin | sha256sum -c - &&
docker build -t movie2gif-transcription:local transcription &&
docker run -d --rm --name movie2gif-transcription --network none \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,size=8m \
  --mount "type=bind,source=$PWD/.tools/whisper,target=/models,readonly" \
  movie2gif-transcription:local
```

The verified models stay on the host and are mounted read-only. The service verifies both digests on startup. Check readiness and submit a normalized WAV containing a short test phrase you have permission to use.

```sh
docker exec movie2gif-transcription python -c \
  'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:8766/v1/capabilities").read().decode())'

docker exec -i movie2gif-transcription python -c \
  'import sys; from urllib.request import Request, urlopen; request = Request("http://127.0.0.1:8766/v1/transcribe?language=en", data=sys.stdin.buffer.read(), headers={"Content-Type": "audio/wav"}); print(urlopen(request, timeout=310).read().decode())' \
  < fixture.wav

docker stop movie2gif-transcription
```

## HTTP contract

- `GET /v1/capabilities` reports the engine, version, device, model digest, and supported audio format.
- `POST /v1/transcribe` accepts a complete mono 16 kHz signed 16-bit PCM WAV of up to 60 seconds with `Content-Type: audio/wav` and a fixed `Content-Length`. Pass `offset_ms` to identify where the WAV begins in the source video and `language` to specify a Whisper language code. Defaults are `0` and `auto`.
- The response includes the detected language, backend metadata, and `segments` with `start`, `end`, and `text`. Times are integer milliseconds on the source timeline. Silence can return an empty segment list.
- Failures return an `error` object with `code` and `message`. A second inference request gets HTTP 503 while a window is running. Plan for a 300-second inference timeout per window.

Use Movie to GIF's `media.extract_transcription_audio` to preserve stream timing and normalize the audio before sending it to the service. Pass the same window start as `offset_ms`.

To exercise extraction and inference together with a local `whisper-cli` and FFmpeg, pass a WAV with a short English phrase that starts near the beginning of the file:

```sh
python -m tests.smoke_transcription whisper-cli .tools/whisper/ggml-small.bin \
  speech.wav "The copper lantern is hanging by the garden gate."
```

The image builds [whisper.cpp v1.9.6](https://github.com/ggml-org/whisper.cpp/releases/tag/v1.9.6) from a pinned source archive. The engine and the [Whisper Small](https://huggingface.co/ggerganov/whisper.cpp/blob/main/ggml-small.bin) and [Silero VAD](https://huggingface.co/ggml-org/whisper-vad) weights have their own MIT licenses.
