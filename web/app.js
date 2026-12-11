"use strict";

const $ = (id) => document.getElementById(id);
const fields = Object.fromEntries(["search", "font", "size", "position", "padding-before", "padding-after", "remove-bars",
  "scene-padding", "aspect", "export-profile", "limit", "path", "track"].map((id) => [id, $(id)]));
const gifInputs = Object.fromEntries(["edge", "fps", "colors", "dither", "loop"].map((key) => [key, $("gif-" + key)]));
const exportStorageKey = "movie2gif.export-profiles";
const state = {
  videos: [], sample: null, current: null, captions: [], previewQuote: null,
  offset: 0, count: 0, timelineRequest: 0, searchRequest: 0, fileRequest: 0,
  browseRequest: 0, browseFolder: "",
  pendingFile: null, importing: false, rendering: false, revision: 0,
  renderJob: null, cancelling: false,
  exportDefaults: null, exportSettings: {},
  indexingVersion: "0", indexingPoll: null, indexingRequest: 0, indexFiles: [], sourceRows: new Map(),
  searchQuery: "", similarSearch: false,
  cuts: [], tab: "search",
  historyCursor: null, historyRequest: 0, sourceRequest: 0, relink: null,
  renderStatus: "render-status", trackRequest: 0, trackFile: null, transcription: false,
};
const releaseDate = new Intl.DateTimeFormat(undefined, {
  year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short",
});
const sourceOrder = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
const sourceSizes = Object.fromEntries(["kilobyte", "megabyte"].map(unit => [unit,
  new Intl.NumberFormat(undefined, { style: "unit", unit, maximumFractionDigits: 1 }),
]));

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "The app could not finish the request.");
  return payload;
}

async function waitForJob(job, onProgress) {
  for (;;) {
    const progress = await api("/api/jobs/" + job);
    onProgress(progress.message, progress.percent);
    if (progress.state === "done") return progress.result;
    if (progress.state === "cancelled") return null;
    if (progress.state === "error") throw new Error(progress.message);
    await new Promise((resolve) => setTimeout(resolve, 850));
  }
}

