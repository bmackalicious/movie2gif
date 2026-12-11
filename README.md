# Movie to GIF

Movie to GIF is a local browser app that uses closed captions to find and time clips. It indexes embedded text captions and uses local text recognition for image-based captions such as Blu-ray PGS. Find your quotes, combine footage from one or more videos, and save it as a GIF or MP4.

![Movie to GIF showing caption search and clip preview with original synthetic demo footage](docs/movie2gif-demo.jpg)

## Start the app

### Docker

Download the source archive from the [latest GitHub release](https://github.com/bmackalicious/movie2gif/releases/latest), extract `compose.yaml`, and run the commands below from the folder containing it. Compose fetches the tagged source from GitHub and builds the image on your machine.

Set MOVIE2GIF_MEDIA_DIR to the host directory containing your videos. For example, in PowerShell:

    $env:MOVIE2GIF_MEDIA_DIR = 'C:\Videos'
    docker compose build --pull --no-cache
    docker compose up -d

Open [Movie to GIF](http://127.0.0.1:8765/), then choose **Add video** to browse the mounted media folder. On Linux or macOS, set the variable with export MOVIE2GIF_MEDIA_DIR=/path/to/videos before running the same Compose commands.

Set these in the Portainer stack's environment variables or in a `.env` file next to `compose.yaml`.

| Variable | Default | What to enter |
| --- | --- | --- |
| MOVIE2GIF_MEDIA_DIR | Required | Path to your videos on the Docker host. |
| PUID | 10001 | Numeric Linux user ID. Run `id -u` as the user that can read your videos. |
| PGID | 10001 | Numeric Linux group ID. Run `id -g` for the primary group. `GUID` is accepted as an alias. |
| MOVIE2GIF_HOST_IP | 127.0.0.1 | IPv4 address of the Docker host's interface. Set it to the host's LAN IP to open the app from another device. |

If you set `MOVIE2GIF_HOST_IP` to `192.168.1.50`, open `http://192.168.1.50:8765`. The startup log shows the configured URL. The app has no sign-in, so publish it on a trusted network.

The image uses the official Python 3.15 slim image on Debian 13 (Trixie). Compose runs the app as a non-root user with a read-only root filesystem and mounts videos read-only. On startup, a separate permissions step updates ownership of the existing movie2gif-data volume for the selected IDs. The volume stores the caption library, indexing queue, previews, and exports. Rebuild with the same build command to pick up updates to the base image and Debian packages.

For a Portainer stack that uses `movie2gif:local`, run this on the Docker host to build the latest published GitHub release. The command uses `curl` and `python3` to look up its tag.

    release=$(curl -fsSL https://api.github.com/repos/bmackalicious/movie2gif/releases/latest |
      python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])') &&
      docker build --pull -t movie2gif:local "https://github.com/bmackalicious/movie2gif.git#$release"

Keep `data-permissions` in the stack. Under `movie2gif`, remove the `build` block and set `pull_policy: never`. Update the stack with **Re-pull image and redeploy** off. If Docker's build network cannot resolve DNS on a Linux host, add `--network=host` to the build command.

The image includes local OCR for supported Latin-script image captions. For other image captions, an extended image needs Tesseract and the relevant language pack. Embedded text captions work directly.

To upgrade, replace `compose.yaml` with the copy from the newer [GitHub release](https://github.com/bmackalicious/movie2gif/releases) and rerun the build and startup commands. To build from a local checkout, set `MOVIE2GIF_BUILD_CONTEXT` to `.`.

### Docker with transcription

Use both Compose files from `main`. `compose.yaml` supplies the regular app, permissions helper, published port, media mount, and data volume. `compose.transcription.yaml` adds Whisper and the private network it uses.

    docker compose -f compose.yaml -f compose.transcription.yaml up -d --build

For a Portainer Git stack, enter `compose.yaml` under **Compose path** and add `compose.transcription.yaml` under **Additional paths**. Keep the stack name and existing environment variables, and set `MOVIE2GIF_MODEL_DIR` after provisioning the models. [CPU pilot setup](transcription/README.md#cpu-pilot-with-docker-compose)

### Windows without Docker

Use Python 3.11 or later on 64-bit Windows. In PowerShell, run these commands from the project folder. Run the setup command once on a new checkout.

    powershell -NoProfile -ExecutionPolicy Bypass -File .\setup.ps1
    python movie2gif.py --open

The app listens on http://127.0.0.1:8765 by default. Use --port to choose another local port. Setup downloads FFmpeg, Subtitle Edit's SeConv, and the Latin OCR database into .tools.

## Index a folder

Choose **Add video**, open the folder you want, and select **Index this folder**. The current file-type filter applies to the batch. Subfolders are included by default.

The **Sources** list shows indexing progress next to each video. The worker processes one video at a time and resumes after an app restart. Re-add a folder to pick up new or changed videos. Unchanged videos keep their existing captions. Choose a track or use **Retry** on the source row when it needs attention. A running preview or export holds the next indexing job until it finishes.

**Sources** lists indexed videos and videos found by a folder scan. Filter by **Not indexed**, **Closed captions**, or **Transcribed**. Search by title, path, or track and sort by title, file path, caption count, duration, or file size. Indexed rows show the active track, caption count, and duration. Choose **Change track** to queue another embedded track. New search results appear when replacement captions are ready.

## Find and export a clip

1. To index a single video, choose **Add video**, browse to the file, choose a subtitle track, and select **Index captions**. Use **File type** to narrow the list or **Enter a video path** to paste a path. The app reads text captions directly and recognizes supported image captions locally.
2. In **Search**, look for a phrase across the library. Exact search matches consecutive words within one original caption and ignores capitalization and punctuation. Choose **Try similar matches** when no exact match appears. Click a result to add it and open **Edit**, or use **Add quote** to stay in Search. You can also add quotes from **Browse captions** in Sources.
3. Move cuts up and down to set the order. Use **Group with previous** on adjacent cuts from the same video to keep the footage between their quotes. Only the chosen captions appear in the clip. Use **Split group** to return to individual cuts or **Clear list** in Search to start fresh.
4. In **Edit**, change the on-screen caption text and use the reference frames to check the footage. Set **Before** and **After** padding, framing, and caption style, then preview and export. Enable **Stop padding at scene changes** under **Footage** to limit the added footage to the nearest detected cut on each side. When source shapes differ, **Keep framing** uses the first cut's aspect ratio and adds bars around other cuts as needed. Clips longer than 20 seconds require confirmation and can be cancelled while rendering. MP4 keeps source audio where present. GIFs are silent.
5. Choose **Standard** or **MMS** under **Export profile**. MMS works with both formats and starts with a 300 KB file size limit. Adjust the limit as needed. The app checks the final file against the cap.
6. Open **GIF settings** to adjust the longest edge, frames per second, maximum colors, dithering, and looping. MMS uses your settings as upper limits and may reduce dimensions, frame rate, or colors to meet the cap. The browser remembers your settings separately for each profile. Choose **Reset profile** to restore its defaults.

In **Edit**, expand **Browse source captions** to find nearby captions. Each selection joins the same quote list. Use **Group all cuts** to keep the footage between all selected quotes from the same source.

Source videos are read in place. The searchable library and preview files are kept in .movie2gif. Finished clips are saved to exports and can also be downloaded from the app.

Recognition can misread characters or punctuation. Try a distinctive word if a phrase comes back empty. For image tracks outside the included Latin OCR database, install Tesseract with the relevant language data and make it available on PATH.

## Find an older export

**History** keeps the latest 10 GIFs and 10 MP4s plus every favorite. An older entry keeps its preview and render settings even after its file is removed. Use **Render again** to restore the same clip or **Load** to open its saved cuts, captions, and export settings as an editable draft. An export from that draft gets its own History entry. Saved cut boundaries already include the original padding. Padding controls on a loaded draft add to those boundaries.

Normal exports check the saved source path and file metadata. History calculates a checksum in the background for verifying copies at new locations. If a source moved, open **Source videos** and use **Relink video**. Moving a file to another drive before its checksum is ready can require making the original available for verification.

## Releases and licensing

See the [changelog](CHANGELOG.md) or open **Changelog** in the app for dated, high-level release notes. Use patch releases such as 0.0.2 for fixes and small improvements. Increase the minor or major version when the scope warrants it.

The app's source code is available under the [MIT License](LICENSE). Setup downloads [FFmpeg](https://ffmpeg.org/legal.html) and [Subtitle Edit](https://github.com/SubtitleEdit/subtitleedit/blob/v5.4.0/LICENSE) separately from their upstream distributions. Those tools retain their own licenses.
