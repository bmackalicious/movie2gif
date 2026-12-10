"""Download and verify the CPU service's model files on the Docker host."""

from argparse import ArgumentParser
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from .models import SILERO_VAD, WHISPER_SMALL


def provision(directory):
    directory.mkdir(parents=True, exist_ok=True)
    for name, digest, url in (WHISPER_SMALL, SILERO_VAD):
        target = directory / name
        if target.is_file():
            with target.open("rb") as source:
                if file_digest(source, "sha256").hexdigest() == digest:
                    print(f"Verified {name}.", flush=True)
                    continue
        print(f"Downloading {name}…", flush=True)
        with TemporaryDirectory(prefix=".download-", dir=directory) as work:
            with urlopen(url, timeout=60) as response:
                temporary = Path(work) / name
                with temporary.open("w+b") as download:
                    while chunk := response.read(1024 * 1024):
                        download.write(chunk)
                    download.seek(0)
                    if file_digest(download, "sha256").hexdigest() != digest:
                        raise ValueError(f"{name} failed its SHA-256 check.")
                temporary.chmod(0o644)
                temporary.replace(target)
        print(f"Verified {name}.", flush=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        provision(args.directory)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Could not provision transcription models: {error}\n")


if __name__ == "__main__":
    main()