function create(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

function message(id, text, error = false) {
  $(id).classList.toggle("error", error);
  $(id).textContent = text;
}

function time(milliseconds, fraction = false) {
  const minutes = Math.floor(milliseconds / 60000);
  const hours = Math.floor(minutes / 60);
  const seconds = Math.floor(milliseconds / 1000) % 60;
  const pad = (value) => String(value).padStart(2, "0");
  const whole = (hours ? hours + ":" : "") + pad(minutes % 60) + ":" + pad(seconds);
  return whole + (fraction ? "." + Math.floor((milliseconds % 1000) / 100) : "");
}

function showSourceFrame() {
  const player = $("player");
  player.pause();
  player.hidden = true;
  $("viewer").classList.remove("has-preview");
  if (player.hasAttribute("src")) {
    player.removeAttribute("src");
    player.load();
  }
  const quote = state.previewQuote || state.cuts[0]?.[0];
  const poster = quote ? frameUrl(quote, "middle") : state.current?.poster;
  $("poster").hidden = !poster;
  if (poster) {
    if ($("poster").getAttribute("src") !== poster) $("poster").src = poster;
  } else $("poster").removeAttribute("src");
  $("viewer-placeholder").hidden = Boolean(poster);
  $("viewer-status").hidden = !poster;
}

function renderLibrary() {
  const count = state.videos.length;
  $("library-count").textContent = count ? count + (count === 1 ? " video" : " videos") : "No videos";
  if (state.tab !== "sources") return;

  const library = $("videos");
  const files = new Map(state.videos.map(video => [video.path, { path: video.path, video }]));
  for (const job of state.indexFiles) {
    if (files.has(job.path)) files.get(job.path).job = job;
    else files.set(job.path, { path: job.path, job });
  }
  const words = $("source-search").value.trim().toLocaleLowerCase().split(/\s+/).filter(Boolean);
  const filter = $("source-filter").value;
  const property = $("source-sort").value;
  const direction = $("source-order").value === "desc" ? -1 : 1;
  const sources = [...files.values()].map(source => {
    const { video, job, path } = source;
    return { ...source, title: video?.title || fileName(path).replace(/\.[^.]+$/, "").replaceAll("_", " "),
      size: video?.size ?? job?.size, duration: video?.duration, caption_count: video?.caption_count ?? 0,
      category: video ? (video.track.kind === "generated" ? "generated" : "captions") : "unindexed" };
  }).filter(source => {
    if (filter !== "all" && filter !== source.category) return false;
    const label = source.video ? trackLabel(source.video.track) : "";
    const searchable = [source.title, source.path, label].join(" ").toLocaleLowerCase();
    return words.every(word => searchable.includes(word));
  }).sort((left, right) => {
    const a = left[property], b = right[property];
    if ((a == null) !== (b == null)) return a == null ? 1 : -1;
    const order = a == null ? 0 : typeof a === "number" ? a - b : sourceOrder.compare(a, b);
    return direction * order || sourceOrder.compare(left.title, right.title) || sourceOrder.compare(left.path, right.path);
  });
  $("sources-count").textContent = words.length || filter !== "all" ? `${sources.length} of ${files.size} sources`
    : files.size ? files.size + (files.size === 1 ? " source" : " sources") : "No sources";
  if (!sources.length) {
    const note = files.size ? "No source files match these filters." : "Add a video or index a folder to see its sources.";
    library.replaceChildren(create("p", "empty-text", note));
    state.sourceRows.clear();
    return;
  }

  // Keep rows and track selectors in place while job progress refreshes.
  const rows = new Map();
  let anchor = library.firstElementChild;
  for (const source of sources) {
    const { video, job, path, size } = source;
    const key = JSON.stringify([video, job?.id, job?.state, job?.request_kind, job?.tracks,
      job?.source_revision, size, state.transcription]);
    const previous = state.sourceRows.get(path);
    const row = previous?.key === key ? previous.row : renderSourceRow(source, previous?.row.querySelector("select")?.value);
    if (row === anchor) anchor = anchor.nextElementSibling;
    else library.insertBefore(row, anchor);
    if (job) updateSourceJob(row, job);
    rows.set(path, { key, row });
  }
  while (anchor) {
    const next = anchor.nextElementSibling;
    anchor.remove();
    anchor = next;
  }
  state.sourceRows = rows;
}

function fileName(path) {
  return path.split(/[\\/]/).filter(Boolean).at(-1) || path;
}

function renderSourceRow(source, selectedTrack) {
  const { video, job, path, title, size, duration, caption_count } = source;
  const row = create("article", "source-row");
  const details = create("div", "source-details");
  details.append(create("strong", "", title), create("p", "", path));
  const metadata = [];
  if (video) {
    metadata.push(caption_count.toLocaleString() + (caption_count === 1 ? " caption" : " captions"));
    metadata.push(time(duration * 1000));
  }
  if (Number.isFinite(size)) {
    const unit = size < 1e6 ? "kilobyte" : "megabyte";
    metadata.push(sourceSizes[unit].format(size / (unit === "kilobyte" ? 1e3 : 1e6)));
  }
  if (metadata.length) details.append(create("small", "", metadata.join(" · ")));
  const actions = create("div", "source-actions");
  if (video) {
    const generated = video.track.kind === "generated";
    details.append(create("small", "", (generated ? "" : "Indexed track · ") + trackLabel(video.track)));
    const browse = cutButton("Browse captions", () => openVideo(video.id));
    browse.setAttribute("aria-label", "Browse captions for " + title);
    actions.append(browse);
    if (!generated || state.transcription) {
      const label = generated ? "Transcribe again" : "Change track";
      const change = cutButton(label, () => openTrackDialog(video));
      change.setAttribute("aria-label", label + " for " + title);
      actions.append(change);
    }
  }
  if (job) addSourceJob(job, title, details, actions, selectedTrack);
  row.append(details);
  if (actions.childElementCount) row.append(actions);
  return row;
}

async function openTrackDialog(video) {
  const dialog = $("source-track-dialog");
  const token = ++state.trackRequest;
  state.trackFile = null;
  $("source-track-title").textContent = video.title;
  $("source-track-current").textContent = trackLabel(video.track);
  const choices = $("source-track-choice");
  const submit = $("source-track-submit");
  choices.replaceChildren();
  choices.disabled = true;
  submit.disabled = true;
  message("source-track-status", "Reading available tracks…");
  dialog.showModal();
  try {
    const source = await api("/api/probe", { path: video.path });
    if (token !== state.trackRequest || !dialog.open) return;
    state.trackFile = source;
    const transcribe = !source.tracks.length && state.transcription && source.audio_tracks.length > 0;
    $("source-track-label").textContent = transcribe ? "Audio track" : "Subtitle track for reindexing";
    submit.textContent = transcribe ? "Transcribe" : "Reindex captions";
    if (transcribe) {
      choices.replaceChildren(...source.audio_tracks.map(audioTrackOption));
      choices.value = defaultAudio(source.audio_tracks);
      choices.disabled = false;
      submit.disabled = false;
      message("source-track-status", "");
      return;
    }
    const alternatives = source.tracks.filter(track => video.track.kind === "generated" || track.index !== video.track.index);
    choices.replaceChildren(new Option("Choose a different subtitle track", ""), ...alternatives.map(trackOption));
    choices.disabled = !alternatives.length;
    message("source-track-status", alternatives.length ? "" : "No other subtitle tracks are available.");
  } catch (error) {
    if (token === state.trackRequest && dialog.open) message("source-track-status", error.message, true);
  }
}

async function reindexSource(event) {
  event.preventDefault();
  const file = state.trackFile;
  const choices = $("source-track-choice");
  if (!file || !choices.value || choices.disabled) return;
  const track = Number(choices.value);
  choices.disabled = true;
  $("source-track-submit").disabled = true;
  try {
    if (file.tracks.length) await api("/api/import", { path: file.path, track });
    else await queueTranscription(file, track);
    $("source-track-dialog").close();
    message("queue-message", (file.tracks.length ? "Queued a new subtitle track for " : "Queued transcription for ") + file.title + ".");
    await refreshQueue();
  } catch (error) {
    message("source-track-status", error.message, true);
    choices.disabled = false;
    $("source-track-submit").disabled = false;
  }
}

function selectTab(name) {
  state.tab = name;
  for (const tab of document.querySelectorAll(".workspace-tabs [role=tab]")) {
    const selected = tab.id === "tab-" + name;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = !selected;
  }
}

function openQuoteEditor() {
  selectTab("edit");
  if (!state.current && state.cuts[0]?.[0]?.video_id) openVideo(state.cuts[0][0].video_id, null, false);
}

function frameUrl(quote, position) {
  if (quote.saved) {
    const [entry, part, cue] = quote.saved;
    return `/api/history/${entry}/frame/${part}/${cue}/${position}`;
  }
  return "/api/cues/" + quote.cue_id + "/frame/" + position;
}

function referenceFrames(quote, onlyQuote) {
  const frames = create("div", "reference-frames");
  const positions = onlyQuote ? ["start", "middle", "end"] : ["middle"];
  for (const position of positions) {
    const name = position[0].toUpperCase() + position.slice(1);
    const figure = create("figure");
    const image = create("img");
    image.alt = name + " frame from " + quote.title;
    image.loading = "lazy";
    image.src = frameUrl(quote, position);
    const label = create("figcaption", "", name);
    image.addEventListener("error", () => { image.hidden = true; label.textContent = name + " frame unavailable"; });
    figure.append(image, label);
    frames.append(figure);
  }
  return frames;
}

function updateCuts() {
  if (!state.cuts.some(cut => cut.includes(state.previewQuote))) state.previewQuote = null;
  renderCutLists();
  syncTimelineSelection();
  changeSelection();
}

function addQuote(hit) {
  if (state.cuts.length >= 250 || state.cuts.flat().length >= 500) {
    message("quote-list-message", "This clip has reached the quote list limit.");
    return false;
  }
  const quote = { ...hit, renderedText: hit.text };
  state.cuts.push([quote]);
  state.previewQuote = quote;
  message("quote-list-message", "Added quote from " + hit.title + ".");
  updateCuts();
  return true;
}

function canJoin(quotes) {
  const source = quote => quote.path || state.videos.find(video => video.id === quote.video_id)?.path || quote.video_id;
  const first = source(quotes[0]);
  return quotes.every(quote => source(quote) === first)
    && new Set(quotes.map(quote => quote.saved?.join("/") ?? quote.cue_id)).size === quotes.length;
}

function removeQuote(quote) {
  state.cuts = state.cuts.map(cut => cut.filter(item => item !== quote)).filter(cut => cut.length);
  updateCuts();
}

function cutButton(label, action, disabled = false) {
  const button = create("button", "button ghost", label);
  button.type = "button";
  button.disabled = disabled;
  button.addEventListener("click", action);
  return button;
}

function renderCutList(container, editing, onlyQuote) {
  container.replaceChildren();
  state.cuts.forEach((cut, index) => {
    const row = create("li");
    const title = cut[0].title + (cut.length === 1 ? " · " + time(cut[0].start, true) : " · " + cut.length + " grouped quotes");
    row.append(create("strong", "cut-title", title));
    cut.forEach((quote, ordinal) => {
      if (editing) {
        const label = create("label", "", "Caption text · " + time(quote.start, true));
        const text = create("textarea");
        text.maxLength = 4000;
        text.value = quote.renderedText;
        text.id = `cut-${index}-quote-${ordinal}`;
        label.htmlFor = text.id;
        text.addEventListener("input", () => {
          quote.renderedText = text.value;
          $("quote-list").querySelector(`[data-cut="${index}"][data-quote="${ordinal}"]`).textContent = text.value;
          changeSelection();
        });
        const frames = referenceFrames(quote, onlyQuote);
        row.append(label, text, frames);
        if (cut.length > 1) row.append(cutButton("Remove quote", () => removeQuote(quote)));
      } else {
        const text = create("p", "cut-quote", quote.renderedText);
        text.dataset.cut = index;
        text.dataset.quote = ordinal;
        row.append(text);
      }
    });
    const controls = create("div", "cut-actions");
    const move = (direction) => {
      state.cuts.splice(index, 1);
      state.cuts.splice(index + direction, 0, cut);
      updateCuts();
    };
    controls.append(cutButton("Move up", () => move(-1), index === 0),
      cutButton("Move down", () => move(1), index === state.cuts.length - 1));
    const previous = state.cuts[index - 1];
    if (previous && canJoin([...previous, ...cut])) {
      controls.append(cutButton("Group with previous", () => {
        state.cuts.splice(index - 1, 2, [...previous, ...cut]);
        updateCuts();
      }));
    }
    if (cut.length > 1) {
      controls.append(cutButton("Split group", () => {
        state.cuts.splice(index, 1, ...cut.map(quote => [quote]));
        updateCuts();
      }, state.cuts.length + cut.length - 1 > 250));
    }
    controls.append(cutButton("Remove cut", () => {
      state.cuts.splice(index, 1);
      updateCuts();
    }));
    row.append(controls);
    container.append(row);
  });
}

function renderCutLists() {
  const count = state.cuts.reduce((total, cut) => total + cut.length, 0);
  $("edit-quotes").disabled = !count;
  $("clear-quotes").disabled = !count;
  const cuts = state.cuts.length;
  $("cut-count").textContent = cuts + (cuts === 1 ? " cut" : " cuts");
  $("quote-list-count").textContent = count ? count + (count === 1 ? " quote" : " quotes") : "No quotes added";
  $("edit-no-quotes").hidden = Boolean(count);
  $("join-cuts").hidden = state.cuts.length < 2 || !canJoin(state.cuts.flat());
  renderCutList($("quote-list"), false, count === 1);
  renderCutList($("edit-cut-list"), true, count === 1);
}

async function loadLibrary() {
  const payload = await api("/api/state");
  state.videos = payload.videos;
  state.sample = payload.sample;
  state.transcription = payload.transcription;
  $("use-sample").hidden = !state.sample;
  const filter = $("browse-type");
  const fileType = filter.value;
  filter.replaceChildren(new Option("All videos", ""),
    ...payload.video_types.map((extension) => new Option(extension.slice(1).toUpperCase(), extension)));
  filter.value = fileType;
  $("library-message").hidden = payload.tools.ffmpeg && payload.tools.ffprobe;
  $("library-message").textContent = "Media tools are missing. Run setup.ps1 from the project folder.";
  const font = fields.font.value;
  fields.font.replaceChildren(...payload.fonts.map((name) => new Option(name, name)));
  if (payload.fonts.includes(font)) fields.font.value = font;
  loadExportProfiles(payload.export_profiles);
  showReleaseHistory(payload.releases);
  renderLibrary();
}

function showReleaseHistory(releases) {
  const history = $("release-history");
  history.replaceChildren();
  const version = $("current-version");
  version.hidden = !releases.length;
  version.textContent = releases[0] ? releases[0].version : "";
  for (const release of releases) {
    const article = create("article", "release");
    const date = new Date(release.timestamp);
    const timestamp = create("time", "", Number.isNaN(date.getTime()) ? release.timestamp : releaseDate.format(date));
    timestamp.dateTime = release.timestamp;
    const header = create("div", "release-heading");
    header.append(create("h3", "", release.version), timestamp);
    const changes = create("ul");
    for (const change of release.changes) changes.append(create("li", "", change));
    article.append(header, changes);
    history.append(article);
  }
}

async function searchLibrary(similar = false) {
  const query = fields.search.value.trim();
  state.searchQuery = query;
  state.similarSearch = similar;
  const token = ++state.searchRequest;
  $("search-results").hidden = !query;
  if (!query) return;
  $("result-count").textContent = "Searching…";
  $("results").replaceChildren();
  try {
    const params = new URLSearchParams({ q: query });
    if (similar) params.set("similar", "1");
    const results = await api("/api/search?" + params);
    if (token !== state.searchRequest) return;
    const kind = similar ? " similar" : " exact";
    $("result-count").textContent = (results.length === 200 ? "First 200" : results.length) + kind
      + (results.length === 1 ? " match" : " matches");
    if (!results.length) {
      const note = similar ? "No similar captions found." : "No captions match that phrase.";
      $("results").append(create("p", "empty-text", note));
      if (!similar) {
        const retry = create("button", "button secondary", "Try similar matches");
        retry.type = "button";
        retry.addEventListener("click", () => searchLibrary(true));
        $("results").append(retry);
      }
    }
    for (const hit of results) {
      const line = create("div", "search-hit");
      const row = create("button", "result-row");
      row.type = "button";
      const origin = hit.generated ? " · Generated" : "";
      row.append(create("strong", "", hit.text), create("small", "", hit.title + " · " + time(hit.start, true) + origin));
      row.addEventListener("click", () => openVideo(hit.video_id, hit.cue_id));
      const add = create("button", "button secondary", "Add quote");
      add.type = "button";
      add.setAttribute("aria-label", "Add quote from " + hit.title + " at " + time(hit.start, true));
      add.addEventListener("click", () => addQuote(hit));
      line.append(row, add);
      $("results").append(line);
    }
  } catch (error) {
    if (token === state.searchRequest) $("result-count").textContent = error.message;
  }
}

async function openVideo(id, cue = null, switchTab = true) {
  const video = state.videos.find((item) => item.id === id);
  if (!video) return;
  const same = state.current?.id === id;
  if (switchTab) selectTab("edit");
  state.current = video;
  if (!same) {
    state.captions = [];
    $("caption-list").replaceChildren();
    $("pagination").hidden = true;
  }
  $("timeline-title").textContent = "Browse source captions · " + video.title;
  $("timeline-editor").hidden = false;
  if (switchTab) $("timeline-editor").open = true;
  if (!state.cuts.length) showSourceFrame();
  await loadTimeline(same && cue === null ? state.offset : 0, cue);
}

async function loadTimeline(offset, cue = null) {
  if (!state.current) return;
  const token = ++state.timelineRequest;
  const draft = state.cuts;
  const query = new URLSearchParams({ offset, individual: 1 });
  if (cue !== null) query.set("cue", cue);
  try {
    const data = await api("/api/videos/" + state.current.id + "/captions?" + query);
    if (token !== state.timelineRequest) return;
    state.offset = data.offset;
    state.count = data.count;
    state.captions = data.captions.map(caption => ({ ...caption, video_id: state.current.id, title: state.current.title }));
    if (cue !== null && state.cuts === draft) {
      const selected = state.cuts.flat().find(quote => quote.cue_id === cue);
      if (selected) {
        state.previewQuote = selected;
        showSourceFrame();
      } else {
        const hit = state.captions.find(caption => caption.cue_id === cue);
        if (hit) addQuote(hit);
      }
    }
    renderTimeline(data.focus);
  } catch (error) {
    if (token === state.timelineRequest) $("caption-list").replaceChildren(create("p", "empty-text", error.message));
  }
}

function syncTimelineSelection() {
  const selected = new Set(state.cuts.flat().map(quote => quote.cue_id));
  for (const check of $("caption-list").querySelectorAll("input[data-cue]")) {
    check.checked = selected.has(Number(check.dataset.cue));
    check.closest("label").classList.toggle("selected", check.checked);
  }
}

function renderTimeline(focus) {
  const list = $("caption-list");
  list.replaceChildren();
  for (const caption of state.captions) {
    const row = create("label", "cue");
    const check = create("input");
    check.type = "checkbox";
    check.dataset.cue = caption.cue_id;
    row.classList.toggle("focused", focus === caption.cue_id);
    const stamp = create("time", "", time(caption.start));
    stamp.title = time(caption.start, true) + " to " + time(caption.end, true);
    row.append(check, stamp, create("span", "cue-text", caption.text));
    check.addEventListener("change", () => {
      if (check.checked) {
        if (!addQuote(caption)) check.checked = false;
      } else {
        state.cuts = state.cuts.map(cut => cut.filter(quote => quote.cue_id !== caption.cue_id)).filter(cut => cut.length);
        updateCuts();
      }
    });
    list.append(row);
  }
  syncTimelineSelection();
  if (!state.captions.length) list.append(create("p", "empty-text", "No captions on this page."));
  $("pagination").hidden = state.count <= 100;
  $("page-range").textContent = (state.offset + 1) + "–" + Math.min(state.offset + 100, state.count) + " of " + state.count;
  $("prev").disabled = state.offset === 0;
  $("next").disabled = state.offset + 100 >= state.count;
  const focused = list.querySelector(".focused");
  list.scrollTop = 0;
  if (focused) list.scrollTop = focused.getBoundingClientRect().top - list.getBoundingClientRect().top - 12;
}

function format() {
  return document.querySelector('input[name="format"]:checked').value;
}

function currentProfile() {
  return fields["export-profile"].value;
}

function readGifSettings() {
  return Object.fromEntries(Object.entries(gifInputs).map(([key, input]) => [
    key, key === "dither" ? input.value : Number(input.value),
  ]));
}

function restoreProfile() {
  const profile = currentProfile();
  const defaults = state.exportDefaults?.[profile];
  if (!defaults) return;
  const saved = state.exportSettings[profile];
  for (const [key, input] of Object.entries(gifInputs)) {
    input.value = saved?.gif?.[key] ?? defaults.gif[key];
    if (!input.value || !input.checkValidity()) input.value = defaults.gif[key];
  }
  fields.limit.value = saved?.limit_kb ?? defaults.limit_kb ?? "";
  if (profile === "mms" && !fields.limit.checkValidity()) fields.limit.value = defaults.limit_kb;
}

function storeExportProfiles() {
  try {
    localStorage.setItem(exportStorageKey, JSON.stringify({
      profile: currentProfile(), settings: state.exportSettings,
    }));
  } catch {
    // Keep the current profile usable when browser storage is unavailable.
  }
}

function loadExportProfiles(defaults) {
  if (state.exportDefaults || !defaults?.standard || !defaults?.mms) return;
  state.exportDefaults = defaults;
  try {
    const saved = JSON.parse(localStorage.getItem(exportStorageKey));
    if (["standard", "mms"].includes(saved?.profile)) fields["export-profile"].value = saved.profile;
    if (saved?.settings && typeof saved.settings === "object" && !Array.isArray(saved.settings)) {
      state.exportSettings = saved.settings;
    }
  } catch {
    // Invalid or unavailable browser storage falls back to the app's defaults.
  }
  restoreProfile();
  updateActions();
}

function saveProfileChanges() {
  const profile = currentProfile();
  const saved = { ...state.exportSettings[profile] };
  if (Object.values(gifInputs).every((input) => input.checkValidity())) saved.gif = readGifSettings();
  if (profile === "mms" && fields.limit.checkValidity()) saved.limit_kb = Number(fields.limit.value);
  state.exportSettings[profile] = saved;
  storeExportProfiles();
}

function updateActions() {
  const locked = !state.cuts.length || state.rendering;
  $("preview").disabled = locked;
  $("export").disabled = locked;
  $("cancel-render").hidden = !state.renderJob || state.renderStatus !== "render-status";
  $("cancel-render").disabled = state.cancelling;
  $("history-cancel").hidden = !state.renderJob || state.renderStatus !== "history-status";
  $("history-cancel").disabled = state.cancelling;
  $("export").textContent = "Export " + format().toUpperCase() + " ↗";
  $("mms-field").hidden = currentProfile() !== "mms";
  $("gif-settings").hidden = format() !== "gif";
  $("mms-note").textContent = format() === "gif"
    ? "MMS may lower dimensions, frame rate, or colors to meet the limit."
    : "MMS may lower resolution and bitrate to meet the limit.";
}

function changeSelection() {
  state.revision++;
  showSourceFrame();
  if (!state.rendering) message("render-status", "");
  $("download").hidden = true;
  updateActions();
}

function confirmLongClip(milliseconds, preview) {
  const dialog = $("long-clip-dialog");
  const duration = milliseconds >= 60000 ? time(milliseconds) : milliseconds / 1000 + " seconds";
  $("long-clip-message").textContent = "This clip is " + duration + " long and may take a while to render.";
  $("confirm-render").textContent = preview ? "Preview anyway" : "Export anyway";
  dialog.returnValue = "";
  return new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "continue"), { once: true });
    dialog.showModal();
  });
}

