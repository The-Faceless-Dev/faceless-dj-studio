const $ = (selector) => document.querySelector(selector);
const stateEl = $("#state");
const trackList = $("#track-list");
const playlistList = $("#playlist-list");
const messageEl = $("#status-message");
const messageTextEl = $("#status-message-text");
const preview = $("#preview");
let tracks = [];
let playlistIds = [];
let repeatMode = "all";
let standbyTrackId = "";
let stationSettings = {};
let stationStatus = {};
let stationApiAvailable = false;
let currentView = "playlist";
let saveQueue = Promise.resolve();
let refreshBusy = false;
let inputsInitialized = false;
let messageTimer = 0;

const DEFAULT_SETTINGS = {
  playlistTrackIds: [], repeatMode: "all", standbyTrackId: null,
  spacerEnabled: false, spacerTrackId: null, spacerDurationSeconds: 8,
  spacerVariabilitySeconds: 0, liveStartFxTrackId: null, liveStartFxEnabled: true,
  liveStartFxSeconds: 1.3, liveEndFxTrackId: null, liveEndFxEnabled: true,
  liveEndFxSeconds: 1.7, voiceConversionEnabled: false,
  voiceConversionReferenceId: null, voiceConversionDevice: "auto", voiceReferences: [],
};

async function request(path, options = {}) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(body.detail || body.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return body;
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character]);
}

function setMessage(text, isError = false) {
  const shouldReveal = Boolean(text && isError
    && (messageEl.hidden || messageTextEl.textContent !== text));
  window.clearTimeout(messageTimer);
  messageTextEl.textContent = text;
  messageEl.hidden = !text;
  messageEl.classList.toggle("visible", Boolean(text));
  messageEl.classList.toggle("error", isError);
  messageEl.setAttribute("role", isError ? "alert" : "status");
  messageEl.setAttribute("aria-live", isError ? "assertive" : "polite");
  if (text && !isError) {
    messageTimer = window.setTimeout(() => setMessage(""), 5000);
  }
  if (shouldReveal) {
    window.requestAnimationFrame(() => messageEl.scrollIntoView({ behavior: "smooth", block: "nearest" }));
  }
}

$("#status-dismiss").addEventListener("click", () => setMessage(""));

function trackById(id) { return tracks.find((track) => track.id === id); }

function coverImage(track) {
  return track?.coverUrl ? `<img src="${escapeHtml(track.coverUrl)}" alt="" loading="lazy">` : "";
}

