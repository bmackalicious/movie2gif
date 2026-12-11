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

## CPU pilot with Docker Compose

On the Docker host, use a checkout of this repository. Set the media directory to the folder already used by Movie to GIF. Provision the model files once in a persistent directory.

```sh
export MOVIE2GIF_MEDIA_DIR=/path/to/videos
export MOVIE2GIF_MODEL_DIR="$PWD/.tools/whisper"
python3 -m transcription.provision "$MOVIE2GIF_MODEL_DIR"
docker compose -f compose.yaml -f compose.transcription.yaml up -d --build
```

Compose merges the files in the order shown. `compose.yaml` supplies the app, UID and GID settings, media and data mounts, published port, and permissions helper. `compose.transcription.yaml` adds the inference service and connects it to the app. By default this configuration builds both images from GitHub `main`. To build a local checkout, set `MOVIE2GIF_BUILD_CONTEXT=.` and `MOVIE2GIF_TRANSCRIPTION_BUILD_CONTEXT=./transcription`.

For a Portainer Git stack, use `compose.yaml` and add `compose.transcription.yaml` as an additional Compose file. Set `MOVIE2GIF_MODEL_DIR` to the absolute path provisioned on the Docker host along with your existing stack variables. Use the existing stack name to keep its Movie to GIF data volume.

The inference service runs as a non-root user on an internal network with no published port. It can read the verified model directory and gets audio windows from Movie to GIF. Keep the computer's model directory readable by UID 10001.

Track transcription progress and use **Cancel transcription** on the video's row in **Sources**. An active job stops after its current audio window. Pending jobs resume after the app restarts. New windows wait while a clip render is pending.

## Build and run a local smoke test

From the repository root on Linux with Docker, download multilingual Whisper Small and Silero voice activity detection, check their digests, and build the CPU image.

```sh
mkdir -p .tools/whisper
python3 -m transcription.provision .tools/whisper &&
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