async function cancelRender() {
  const job = state.renderJob;
  const status = state.renderStatus;
  if (!job || state.cancelling) return;
  state.cancelling = true;
  updateActions();
  message(status, "Cancelling clip…");
  try {
    await api("/api/jobs/" + job + "/cancel", {});
  } catch (error) {
    if (state.renderJob !== job) return;
    state.cancelling = false;
    updateActions();
    message(status, error.message, true);
  }
}

async function waitForRender(route, body, preview, current = () => true) {
  let request = await api(route, body);
  for (;;) {
    if (request.confirm_duration_ms) {
      if (!await confirmLongClip(request.confirm_duration_ms, preview) || !current()) {
        message(state.renderStatus, "");
        return null;
      }
      body.confirmed_duration_ms = request.confirm_duration_ms;
      request = await api(route, body);
      continue;
    }
    state.renderJob = request.job;
    updateActions();
    const result = await waitForJob(request.job, (text, percent) => {
      message(state.renderStatus, Number.isFinite(percent) && percent < 100 ? text + " " + percent + "%" : text);
    });
    if (!result?.confirm_duration_ms) return result;
    state.renderJob = null;
    updateActions();
    request = result;
  }
}

function finishRender() {
  state.rendering = false;
  state.renderJob = null;
  state.cancelling = false;
  updateActions();
}