function formatTime(value) {
  if (value === null || value === undefined || !Number.isFinite(Number(value))) return "--:--";
  const seconds = Math.max(0, Math.floor(Number(value) || 0));
  const minutes = Math.floor(seconds / 60);
  const remainder = seconds % 60;
  if (minutes >= 60) return `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
  return `${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`;
}

function formatUptime(startedAt) {
  if (!startedAt) return "00:00:00";
  const seconds = Math.max(0, Math.floor((Date.now() - Date.parse(startedAt)) / 1000));
  return `${String(Math.floor(seconds / 3600)).padStart(2, "0")}:${String(Math.floor((seconds % 3600) / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
}

function sourceLabel(source) {
  return ({ playlist: "Playlist", live: "Live input", standby: "Standby audio", spacer: "Audio spacer", silence: "Silent fallback", paused: "Paused", switching: "Changing source", starting: "Starting" })[source] || "Idle";
}

function setSelectOptions(select, firstLabel, selectedId) {
  const value = selectedId || "";
  const options = [`<option value="">${escapeHtml(firstLabel)}</option>`].concat(tracks.map((track) =>
    `<option value="${escapeHtml(track.id)}">${escapeHtml(track.title)}</option>`));
  const next = options.join("");
  if (select.dataset.options !== next) {
    select.innerHTML = next;
    select.dataset.options = next;
  }
  if (document.activeElement !== select && select.value !== value) select.value = value;
}

function filteredTracks() {
  const query = $("#track-search").value.trim().toLocaleLowerCase();
  return query ? tracks.filter((track) => track.title.toLocaleLowerCase().includes(query)) : tracks;
}

function renderTracks() {
  const list = filteredTracks();
  $("#collection-count").textContent = currentView === "library"
    ? `${list.length} of ${tracks.length} tracks` : `${playlistIds.length} tracks`;
  $("#track-count")?.replaceChildren();
  if (!tracks.length) {
    trackList.innerHTML = '<div class="empty">Your library is empty. Add an audio file to get started.</div>';
    return;
  }
  trackList.innerHTML = list.length ? list.map((track) => `
    <div class="library-row">
      <span class="track-row__icon${track.coverUrl ? " has-cover" : ""}" aria-hidden="true">${coverImage(track) || "♫"}</span>
      <span class="track-row__text"><strong>${escapeHtml(track.title)}</strong><small>${formatTime(track.durationSeconds)} · ${(track.sizeBytes / 1024 / 1024).toFixed(1)} MB</small></span>
      <button type="button" class="small-action" data-add-track="${escapeHtml(track.id)}" title="${stationApiAvailable ? "Add to playlist" : "Playlist controls require the current Studio server"}" aria-label="Add ${escapeHtml(track.title)} to playlist" ${stationApiAvailable ? "" : "disabled"}>Add</button>
    </div>`).join("") : '<div class="empty">No tracks match your search.</div>';
}

function renderPlaylist() {
  const selectedId = stationStatus.track?.id;
  if (!playlistIds.length) {
    playlistList.innerHTML = '<li class="empty">Your playlist is empty. Switch to Library to add tracks.</li>';
  } else {
    playlistList.innerHTML = playlistIds.map((trackId, index) => {
      const track = trackById(trackId);
      const title = track?.title || "Missing audio file";
      const selected = trackId === selectedId && ["playlist", "paused"].includes(stationStatus.activeSource);
      return `<li class="playlist-item${selected ? " is-current" : ""}" data-index="${index}">
        <span class="playlist-index">${String(index + 1).padStart(2, "0")}</span>
        <span class="track-row__icon${track?.coverUrl ? " has-cover" : ""}" aria-hidden="true">${coverImage(track) || (selected ? "♫" : "♪")}</span>
        <span class="playlist-item__details"><strong class="playlist-item__name" title="${escapeHtml(title)}">${escapeHtml(title)}</strong><small>${formatTime(track?.durationSeconds)}</small></span>
        ${selected ? '<span class="playing-bars" aria-label="Now playing"><i></i><i></i><i></i></span>' : ""}
        <span class="playlist-item__actions">
          <button type="button" class="icon-action" data-move="up" data-index="${index}" ${index === 0 || !stationApiAvailable ? "disabled" : ""} title="Move up" aria-label="Move ${escapeHtml(title)} up">↑</button>
          <button type="button" class="icon-action" data-move="down" data-index="${index}" ${index === playlistIds.length - 1 || !stationApiAvailable ? "disabled" : ""} title="Move down" aria-label="Move ${escapeHtml(title)} down">↓</button>
          <button type="button" class="icon-action remove-action" data-remove="${index}" title="Remove from playlist" aria-label="Remove ${escapeHtml(title)} from playlist" ${stationApiAvailable ? "" : "disabled"}>×</button>
        </span>
      </li>`;
    }).join("");
  }
  $("#playlist-summary").textContent = `${playlistIds.length} ${playlistIds.length === 1 ? "track" : "tracks"}`;
  $("#collection-count").textContent = currentView === "playlist" ? `${playlistIds.length} tracks` : `${filteredTracks().length} of ${tracks.length} tracks`;
}

function renderUpcoming() {
  const index = stationStatus.queuePosition ? stationStatus.queuePosition - 1 : 0;
  const upcoming = playlistIds.slice(index + 1).concat(repeatMode === "all" ? playlistIds.slice(0, index + 1) : []);
  const renderItem = (id, small = false) => {
    const track = trackById(id);
    return track ? `<div class="up-next-item${small ? " small" : ""}"><span class="mini-cover${track.coverUrl ? " has-cover" : ""}" aria-hidden="true">${coverImage(track) || "♫"}</span><span class="up-next-copy"><strong>${escapeHtml(track.title)}</strong><small>${formatTime(track.durationSeconds)}</small></span></div>` : "";
  };
  $("#up-next").innerHTML = upcoming.length ? renderItem(upcoming[0]) : '<p class="quiet-empty">No upcoming track</p>';
  $("#following").innerHTML = upcoming.length > 1 ? upcoming.slice(1, 3).map((id) => renderItem(id, true)).join("") : '<p class="quiet-empty">Queue more tracks</p>';
}

function renderTimeline() {
  const position = stationStatus.queuePosition ? stationStatus.queuePosition - 1 : 0;
  const queue = playlistIds.slice(position).concat(repeatMode === "all" ? playlistIds.slice(0, position) : []);
  if (stationStatus.activeSource === "live") {
    queue.unshift("__live__");
  } else if (stationStatus.activeSource === "standby") {
    queue.unshift("__standby__");
  } else if (["playlist", "paused", "spacer"].includes(stationStatus.activeSource) && stationStatus.track?.id) {
    queue[0] = stationStatus.track.id;
  }
  const display = queue.slice(0, 5);
  if (!display.length) {
    $("#timeline-track").innerHTML = '<div class="timeline-empty">Your upcoming broadcast will appear here.</div>';
    return;
  }
  $("#timeline-track").innerHTML = display.map((id, index) => {
    if (id === "__live__") return '<div class="timeline-block live-block" style="--block-share:1"><span class="timeline-type">LIVE INPUT</span><strong>On air</strong><small>Return to the playlist to resume</small></div>';
    if (id === "__standby__") return '<div class="timeline-block standby-block" style="--block-share:1"><span class="timeline-type">STANDBY</span><strong>Fallback audio</strong><small>Playlist remains queued</small></div>';
    const track = trackById(id);
    if (!track) return "";
    const isCurrent = index === 0 && ["playlist", "paused"].includes(stationStatus.activeSource);
    const duration = Math.max(1, track.durationSeconds || 45);
    const share = Math.max(0.24, Math.min(1.8, duration / 90));
    const currentPosition = isCurrent ? Number(stationStatus.trackPositionSeconds) || 0 : 0;
    const progress = isCurrent && track.durationSeconds ? `${Math.min(100, currentPosition / track.durationSeconds * 100)}%` : "0%";
    return `${index > 0 && stationSettings.spacerEnabled ? `<div class="timeline-block spacer-block" style="--block-share:.28"><span>Spacer</span><small>~${Number(stationSettings.spacerDurationSeconds || 8).toFixed(1)}s</small></div>` : ""}
      <div class="timeline-block${isCurrent ? " current-block" : ""}" style="--block-share:${share}">
        <span class="timeline-type">${isCurrent ? "ON AIR" : "PLAYLIST"}</span><strong>${escapeHtml(track.title)}</strong><small>${formatTime(currentPosition)} / ${formatTime(track.durationSeconds)}</small>
        ${isCurrent ? `<span class="timeline-progress" style="--progress:${progress}"></span>` : ""}
      </div>`;
  }).join("");
}

function renderSettings() {
  stationSettings = { ...DEFAULT_SETTINGS, ...stationSettings };
  const stationControls = [
    "#repeat-mode", "#standby-track", "#spacer-enabled", "#spacer-track", "#spacer-duration", "#spacer-variability",
    "#live-start-fx", "#live-start-fx-duration", "#start-fx-toggle", "#live-end-fx", "#live-end-fx-duration", "#end-fx-toggle",
    "#sort-playlist", "#live-source-type", "#live-device", "#live-url", "#refresh-inputs", "#go-live", "#return-playlist",
    "#voice-conversion-enabled", "#voice-reference-upload", "#voice-conversion-reference", "#voice-reference-remove", "#voice-conversion-device",
  ];
  stationControls.forEach((selector) => { $(selector).disabled = !stationApiAvailable; });
  const selectValues = [
    ["#standby-track", "No standby audio", stationSettings.standbyTrackId],
    ["#spacer-track", "Silence spacer", stationSettings.spacerTrackId],
    ["#live-start-fx", "No start effect", stationSettings.liveStartFxTrackId],
    ["#live-end-fx", "No end effect", stationSettings.liveEndFxTrackId],
  ];
  for (const [selector, label, value] of selectValues) setSelectOptions($(selector), label, value);
  const fields = [
    ["#repeat-mode", stationSettings.repeatMode],
    ["#spacer-enabled", stationSettings.spacerEnabled],
    ["#spacer-duration", stationSettings.spacerDurationSeconds],
    ["#spacer-variability", stationSettings.spacerVariabilitySeconds],
    ["#live-start-fx-duration", stationSettings.liveStartFxSeconds],
    ["#live-end-fx-duration", stationSettings.liveEndFxSeconds],
    ["#start-fx-toggle", stationSettings.liveStartFxEnabled],
    ["#end-fx-toggle", stationSettings.liveEndFxEnabled],
  ];
  for (const [selector, value] of fields) {
    const field = $(selector);
    if (document.activeElement !== field && String(field.value ?? field.checked) !== String(value)) {
      if (field.type === "checkbox") field.checked = Boolean(value);
      else field.value = String(value);
    }
  }
  const references = stationSettings.voiceReferences || [];
  const referenceSelect = $("#voice-conversion-reference");
  const referenceValue = stationSettings.voiceConversionReferenceId || "";
  const referenceOptions = ['<option value="">No target voice reference</option>'].concat(references.map((reference) =>
    `<option value="${escapeHtml(reference.id)}">${escapeHtml(reference.name)}</option>`)).join("");
  if (referenceSelect.dataset.options !== referenceOptions) {
    referenceSelect.innerHTML = referenceOptions;
    referenceSelect.dataset.options = referenceOptions;
  }
  if (document.activeElement !== referenceSelect) referenceSelect.value = referenceValue;
  $("#voice-conversion-enabled").checked = Boolean(stationSettings.voiceConversionEnabled);
  const deviceSelect = $("#voice-conversion-device");
  if (document.activeElement !== deviceSelect) deviceSelect.value = stationSettings.voiceConversionDevice;
  const liveInputActive = stationStatus.activeSource === "live";
  ["#voice-conversion-enabled", "#voice-reference-upload", "#voice-conversion-reference", "#voice-reference-remove", "#voice-conversion-device"]
    .forEach((selector) => { $(selector).disabled = !stationApiAvailable || liveInputActive; });
  $("#voice-reference-remove").disabled ||= !referenceValue;
  const runtime = stationStatus.voiceConversion?.runtime || {};
  const status = $("#voice-conversion-status");
  let statusText = "Voice conversion is off.";
  let statusState = "off";
  if (stationSettings.voiceConversionEnabled) {
    if (runtime.lastError) {
      statusText = `Conversion bypassed: ${runtime.lastError}`;
      statusState = "error";
    } else if (!runtime.installed) {
      statusText = "MeanVC2 runtime is not installed on this computer.";
      statusState = "missing";
    } else if (runtime.active) {
      const timing = Number.isFinite(Number(runtime.lastRtf)) ? ` · RTF ${Number(runtime.lastRtf).toFixed(2)}` : "";
      const underruns = runtime.silenceFrames ? ` · ${Math.round(runtime.silenceFrames / 44.1)} ms buffered silence` : "";
      statusText = `MeanVC2 active on ${runtime.activeDevice || "device"}${timing}${underruns}.`;
      statusState = "ready";
    } else {
      statusText = "MeanVC2 loads when live input starts.";
      statusState = "ready";
    }
  }
  status.textContent = statusText;
  status.dataset.state = statusState;
  const spacerActive = stationSettings.spacerEnabled;
  $("#spacer-summary").textContent = spacerActive ? "On" : "Off";
  $("#spacer-note").textContent = spacerActive
    ? `A spacer plays between queued tracks for about ${Number(stationSettings.spacerDurationSeconds).toFixed(1)} seconds.`
    : "Spacers are inserted between playlist tracks. Choose silence or a library clip.";
  const effectCount = Number(Boolean(stationSettings.liveStartFxEnabled && stationSettings.liveStartFxTrackId))
    + Number(Boolean(stationSettings.liveEndFxEnabled && stationSettings.liveEndFxTrackId));
  $("#fx-summary").textContent = effectCount ? `${effectCount} ${effectCount === 1 ? "effect" : "effects"}` : "No effects";
  $("#start-fx-label").textContent = stationSettings.liveStartFxTrackId ? `(${escapeHtml(trackById(stationSettings.liveStartFxTrackId)?.title || "selected")})` : "(none selected)";
  $("#end-fx-label").textContent = stationSettings.liveEndFxTrackId ? `(${escapeHtml(trackById(stationSettings.liveEndFxTrackId)?.title || "selected")})` : "(none selected)";
}

function setView(view) {
  currentView = view;
  const library = view === "library";
  playlistList.hidden = library;
  trackList.hidden = !library;
  $("#collection-title").textContent = library ? "Audio Library" : "Playlist";
  $("#collection-helper").textContent = !stationApiAvailable
    ? "This server is out of date. Your audio remains in the library, but queue controls are unavailable; the active broadcast was left untouched."
    : library
      ? "Add your music and short clips here, then use them in playlists, spacers, and live effects."
      : "Use the arrows to arrange your broadcast set. Tracks repeat according to your setting.";
  renderTracks();
  renderPlaylist();
}

function renderStatus() {
  const active = stationStatus.state === "on_air";
  const source = stationStatus.activeSource || "idle";
  const paused = active && (Boolean(stationStatus.paused) || source === "paused");
  stateEl.classList.toggle("active", active);
  stateEl.classList.toggle("paused", paused);
  $(".now-playing").classList.toggle("is-active", active && !paused);
  $(".footer-state").classList.toggle("active", active && !paused);
  stateEl.querySelector("strong").textContent = active ? (paused ? "PAUSED" : "ON AIR") : "OFF AIR";
  stateEl.querySelector("small").textContent = active ? sourceLabel(paused ? "paused" : source) : "Broadcast stopped";
  renderDirectoryHealth();
  $("#footer-state").textContent = active ? (paused ? "Broadcast Paused" : "Broadcast Active") : "Broadcast Idle";
  $("#listener-count").textContent = String(stationStatus.listenerCount || 0);
  $("#uptime").textContent = formatUptime(stationStatus.startedAt);
  $("#stream-format").textContent = `${stationStatus.bitrate || "128k"} · MP3`;
  $("#footer-format").textContent = `MP3 stereo · ${stationStatus.bitrate || "128k"}`;
  $("#stream-summary").textContent = active ? "Live" : "Ready";
  $("#stream-url").textContent = stationStatus.streamUrl || "Stream address unavailable";
  $("#footer-url").textContent = stationStatus.streamUrl || "Stream address unavailable";
  $("#start").disabled = active || !stationApiAvailable;
  $("#stop").disabled = !active || !stationApiAvailable;
  $("#preview-button").disabled = !active;
  $("#preview-button").textContent = preview.paused ? "Listen to local output" : "Stop local preview";
  $("#return-playlist").disabled = !stationApiAvailable || !active || source !== "live";
  $("#go-live").disabled = !stationApiAvailable || source === "live";
  $("#go-live").querySelector("span:last-child").textContent = source === "live" ? "Live Input On Air" : "Go Live (Interject)";
  $("#pause-play").disabled = !stationApiAvailable || !active || source === "live" || source === "switching";
  $("#pause-play").textContent = stationStatus.paused ? "▶" : "Ⅱ";
  $("#pause-play").title = stationStatus.paused ? "Resume station audio" : "Pause station audio";
  $("#pause-play").setAttribute("aria-label", $("#pause-play").title);
  const canNavigate = stationApiAvailable && active && (source === "playlist" || source === "paused") && !stationStatus.liveInput;
  $("#previous-track").disabled = !canNavigate;
  $("#next-track").disabled = !canNavigate;
  const duration = Number(stationStatus.trackDurationSeconds) || 0;
  const position = Math.min(duration || Number.MAX_SAFE_INTEGER, Number(stationStatus.trackPositionSeconds) || 0);
  const slider = $("#seek-slider");
  slider.disabled = !canNavigate || duration <= 0;
  slider.max = String(Math.max(1, Math.floor(duration * 10)));
  if (document.activeElement !== slider) slider.value = String(Math.floor(position * 10));
  $("#elapsed-time").textContent = formatTime(position);
  $("#duration-time").textContent = formatTime(duration);
  $("#track-position").textContent = `${String(stationStatus.queuePosition || 0).padStart(2, "0")} / ${String(stationStatus.queueLength || 0).padStart(2, "0")}`;
  $("#next-clock").innerHTML = `Next in <strong>${duration ? formatTime(Math.max(0, duration - position)) : "--:--"}</strong>`;
  $("#now-label").textContent = source === "live" ? "LIVE INPUT" : source === "standby" ? "STANDBY AUDIO" : source === "spacer" ? "AUDIO SPACER" : paused ? "PAUSED" : "NOW PLAYING";
  $("#now-playing").textContent = stationStatus.nowPlaying || (active ? "Waiting for source" : "Broadcast is stopped");
  const currentTrack = trackById(stationStatus.track?.id);
  const coverArt = $(".cover-art");
  const coverTrackId = currentTrack?.id || "";
  if (coverArt.dataset.trackId !== coverTrackId) {
    coverArt.dataset.trackId = coverTrackId;
    coverArt.classList.toggle("has-cover", Boolean(currentTrack?.coverUrl));
    coverArt.innerHTML = currentTrack?.coverUrl
      ? coverImage(currentTrack)
      : '<span class="cover-lines"><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i><i></i></span><span class="cover-disc"></span>';
  }
  $("#now-meta").textContent = source === "live"
    ? `${stationStatus.liveInput?.label || "Live input"} · ${stationStatus.liveInput?.kind === "url" ? "Network stream" : "Capture device"}`
    : currentTrack ? `${currentTrack.fileName} · ${formatTime(currentTrack.durationSeconds)}`
      : active ? sourceLabel(source) : "Add music to your playlist to begin.";
  const level = Math.round((Number(stationStatus.inputLevel) || 0) * 100);
  $("#input-level-bar").style.width = `${level}%`;
  $(".level-meter").setAttribute("aria-valuenow", String(level));
  const levels = stationStatus.audioLevels || [];
  waveform.querySelectorAll("i").forEach((bar, index) => {
    const sample = Math.max(0, Number(levels[index]) || 0);
    bar.style.setProperty("--bar-height", `${Math.max(2, Math.round(sample * 140))}px`);
    bar.classList.toggle("is-loud", sample > 0.018);
  });
  $("#live-ready").classList.toggle("live-active", source === "live");
  $("#live-ready span").textContent = source === "live" ? "On air" : active ? "Ready" : "Standby";
  renderPlaylist();
  renderUpcoming();
  renderTimeline();
}

function renderDirectoryHealth() {
  const directory = stationStatus.directory || {};
  const state = directory.connectionState || (
    directory.configured ? (directory.lastError ? "retrying" : "legacy") : "not_configured"
  );
  const active = stationStatus.state === "on_air";
  const alert = $("#directory-alert");
  const alertText = $("#directory-alert-text");
  const status = $("#directory-status");
  const webrtcStatus = $("#webrtc-status");
  const lastSuccess = directory.lastSuccessAt
    ? new Date(directory.lastSuccessAt).toLocaleTimeString()
    : null;
  const lastAttempt = directory.lastAttemptAt
    ? new Date(directory.lastAttemptAt).toLocaleTimeString()
    : null;
  let message;
  let settingsMessage;
  if (state === "not_configured") {
    message = "Directory presence is not configured. This station will appear offline on the site.";
    settingsMessage = "Not connected. Add the station ID and publish token to enable directory heartbeats.";
  } else if (state === "credentials_missing") {
    message = directory.credentialWarning || "The saved publish token is unavailable. Re-enter it to restore site presence.";
    settingsMessage = message;
  } else if (state === "attention") {
    message = `${directory.lastError || "The directory rejected the publish token."} Update the token in Directory Settings.`;
    settingsMessage = `${directory.lastError || "Authentication failed."} Re-enter the station publish token.`;
  } else if (state === "retrying") {
    const retry = directory.retryInSeconds ? ` Retrying in ${directory.retryInSeconds}s.` : " Retrying automatically.";
    const attempted = lastAttempt ? ` Last attempt ${lastAttempt}.` : "";
    message = `${directory.lastError || "Directory heartbeat failed."}${attempted}${retry}`;
    settingsMessage = `${directory.lastError || "Heartbeat failed."}${attempted}${retry}`;
  } else if (state === "connecting") {
    message = "Connecting to the station directory; site presence is not confirmed yet.";
    settingsMessage = "Connecting; waiting for the first successful heartbeat.";
  } else if (state === "configured") {
    settingsMessage = directory.lastError
      ? `Configured · last heartbeat failed: ${directory.lastError}. Heartbeats resume when broadcasting.`
      : "Configured · directory heartbeats are sent while broadcasting.";
  } else if (state === "legacy") {
    message = "Directory is configured, but this running Studio backend does not report heartbeat acknowledgements. Check the site presence; update Studio safely for confirmed status.";
    settingsMessage = "Configured · this Studio process does not expose heartbeat success timestamps.";
  } else {
    settingsMessage = `Connected${lastSuccess ? ` · last heartbeat ${lastSuccess}` : " · heartbeat active while broadcasting"}.`;
    if (directory.credentialWarning || !directory.credentialStored) {
      message = directory.credentialWarning || "Heartbeat is active, but the publish token is not saved in the OS credential store.";
    }
  }
  if (directory.credentialWarning && state !== "credentials_missing") {
    if (state === "connected") {
      message = directory.credentialWarning;
      settingsMessage = `${settingsMessage} ${directory.credentialWarning}`;
    } else {
      message = `${message || "Directory is not connected."} ${directory.credentialWarning}`;
      settingsMessage = `${settingsMessage} ${directory.credentialWarning}`;
    }
  }
  const needsAttention = active && (state !== "connected" || Boolean(directory.credentialWarning) || !directory.credentialStored);
  alert.hidden = !needsAttention;
  alert.classList.toggle("is-pending", ["connecting", "legacy"].includes(state));
  alertText.textContent = message || "";
  status.textContent = settingsMessage || "Not connected";
  status.classList.toggle("is-error", ["not_configured", "credentials_missing", "attention", "retrying"].includes(state));
  status.classList.toggle("is-pending", ["configured", "connecting", "legacy"].includes(state));
  status.classList.toggle("is-connected", state === "connected");
  const webrtc = stationStatus.webrtc || {};
  const webrtcState = webrtc.state || "idle";
  const directListeners = Number(webrtc.listenerCount || 0);
  if (!active) {
    webrtcStatus.textContent = "Direct WebRTC audio starts while a broadcast is on air.";
  } else if (["ready", "listening"].includes(webrtcState)) {
    webrtcStatus.textContent = `Direct WebRTC ready · ${directListeners} listener${directListeners === 1 ? "" : "s"} connected.`;
  } else if (webrtcState === "unavailable") {
    webrtcStatus.textContent = webrtc.lastError || "Install the faceless-dj-studio optional dependency to enable direct listening.";
  } else if (webrtcState === "retrying") {
    webrtcStatus.textContent = webrtc.lastError || "Retrying directory signaling for direct listener connections.";
  } else {
    webrtcStatus.textContent = "Preparing the direct WebRTC listener service.";
  }
  webrtcStatus.classList.toggle("is-error", active && ["unavailable", "retrying"].includes(webrtcState));
  webrtcStatus.classList.toggle("is-connected", active && ["ready", "listening"].includes(webrtcState));
  const directoryUrl = $("#directory-url");
  const stationId = $("#station-id");
  if (directory.apiBaseUrl && !directoryUrl.dataset.directoryPrefilled) {
    directoryUrl.value = directory.apiBaseUrl;
    directoryUrl.dataset.directoryPrefilled = "true";
  }
  if (directory.stationId && !stationId.dataset.directoryPrefilled) {
    stationId.value = directory.stationId;
    stationId.dataset.directoryPrefilled = "true";
  }
}

async function saveSettings(message) {
  if (!stationApiAvailable) {
    setMessage("This Studio server is out of date and cannot save playlist settings. The current broadcast was left untouched.", true);
    return;
  }
  const snapshot = {
    playlist_track_ids: [...playlistIds],
    repeat_mode: $("#repeat-mode").value,
    standby_track_id: $("#standby-track").value || null,
    spacer_enabled: $("#spacer-enabled").checked,
    spacer_track_id: $("#spacer-track").value || null,
    spacer_duration_seconds: Number($("#spacer-duration").value) || 8,
    spacer_variability_seconds: Number($("#spacer-variability").value) || 0,
    live_start_fx_track_id: $("#live-start-fx").value || null,
    live_start_fx_enabled: $("#start-fx-toggle").checked,
    live_start_fx_seconds: Number($("#live-start-fx-duration").value) || 1.3,
    live_end_fx_track_id: $("#live-end-fx").value || null,
    live_end_fx_enabled: $("#end-fx-toggle").checked,
    live_end_fx_seconds: Number($("#live-end-fx-duration").value) || 1.7,
  };
  saveQueue = saveQueue.then(async () => {
    stationSettings = await request("/api/station/settings", {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(snapshot),
    });
    renderSettings();
    renderTimeline();
    if (message) setMessage(message);
  }).catch((error) => setMessage(error.message, true));
  await saveQueue;
}

async function refresh() {
  if (refreshBusy) return;
  refreshBusy = true;
  try {
    const [statusResult, trackResult] = await Promise.allSettled([
      request("/api/status"), request("/api/tracks"),
    ]);
    let settingsResult;
    if (statusResult.status === "fulfilled"
      && Object.hasOwn(statusResult.value, "activeSource")
      && Object.hasOwn(statusResult.value, "queueLength")) {
      try {
        settingsResult = { status: "fulfilled", value: await request("/api/station/settings") };
      } catch (reason) {
        settingsResult = { status: "rejected", reason };
      }
    } else {
      const reason = statusResult.status === "rejected"
        ? statusResult.reason
        : Object.assign(new Error("This Studio server is out of date and does not expose playlist controls."), { status: 404 });
      settingsResult = { status: "rejected", reason };
    }
    let refreshError = "";
    if (statusResult.status === "fulfilled") {
      const status = statusResult.value;
      stationStatus = {
        ...status,
        activeSource: status.activeSource || (status.state === "on_air" ? "legacy" : "idle"),
        nowPlaying: status.nowPlaying || status.track?.title || null,
      };
    } else {
      stationStatus = {};
      refreshError = `Could not read station status: ${statusResult.reason.message}`;
    }
    if (trackResult.status === "fulfilled") {
      tracks = trackResult.value.tracks;
    } else {
      refreshError = refreshError || `Could not load your audio library: ${trackResult.reason.message}`;
    }
    if (settingsResult.status === "fulfilled") {
      stationApiAvailable = true;
      const settings = settingsResult.value;
      playlistIds = settings.playlistTrackIds;
      repeatMode = settings.repeatMode;
      standbyTrackId = settings.standbyTrackId || "";
      stationSettings = settings;
    } else {
      stationApiAvailable = false;
      playlistIds = [];
      repeatMode = DEFAULT_SETTINGS.repeatMode;
      standbyTrackId = "";
      stationSettings = { ...DEFAULT_SETTINGS };
      const reason = settingsResult.reason;
      refreshError = reason.status === 404
        ? "This Studio server is out of date and is missing playlist controls. Your audio library remains available, but queue/start controls are disabled. The current broadcast was left untouched."
        : `Could not load station settings: ${reason.message}`;
    }
    renderSettings();
    renderStatus();
    renderTracks();
    if (refreshError) setMessage(refreshError, true);
    else if (stationStatus.lastError) setMessage(stationStatus.lastError, true);
    if (stationApiAvailable && !inputsInitialized) {
      inputsInitialized = true;
      void refreshInputs();
    }
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    refreshBusy = false;
  }
}

async function refreshInputs() {
  const select = $("#live-device");
  const message = $("#input-message");
  select.innerHTML = '<option value="">Loading inputs…</option>';
  $("#refresh-inputs").disabled = true;
  try {
    const result = await request("/api/live/inputs");
    select.innerHTML = result.inputs.length
      ? result.inputs.map((input) => `<option value="${escapeHtml(input.id)}">${escapeHtml(input.label)}</option>`).join("")
      : '<option value="">No capture devices found</option>';
    message.textContent = result.message || "Live input temporarily takes priority. Your playlist resumes when you return.";
    message.classList.toggle("warning", !result.inputs.length);
  } catch (error) {
    select.innerHTML = '<option value="">Could not load capture devices</option>';
    message.textContent = error.message;
    message.classList.add("warning");
  } finally {
    $("#refresh-inputs").disabled = false;
  }
}

async function copyStreamUrl() {
  try {
    await navigator.clipboard.writeText($("#stream-url").textContent);
    setMessage("Direct stream URL copied.");
  } catch {
    setMessage("Select and copy the stream URL manually.", true);
  }
}

function updateSeekLabels() {
  $("#elapsed-time").textContent = formatTime(Number($("#seek-slider").value) / 10);
}

document.querySelectorAll("[data-nav]").forEach((nav) => nav.addEventListener("click", () => {
  document.querySelectorAll(".nav-item").forEach((item) => item.classList.toggle("active", item === nav));
  const settingsView = nav.dataset.nav === "settings";
  $("#station-settings").hidden = !settingsView;
  if (settingsView) window.setTimeout(() => $("#station-settings").scrollIntoView({ behavior: "smooth", block: "start" }), 0);
  if (nav.dataset.view) setView(nav.dataset.view);
}));

trackList.addEventListener("click", async (event) => {
  const button = event.target.closest("[data-add-track]");
  if (!button) return;
  playlistIds.push(button.dataset.addTrack);
  renderPlaylist();
  await saveSettings("Track added to playlist.");
});

playlistList.addEventListener("click", async (event) => {
  const move = event.target.closest("[data-move]");
  const remove = event.target.closest("[data-remove]");
  if (move) {
    const index = Number(move.dataset.index);
    const next = move.dataset.move === "up" ? index - 1 : index + 1;
    [playlistIds[index], playlistIds[next]] = [playlistIds[next], playlistIds[index]];
    renderPlaylist();
    await saveSettings("Playlist order saved.");
  } else if (remove) {
    playlistIds.splice(Number(remove.dataset.remove), 1);
    renderPlaylist();
    await saveSettings("Track removed from playlist.");
  }
});

$("#track-search").addEventListener("input", renderTracks);
$("#sort-playlist").addEventListener("click", async () => {
  playlistIds.sort((left, right) => (trackById(left)?.title || "").localeCompare(trackById(right)?.title || ""));
  renderPlaylist();
  await saveSettings("Playlist sorted alphabetically.");
});

$("#track-file").addEventListener("change", async (event) => {
  const input = event.currentTarget;
  const file = input.files?.[0];
  if (!file) return;
  setMessage(`Uploading ${file.name}…`);
  const body = new FormData();
  body.set("file", file);
  try {
    const result = await request("/api/tracks", { method: "POST", body });
    tracks.push(result.track);
    renderSettings();
    renderTracks();
    setView("library");
    setMessage(`${result.track.title} is ready in your library.`);
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    input.value = "";
  }
});

const settingControls = [
  "#repeat-mode", "#standby-track", "#spacer-enabled", "#spacer-track", "#spacer-duration", "#spacer-variability",
  "#live-start-fx", "#live-start-fx-duration", "#start-fx-toggle", "#live-end-fx", "#live-end-fx-duration", "#end-fx-toggle",
];
settingControls.forEach((selector) => $(selector).addEventListener("change", () => void saveSettings("Station settings saved.")));
document.querySelectorAll(".setting-grid input, .duration-field input").forEach((field) => field.addEventListener("blur", () => void saveSettings("Station settings saved.")));

$("#live-source-type").addEventListener("change", (event) => {
  const isDevice = event.currentTarget.value === "device";
  $("#device-field").hidden = !isDevice;
  $("#url-field").hidden = isDevice;
});
$("#refresh-inputs").addEventListener("click", () => void refreshInputs());

async function saveVoiceConversionSettings() {
  try {
    const result = await request("/api/voice-conversion", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#voice-conversion-enabled").checked,
        reference_id: $("#voice-conversion-reference").value || null,
        device: $("#voice-conversion-device").value,
      }),
    });
    stationSettings.voiceConversionEnabled = result.enabled;
    stationSettings.voiceConversionReferenceId = result.referenceId;
    stationSettings.voiceConversionDevice = result.device;
    await refresh();
  } catch (error) {
    setMessage(error.message, true);
    await refresh();
  }
}

$("#voice-conversion-enabled").addEventListener("change", () => void saveVoiceConversionSettings());
$("#voice-conversion-reference").addEventListener("change", () => void saveVoiceConversionSettings());
$("#voice-conversion-device").addEventListener("change", () => void saveVoiceConversionSettings());
$("#voice-reference-upload").addEventListener("click", () => $("#voice-reference-file").click());
$("#voice-reference-file").addEventListener("change", async (event) => {
  const file = event.currentTarget.files?.[0];
  if (!file) return;
  const body = new FormData();
  body.append("file", file);
  try {
    const uploaded = await request("/api/voice-conversion/references", { method: "POST", body });
    await request("/api/voice-conversion", {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        enabled: $("#voice-conversion-enabled").checked,
        reference_id: uploaded.reference.id,
        device: $("#voice-conversion-device").value,
      }),
    });
    setMessage(`Target voice added: ${uploaded.reference.name}`);
    await refresh();
  } catch (error) { setMessage(error.message, true); }
  finally { event.currentTarget.value = ""; }
});
$("#voice-reference-remove").addEventListener("click", async () => {
  const referenceId = $("#voice-conversion-reference").value;
  if (!referenceId) return;
  try {
    await request(`/api/voice-conversion/references/${encodeURIComponent(referenceId)}`, { method: "DELETE" });
    setMessage("Target voice removed.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
});

$("#start").addEventListener("click", async () => {
  if (!stationApiAvailable) {
    setMessage("This Studio server is out of date and cannot start or manage the playlist. The current broadcast was left untouched.", true);
    return;
  }
  if (!playlistIds.length && !standbyTrackId) {
    setMessage("Nothing is queued yet. Open Library and click Add for each track you want to broadcast, then start the station.", true);
    return;
  }
  const startButton = $("#start");
  startButton.disabled = true;
  startButton.textContent = "Starting…";
  try {
    await saveQueue;
    await request("/api/broadcast/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
    setMessage("Station is on air. Playlist, spacers, and standby are active.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
  finally {
    startButton.textContent = "Start Station";
    if (stationApiAvailable && stationStatus.state !== "on_air") startButton.disabled = false;
  }
});

$("#go-live").addEventListener("click", async () => {
  const sourceType = $("#live-source-type").value;
  const payload = sourceType === "device"
    ? { source_type: "device", input_id: $("#live-device").value }
    : { source_type: "url", url: $("#live-url").value.trim() };
  $("#go-live").disabled = true;
  setMessage("Starting live input…");
  try {
    await saveQueue;
    await request("/api/broadcast/live/start", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload) });
    setMessage("Live input is on air. The playlist is paused.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
  finally { $("#go-live").disabled = stationStatus.activeSource === "live"; }
});

$("#return-playlist").addEventListener("click", async () => {
  try {
    await request("/api/broadcast/live/stop", { method: "POST" });
    setMessage("Live input ended. Returning to the paused playlist or standby audio.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
});

$("#pause-play").addEventListener("click", async () => {
  try { await request("/api/broadcast/pause", { method: "POST" }); await refresh(); }
  catch (error) { setMessage(error.message, true); }
});

async function navigateTrack(direction) {
  try { await request("/api/broadcast/skip", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ direction }) }); await refresh(); }
  catch (error) { setMessage(error.message, true); }
}
$("#previous-track").addEventListener("click", () => void navigateTrack(-1));
$("#next-track").addEventListener("click", () => void navigateTrack(1));

$("#seek-slider").addEventListener("input", updateSeekLabels);
$("#seek-slider").addEventListener("change", async (event) => {
  try {
    await request("/api/broadcast/seek", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ position_seconds: Number(event.currentTarget.value) / 10 }) });
    await refresh();
  } catch (error) { setMessage(error.message, true); }
});

$("#stop").addEventListener("click", async () => {
  try {
    await request("/api/broadcast/stop", { method: "POST" });
    preview.pause();
    preview.removeAttribute("src");
    setMessage("Broadcast stopped.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
});

$("#preview-button").addEventListener("click", async () => {
  if (!preview.paused) { preview.pause(); return; }
  if (!preview.src) preview.src = `/stream/live.mp3?listen=${Date.now()}`;
  try { await preview.play(); }
  catch { setMessage("Browser blocked playback. Use the audio control to start listening.", true); }
});

$("#copy-url").addEventListener("click", () => void copyStreamUrl());
$("#footer-copy").addEventListener("click", () => void copyStreamUrl());

$("#directory-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await request("/api/directory", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ api_base_url: $("#directory-url").value, station_id: $("#station-id").value, publish_token: $("#publish-token").value }),
    });
    $("#publish-token").value = "";
    setMessage("Directory configured. Presence will update while broadcasting.");
    await refresh();
  } catch (error) { setMessage(error.message, true); }
});

$("#directory-alert-settings").addEventListener("click", () => {
  document.querySelector('[data-nav="settings"]').click();
});

document.addEventListener("keydown", (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    setView("library");
    $("#track-search").focus();
  }
});

const waveform = $("#waveform");
waveform.innerHTML = Array.from({ length: 80 }, () => '<i style="--bar-height:2px"></i>').join("");

void refresh();
window.setInterval(() => {
  void refresh();
  $("#uptime").textContent = formatUptime(stationStatus.startedAt);
}, 2000);
