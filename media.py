"""Read timed subtitles and render local clips with FFmpeg and SeConv."""

import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parent
TOOLS = ROOT / ".tools"
VIDEO_EXTENSIONS = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".wmv", ".mpg", ".mpeg"}
BITMAP_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
FONTS = ("Arial", "Segoe UI", "Verdana", "Georgia", "Trebuchet MS", "Courier New")
ALIGNMENT = {"top": 8, "middle": 5, "bottom": 2}
TIMING = re.compile(r"(?m)^[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})[ \t]+-->[ \t]+(\d+:\d{2}:\d{2}[,.]\d{3})[^\n]*\n")
SUBTITLE_TAG = re.compile(r"</?(?:b|i|u|s|font)(?:\s[^>]*)?>|{\\[^}]*}", re.IGNORECASE)


class MediaError(Exception):
    """An error the UI can show as-is."""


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


def run(name, arguments, *, cwd=None, timeout=1800, env=None):
    executable = tool(name)
    if not executable:
        raise MediaError(f"{name} is missing. Run setup.ps1 from the project folder.")
    try:
        result = subprocess.run(
            [executable, *map(str, arguments)], cwd=cwd, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, stdin=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as error:
        raise MediaError(f"{name} timed out. Try a shorter clip or reopen the source video.") from error
    except OSError as error:
        raise MediaError(f"Could not launch {name}. {error}") from error
    if result.returncode:
        message = (result.stderr.strip() or result.stdout.strip()).splitlines()
        raise MediaError(f"{name} could not complete the operation. " + " ".join(message[-3:])[:500])
    return result.stdout


def source_path(value):
    if not isinstance(value, str) or not value.strip():
        raise MediaError("Enter the full path to a video file.")
    path = Path(value.strip().strip('"'))
    if not path.is_absolute() or path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise MediaError("Enter the full path to a supported video file, such as MKV or MP4.")
    try:
        path = path.resolve(strict=True)
        if not path.is_file():
            raise OSError
        with path.open("rb") as source:
            if not source.read(1):
                raise OSError
    except (OSError, ValueError) as error:
        raise MediaError("The video could not be read. Check the path and wait for any copy to finish.") from error
    return path


def probe(path):
    data = json.loads(run("ffprobe", [
        "-v", "error", "-protocol_whitelist", "file,crypto,data",
        "-show_format", "-show_streams", "-of", "json", str(path),
    ], timeout=75))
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
    for item in streams:
        if item.get("codec_type") != "subtitle":
            continue
        tags = item.get("tags", {})
        disposition = item.get("disposition", {})
        codec = item.get("codec_name", "unknown")
        tracks.append({
            "index": item["index"], "ordinal": len(tracks) + 1, "codec": codec,
            "language": tags.get("language", "und"), "title": tags.get("title", ""),
            "default": bool(disposition.get("default")), "forced": bool(disposition.get("forced")),
            "bitmap": codec in BITMAP_CODECS,
        })
    stat = path.stat()
    return {
        "path": str(path), "title": path.stem.replace("_", " "), "tracks": tracks,
        "duration": duration if math.isfinite(duration) else 0,
        "picture": picture["index"], "size": stat.st_size, "modified": stat.st_mtime_ns,
    }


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
    """Join continuing lines for phrase search while retaining each original interval."""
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


def extract_captions(path, track, directory, progress):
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
        progress("Reading subtitle images from the video…")
        source = directory / ("track.sup" if track["codec"] == "hdmv_pgs_subtitle" else "track.mkv")
        run("ffmpeg", [*arguments, "-c:s", "copy", source])
        progress("Recognizing caption text on this PC…")
        environment = os.environ.copy()
        tesseract = tool("tesseract")
        if tesseract:
            environment["PATH"] = str(Path(tesseract).parent) + os.pathsep + environment.get("PATH", "")
        run("seconv", [source.name, "subrip", *ocr, "--output-filename:captions.srt",
                       "--encoding:utf-8", "--overwrite"], cwd=directory, env=environment)
    else:
        progress("Reading timed caption text…")
        run("ffmpeg", [*arguments, "-c:s", "srt", directory / "captions.srt"])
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


def make_ass(captions, start, font, size, position):
    lines = [
        "[Script Info]", "ScriptType: v4.00+", "PlayResX: 960", "PlayResY: 540",
        "WrapStyle: 0", "ScaledBorderAndShadow: yes", "", "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Caption,{font},{size},&H00FFFFFF,&H00FFFFFF,&H00202020,&H72000000,-1,0,0,0,100,100,0,0,1,2.4,0.8,{ALIGNMENT[position]},32,32,24,1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for caption in sorted(captions, key=lambda cue: (cue["start"], cue["end"])):
        # Subtitle content is plain text. Do not let source captions inject ASS overrides.
        filtered = caption["text"].translate(str.maketrans({"{": "｛", "}": "｝", "\\": "＼"}))
        filtered = filtered.replace("\n", r"\N")
        relative_start = ass_time(caption["start"] - start)
        relative_end = ass_time(caption["end"] - start)
        lines.append(f"Dialogue: 0,{relative_start},{relative_end},Caption,,0,0,0,,{filtered}")
    return "\n".join(lines) + "\n"


def render_clip(path, picture, captions, style, options, output, progress):
    start = min(caption["start"] for caption in captions)
    end = max(caption["end"] for caption in captions)
    duration = (end - start) / 1000
    extension = options["format"]
    cap = options["cap"]
    profiles = [(960, 20 if extension == "gif" else 30)]
    if cap:
        profiles = [(480, 12), (384, 10), (320, 8), (256, 6), (192, 5)] if extension == "gif" else [
            (640, 24), (480, 18), (384, 15), (320, 12), (256, 10), (192, 8),
        ]
    if options["preview"]:
        profiles = [(640, 24)]
    with TemporaryDirectory(prefix="clip-", dir=output.parent) as temporary:
        directory = Path(temporary)
        (directory / "caption.ass").write_text(make_ass(captions, start, **style), encoding="utf-8")
        candidate = directory / f"clip.{extension}"
        for index, (width, fps) in enumerate(profiles):
            progress(f"Rendering {extension.upper()}…" if index == 0 else "Trying a smaller export…")
            video_filter = f"fps={fps},scale='min(iw,{width})':-2:flags=lanczos,setsar=1,ass=caption.ass"
            arguments = [
                "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-filter_threads", "2", "-filter_complex_threads", "2",
                "-ss", f"{start / 1000:.3f}", "-t", f"{duration:.3f}",
                "-protocol_whitelist", "file,crypto,data", "-i", path,
                "-t", f"{duration:.3f}", "-map_chapters", "-1", "-map_metadata", "-1",
            ]
            if extension == "gif":
                colors = [192, 128, 96, 64, 48][index] if cap else 256
                arguments += ["-filter_complex", (
                    f"[0:{picture}]{video_filter},split[a][b];[a]palettegen=max_colors={colors}:stats_mode=diff[p];"
                    "[b][p]paletteuse=dither=bayer:bayer_scale=4[out]"
                ), "-map", "[out]", "-an", "-loop", "0"]
            else:
                arguments += ["-map", f"0:{picture}", "-map", "0:a:0?", "-vf", video_filter,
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
            run("ffmpeg", [*arguments, candidate], cwd=directory)
            size = candidate.stat().st_size
            if size and (not cap or size <= cap):
                candidate.replace(output)
                return {"bytes": size, "seconds": duration}
    raise MediaError("The selected clip could not fit the MMS size limit. Select a shorter span or raise the limit.")