async function renderClip(preview) {
  if (state.rendering || !state.cuts.length) return;
  const profile = currentProfile();
  const gif = format() === "gif";
  const settings = [fields.size, fields["padding-before"], fields["padding-after"]];
  if (!preview && profile === "mms") settings.push(fields.limit);
  if (!preview && gif) settings.push(...Object.values(gifInputs));
  const invalid = settings.find((input) => !input.checkValidity());
  if (invalid) {
    for (let section = invalid.closest("details"); section; section = section.parentElement.closest("details")) {
      section.open = true;
    }
    invalid.reportValidity();
    return;
  }
  const revision = state.revision;
  state.rendering = true;
  state.renderStatus = "render-status";
  updateActions();
  message("render-status", "Preparing clip…");
  try {
    const body = {
      cuts: state.cuts.map(cut => cut.map(quote => ({
        ...(quote.saved ? { saved: quote.saved } : { id: quote.cue_id }),
        ...(quote.renderedText !== quote.text ? { text: quote.renderedText } : {}),
      }))),
      font: fields.font.value, size: Number(fields.size.value), position: fields.position.value,
      padding_before: Number(fields["padding-before"].value),
      padding_after: Number(fields["padding-after"].value), scene_padding: fields["scene-padding"].checked,
      remove_bars: fields["remove-bars"].checked,
      aspect: fields.aspect.value,
      format: format(), profile, limit_kb: profile === "mms" ? Number(fields.limit.value) : null,
      gif_settings: !preview && gif ? readGifSettings() : null, preview,
    };
    $("download").hidden = true;
    const result = await waitForRender("/api/render", body, preview, () => revision === state.revision);
    if (!result) return;
    const duration = result.seconds.toFixed(2).replace(/\.?0+$/, "") + " s";
    const cuts = result.segments > 1 ? " · " + result.segments + " segments" : "";
    const framing = body.remove_bars && !result.bars_removed ? " · No black bars detected" : "";
    if (preview) {
      if (revision !== state.revision) {
        message("render-status", "The selection changed. Preview again to see the current clip.");
        return;
      }
      $("poster").hidden = true;
      $("viewer-placeholder").hidden = true;
      $("viewer-status").hidden = true;
      $("player").src = result.url;
      $("viewer").classList.add("has-preview");
      $("player").hidden = false;
      $("player").play().catch(() => {});
      message("render-status", "Preview ready · " + duration + cuts + framing);
    } else {
      const size = result.bytes >= 1000000 ? (result.bytes / 1000000).toFixed(2) + " MB" : (result.bytes / 1000).toFixed(1) + " KB";
      const details = result.gif
        ? "\n" + result.gif.width + " × " + result.gif.height + " · " + result.gif.fps + " fps · up to " + result.gif.colors + " colors"
        : "";
      message("render-status", "Saved to exports · " + size + " · " + duration + cuts + framing + details);
      const download = $("download");
      download.href = result.url;
      download.download = result.filename;
      download.textContent = "Download " + result.format.toUpperCase();
      download.hidden = false;
      if (state.tab === "history") loadHistory();
    }
  } catch (error) {
    message("render-status", error.message, true);
  } finally {
    finishRender();
  }
}

