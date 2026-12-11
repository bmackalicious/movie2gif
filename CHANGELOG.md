# Changelog

## [0.0.15] - 2026-12-11T16:19:01-05:00

- See indexed videos and indexing jobs together in Sources. Filter by Not indexed, Closed captions, or Transcribed, and manage jobs from their source rows.
- Generate searchable captions for videos without subtitle tracks using the optional CPU transcription service in Docker Compose.
- Stop before and after padding at detected scene changes when enabled.
- Use a default caption font size of 72 px for new clips.

## [0.0.14] - 2026-12-09T18:44:06-05:00

- Clear the quote list from its header and see the cut count with the reference frames in Edit.
- Search source files and sort them by title, path, caption count, duration, or size.

## [0.0.13] - 2026-12-09T15:07:06-05:00

- Manage source files and change indexed subtitle tracks from the Sources tab.
- Use one editor for search results, source caption selections, and the quote list.
- Load past exports as editable drafts and calculate History checksums in the background.

## [0.0.12] - 2026-12-09T11:01:48-05:00

- Use Search and Edit tabs to build clips from several videos, group cuts, edit caption text, and view reference frames.
- Save GIF and MP4 exports in History with favorites, repeatable render settings, and verified relinking for moved source videos.

## [0.0.11] - 2026-12-09T10:27:16-05:00

- Index folders in a background queue that resumes after restart and skips unchanged videos.
- Search individual captions at their original timestamps, with optional similar matches.

## [0.0.10] - 2026-12-08T16:46:30-05:00

- Show progress while reading and recognizing captions during video import.

## [0.0.9] - 2026-12-08T14:35:00-05:00

- Browse folders, filter by video file type, and select a file in Add video.

## [0.0.8] - 2026-12-08T14:06:21-05:00

- Choose the Linux user and group IDs for Docker while keeping the existing library and exports.
- Publish the Docker app on a chosen host IP address and show that address in the log.

## [0.0.7] - 2026-12-08T13:52:00-05:00

- Fix Docker builds that do not supply the target architecture.

## [0.0.6] - 2026-12-08T13:39:00-05:00

- Confirm before previewing or exporting clips longer than 20 seconds.
- Cancel a preview or export in progress.

## [0.0.5] - 2026-12-08T13:08:31-05:00

- Run Movie to GIF in a slim Debian container with local caption recognition, a read-only video mount, and persistent exports.
- Build the Docker image directly from the tagged GitHub source.

## [0.0.4] - 2026-12-08T13:03:06-05:00

- Collapse each section in Clip settings. Caption style is first and open by default.

## [0.0.3] - 2026-12-08T12:51:07-05:00

- Choose a Standard or MMS export profile for GIF and MP4.
- Customize GIF size, frame rate, colors, dithering, and looping. The browser remembers your changes for each profile.
- See the dimensions, frame rate, and color limit used for each GIF export.

## [0.0.2] - 2026-12-08T12:30:40-05:00

- Choose whether to keep the footage between selected captions or join only the selected moments.
- Set separate before and after padding in fractional seconds, stopping at nearby unselected captions.
- Remove detected black bars or crop to a widescreen, standard, square, or portrait frame.

## [0.0.1] - 2026-12-08T12:21:42-05:00

- Search captions across a local video library, including image-based captions converted to text.
- Select caption lines, preview the matching clip, and customize the caption font, size, and placement.
- Export GIF and MP4 clips with an optional file size limit for MMS.
