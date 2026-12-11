"""Read timed subtitles and render local clips with FFmpeg and SeConv."""

from bisect import bisect_left, bisect_right
from contextlib import ExitStack
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic


ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / ".tools"
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".wmv", ".mpg", ".mpeg"}
BITMAP_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
FONTS = (
    ("Arial", "Segoe UI", "Verdana", "Georgia", "Trebuchet MS", "Courier New")
    if os.name == "nt" else ("Liberation Sans", "Liberation Serif", "Liberation Mono")
)
ALIGNMENT = {"top": 8, "middle": 5, "bottom": 2}
ASPECT_RATIOS = {"source": None, "16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1, "9:16": 9 / 16}
MONTAGE_FPS = 30
EXPORT_PROFILES = {
    "standard": {"limit_kb": None, "gif": {"edge": 960, "fps": 20, "colors": 256, "dither": "bayer", "loop": 0}},
    "mms": {"limit_kb": 300, "gif": {"edge": 480, "fps": 12, "colors": 192, "dither": "bayer", "loop": 0}},
}
GIF_NUMERIC_LIMITS = {"edge": (16, 4096), "fps": (1, 50), "colors": (2, 256)}
GIF_DITHERING = ("bayer", "none", "floyd_steinberg", "sierra2_4a")
MMS_GIF_STEPS = [(480, 12, 192), (384, 10, 128), (320, 8, 96), (256, 6, 64),
                 (192, 5, 48), (160, 5, 48), (128, 4, 32)]
TIMING = re.compile(r"(?m)^[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})[ \t]+-->[ \t]+(\d+:\d{2}:\d{2}[,.]\d{3})[^\n]*\n")
SUBTITLE_TAG = re.compile(r"</?(?:b|i|u|s|font)(?:\s[^>]*)?>|{\\[^}]*}", re.IGNORECASE)


class MediaError(Exception):
    """An error the UI can show as-is."""


class RenderCancelled(Exception):
    """The user stopped a preview or export."""


def check_cancelled(cancel):
    if cancel is not None and cancel.is_set():
        raise RenderCancelled


def gif_settings(profile, overrides):
    defaults = EXPORT_PROFILES[profile]["gif"]
    if overrides is None:
        return defaults.copy()
    if not isinstance(overrides, dict) or overrides.keys() - defaults.keys():
        raise MediaError("Choose valid GIF export settings.")
    settings = defaults | overrides
    for key, (minimum, maximum) in GIF_NUMERIC_LIMITS.items():
        value = settings[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise MediaError("Set the GIF dimension, frame rate, and colors within the displayed ranges.")
    if settings["dither"] not in GIF_DITHERING or type(settings["loop"]) is not int or settings["loop"] not in (-1, 0):
        raise MediaError("Choose one of the listed GIF dithering and looping options.")
    return settings


def gif_attempts(settings, limited):
    preferred = tuple(settings[key] for key in ("edge", "fps", "colors"))
    attempts = [preferred]
    if limited:
        attempts.extend(tuple(min(requested, step) for requested, step in zip(preferred, limits))
                        for limits in MMS_GIF_STEPS)
    return list(dict.fromkeys(attempts))


def tool(name):
    override = os.environ.get(f"MOVIE2GIF_{name.upper()}")
    if override and Path(override).is_file():
        return str(Path(override).resolve())
    executable = f"{name}.exe" if os.name == "nt" else name
    folder = "ffmpeg" if name in {"ffmpeg", "ffprobe"} else name
    bundled = next((path for path in (TOOLS / folder).rglob(executable) if path.is_file()), None)
    return str(bundled) if bundled else shutil.which(name)


def available_tools():
    return {name: bool(tool(name)) for name in ("ffmpeg", "ffprobe", "seconv", "tesseract")} | {
        "latin_ocr": (TOOLS / "Latin.nocr").is_file()
    }


def run(name, arguments, *, cwd=None, timeout=1800, env=None, cancel=None, on_stdout=None):
    check_cancelled(cancel)
    executable = tool(name)
    if not executable:
        raise MediaError(f"{name} is missing. Run setup.ps1 from the project folder.")
    try:
        with ExitStack() as stack:
            destination = subprocess.PIPE
            transcript = None
            if on_stdout is not None:
                folder = stack.enter_context(TemporaryDirectory(dir=cwd))
                log_path = Path(folder) / "stdout.log"
                destination = stack.enter_context(log_path.open("wb"))
                transcript = stack.enter_context(log_path.open(encoding="utf-8", errors="replace"))
            process = stack.enter_context(subprocess.Popen(
                [executable, *map(str, arguments)], cwd=cwd, env=env,
                stdout=destination, stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ))
            pending_line = ""

            def report_output():
                nonlocal pending_line
                lines = (pending_line + transcript.read()).split("\n")
                pending_line = lines.pop()
                for line in lines:
                    on_stdout(line)

            deadline = monotonic() + timeout
            try:
                while True:
                    check_cancelled(cancel)
                    remaining = max(0, deadline - monotonic())
                    try:
                        interval = min(0.25, remaining) if cancel is not None or transcript is not None else remaining
                        stdout, stderr = process.communicate(timeout=interval)
                        break
                    except subprocess.TimeoutExpired:
                        if monotonic() >= deadline:
                            raise
                        if transcript is not None:
                            report_output()
            except BaseException:
                process.kill()
                process.communicate()
                raise
            if transcript is not None:
                report_output()
                if pending_line:
                    on_stdout(pending_line)
                transcript.seek(0)
                stdout = transcript.read()
    except subprocess.TimeoutExpired as error:
        raise MediaError(f"{name} timed out. Try a shorter clip or reopen the source video.") from error
    except OSError as error:
        raise MediaError(f"Could not launch {name}. {error}") from error
    check_cancelled(cancel)
    if process.returncode:
        message = (stderr.strip() or stdout.strip()).splitlines()
        raise MediaError(f"{name} could not complete the operation. " + " ".join(message[-3:])[:500])
    return stdout


def configured_media_root():
    setting = os.environ.get("MOVIE2GIF_MEDIA_ROOT")
    return Path(setting).resolve() if setting else None


def folder_path(value):
    if not isinstance(value, str) or not value.strip():
        raise MediaError("Choose a folder to scan.")
    folder = Path(value.strip().strip('"'))
    if not folder.is_absolute():
        raise MediaError("Enter the full path to a folder.")
    try:
        folder = folder.resolve()
    except (OSError, RuntimeError, ValueError) as error:
        raise MediaError("The folder path could not be resolved.") from error
    root = configured_media_root()
    if root is not None and not folder.is_relative_to(root):
        raise MediaError("Choose a folder under the configured media directory.")
    return folder


def browse_videos(value, extension):
    if extension and extension not in VIDEO_EXTENSIONS:
        raise MediaError("Choose a supported video file type.")
    try:
        root = configured_media_root()
        value = value.strip().strip('"')
        if not value and root is None and os.name == "nt":
            from ctypes import WinError, windll

            mask = windll.kernel32.GetLogicalDrives()
            if not mask:
                raise WinError()
            drives = [f"{letter}:\\" for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ") if mask & (1 << index)]
            return {"folder": "", "parent": None, "entries": [
                {"name": drive, "path": drive, "directory": True} for drive in drives
            ]}
        folder = folder_path(value or str(root or Path.home()))
        entries = []
        with os.scandir(folder) as children:
            for child in children:
                path = Path(child.path)
                try:
                    if root is not None and not path.resolve(strict=True).is_relative_to(root):
                        continue
                    directory = child.is_dir()
                    suffix = path.suffix.lower()
                    if not directory and (suffix not in VIDEO_EXTENSIONS or
                                          (extension and extension != suffix) or not child.is_file()):
                        continue
                except (OSError, RuntimeError):
                    continue
                entries.append({"name": child.name, "path": child.path, "directory": directory})
    except (OSError, RuntimeError, ValueError) as error:
        raise MediaError("The folder could not be opened. Check the path and your permissions.") from error

    parent = None
    if folder != root:
        if folder.parent != folder:
            parent = str(folder.parent)
        elif os.name == "nt":
            parent = ""
    entries.sort(key=lambda entry: (not entry["directory"], entry["name"].casefold(), entry["name"]))
    return {"folder": str(folder), "parent": parent, "entries": entries}


def source_path(value):
    if not isinstance(value, str) or not value.strip():
        raise MediaError("Enter the full path to a video file.")
    path = Path(value.strip().strip('"'))
    if not path.is_absolute() or path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise MediaError("Enter the full path to a supported video file, such as MKV or MP4.")
    try:
        path = path.resolve(strict=True)
        media_root = configured_media_root()
        if media_root is not None and not path.is_relative_to(media_root):
            raise MediaError("Choose a video under the configured media directory.")
        if not path.is_file():
            raise OSError
        with path.open("rb") as source:
            if not source.read(1):
                raise OSError
    except (OSError, ValueError) as error:
        raise MediaError("The video could not be read. Check the path and wait for any copy to finish.") from error
    return path


def probe(path, *, cancel=None):
    data = json.loads(run("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file,crypto,data",
        "-show_format", "-show_streams", "-of", "json", str(path),
    ], timeout=75, cancel=cancel))
    streams = data.get("streams", [])
    picture = next((item for item in streams if item.get("codec_type") == "video"
                    and not item.get("disposition", {}).get("attached_pic")), None)
    if picture is None:
        raise MediaError("This file does not contain a video stream.")
    try:
        duration = float(data.get("format", {}).get("duration", 0))
    except (TypeError, ValueError):
        duration = 0
    tracks = []
    audio_tracks = []
    for item in streams:
        track_type = item.get("codec_type")
        if track_type not in ("audio", "subtitle"):
            continue
        tags = item.get("tags", {})
        disposition = item.get("disposition", {})
        codec = item.get("codec_name", "unknown")
        target = audio_tracks if track_type == "audio" else tracks
        track = {
            "index": item["index"], "ordinal": len(target) + 1, "codec": codec,
            "language": tags.get("language", "und"), "title": tags.get("title", ""),
            "default": bool(disposition.get("default")),
        }
        if track_type == "subtitle":
            track.update(forced=bool(disposition.get("forced")), bitmap=codec in BITMAP_CODECS)
        target.append(track)
    try:
        start = float(data.get("format", {}).get("start_time", 0))
    except (TypeError, ValueError):
        start = 0
    stat = path.stat()
    return {
        "path": str(path), "title": path.stem.replace("_", " "), "tracks": tracks,
        "audio_tracks": audio_tracks, "timeline_start": start if math.isfinite(start) else 0,
        "duration": duration if math.isfinite(duration) else 0,
        "picture": picture["index"], "size": stat.st_size, "modified": stat.st_mtime_ns,
        "source_revision": f"{stat.st_size}:{stat.st_mtime_ns}",
    }


def extract_transcription_audio(path, info, track, output, *, start_ms, duration_ms, cancel=None):
    """Write a 16 kHz mono PCM window aligned to the source playback timeline."""
    if type(track) is not int or not any(audio["index"] == track for audio in info["audio_tracks"]):
        raise MediaError("Choose an audio track from this video.")
    if type(start_ms) is not int or start_ms < 0 or type(duration_ms) is not int or duration_ms <= 0:
        raise MediaError("Choose a valid audio window.")

    start = info["timeline_start"] + start_ms / 1000
    end = start + duration_ms / 1000
    # Keep the demuxer timestamps so a delayed audio stream retains its offset.
    # The resampler fills silence between the start of the window and first sample.
    filters = (
        f"atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-({start:.6f})/TB,"
        "aresample=16000:async=1:first_pts=0"
    )
    run("ffmpeg", [
        "-v", "error", "-y", "-copyts", "-ss", f"{start_ms / 1000:.3f}",
        "-protocol_whitelist", "file,crypto,data", "-i", path,
        "-map", f"0:{track}", "-af", filters, "-t", f"{duration_ms / 1000:.3f}",
        "-ac", "1", "-c:a", "pcm_s16le", "-f", "wav", output,
    ], timeout=120, cancel=cancel)


def time_ms(value):
    hours, minutes, rest = value.replace(",", ".").split(":")
    seconds, milliseconds = rest.split(".")
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(milliseconds)


def read_captions(source):
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    headers = list(TIMING.finditer(source))
    captions = []
    for index, header in enumerate(headers):
        end_position = headers[index + 1].start() if index + 1 < len(headers) else len(source)
        body = source[header.end():end_position].strip()
        body = re.sub(r"\n[ \t]*\n[ \t]*\d+[ \t]*$", "", body)
        text = SUBTITLE_TAG.sub("", body).strip()
        start, end = map(time_ms, header.groups())
        if text and start < end:
            captions.append({"start": start, "end": end, "text": text})
    return sorted(captions, key=lambda caption: (caption["start"], caption["end"]))


def group_captions(captions):
    """Join continuing lines for the timeline and retain each original interval."""
    groups = []
    for caption in captions:
        previous = groups[-1][-1] if groups else None
        if previous and len(groups[-1]) < 4 and (
            0 <= caption["start"] - previous["end"] <= 1000
            and not re.search(r"""[.?!…]["'”’)\]]*$""", previous["text"])
            and not re.match(r"[-–—\[(♪]", caption["text"])
            and caption["text"][0].islower()
        ):
            groups[-1].append(caption)
        else:
            groups.append([caption])
    return groups


def extract_caption_track(arguments, output, duration, message, progress, *, cancel=None):
    progress(message)
    last_percentage = 0

    def report_time(line):
        nonlocal last_percentage
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.isdecimal():
            seconds = int(value) / 1_000_000
            percentage = min(99, int(seconds / duration * 100))
            if percentage > last_percentage:
                last_percentage = percentage
                progress(message, percentage)

    if duration > 0:
        run("ffmpeg", ["-progress", "pipe:1", *arguments, output], on_stdout=report_time, cancel=cancel)
    else:
        run("ffmpeg", [*arguments, output], cancel=cancel)


def extract_captions(path, track, directory, duration, progress, *, cancel=None):
    arguments = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 "-protocol_whitelist", "file,crypto,data", "-i", path, "-map", f"0:{track['index']}"]
    if track["bitmap"]:
        language = track["language"].lower().split("-")[0]
        latin_database = TOOLS / "Latin.nocr"
        if language in {"eng", "en", "und", "spa", "fra", "fre", "deu", "ger", "ita", "por", "nld", "dut"} and latin_database.is_file():
            ocr = ["--ocr-engine:nocr", f"--ocr-db:{latin_database}"]
        else:
            if not tool("tesseract"):
                raise MediaError("This track needs Tesseract and its language data. For English PGS, run setup.ps1 to install the local OCR tools.")
            language = {"en": "eng", "und": "eng", "fre": "fra", "ger": "deu", "dut": "nld"}.get(language, language)
            ocr = ["--ocr-engine:tesseract", f"--ocr-language:{language}"]
        if not tool("seconv"):
            raise MediaError("Subtitle Edit OCR is missing. Run setup.ps1 from the project folder.")
        # Remux just the requested stream so the OCR tool never guesses between tracks.
        source = directory / ("track.sup" if track["codec"] == "hdmv_pgs_subtitle" else "track.mkv")
        extract_caption_track([*arguments, "-c:s", "copy"], source, duration,
                              "Reading subtitle images from the video…", progress, cancel=cancel)
        progress("Recognizing caption text…")

        def report_images(line):
            if match := re.search(r"\bOCR (\d+)/([1-9]\d*) \(\d+%\)", line):
                count, total = map(int, match.groups())
                progress(f"Recognizing subtitle images ({count:,} of {total:,})…", min(99, 100 * count // total))

        environment = os.environ.copy()
        tesseract = tool("tesseract")
        if tesseract:
            environment["PATH"] = str(Path(tesseract).parent) + os.pathsep + environment.get("PATH", "")
        run("seconv", [source.name, "subrip", *ocr, "--output-filename:captions.srt",
                       "--encoding:utf-8", "--overwrite"], cwd=directory, env=environment,
            on_stdout=report_images, cancel=cancel)
    else:
        extract_caption_track([*arguments, "-c:s", "srt"], directory / "captions.srt", duration,
                              "Reading timed caption text…", progress, cancel=cancel)
    outfile = directory / "captions.srt"
    if not outfile.is_file():
        raise MediaError("No caption text was produced. Try another subtitle track.")
    captions = read_captions(outfile.read_text(encoding="utf-8-sig"))
    if not captions:
        raise MediaError("This subtitle track returned no searchable captions. Try another track.")
    return group_captions(captions)


def ass_time(ms):
    centiseconds = round(max(0, ms) / 10)
    minutes, centiseconds = divmod(centiseconds, 6000)
    hours, minutes = divmod(minutes, 60)
    seconds, centiseconds = divmod(centiseconds, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def make_ass(captions, font, size, position, display_ratio=16 / 9):
    lines = [
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {round(540 * display_ratio)}", "PlayResY: 540",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00202020,&H72000000,-1,0,0,0,100,100,0,0,1,2.4,0.8,{ALIGNMENT[position]},32,32,24,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for caption in sorted(captions, key=lambda cue: (cue["start"], cue["end"])):
        # Subtitle content is plain text. Do not let source captions inject ASS overrides.
        filtered = caption["text"].translate(str.maketrans({"{": "｛", "}": "｝", "\\": "＼"}))
        filtered = filtered.replace("\n", r"\N")
        relative_start = ass_time(caption["start"])
        relative_end = ass_time(caption["end"])
        lines.append(f"Dialogue: 0,{relative_start},{relative_end},Caption,,0,0,0,,{filtered}")
    return "\n".join(lines) + "\n"


def merge_ranges(ranges):
    merged = []
    for start, end in sorted(ranges):
        if start >= end:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def clip_ranges(captions, excluded, before_ms, after_ms, cut_mode, duration_ms):
    return merge_ranges((left, right) for left, _, _, right in
                        clip_bounds(captions, excluded, before_ms, after_ms, cut_mode, duration_ms))


def clip_bounds(captions, excluded, before_ms, after_ms, cut_mode, duration_ms):
    """Return padded limits and the selected interval they surround."""
    selected = merge_ranges((cue["start"], cue["end"]) for cue in captions)
    if not selected:
        return []
    if cut_mode == "continuous":
        selected = [(selected[0][0], selected[-1][1])]
    blockers = merge_ranges((cue["start"], cue["end"]) for cue in excluded)
    blocker_starts = [start for start, _ in blockers]
    blocker_ends = [end for _, end in blockers]
    ranges = []
    for start, end in selected:
        left, right = max(0, start - before_ms), end + after_ms
        previous = bisect_left(blocker_starts, start) - 1
        following = bisect_right(blocker_ends, end)
        if previous >= 0:
            left = max(left, min(start, blocker_ends[previous]))
        if following < len(blockers):
            right = min(right, max(end, blocker_starts[following]))
        if duration_ms:
            right = min(right, duration_ms)
        if left < right:
            ranges.append((left, min(start, right), min(end, right), right))
    return ranges


def window_input(path, start, end):
    return ["-ss", f"{start / 1000:.6f}", "-t", f"{(end - start) / 1000:.6f}",
            "-protocol_whitelist", "file,crypto,data", "-i", path]


def detect_scene_changes(path, picture, start, end, *, cancel=None):
    values = run("ffmpeg", [
        "-hide_banner", "-loglevel", "error", "-nostdin", *window_input(path, start, end),
        "-map", f"0:{picture}", "-an", "-filter_threads", "2",
        "-vf", "scale=320:180:flags=area,scdet,metadata=mode=print:key=lavfi.scd.time:file=-",
        "-fps_mode", "passthrough", "-f", "null", "-",
    ], timeout=60, cancel=cancel)
    return [start + round(float(value) * 1000)
            for value in re.findall(r"(?m)^lavfi\.scd\.time=(\S+)", values)]


def limit_padding_at_scenes(path, picture, bounds, *, cancel=None):
    padding = [(left, start) for left, start, _, _ in bounds if left < start]
    padding += [(end, right) for _, _, end, right in bounds if end < right]
    # Decode a short lead-in so the detector can compare frames across a cut.
    windows = merge_ranges((max(0, start - 250), end + 250) for start, end in padding)
    changes = sorted({change for start, end in windows
                      for change in detect_scene_changes(path, picture, start, end, cancel=cancel)})
    ranges = []
    for left, start, end, right in bounds:
        previous = bisect_right(changes, start) - 1
        following = bisect_left(changes, end)
        if left < start and previous >= 0:
            left = max(left, changes[previous])
        if end < right and following < len(changes):
            right = min(right, changes[following])
        ranges.append((left, right))
    return merge_ranges(ranges)


def still_frame(path, picture, milliseconds, output, *, cancel=None):
    run("ffmpeg", [
        "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-ss", f"{milliseconds / 1000:.6f}",
        "-protocol_whitelist", "file,crypto,data", "-i", path, "-map", f"0:{picture}", "-frames:v", "1",
        "-vf", scale_filter(320), "-q:v", "4", output,
    ], timeout=45, cancel=cancel)
    if not output.is_file():
        raise MediaError("No frame was available at this time.")


def render_source(path, picture, *, cancel=None):
    metadata = json.loads(run("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file,crypto,data",
        "-show_entries", "stream=index,codec_type,width,height,sample_aspect_ratio:stream_side_data=rotation",
        "-of", "json", path,
    ], timeout=75, cancel=cancel))
    streams = metadata.get("streams", [])
    stream = next((item for item in streams if item["index"] == picture), None)
    if not stream or not stream.get("width") or not stream.get("height"):
        raise MediaError("The video frame dimensions could not be read.")
    width, height = stream["width"], stream["height"]
    parts = stream.get("sample_aspect_ratio", "").split(":")
    sar = int(parts[0]) / int(parts[1]) if len(parts) == 2 and all(part.isdigit() and int(part) for part in parts) else 1
    rotation = next((side["rotation"] for side in stream.get("side_data_list", []) if "rotation" in side), 0)
    if rotation % 180 == 90:
        width, height, sar = height, width, 1 / sar
    return width, height, sar, any(item["codec_type"] == "audio" for item in streams)


def detect_borders(path, picture, ranges, width, height, *, cancel=None):
    total = sum(end - start for start, end in ranges)
    windows = set()
    for fraction in (0.18, 0.5, 0.82):
        offset = total * fraction
        for start, end in ranges:
            if offset <= end - start:
                length = min(900, end - start)
                position = round(max(start, min(start + offset - length / 2, end - length)))
                windows.add((position, position + length))
                break
            offset -= end - start
    margins = []
    for start, end in sorted(windows):
        values = run("ffmpeg", [
            "-hide_banner", "-loglevel", "error", "-nostdin", *window_input(path, start, end),
            "-map", f"0:{picture}", "-an",
            "-vf", "cropdetect=limit=0.094:round=2:skip=0,metadata=mode=print:file=-",
            "-f", "null", "-",
        ], timeout=60, cancel=cancel)
        candidates = re.findall(
            r"lavfi\.cropdetect\.w=(\d+)\s+lavfi\.cropdetect\.h=(\d+)\s+"
            r"lavfi\.cropdetect\.x=(\d+)\s+lavfi\.cropdetect\.y=(\d+)", values,
        )
        for detected_w, detected_h, x, y in (map(int, item) for item in candidates[-1:]):
            # Ignore near-black frames and keep the picture area seen in every usable sample.
            if detected_w < width * 0.55 or detected_h < height * 0.55:
                continue
            margins.append((min(x, width - x - detected_w), min(y, height - y - detected_h)))
    x = max(0, min((margin[0] for margin in margins), default=0)) // 2 * 2
    y = max(0, min((margin[1] for margin in margins), default=0)) // 2 * 2
    return (width - 2 * x, height - 2 * y, x, y) if max(x, y) >= 4 else None


def frame_crop(path, picture, ranges, geometry, options, progress, *, cancel=None):
    width, height, sar, _ = geometry
    box = None
    if options.get("remove_bars"):
        progress("Checking the selected footage for black bars…")
        box = detect_borders(path, picture, ranges, width, height, cancel=cancel)
    filters = []
    if box:
        width, height, x, y = box
        filters.append(f"crop={width}:{height}:{x}:{y}")
    ratio = ASPECT_RATIOS[options.get("aspect", "source")]
    if ratio:
        target_width = max(2, int(min(width, height * ratio / sar)) // 2 * 2)
        target_height = max(2, int(min(height, width * sar / ratio)) // 2 * 2)
        if (target_width, target_height) != (width, height):
            filters.append(f"crop={target_width}:{target_height}")
        width, height = target_width, target_height
    return filters, width * sar / height, bool(box)


def scale_filter(edge):
    width = f"max(2,trunc(iw*sar*min(1,{edge}/max(iw*sar,ih))/2)*2)"
    height = f"max(2,min({edge // 2 * 2},round(ow*ih/(iw*sar)/2)*2))"
    return f"scale='{width}':'{height}':flags=lanczos,setsar=1"


def prepare_segment(path, picture, start, end, filters, audio, has_audio, fps, directory, filename,
                    *, audio_track=None, cancel=None):
    duration = max(1, round((end - start) * fps / 1000)) / fps
    inputs = window_input(path, start, end)
    if audio and not has_audio:
        inputs += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
    arguments = [
        "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *inputs, "-map", f"0:{picture}",
        "-vf", ",".join([*filters, f"fps={fps}", "tpad=stop_mode=clone:stop_duration=0.05"]),
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-crf", "17",
        "-threads", "4", "-filter_threads", "2", "-t", f"{duration:.6f}", "-map_chapters", "-1", "-map_metadata", "-1",
    ]
    if audio:
        audio_map = "0:a:0" if audio_track is None else f"0:{audio_track}"
        arguments += ["-map", audio_map if has_audio else "1:a:0", "-af", "apad", "-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000"]
    else:
        arguments.append("-an")
    run("ffmpeg", [*arguments, filename], cwd=directory, cancel=cancel)
    return duration * 1000


def concat_input(directory, lengths):
    playlist = ["ffconcat version 1.0"]
    for index, length in enumerate(lengths, 1):
        playlist.extend((f"file segment-{index}.mkv", f"duration {length / 1000:.6f}"))
    (directory / "montage.ffconcat").write_text("\n".join(playlist) + "\n", encoding="ascii")
    return ["-f", "concat", "-safe", "1", "-i", "montage.ffconcat"]


def montage_input(path, picture, ranges, crop, audio, edge, fps, directory, progress, *, audio_track=None, cancel=None):
    lengths = []
    for index, (start, end) in enumerate(ranges, 1):
        progress(f"Preparing caption segment {index} of {len(ranges)}…")
        lengths.append(prepare_segment(path, picture, start, end, [*crop, scale_filter(edge)], audio, audio, fps,
                                       directory, f"segment-{index}.mkv", audio_track=audio_track, cancel=cancel))
    return concat_input(directory, lengths), lengths


def rebase_captions(captions, ranges, lengths):
    starts = [start for start, _ in ranges]
    offsets = []
    elapsed = 0
    for length in lengths:
        offsets.append(elapsed)
        elapsed += length
    rebased = []
    for cue in captions:
        index = bisect_right(starts, cue["start"]) - 1
        if index < 0:
            continue
        start, end = ranges[index]
        if cue["start"] >= end:
            continue
        relative_start = cue["start"] - start
        relative_end = min(lengths[index], min(cue["end"], end) - start)
        if relative_start < relative_end:
            shift = offsets[index]
            rebased.append(cue | {"start": shift + relative_start, "end": shift + relative_end})
    return rebased


def render_clip(path, picture, captions, style, options, output, progress, *, audio_track=None, cancel=None):
    ranges = options.get("ranges")
    if ranges is None:
        ranges = clip_ranges(captions, (), 0, 0, "continuous", 0)
    if not ranges:
        raise MediaError("The selected captions are outside the video.")
    geometry = render_source(path, picture, cancel=cancel)
    crop, display_ratio, found_bars = frame_crop(path, picture, ranges, geometry, options, progress, cancel=cancel)
    settings = options.get("gif_settings")
    with TemporaryDirectory(prefix="clip-", dir=output.parent) as temporary:
        directory = Path(temporary)
        if len(ranges) > 1:
            montage_edge = settings["edge"] if settings else 960
            montage_fps = max(MONTAGE_FPS, settings["fps"]) if settings else MONTAGE_FPS
            source, lengths = montage_input(
                path, picture, ranges, crop, geometry[3] and options["format"] != "gif",
                montage_edge, montage_fps, directory, progress, audio_track=audio_track, cancel=cancel,
            )
            picture = 0
            crop = []
            audio_track = None
        else:
            start, end = ranges[0]
            source = window_input(path, start, end)
            lengths = [end - start]
        events = rebase_captions(captions, ranges, lengths)
        return encode_clip(source, picture, crop, display_ratio, events, lengths, found_bars, style, options,
                           directory, output, progress, audio_track=audio_track, cancel=cancel)


def render_sequence(parts, style, options, output, progress, *, cancel=None):
    if len(parts) == 1:
        part = parts[0]
        return render_clip(part["path"], part["picture"], part["captions"], style,
                           options | {"ranges": part["ranges"]}, output, progress,
                           audio_track=part.get("audio_track"), cancel=cancel)
    geometries = {}
    source_ranges = {}
    for part in parts:
        key = part["path"], part["picture"]
        source_ranges.setdefault(key, []).extend(part["ranges"])
    framing = {}
    for key, ranges in source_ranges.items():
        path, picture = key
        geometry = render_source(path, picture, cancel=cancel)
        geometries[key] = geometry
        framing[key] = frame_crop(path, picture, merge_ranges(ranges), geometry, options, progress, cancel=cancel)
    settings = options.get("gif_settings")
    edge = settings["edge"] if settings else 960
    fps = max(MONTAGE_FPS, settings["fps"]) if settings else MONTAGE_FPS
    first = parts[0]["path"], parts[0]["picture"]
    ratio = framing[first][1]
    width, height, sar, _ = geometries[first]
    edge = min(edge, max(width * sar, height))
    canvas_w = max(2, int(edge * min(ratio, 1) / 2) * 2)
    canvas_h = max(2, int(edge * min(1 / ratio, 1) / 2) * 2)
    fit = [scale_filter(max(canvas_w, canvas_h)),
           f"scale={canvas_w}:{canvas_h}:force_original_aspect_ratio=decrease:force_divisible_by=2:flags=lanczos",
           f"pad={canvas_w}:{canvas_h}:(ow-iw)/2:(oh-ih)/2", "setsar=1"]
    audio = options["format"] != "gif" and any(geometry[3] for geometry in geometries.values())
    found_bars = any(frame[2] for frame in framing.values())
    with TemporaryDirectory(prefix="clip-", dir=output.parent) as temporary:
        directory = Path(temporary)
        totals, events = [], []
        elapsed = 0
        total_parts = sum(len(part["ranges"]) for part in parts)
        for part in parts:
            path, picture = key = part["path"], part["picture"]
            crop = framing[key][0]
            lengths = []
            for start, end in part["ranges"]:
                index = len(totals) + len(lengths) + 1
                progress(f"Preparing caption segment {index} of {total_parts}…")
                lengths.append(prepare_segment(path, picture, start, end, [*crop, *fit], audio, geometries[key][3], fps,
                                               directory, f"segment-{index}.mkv",
                                               audio_track=part.get("audio_track"), cancel=cancel))
            events.extend(cue | {"start": elapsed + cue["start"], "end": elapsed + cue["end"]}
                          for cue in rebase_captions(part["captions"], part["ranges"], lengths))
            totals.extend(lengths)
            elapsed += sum(lengths)
        source = concat_input(directory, totals)
        return encode_clip(source, 0, [], canvas_w / canvas_h, events, totals, found_bars,
                           style, options, directory, output, progress, cancel=cancel)


def encode_clip(source, picture, crop, display_ratio, events, lengths, found_bars, style, options,
                directory, output, progress, *, audio_track=None, cancel=None):
    extension = options["format"]
    cap = options["cap"]
    settings = None
    if extension == "gif":
        settings = options.get("gif_settings") or gif_settings("mms" if cap else "standard", None)
        attempts = gif_attempts(settings, bool(cap))
    elif options["preview"]:
        attempts = [(640, 24)]
    elif cap:
        attempts = [
            (640, 24), (480, 18), (384, 15), (320, 12), (256, 10), (192, 8),
        ]
    else:
        attempts = [(960, 30)]
    duration = sum(lengths) / 1000
    (directory / "caption.ass").write_text(make_ass(events, **style, display_ratio=display_ratio), encoding="utf-8")
    candidate = directory / f"clip.{extension}"
    for index, (edge, fps, *palette) in enumerate(attempts):
        progress(f"Rendering {extension.upper()}…" if index == 0 else "Trying a smaller export…")
        video_filter = ",".join([f"fps={fps}", *crop, scale_filter(edge), "ass=caption.ass"])
        arguments = [
            "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            "-filter_threads", "2", "-filter_complex_threads", "2",
            *source, "-t", f"{duration:.6f}", "-map_chapters", "-1", "-map_metadata", "-1",
        ]
        if settings:
            colors = palette[0]
            dither = settings["dither"]
            arguments += ["-filter_complex", (
                f"[0:{picture}]{video_filter},split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
                f"[b][p]paletteuse=dither={dither}:bayer_scale=4[out]"
            ), "-map", "[out]", "-an", "-loop", str(settings["loop"])]
        else:
            audio_map = "0:a:0?" if audio_track is None else f"0:{audio_track}"
            arguments += ["-map", f"0:{picture}", "-map", audio_map, "-vf", video_filter,
                          "-c:v", "libx264", "-threads", "4", "-preset", "fast", "-pix_fmt", "yuv420p",
                          "-c:a", "aac", "-ac", "2", "-movflags", "+faststart"]
            if cap:
                audio_rate = (64, 56, 48, 40, 32, 24)[index]
                total_rate = max(1, int((cap * 0.88 - 2500) * 8 / duration / 1000))
                video_rate = max(10, min(900, int(total_rate * (1 - index * 0.06)) - audio_rate))
                arguments += ["-b:v", f"{video_rate}k", "-maxrate", f"{video_rate}k",
                              "-bufsize", f"{video_rate * 2}k", "-b:a", f"{audio_rate}k"]
            else:
                arguments += ["-crf", "24" if options["preview"] else "20", "-b:a", "128k"]
        run("ffmpeg", [*arguments, candidate], cwd=directory, cancel=cancel)
        size = candidate.stat().st_size
        if size and (not cap or size <= cap):
            result = {"bytes": size, "seconds": duration, "segments": len(lengths), "bars_removed": found_bars}
            if settings:
                width, height, _, _ = render_source(candidate, 0, cancel=cancel)
                result["gif"] = {"width": width, "height": height, "fps": fps, "colors": colors}
            check_cancelled(cancel)
            candidate.replace(output)
            return result
    raise MediaError("The selected clip could not fit the MMS size limit. Select a shorter span or raise the limit.")