function historyCard(entry) {
  const card = create("article", "history-card");
  if (entry.thumbnail) {
    const preview = create("img");
    preview.alt = "Preview of " + entry.title;
    preview.loading = "lazy";
    preview.src = entry.thumbnail;
    card.append(preview);
  }
  const body = create("div", "history-body");
  const date = releaseDate.format(new Date(entry.rendered));
  const metadata = `${entry.format.toUpperCase()} · ${Number(entry.seconds.toFixed(2))} s · ${date}`;
  body.append(create("strong", "", entry.title), create("small", "", metadata));
  if (entry.caption) body.append(create("p", "", entry.caption));
  if (!entry.download) body.append(create("small", "", "Render again to restore the file."));
  const actions = create("div", "history-actions");
  if (entry.download) {
    const link = create("a", "button secondary", "Download " + entry.format.toUpperCase());
    link.href = entry.download;
    link.download = entry.filename;
    actions.append(link);
  }
  const favorite = cutButton("Favorite", async () => {
    favorite.disabled = true;
    try {
      await api(`/api/history/${entry.id}/favorite`, { favorite: !entry.favorite });
      await loadHistory();
    } catch (error) {
      message("history-status", error.message, true);
    } finally {
      favorite.disabled = false;
    }
  });
  favorite.setAttribute("aria-pressed", String(Boolean(entry.favorite)));
  actions.append(favorite, cutButton("Load", () => loadHistoryDraft(entry)), cutButton("Render again", () => renderHistory(entry)),
    cutButton("Source videos", () => openHistorySources(entry)));
  body.append(actions);
  card.append(body);
  return card;
}

async function loadHistory(older = false) {
  const token = ++state.historyRequest;
  const params = new URLSearchParams();
  if ($("history-favorites").checked) params.set("favorites", "1");
  if (older && state.historyCursor) params.set("before", state.historyCursor);
  const list = $("history-entries");
  $("history-older").disabled = true;
  try {
    const page = await api("/api/history?" + params);
    if (token !== state.historyRequest) return;
    if (!older) list.replaceChildren();
    list.append(...page.entries.map(historyCard));
    if (!page.entries.length && !older) {
      list.append(create("p", "empty-text", $("history-favorites").checked ? "No favorites yet." : "No exports yet."));
    }
    state.historyCursor = page.next;
    $("history-older").hidden = !page.next;
  } catch (error) {
    if (token === state.historyRequest) message("history-status", error.message, true);
  } finally {
    if (token === state.historyRequest) $("history-older").disabled = false;
  }
}

async function loadHistoryDraft(entry) {
  try {
    const draft = await api(`/api/history/${entry.id}/draft`);
    if (!draft.cuts.length) throw new Error("This saved clip has no captions to edit.");
    if (state.cuts.length) {
      const dialog = $("load-draft-dialog");
      if (dialog.open) return;
      dialog.returnValue = "";
      const replace = await new Promise(resolve => {
        dialog.addEventListener("close", () => resolve(dialog.returnValue === "load"), { once: true });
        dialog.showModal();
      });
      if (!replace) return;
    }
    state.cuts = draft.cuts.map(cut => cut.map(quote => ({ ...quote, renderedText: quote.text })));
    state.current = null;
    state.timelineRequest++;
    $("timeline-editor").hidden = true;
    $("timeline-editor").open = false;
    const { style, settings } = draft;
    if ([...fields.font.options].some(option => option.value === style.font)) fields.font.value = style.font;
    fields.size.value = style.size;
    fields.position.value = style.position;
    fields["padding-before"].value = 0;
    fields["padding-after"].value = 0;
    fields["scene-padding"].checked = settings.scene_padding === true;
    fields.aspect.value = settings.aspect;
    fields["remove-bars"].checked = settings.remove_bars;
    document.querySelector(`input[name="format"][value="${settings.format}"]`).checked = true;
    fields["export-profile"].value = settings.limit_kb === null ? "standard" : "mms";
    restoreProfile();
    if (settings.limit_kb !== null) fields.limit.value = settings.limit_kb;
    if (settings.gif_settings) {
      for (const [key, input] of Object.entries(gifInputs)) input.value = settings.gif_settings[key];
    }
    selectTab("edit");
    updateCuts();
    const video = state.videos.find(item => item.path === state.cuts[0][0].path);
    if (video) openVideo(video.id, null, false);
    message("render-status", "Loaded " + draft.title + " as a draft.");
  } catch (error) {
    message("history-status", error.message, true);
  }
}

