FROM python:3.15-slim-trixie AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake \
    && rm -rf /var/lib/apt/lists/*

RUN python -c 'from urllib.request import urlretrieve; urlretrieve("https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/96ec4d9823e9d0211944172da35f9f29134af990", "/tmp/whisper.tar.gz")' \
    && printf '%s  %s\n' 4d46e659151f31535b3947e322a58b0c604d3cbe93dfb284294e989a19d25ad7 /tmp/whisper.tar.gz | sha256sum -c - \
    && mkdir -p /src/whisper \
    && tar -xzf /tmp/whisper.tar.gz -C /src/whisper --strip-components=1 \
    && cmake -S /src/whisper -B /build -DCMAKE_BUILD_TYPE=Release \
        -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DGGML_OPENMP=OFF \
        -DWHISPER_BUILD_IS_DEV=OFF -DWHISPER_BUILD_TESTS=OFF -DWHISPER_BUILD_SERVER=OFF \
    && cmake --build /build --target whisper-cli --parallel 2

FROM python:3.15-slim-trixie

RUN apt-get update \
    && apt-get install -y --no-install-recommends libstdc++6 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /build/bin/whisper-cli /usr/local/bin/
COPY --from=build /src/whisper/LICENSE /usr/local/share/doc/whisper.cpp/LICENSE
WORKDIR /app
COPY service.py models.py ./transcription/

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
RUN whisper-cli --version
EXPOSE 8766
CMD ["python", "-m", "transcription.service", "--bind", "0.0.0.0"]
