FROM python:3.15-slim-trixie AS ocr-download

ARG TARGETARCH
RUN set -eu; \
    arch="${TARGETARCH:-$(dpkg --print-architecture)}"; \
    case "$arch" in \
        amd64) archive=SeConv-Linux-x64.tar.gz; digest=6d640b4e4dcb49cf8e5b85ecd276d9603b7513178dbbc7ab5c1bec5e44aeda16 ;; \
        arm64) archive=SeConv-Linux-ARM64.tar.gz; digest=7a70e51beba753e6ff74c9e96267e4b3c49f0225384afb21e04dd86a53bb9859 ;; \
        *) printf 'SeConv is unavailable for %s\n' "$arch" >&2; exit 1 ;; \
    esac; \
    python -c 'import sys; from urllib.request import urlretrieve; urlretrieve(sys.argv[1], sys.argv[2])' \
        "https://github.com/SubtitleEdit/subtitleedit/releases/download/v5.4.0/$archive" /tmp/seconv.tar.gz; \
    printf '%s  /tmp/seconv.tar.gz\n' "$digest" | sha256sum -c -; \
    mkdir -p /opt/seconv /opt/ocr; \
    tar -xzf /tmp/seconv.tar.gz -C /opt/seconv; \
    test -x /opt/seconv/seconv; \
    python -c 'import sys; from urllib.request import urlretrieve; urlretrieve(sys.argv[1], sys.argv[2])' \
        "https://raw.githubusercontent.com/SubtitleEdit/subtitleedit/v5.4.0/Ocr/Latin.nocr" /opt/ocr/Latin.nocr; \
    printf '%s  /opt/ocr/Latin.nocr\n' cdc1f081bafde8cf8a7b378472e513fa6f3100ddbb102811c22ab19b3270aa3d | sha256sum -c -

FROM python:3.15-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg fonts-liberation libicu76 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 movie2gif \
    && useradd --system --uid 10001 --gid 10001 --home-dir /data --shell /usr/sbin/nologin movie2gif \
    && install -d -o 10001 -g 10001 /data /data/library /data/exports \
    && mkdir -p /media

WORKDIR /app
COPY --from=ocr-download /opt/seconv/ /opt/seconv/
COPY --from=ocr-download /opt/ocr/Latin.nocr /app/.tools/Latin.nocr
COPY movie2gif.py media.py indexing.py history.py transcription_client.py CHANGELOG.md LICENSE ./
COPY web/app.js web/index.html web/styles.css ./web/

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/data \
    MOVIE2GIF_DATA_DIR=/data/library \
    MOVIE2GIF_EXPORT_DIR=/data/exports \
    MOVIE2GIF_MEDIA_ROOT=/media \
    MOVIE2GIF_SECONV=/opt/seconv/seconv

USER 10001:10001
RUN /opt/seconv/seconv --version

EXPOSE 8765
STOPSIGNAL SIGINT
HEALTHCHECK --interval=30s --timeout=4s --start-period=10s \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8765/', timeout=2).close()"]
CMD ["python", "movie2gif.py", "--bind", "0.0.0.0"]