async function renderHistory(entry) {
  if (state.rendering) {
    message("history-status", "Wait for the current render to finish.");
    return;
  }
  state.rendering = true;
  state.renderStatus = "history-status";
  updateActions();
  message("history-status", "Preparing saved clip…");
  try {
    const result = await waitForRender(`/api/history/${entry.id}/render`, {}, false);
    if (result) {
      message("history-status", "Rendered " + entry.title + ".");
      await loadHistory();
    }
  } catch (error) {
    message("history-status", error.message, true);
  } finally {
    finishRender();
  }
}

async function openHistorySources(entry) {
  const dialog = $("history-source-dialog");
  const token = ++state.sourceRequest;
  const list = $("history-sources");
  list.replaceChildren();
  if (!dialog.open) dialog.showModal();
  message("history-source-status", "Checking source videos…");
  try {
    const { sources } = await api(`/api/history/${entry.id}`);
    if (token !== state.sourceRequest || !dialog.open) return;
    message("history-source-status", "");
    for (const source of sources) {
      const row = create("div", "history-source");
      const status = { ready: "Ready to render", changed: "File changed", unavailable: "File unavailable" }[source.status];
      row.append(create("strong", "", source.title), create("small", "", source.path), create("small", "", status),
        cutButton("Relink video", () => openImport({ entry, source })));
      list.append(row);
    }
  } catch (error) {
    if (token === state.sourceRequest) message("history-source-status", error.message, true);
  }
}

function openImport(relink = null) {
  state.relink = relink;
  fields.path.value = "";
  $("import-title").textContent = relink ? "Relink source video" : "Add a video";
  $("folder-actions").hidden = Boolean(relink);
  $("probe").hidden = Boolean(relink);
  $("use-sample").hidden = Boolean(relink) || !state.sample;
  $("index-video").textContent = relink ? "Verify and relink" : "Index captions";
  $("import-progress").setAttribute("aria-label", relink ? "Source verification progress" : "Caption indexing progress");
  resetFile();
  $("import-dialog").showModal();
  $("browse-folder").focus();
  browseFolder(state.browseFolder);
}

async function browseFolder(folder) {
  const token = ++state.browseRequest;
  const list = $("browse-files");
  const query = new URLSearchParams({ folder, type: $("browse-type").value });
  $("index-folder").disabled = true;
  list.setAttribute("aria-busy", "true");
  message("browse-status", "Opening folder…");
  try {
    const listing = await api("/api/video-files?" + query);
    if (token !== state.browseRequest) return;
    const focusList = list.contains(document.activeElement);
    state.browseFolder = listing.folder;
    $("index-folder").disabled = !listing.folder;
    $("browse-folder").value = listing.folder;
    const parent = $("browse-up");
    parent.disabled = listing.parent === null;
    parent.dataset.path = listing.parent ?? "";
    const entries = document.createDocumentFragment();
    for (const entry of listing.entries) {
      const button = create("button", "browse-entry");
      button.type = "button";
      button.append(create("span", "browse-name", entry.name));
      if (entry.directory) {
        button.append(create("span", "browse-kind", "Folder ›"));
        button.addEventListener("click", () => browseFolder(entry.path));
      } else {
        button.dataset.path = entry.path;
        button.setAttribute("aria-pressed", String(entry.path === fields.path.value));
        button.addEventListener("click", () => {
          fields.path.value = entry.path;
          if (state.relink) {
            resetFile();
            message("import-status", entry.name);
          } else checkFile();
        });
      }
      entries.append(button);
    }
    list.replaceChildren(entries);
    list.scrollTop = 0;
    if (focusList) (list.querySelector("button") || $("browse-folder")).focus();
    message("browse-status", listing.entries.length ? "" : "No folders or matching video files here.");
  } catch (error) {
    if (token === state.browseRequest) message("browse-status", error.message, true);
  } finally {
    if (token === state.browseRequest) list.setAttribute("aria-busy", "false");
  }
}

async function indexFolder() {
  const button = $("index-folder");
  if (!state.browseFolder || button.disabled) return;
  button.disabled = true;
  try {
    await api("/api/indexing/folders", {
      folder: state.browseFolder, type: $("browse-type").value, recursive: $("index-subfolders").checked,
    });
    $("import-dialog").close();
    selectTab("sources");
    await refreshQueue();
  } catch (error) {
    message("browse-status", error.message, true);
  } finally {
    if ($("browse-files").getAttribute("aria-busy") === "false") button.disabled = false;
  }
}

function trackLanguage(track) {
  const names = { eng: "English", spa: "Spanish", deu: "German", fra: "French", und: "Language unspecified" };
  return names[track.language] || track.language || "Language unspecified";
}

function audioTrackLabel(track) {
  const number = track.ordinal === undefined ? "Stream " + track.index : "Audio " + track.ordinal;
  return [number, trackLanguage(track), track.title, track.default && "default"].filter(Boolean).join(" · ");
}

function audioTrackOption(track) {
  return new Option(audioTrackLabel(track), track.index);
}

function defaultAudio(tracks) {
  return (tracks.find(track => track.default) || tracks[0]).index;
}

function queueTranscription(file, track) {
  return api("/api/transcribe", { path: file.path, track, source_revision: file.source_revision });
}

function trackLabel(track) {
  if (track.index === undefined) return "Unknown track";
  if (track.kind === "generated") return "Generated · " + audioTrackLabel(track);
  const type = track.codec === "hdmv_pgs_subtitle" ? "PGS image" : (track.bitmap ? "Image" : "Text");
  const flags = track.forced ? " · forced" : "";
  const title = track.title ? " · " + track.title : "";
  const number = track.ordinal ?? "Stream " + track.index;
  return number + " · " + trackLanguage(track) + " · " + type + flags + title;
}

function trackOption(track) {
  return new Option(trackLabel(track), track.index);
}

function transcriptionCancel(file, title) {
  const button = create("button", "button secondary", "Cancel transcription");
  button.type = "button";
  button.setAttribute("aria-label", "Cancel transcription for " + title);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api("/api/indexing/files/" + file.id + "/cancel", {});
      message("queue-message", "");
      await refreshQueue();
    } catch (error) {
      message("queue-message", error.message, true);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

function addSourceJob(file, title, details, actions, selectedTrack) {
  details.append(create("small", "source-job-note"));
  if (["running", "cancelling"].includes(file.state)) {
    const progress = create("progress");
    progress.max = 100;
    const kind = file.request_kind === "transcription" ? "Transcription" : "Indexing";
    progress.setAttribute("aria-label", kind + " progress for " + title);
    details.append(progress);
  }
  if (file.request_kind === "transcription" && ["queued", "running"].includes(file.state)) {
    actions.append(transcriptionCancel(file, title));
  }
  if (!["review", "needs_captions", "error", "cancelled"].includes(file.state)) return;
  const transcribe = file.state === "needs_captions";
  if (transcribe && !state.transcription) return;
  const label = transcribe ? "Transcribe" : (file.state === "review" ? "Index track" : "Retry");
  const retry = create("button", "button secondary", label);
  retry.type = "button";
  retry.setAttribute("aria-label", label + " for " + title);
  let tracks;
  if (file.state === "review" || transcribe) {
    tracks = create("select");
    tracks.setAttribute("aria-label", (transcribe ? "Audio" : "Subtitle") + " track for " + title);
    if (!transcribe) tracks.append(new Option("Choose a subtitle track", ""));
    tracks.append(...file.tracks.map(transcribe ? audioTrackOption : trackOption));
    tracks.value = file.tracks.some(track => String(track.index) === selectedTrack)
      ? selectedTrack : (transcribe ? defaultAudio(file.tracks) : "");
    retry.disabled = !tracks.value;
    tracks.addEventListener("change", () => { retry.disabled = !tracks.value; });
    actions.append(tracks);
  }
  retry.addEventListener("click", async () => {
    retry.disabled = true;
    if (tracks) tracks.disabled = true;
    try {
      if (transcribe) await queueTranscription(file, Number(tracks.value));
      else await api("/api/indexing/files/" + file.id + "/retry", tracks ? { track: Number(tracks.value) } : {});
      message("queue-message", "");
      await refreshQueue();
    } catch (error) {
      message("queue-message", error.message, true);
    } finally {
      retry.disabled = tracks ? !tracks.value : false;
      if (tracks) tracks.disabled = false;
    }
  });
  actions.append(retry);
}

function updateSourceJob(row, file) {
  const note = row.querySelector(".source-job-note");
  const unavailable = file.state === "needs_captions" && !state.transcription;
  const waiting = file.state === "queued" && file.request_kind === "transcription";
  const text = unavailable ? "No subtitle track. Transcription is unavailable." : waiting ? "Waiting to transcribe…" : file.message;
  if (note.textContent !== text) note.textContent = text;
  const progress = row.querySelector("progress");
  if (progress) {
    if (Number.isFinite(file.percent)) progress.value = file.percent;
    else progress.removeAttribute("value");
  }
}

function renderSourceActivity(queue) {
  const { counts, scans } = queue;
  const waiting = (counts.queued || 0) + (counts.running || 0) + (counts.cancelling || 0);
  const attention = (counts.review || 0) + (counts.needs_captions || 0) + (counts.error || 0);
  const summary = [waiting ? waiting + " pending" : "", attention ? attention + " to review" : ""].filter(Boolean);
  $("source-activity").hidden = !summary.length && !scans.length;
  $("queue-summary").textContent = summary.join(" · ");
  const relevant = scans.filter((scan, index) => index === 0 || ["queued", "running", "error"].includes(scan.state));
  $("queue-scan").textContent = relevant.map(scan => fileName(scan.path) + " · " + scan.message).join("\n");
}

async function refreshQueue() {
  clearTimeout(state.indexingPoll);
  const token = ++state.indexingRequest;
  let delay = 4200;
  try {
    const sourcesOpen = state.tab === "sources";
    const queue = await api(sourcesOpen ? "/api/indexing?all_files=1" : "/api/indexing");
    if (token !== state.indexingRequest) return;
    if (sourcesOpen) {
      state.indexFiles = queue.files;
      renderSourceActivity(queue);
    }
    if (queue.counts.queued || queue.counts.running || queue.counts.cancelling
        || queue.scans.some((scan) => ["running", "queued"].includes(scan.state))) {
      delay = 950;
    }
    if (queue.library_version !== state.indexingVersion) {
      const videos = await api("/api/videos");
      if (token !== state.indexingRequest) return;
      state.indexingVersion = queue.library_version;
      state.videos = videos;
      const current = state.current && videos.find(video => video.id === state.current.id);
      if (current && current.caption_revision !== state.current.caption_revision) {
        state.current = current;
        loadTimeline(0);
        if (state.cuts.some(cut => cut.some(quote => quote.video_id === current.id)) && !state.rendering) {
          message("render-status", "Captions were reindexed for " + current.title + ". Add fresh quotes from this source before exporting.");
        }
      }
      if (state.searchQuery && state.searchQuery === fields.search.value.trim()) searchLibrary(state.similarSearch);
    }
    renderLibrary();
  } catch (error) {
    if (token === state.indexingRequest && state.tab === "sources") message("queue-message", error.message, true);
  } finally {
    if (token === state.indexingRequest) state.indexingPoll = setTimeout(refreshQueue, delay);
  }
}

function resetFile() {
  state.fileRequest++;
  state.pendingFile = null;
  $("track-fields").hidden = true;
  $("index-video").textContent = state.relink ? "Verify and relink" : "Index captions";
  $("index-video").disabled = !(state.relink && fields.path.value.trim());
  for (const button of $("browse-files").querySelectorAll("button[data-path]")) {
    button.setAttribute("aria-pressed", String(button.dataset.path === fields.path.value));
  }
  message("import-status", "");
}

function showTrackNote() {
  if (state.pendingFile && !state.pendingFile.tracks.length) {
    $("track-note").textContent = "No subtitle track. Transcribe this audio to make its dialogue searchable.";
    return;
  }
  const track = state.pendingFile?.tracks.find((item) => item.index === Number(fields.track.value));
  $("track-note").textContent = track?.bitmap
    ? "The app will recognize and index the caption text." : "The app will read the track’s timed text.";
}

async function checkFile() {
  if (!fields.path.reportValidity() || state.importing) return;
  resetFile();
  const token = state.fileRequest;
  $("probe").disabled = true;
  message("import-status", "Checking the file…");
  try {
    const file = await api("/api/probe", { path: fields.path.value });
    if (token !== state.fileRequest) return;
    const transcribe = !file.tracks.length;
    if (transcribe && !file.audio_tracks.length) throw new Error("No audio or subtitle tracks were found in this video.");
    if (transcribe && !state.transcription) throw new Error("No subtitle track. Transcription is unavailable.");
    state.pendingFile = file;
    $("import-track-label").textContent = transcribe ? "Audio track" : "Subtitle track";
    $("index-video").textContent = transcribe ? "Transcribe" : "Index captions";
    if (transcribe) {
      fields.track.replaceChildren(...file.audio_tracks.map(audioTrackOption));
      fields.track.value = defaultAudio(file.audio_tracks);
    } else {
      fields.track.replaceChildren(...file.tracks.map(trackOption));
      const preferred = file.tracks.find((track) => track.default && !track.forced)
        || file.tracks.find((track) => !track.forced) || file.tracks[0];
      fields.track.value = preferred.index;
    }
    showTrackNote();
    $("track-fields").hidden = false;
    $("index-video").disabled = false;
    message("import-status", file.title + " · " + time(file.duration * 1000));
  } catch (error) {
    if (token === state.fileRequest) message("import-status", error.message, true);
  } finally {
    if (!state.importing) $("probe").disabled = false;
  }
}

async function indexVideo(event) {
  event.preventDefault();
  const relink = state.relink;
  if (state.importing || (relink ? !fields.path.reportValidity() : !state.pendingFile)) return;
  state.importing = true;
  const controls = [fields.path, fields.track, $("video-browser"), $("probe"), $("index-video"), $("use-sample"), $("close-dialog")];
  for (const control of controls) control.disabled = true;
  const bar = $("import-progress");
  try {
    if (!relink && !state.pendingFile.tracks.length) {
      const file = state.pendingFile;
      await queueTranscription(file, Number(fields.track.value));
      $("import-dialog").close();
      selectTab("sources");
      message("queue-message", "Queued transcription for " + file.title + ".");
      await refreshQueue();
      return;
    }
    bar.removeAttribute("value");
    bar.hidden = false;
    message("import-status", relink ? "Verifying the replacement video…" : "Preparing to index captions…");
    const { job } = relink
      ? await api(`/api/history/${relink.entry.id}/relink`, {
        path: fields.path.value, source: relink.source.index, original: relink.source.path,
      })
      : await api("/api/import", { path: state.pendingFile.path, track: Number(fields.track.value) });
    const result = await waitForJob(job, (text, percent) => {
      if (Number.isFinite(percent)) {
        bar.value = percent;
        text += " " + percent + "%";
      } else {
        bar.removeAttribute("value");
      }
      if ($("import-status").textContent !== text) message("import-status", text);
    });
    $("import-dialog").close();
    if (relink) {
      await openHistorySources(relink.entry);
      message("history-source-status", "Relinked to " + result.name + ".");
    } else {
      await loadLibrary();
      await openVideo(result.video_id, null, true);
      await searchLibrary();
    }
  } catch (error) {
    message("import-status", error.message, true);
  } finally {
    bar.hidden = true;
    state.importing = false;
    for (const control of controls) control.disabled = false;
  }
}

let delay;
function goToTab(name) {
  if (name === "edit") openQuoteEditor();
  else selectTab(name);
  if (name === "history") loadHistory();
  if (name === "sources") {
    renderLibrary();
    refreshQueue();
  }
}

const tabs = [...document.querySelectorAll(".workspace-tabs [role=tab]")];
tabs.forEach((tab, index) => {
  tab.addEventListener("click", () => goToTab(tab.id.slice(4)));
  tab.addEventListener("keydown", (event) => {
    if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const target = event.key === "Home" ? tabs[0] : event.key === "End" ? tabs.at(-1)
      : tabs[(index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
    goToTab(target.id.slice(4));
    target.focus();
  });
});
$("edit-quotes").addEventListener("click", openQuoteEditor);
$("clear-quotes").addEventListener("click", () => {
  state.cuts = [];
  updateCuts();
  message("quote-list-message", "Quote list cleared.");
});
$("source-search").addEventListener("input", renderLibrary);
$("source-filter").addEventListener("change", renderLibrary);
$("source-sort").addEventListener("change", renderLibrary);
$("source-order").addEventListener("change", renderLibrary);
$("join-cuts").addEventListener("click", () => {
  state.cuts = [state.cuts.flat()];
  updateCuts();
});
$("history-favorites").addEventListener("change", () => loadHistory());
$("history-older").addEventListener("click", () => loadHistory(true));
$("history-cancel").addEventListener("click", cancelRender);
$("history-source-close").addEventListener("click", () => $("history-source-dialog").close());
$("source-track-close").addEventListener("click", () => $("source-track-dialog").close());
$("source-track-choice").addEventListener("change", (event) => { $("source-track-submit").disabled = !event.target.value; });
$("source-track-form").addEventListener("submit", reindexSource);
fields.search.addEventListener("input", () => {
  state.searchRequest++;
  clearTimeout(delay);
  $("results").replaceChildren();
  $("search-results").hidden = !fields.search.value.trim();
  $("result-count").textContent = "Searching…";
  delay = setTimeout(searchLibrary, 180);
});
$("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  clearTimeout(delay);
  searchLibrary();
});
$("prev").addEventListener("click", () => loadTimeline(Math.max(0, state.offset - 100)));
$("next").addEventListener("click", () => loadTimeline(state.offset + 100));
for (const id of ["font", "size", "position", "padding-before", "padding-after", "scene-padding", "remove-bars", "aspect"]) {
  fields[id].addEventListener("change", changeSelection);
}
for (const control of document.querySelectorAll('input[name="format"]')) control.addEventListener("change", updateActions);
fields["export-profile"].addEventListener("change", () => {
  restoreProfile();
  updateActions();
  storeExportProfiles();
});
for (const control of [...Object.values(gifInputs), fields.limit]) {
  control.addEventListener("input", saveProfileChanges);
  control.addEventListener("change", saveProfileChanges);
}
$("reset-export-profile").addEventListener("click", () => {
  delete state.exportSettings[currentProfile()];
  restoreProfile();
  storeExportProfiles();
});
$("preview").addEventListener("click", () => renderClip(true));
$("export").addEventListener("click", () => renderClip(false));
$("cancel-render").addEventListener("click", cancelRender);
$("add-video").addEventListener("click", () => openImport());
$("close-dialog").addEventListener("click", () => $("import-dialog").close());
$("import-dialog").addEventListener("close", () => { state.browseRequest++; });
$("browse-up").addEventListener("click", () => browseFolder($("browse-up").dataset.path));
$("browse-go").addEventListener("click", () => browseFolder($("browse-folder").value));
$("index-folder").addEventListener("click", indexFolder);
$("browse-type").addEventListener("change", () => browseFolder(state.browseFolder));
$("browse-folder").addEventListener("keydown", (event) => {
  if (event.key !== "Enter") return;
  event.preventDefault();
  browseFolder(event.currentTarget.value);
});
$("show-changelog").addEventListener("click", () => $("changelog-dialog").showModal());
$("close-changelog").addEventListener("click", () => $("changelog-dialog").close());
$("import-dialog").addEventListener("cancel", (event) => { if (state.importing) event.preventDefault(); });
$("use-sample").addEventListener("click", () => { fields.path.value = state.sample; checkFile(); });
fields.path.addEventListener("input", resetFile);
fields.path.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !state.pendingFile && !state.relink) {
    event.preventDefault();
    checkFile();
  }
});
fields.track.addEventListener("change", showTrackNote);
$("probe").addEventListener("click", checkFile);
$("import-form").addEventListener("submit", indexVideo);

loadLibrary().then(() => {
  if (state.videos.length) openVideo(state.videos[0].id, null, false);
}).catch((error) => {
  $("library-message").hidden = false;
  $("library-message").textContent = error.message;
}).finally(refreshQueue);
