"use strict";
const $ = (selector) => document.querySelector(selector);
const state = {
  token: "",
  config: null,
  id: null,
  detail: null,
  words: [],
  page: 0,
  candidatePage: 0,
  busy: false,
  tab: "clips",
  selected: new Set(),
  noticeTimer: null,
  captionDraft: null,
  captionKey: "",
  captionSerial: 0,
  captionPreset: "default",
  previewFile: null,
  pendingPreview: null,
};
const escapeHTML = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const basename = (source) =>
  source.split(/[\\/]/).filter(Boolean).pop() || source;
const projectName = (source) =>
  /^https?:/.test(source)
    ? source.replace(/^https?:\/\//, "").slice(0, 65)
    : basename(source);
// ----------------------------------------------------- dialogs (Phase 3)
// One accessible modal for confirmations and simple questions; replaces the
// browser's alert/confirm/prompt. Resolves to true / the typed text, or null.
function askDialog({ title, body = "", html = "", confirmText = "OK", danger = false,
  input = null, validate = null }) {
  const dialog = $("#app-dialog");
  $("#app-dialog-title").textContent = title;
  const content = $("#app-dialog-body");
  if (html) content.innerHTML = html;
  else content.textContent = body;
  const field = $("#app-dialog-field");
  const box = $("#app-dialog-input");
  field.hidden = !input;
  if (input) {
    $("#app-dialog-label").textContent = input.label;
    box.type = input.type || "text";
    box.value = input.value ?? "";
    box.placeholder = input.placeholder || "";
  }
  const error = $("#app-dialog-error");
  error.hidden = true;
  const ok = $("#app-dialog-ok");
  ok.textContent = confirmText;
  ok.classList.toggle("danger", danger);
  // Each call is one "turn" of the shared dialog. The browser delivers the
  // "close" event asynchronously, so when a dialog is closed and the next one
  // is opened at once, the old close event can arrive while the new dialog is
  // open. Every turn therefore records its own answer when it is submitted and
  // only reacts to events of its own turn: the old turn resolves with its own
  // answer, the new one keeps waiting for the user.
  const turn = String((Number(dialog.dataset.turn) || 0) + 1);
  dialog.dataset.turn = turn;
  return new Promise((resolve) => {
    let answer = null;
    const submit = (event) => {
      if (dialog.dataset.turn !== turn) return;
      if (event.submitter?.value !== "ok") {
        answer = null;
        return;
      }
      const value = input ? box.value.trim() : true;
      const problem = validate ? validate(value) : "";
      if (problem) {
        event.preventDefault();
        error.textContent = problem;
        error.hidden = false;
        return;
      }
      answer = value;
    };
    const onClose = () => {
      if (dialog.dataset.turn === turn && dialog.open) return;   // an older turn's event
      dialog.removeEventListener("close", onClose);
      dialog.querySelector("form").removeEventListener("submit", submit);
      resolve(answer);
    };
    dialog.querySelector("form").addEventListener("submit", submit);
    dialog.addEventListener("close", onClose);
    dialog.returnValue = "";
    dialog.showModal();
    (input ? box : ok).focus();
  });
}

function notice(message, error = false) {
  clearTimeout(state.noticeTimer);
  const box = $("#notice");
  box.hidden = false;
  box.textContent = message;
  box.classList.toggle("error", error);
  state.noticeTimer = setTimeout(
    () => {
      box.hidden = true;
    },
    error ? 15000 : 6000,
  );
}
// Every request has a time limit and a readable error. A request the
// browser could not deliver (Studio stopped, network) or that took too long
// never fails silently.
const API_TIMEOUT_MS = 30000;
class ApiError extends Error {
  constructor(message, { status = 0, requestId = null, kind = "http" } = {}) {
    super(message);
    this.status = status;
    this.requestId = requestId;
    this.kind = kind;
  }
}
async function api(path, data, { timeout = state.apiTimeout || API_TIMEOUT_MS } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  let response;
  try {
    response = await fetch(
      path,
      data === undefined
        ? { signal: controller.signal }
        : {
            method: "POST",
            headers: {
              "Content-Type": "application/json",
              "X-Chopify-Token": state.token,
            },
            body: JSON.stringify(data),
            signal: controller.signal,
          },
    );
  } catch (error) {
    if (error.name === "AbortError")
      throw new ApiError(
        `Studio did not answer within ${Math.round(timeout / 1000)} seconds. ` +
          "It may be busy or stopped; check the Studio terminal, then try again.",
        { kind: "timeout" },
      );
    throw new ApiError(
      "Cannot reach Chopify Studio. Check that it is still running " +
        "(python dashboard.py), then reload this page.",
      { kind: "network" },
    );
  } finally {
    clearTimeout(timer);
  }
  const requestId = response.headers.get("X-Request-ID");
  let result = null;
  try {
    result = await response.json();
  } catch (error) {
    result = null;
  }
  if (!response.ok || result === null) {
    const reason =
      (result && result.error) ||
      `Studio answered with HTTP ${response.status} and no details.`;
    const ref = requestId && response.status >= 500 ? ` (request ${requestId})` : "";
    const failure = new ApiError(reason + ref, { status: response.status, requestId });
    failure.body = result;
    throw failure;
  }
  return result;
}
function safe(handler) {
  return async (event) => {
    try {
      await handler(event);
    } catch (error) {
      notice(error.message, true);
    }
  };
}
function newProjectOptions() {
  return {
    aspect: $("#new-aspect").value,
    style: $("#new-style").value,
    profile: $("#new-profile").value,
    device: $("#new-device").value,
    subtitles: $("#new-subtitles").value,
    whisper_model: $("#new-model").value || null,
  };
}

// What the create form will do, before anything runs: profile, model,
// captions and the device that will really be used.
function showProcessingMode() {
  const out = $("#processing-mode");
  if (!out || !state.config) return;
  const profiles = state.config.profiles || {};
  const profile = profiles[$("#new-profile").value] || {};
  const model = $("#new-model").value || profile.model || "medium";
  const gpu = state.config.gpu || {};
  const device = $("#new-device").value;
  let where;
  let warn = false;
  if (device === "cpu") where = "CPU (chosen)";
  else if (gpu.usable) where = "GPU";
  else if (device === "cuda") {
    where = `GPU requested, but ${gpu.reason}: the job will stop with an error`;
    warn = true;
  } else {
    where = `CPU, because ${gpu.reason} (several times slower)`;
    warn = true;
  }
  const captionsOn = $("#new-subtitles").value === "auto" && profile.captions !== "off";
  const how = captionsOn
    ? `${profile.speed}. If the captions are missing or fail the checks, Whisper ${model} transcribes the whole video.`
    : `Whisper ${model} transcribes the whole video.`;
  out.textContent = `${profile.label || "Profile"} on ${where}: ${how}`;
  out.classList.toggle("warn", warn);
}
for (const id of ["#new-profile", "#new-device", "#new-subtitles", "#new-model"])
  $(id)?.addEventListener("change", showProcessingMode);

function showCompliance() {
  const note = $("#compliance-note");
  const info = state.config?.compliance;
  if (!note || !info) return;
  note.hidden = !info.message;
  note.textContent = info.message || "";
}

async function config() {
  state.config = await api("/api/config");
  state.token = state.config.token;
  showCompliance();
  showProcessingMode();
  updatePresets();
  updateBrands();
  renderCaptionGallery();
}
function presetNames() {
  return Object.keys(state.config.caption_presets || {});
}
function updatePresets() {
  const markup = presetNames()
    .map((name) => `<option>${escapeHTML(name)}</option>`)
    .join("");
  for (const select of [
    $("#new-style"),
    $("#caption-preset"),
    $("#settings-form").elements.style,
  ]) {
    if (!select) continue;
    const current = select.value;
    select.innerHTML = markup;
    if (presetNames().includes(current)) select.value = current;
  }
}
function aspectCaptionBase(aspect) {
  return (
    state.config.caption_aspects[aspect] ||
    state.config.caption_aspects["16:9"] || { font_size: 72, margin: 95 }
  );
}
function brandCaption(name) {
  return (state.config.caption_brands || {})[name] || {};
}
function savedCaptionStyle() {
  const options = state.detail.project.options;
  const brand = options.brand
    ? basename(options.brand).replace(/\.json$/, "")
    : "";
  const base = aspectCaptionBase(options.aspect);
  const merged = {
    ...state.config.caption_defaults,
    ...(state.config.caption_presets[options.style] || {}),
    ...brandCaption(brand),
    ...(options.caption || {}),
  };
  if (merged.font_size == null) merged.font_size = base.font_size;
  if (merged.margin == null) merged.margin = base.margin;
  return merged;
}
function captionFromForm() {
  const form = $("#caption-form");
  const value = (name) => form.elements[name].value;
  return {
    font: value("font").trim() || "Arial Black",
    font_size: Number(value("font_size")),
    color: value("color"),
    highlight: value("highlight"),
    emphasis_color: value("emphasis_color"),
    outline_color: value("outline_color"),
    uppercase: form.elements.uppercase.checked,
    words_per_cue: Number(value("words_per_cue")),
    position: value("position"),
    margin: Number(value("margin")),
    outline: Number(value("outline")),
    shadow: Number(value("shadow")),
    background: value("background"),
    background_color: value("background_color"),
    background_opacity: Number(value("background_opacity")),
    animation: value("animation"),
    highlight_mode: value("highlight_mode"),
    emoji: form.elements.emoji.checked,
    emphasis: form.elements.emphasis.checked,
  };
}
function fillCaptionForm(style, preset) {
  const form = $("#caption-form");
  for (const [key, value] of Object.entries(style)) {
    const input = form.elements.namedItem(key);
    if (!input) continue;
    if (input.type === "checkbox") input.checked = !!value;
    else input.value = value ?? "";
  }
  $("#caption-preset").value = preset;
  state.captionDraft = captionFromForm();
  state.captionSerial++;
  state.captionKey = "";
  updateCaptionSummary();
  updateCaptionOverlay();
}
function syncCaption() {
  if (!state.detail) return;
  state.captionDraft = captionFromForm();
  state.captionSerial++;
  state.captionKey = "";
  updateCaptionSummary();
  updateCaptionOverlay();
}
function updateCaptionSummary() {
  const style = state.captionDraft;
  if (!style) return;
  $("#caption-summary").textContent =
    `${style.words_per_cue} words · ${style.position} · ` +
    `${style.animation === "none" ? "no motion" : style.animation}`;
}
function renderCaptionGallery() {
  const wrap = $("#caption-presets");
  if (!wrap) return;
  wrap.innerHTML = presetNames()
    .map(
      (name) =>
        `<button type="button" class="caption-preset" data-caption-preset="${escapeHTML(name)}" aria-pressed="false">${escapeHTML(name)}</button>`,
    )
    .join("");
  for (const button of wrap.querySelectorAll("[data-caption-preset]")) {
    const preset = state.config.caption_presets[button.dataset.captionPreset];
    button.style.setProperty("--preset-font", preset.font);
    button.style.setProperty("--preset-color", preset.color);
    button.style.setProperty("--preset-highlight", preset.highlight);
  }
  markCaptionPreset(state.captionPreset);
}
function markCaptionPreset(name) {
  state.captionPreset = name;
  for (const button of document.querySelectorAll("[data-caption-preset]"))
    button.setAttribute(
      "aria-pressed",
      String(button.dataset.captionPreset === name),
    );
}
function applyCaptionPreset(name) {
  if (!state.detail || !state.config.caption_presets[name]) return;
  const base = aspectCaptionBase(state.detail.project.options.aspect);
  const style = { ...state.config.caption_defaults, ...state.config.caption_presets[name] };
  if (style.font_size == null) style.font_size = base.font_size;
  if (style.margin == null) style.margin = base.margin;
  fillCaptionForm(style, name);
  $("#settings-form").elements.style.value = name;
  markCaptionPreset(name);
}
function hexToRgba(hex, opacity) {
  const match = /^#([0-9a-f]{6})$/i.exec(String(hex));
  if (!match) return "rgba(0, 0, 0, 0.7)";
  const value = parseInt(match[1], 16);
  const alpha = Math.max(0, Math.min(100, Number(opacity) || 0)) / 100;
  return `rgba(${(value >> 16) & 255}, ${(value >> 8) & 255}, ${value & 255}, ${alpha})`;
}
function isEmphasizedWord(text) {
  const plain = String(text)
    .trim()
    .replace(/^[^\w$€£¥]+|[^\w%$€£¥]+$/g, "");
  if (!plain) return false;
  if (/[\d$€£¥]/.test(plain)) return true;
  if (plain.length > 2 && plain === plain.toUpperCase() && /[A-Z]/.test(plain))
    return true;
  return state.config.caption_power_words.includes(
    plain.toLowerCase().replace(/[.,!?;:'"]+$/, ""),
  );
}
function emojiForWord(text) {
  const token = String(text)
    .toLowerCase()
    .replace(/[^a-z0-9']/g, "");
  if (!token) return "";
  for (const rule of state.config.caption_emoji_rules || [])
    if (rule.words.some((stem) => token.startsWith(stem))) return rule.emoji;
  return "";
}
function updateCaptionOverlay(force = false) {
  const overlay = $("#caption-overlay"),
    player = $("#source-player"),
    style = state.captionDraft;
  if (
    !state.detail ||
    !state.detail.transcript ||
    state.detail.playable_source === false ||
    state.previewFile ||
    state.tab !== "captions" ||
    !style
  ) {
    overlay.hidden = true;
    return;
  }
  const words = state.words.filter((item) => !item.hidden);
  const per = Math.max(1, Math.min(8, Number(style.words_per_cue) || 3));
  const current = player.currentTime || 0;
  let cue = null,
    cueIndex = -1;
  for (let i = 0; i < words.length; i += per) {
    const group = words.slice(i, i + per);
    if (
      group.length &&
      current >= group[0].start &&
      current <= group[group.length - 1].end
    ) {
      cue = group;
      cueIndex = i;
      break;
    }
  }
  if (!cue) {
    overlay.hidden = true;
    return;
  }
  let active = 0;
  for (let i = 0; i < cue.length; i++) if (current >= cue[i].start) active = i;
  const marked = [];
  for (let i = 0; i < cue.length; i++)
    if (cue[i].emphasis === true) marked.push(i);
  if (style.emphasis)
    for (let i = 0; i < cue.length; i++)
      if (!marked.includes(i) && isEmphasizedWord(cue[i].word)) marked.push(i);
  const emphasised = new Set(marked.slice(0, 2));
  let emojiIndex = -1,
    emoji = "";
  if (style.emoji) {
    for (let i = 0; i < cue.length; i++) {
      emoji = emojiForWord(cue[i].word);
      if (emoji) {
        emojiIndex = i;
        break;
      }
    }
  }
  const key = `${cueIndex}:${active}:${state.captionSerial}`;
  if (state.captionKey !== key || force) {
    const parts = [];
    cue.forEach((item, i) => {
      if (style.animation === "typewriter" && i > active) return;
      let token = escapeHTML(
        style.uppercase ? item.word.toUpperCase() : item.word,
      );
      if (i === emojiIndex) token += ` <span class="caption-emoji">${emoji}</span>`;
      let className = "caption-word";
      if (style.highlight_mode !== "none" && i === active)
        className += " is-active";
      else if (style.highlight_mode === "karaoke" && i < active)
        className += " is-karaoke";
      else if (style.highlight_mode !== "none" && emphasised.has(i))
        className += " is-emphasis";
      if (
        i === active &&
        style.animation !== "none" &&
        style.animation !== "typewriter"
      )
        className += ` is-${style.animation}`;
      parts.push(`<span class="${className}">${token}</span>`);
    });
    $("#caption-cue").innerHTML = parts.join(" ");
    state.captionKey = key;
  }
  const wrap = $(".player-wrap");
  const scale = Math.max(0.04, (wrap.clientHeight || 1) / 1080);
  const set = (name, value) => overlay.style.setProperty(name, value);
  overlay.className =
    `caption-overlay caption-${style.position}` +
    (style.background === "box" ? " caption-boxed" : "");
  set("--caption-font", `${style.font}, "Segoe UI Emoji", sans-serif`);
  set("--caption-font-size", `${Math.max(8, style.font_size * scale)}px`);
  set("--caption-margin", `${Math.max(0, style.margin * scale)}px`);
  set("--caption-outline", `${Math.max(0, style.outline * scale)}px`);
  set("--caption-shadow", `${Math.max(0, style.shadow * scale)}px`);
  set("--caption-color", style.color);
  set("--caption-highlight", style.highlight);
  set("--caption-emphasis", style.emphasis_color);
  set("--caption-outline-color", style.outline_color);
  set(
    "--caption-box-bg",
    hexToRgba(style.background_color, style.background_opacity),
  );
  set("--caption-box-pad", `${Math.max(2, style.outline * scale + 2)}px`);
  overlay.hidden = false;
}
function updateBrands(selected = "") {
  $("#brand-select").innerHTML =
    '<option value="">Use caption style</option>' +
    state.config.brands
      .map(
        (name) =>
          `<option value="${escapeHTML(name)}">${escapeHTML(name)}</option>`,
      )
      .join("");
  $("#brand-select").value = selected;
}
async function refreshProjects() {
  const result = await api("/api/projects");
  state.projectsById = Object.fromEntries(result.projects.map((p) => [p.id, p]));
  $("#project-count").textContent = result.projects.length;
  renderSourceSlots(result.scheduler);
  const markup = result.projects.length
    ? result.projects
        .map(
          (p) =>
            `<div class="project-row"><button class="project-item ${p.id === state.id ? "active" : ""}" data-id="${p.id}" title="${escapeHTML(p.source || "")}"><strong>${escapeHTML(p.display_title || projectName(p.source))}</strong><small>${escapeHTML(p.status_label || `${p.status} · ${p.stage}`)}</small></button><button type="button" class="kebab" data-menu-for="${p.id}" aria-haspopup="menu" aria-label="Actions for ${escapeHTML(p.display_title || "project")}">⋯</button></div>`,
        )
        .join("")
    : '<p class="muted">Add a recording to begin.</p>';
  // Preserve keyboard focus while polling unchanged projects.
  if (state.projectMarkup !== markup) {
    $("#projects").innerHTML = markup;
    state.projectMarkup = markup;
  }
  renderHomeRecent(result.projects);
}
// Project thumbnails: a YouTube source whose details Chopify already read
// (so the video exists) shows the video's own thumbnail from YouTube's image
// server, like Discover; anything else, or a thumbnail that fails to load,
// shows the project's initial on a tile.
function youtubeId(source) {
  const match = String(source || "").match(/(?:youtube\.com\/(?:watch\?(?:.*&)?v=|shorts\/|live\/|embed\/)|youtu\.be\/)([\w-]{11})/);
  return match ? match[1] : null;
}
function projectThumb(p, title, tone = "") {
  const initial = (String(title || "").replace(/^[^\p{L}\p{N}]+/u, "")[0] || "#").toUpperCase();
  const meta = p.source_meta || state.projectsById?.[p.id]?.source_meta || {};
  const id = meta.title ? youtubeId(meta.url || p.source) : null;
  const img = id
    ? `<img data-thumb src="https://i.ytimg.com/vi/${id}/mqdefault.jpg" alt="" loading="lazy" width="320" height="180" referrerpolicy="no-referrer">`
    : "";
  return `<span class="proj-tile" data-tone="${tone}" aria-hidden="true"><span class="proj-initial">${escapeHTML(initial)}</span>${img}</span>`;
}
document.addEventListener(
  "error",
  (event) => {
    if (event.target instanceof HTMLImageElement && event.target.hasAttribute("data-thumb")) event.target.remove();
  },
  true,
);
// Home: the most recent projects with their state and one way in.
function renderHomeRecent(list) {
  const recent = [...list]
    .sort((a, b) => (b.updated || b.created || 0) - (a.updated || a.created || 0))
    .slice(0, 6);
  const markup = recent.length
    ? recent
        .map((p) => {
          const tone = ["failed", "interrupted"].includes(p.status)
            ? "bad"
            : ["queued", "running"].includes(p.status)
              ? "live"
              : p.status === "complete"
                ? "done"
                : "";
          const title = p.display_title || projectName(p.source || p.id);
          return `<button type="button" class="recent-card ${tone}" data-dash-open="${escapeHTML(p.id)}">${projectThumb(p, title, tone)}<span class="recent-text"><strong>${escapeHTML(title)}</strong><small>${escapeHTML(p.status_label || `${p.status} · ${p.stage}`)}</small></span><span class="recent-open" aria-hidden="true">Open →</span></button>`;
        })
        .join("")
    : '<p class="muted">No projects yet. Paste a video above to start.</p>';
  if (state.homeMarkup !== markup) {
    $("#home-recent").innerHTML = markup;
    state.homeMarkup = markup;
  }
}
async function selectProject(id) {
  state.id = id;
  state.page = 0;
  state.candidatePage = 0;
  state.tab = "clips";
  state.captionDraft = null;
  state.captionKey = "";
  state.previewFile = null;
  state.pendingPreview = null;
  showView("project");
  if (location.hash) history.replaceState(null, "", location.pathname);
  const detail = await api(`/api/projects/${id}`);
  if (state.id !== id) return;
  state.detail = detail;
  state.words = structuredClone(state.detail.transcript?.words || []);
  state.selected = new Set(state.detail.candidates.map((_, i) => i + 1));
  renderDetail();
  await refreshProjects();
  await loadYouTube();
  await loadConsent().catch(() => {});
}
function updateStatus(detail) {
  const progress = detail.progress || {};
  const total = Number(progress.total);
  const progressText =
    detail.busy && progress.stage && Number.isFinite(total) && total > 0
      ? ` · ${progress.stage} ${Number(progress.done) || 0}/${total}`
      : "";
  $("#status").textContent =
    `${detail.status_label || `${detail.project.status} · ${detail.project.stage}`}${progressText}`;
  $("#status").className = `status status-${detail.busy ? "running" : detail.project.status || "new"}`;
  renderClipCounts(detail);
  const errors = detail.render_errors || [];
  const error =
    detail.project.error ||
    (errors.length ? `${errors.length} clip(s) failed to render.` : "");
  const diagnosis = detail.diagnosis;
  const failedText =
    diagnosis && error
      ? `Failed at ${diagnosis.stage}: ${diagnosis.problem}` +
        (diagnosis.problem !== error ? ` — ${error}` : "")
      : error;
  $("#job-error").hidden = !failedText;
  $("#job-error").textContent = failedText;
  $("#job-advice").hidden = !(diagnosis && diagnosis.advice);
  $("#job-advice").textContent = diagnosis?.advice ? `What to do: ${diagnosis.advice}` : "";
  renderActivity(detail);
  $("#log").textContent = detail.log || "No job has run yet.";
  // Keep polling while the saved status still says work is pending, even if
  // the job lane reported idle at that instant (the status catches up).
  state.busy =
    detail.busy || ["queued", "running"].includes(detail.project?.status);
  $("#cancel-job").hidden = !detail.busy;
  renderRecording(detail);
  for (const selector of [
    "#prepare",
    "#preview",
    "#render",
    "#save-candidates",
    "#save-transcript",
  ])
    $(selector).disabled = detail.busy;
  for (const el of document.querySelectorAll(
    "#settings-form button, #caption-form button, #caption-preview",
  ))
    el.disabled = detail.busy;
  for (const el of document.querySelectorAll(
    "#settings-form input, #settings-form select, #candidates input, #transcript-words input, #caption-form input, #caption-form select, #caption-presets button",
  ))
    el.disabled = detail.busy;
  renderNextStep(detail);
}
// Where this project is in the workflow and the one thing to do next.
const PROJECT_STEPS = ["Import", "Process", "Discover", "Review", "Render", "Share"];
function renderNextStep(detail) {
  const box = $("#next-step");
  if (!detail?.project || !detail.candidates) {
    box.hidden = true;
    return;
  }
  const finals = (detail.files || []).filter(
    (f) => f.kind === "clips" && f.name.endsWith(".mp4"),
  );
  const candidates = detail.candidates.length;
  const done = [
    true,
    !!detail.transcript,
    candidates > 0,
    candidates > 0 && (state.selected?.size || 0) > 0 && (finals.length > 0 || detail.busy),
    finals.length > 0,
    finals.some((f) => uploadFor(f.name)),
  ];
  const current = done.indexOf(false);
  $("#project-steps").innerHTML = PROJECT_STEPS.map(
    (name, i) =>
      `<li class="${done[i] ? "done" : i === current ? "current" : ""}"${i === current ? ' aria-current="step"' : ""}>${escapeHTML(name)}</li>`,
  ).join("");
  const status = detail.project.status;
  const review = (detail.render_errors || []).filter((e) => e.needs_review).length;
  const reviewText = review ? ` ${review} story clip(s) need review (see the error above).` : "";
  let title, text, label = "", action = null;
  if (detail.recording_active) {
    title = "Recording the live stream";
    text = "Clips can be found when the recording is finalized.";
  } else if (detail.busy) {
    title = "Chopify is working on this project";
    text = detail.activity?.current || "You can leave this page; work continues in the background.";
  } else if (["failed", "interrupted"].includes(status)) {
    title = "The last job stopped";
    text = "Read the problem above, change what it suggests, then try again.";
    label = "Try again";
    action = async () => {
      await api(`/api/projects/${state.id}/retry`, {});
      notice("Queued again. Finished stages are reused.");
      await selectProject(state.id);
    };
  } else if (!detail.transcript) {
    title = "Find clips in this video";
    text = "Chopify transcribes the source and picks complete moments.";
    label = "Find clips";
    action = () => run("prepare");
  } else if (!candidates) {
    title = "No clips found yet";
    text = "Change the clip settings (length, mode or Advanced settings), then find clips again.";
    label = "Open clip settings";
    action = () => {
      $(".settings").scrollIntoView({ block: "start", behavior: "smooth" });
      $("#settings-form").elements.clip_mode.focus({ preventScroll: true });
    };
  } else if (!finals.length) {
    title = `Review ${candidates} candidate${candidates === 1 ? "" : "s"}, then export`;
    text = `Watch, adjust times and titles, preview, then press Export selected.${reviewText}`;
    label = "Review candidates";
    action = () => {
      setTab("clips");
      $("#clip-panel").scrollIntoView({ block: "start", behavior: "smooth" });
    };
  } else {
    title = `${finals.length} clip${finals.length === 1 ? "" : "s"} ready to share`;
    text = `Upload to YouTube or prepare Instagram, TikTok and X packages.${reviewText}`;
    label = "Share & export";
    action = () => showShare(state.id);
  }
  $("#next-step-title").textContent = title;
  $("#next-step-detail").textContent = text;
  const go = $("#next-step-go");
  go.hidden = !action;
  go.textContent = label;
  state.nextAction = action;
  box.hidden = false;
}
$("#next-step-go").addEventListener(
  "click",
  safe(async () => {
    if (state.nextAction) await state.nextAction();
  }),
);
function renderActivity(detail) {
  const activity = detail.activity;
  const box = $("#job-status");
  if (!activity) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const status = detail.project.status;
  $("#job-current").textContent =
    activity.current ||
    (status === "failed"
      ? "Stopped (see the error below)"
      : status === "cancelled"
        ? "Cancelled"
        : status === "interrupted"
          ? "Interrupted (press Retry on the dashboard or Find / refresh clips)"
          : "Idle");
  $("#job-last").textContent = activity.last_completed || "Nothing yet";
  const bar = $("#job-progress");
  const fraction = activity.progress?.fraction;
  bar.hidden = !(detail.busy && typeof fraction === "number");
  if (!bar.hidden) bar.value = Math.round(fraction * 100);
  renderTranscription(detail.project.transcription);
}
// Which device, profile and transcript source this project really used.
function renderTranscription(info) {
  const box = $("#job-mode-box");
  const warning = $("#job-warning");
  box.hidden = !info;
  warning.hidden = true;
  if (!info) return;
  const device = info.device === "cuda" ? "GPU" : "CPU";
  const source = String(info.source || "whisper").startsWith("youtube")
    ? `YouTube ${info.source.replace("youtube_", "")} captions (${info.track}, ${Math.round((info.agreement || 0) * 100)}% agreement with Whisper) + Whisper ${info.model} for exported clips`
    : `Whisper ${info.model}`;
  const speed = info.realtime_factor
    ? ` · ${info.seconds < 90 ? `${info.seconds}s` : `${Math.round(info.seconds / 60)} min`} (${info.realtime_factor}× video length)`
    : info.estimate?.whisper_minutes && !String(info.source).startsWith("youtube")
      ? ` · estimated ${info.estimate.whisper_minutes} min`
      : "";
  $("#job-mode").textContent = `${info.profile || "accurate"} · ${source} on ${device} (${info.compute})${speed}`;
  const notes = [info.warning, info.captions_refused && `Captions not used: ${info.captions_refused}.`].filter(Boolean);
  if (notes.length) {
    warning.textContent = notes.join(" ");
    warning.hidden = false;
  }
}
function formatBytes(value) {
  const bytes = Number(value) || 0;
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
}
function recordingSettings(root) {
  const hours = Number(root.querySelector("[name=max_hours]").value) || 12;
  return {
    from_start: root.querySelector("[name=from_start]").checked,
    max_duration: Math.round(Math.min(48, Math.max(0.1, hours)) * 3600),
    after: root.querySelector("[name=after]").value,
  };
}
const RECORDING_LIVE_KINDS = ["live", "upcoming", "processing"];
function renderRecording(detail) {
  const panel = $("#recording-panel");
  const rec = detail.recording;
  const kind = detail.source_kind?.kind;
  const show =
    !!rec || (detail.can_record && RECORDING_LIVE_KINDS.includes(kind));
  panel.hidden = !show;
  if (!show) return;
  const status = rec?.state || "not started";
  const active = !!detail.recording_active;
  const parts = Number(detail.recording_parts) || 0;
  $("#recording-state").textContent = status.toUpperCase();
  $("#recording-message").textContent =
    rec?.error || rec?.message || detail.source_kind?.message || "";
  $("#recording-duration").textContent = formatDuration(rec?.seconds);
  $("#recording-size").textContent = formatBytes(rec?.bytes);
  $("#recording-parts").textContent = String(
    Math.max(parts, (rec?.parts || []).length),
  );
  $("#recording-retries").textContent = String(rec?.retries || 0);
  const canStart = !active && status !== "recorded" && detail.can_record;
  const resumable = ["interrupted", "failed", "stopped"].includes(status);
  $("#record-start").hidden = !canStart;
  $("#record-start").textContent =
    resumable && parts ? "● Resume recording" : "● Start recording";
  $("#record-stop").hidden = !(active && status !== "finalizing");
  $("#record-finalize").hidden = !(
    !active &&
    parts > 0 &&
    status !== "recorded"
  );
  $("#recording-form").hidden = !canStart;
  if (canStart && rec?.settings && state.recordingFormFor !== detail.project.id) {
    const form = $("#recording-form");
    form.elements.from_start.checked = !!rec.settings.from_start;
    form.elements.max_hours.value = String(
      Math.round((rec.settings.max_duration / 3600) * 10) / 10,
    );
    form.elements.after.value = rec.settings.after;
    state.recordingFormFor = detail.project.id;
  }
}
async function startRecording() {
  await api(`/api/projects/${state.id}/record`, {
    settings: recordingSettings($("#recording-form")),
  });
  notice("Recording started. You can keep working on other projects.");
  await selectProject(state.id);
}
const CANDIDATES_PER_PAGE = 25;
const CONTENT_PROFILE_LABELS = {
  talk: "podcast/talk",
  mixed: "mixed footage",
  "gameplay/action": "gameplay/action",
};
function formatDuration(seconds) {
  const total = Number(seconds);
  if (!Number.isFinite(total) || total <= 0) return "0s";
  if (total < 10) return `${Math.round(total * 10) / 10}s`;
  if (total < 60) return `${Math.round(total * 10) / 10}s`;
  const whole = Math.round(total);
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  const remainder = whole % 60;
  if (hours)
    return `${hours}h ${String(minutes).padStart(2, "0")}m`;
  return `${minutes}m ${String(remainder).padStart(2, "0")}s`;
}
function visualLine(c) {
  const v = c && c.visual;
  const story = (c && c.story) || {};
  const bits = [];
  if (Number.isFinite(Number(story.natural_seconds)))
    bits.push(`story ${formatDuration(story.natural_seconds)} as told`);
  if (story.flags && story.flags.length) bits.push(`check: ${story.flags.join(", ")}`);
  if (v && v.status) {
    const label = {
      verified: "visually verified",
      partly: "partly verified",
      not_seen: "not visually confirmed",
      unverifiable: "not visually verifiable",
      unavailable: "no visual check",
    }[v.status] || v.status;
    const checks = (v.checks || [])
      .map((x) => `${x.claim} ${x.status === "seen" ? "seen" : x.status.replace("_", " ")}`)
      .join(", ");
    bits.push(`${label}${checks ? ` (${checks})` : ""}`);
  } else if (c && c.evidence) {
    bits.push("evidence: transcript" + (c.evidence.audio ? " + audio" : "") + ", no visual check yet");
  }
  return bits.length ? `<div class="candidate-visual">${escapeHTML(bits.join(" · "))}</div>` : "";
}
function breakdownLine(c) {
  const b = c && c.breakdown;
  if (!b) return visualLine(c);
  const n = (v) => (Number.isFinite(Number(v)) ? Number(v).toFixed(Number.isInteger(Number(v)) ? 0 : 1) : "–");
  const parts = [
    `quality ${n(b.overall)}`,
    `complete ${n(b.completeness)}`,
    `hook ${n(b.hook)}`,
    `context ${n(b.context)}`,
    `event ${n(b.event)}`,
    `payoff ${n(b.payoff)}`,
    `engagement ${n(b.engagement)}`,
  ];
  if (b.campaign_relevance !== undefined)
    parts.push(`campaign fit ${n(b.campaign_relevance)} (separate; ranking ${n(b.ranking)})`);
  return `<div class="candidate-breakdown">${escapeHTML(parts.join(" · "))}</div>${visualLine(c)}`;
}
const DISCOVERY_STATUS = {
  ok: "Discovery complete",
  empty: "The AI judge read every part and found no moments",
  ai_failed: "AI failure: the judge did not answer for any part",
  partial: "Incomplete analysis: some parts were not judged",
  all_rejected: "Every moment the AI found was rejected",
  below_threshold: "Moments were found but none reached the threshold",
};
// What the AI judge did, worded for a selection that shows lower-confidence
// suggestions (never "no moments" while clips are shown).
const FALLBACK_JUDGE_STATUS = {
  empty: "no part had a strong moment",
  all_rejected: "every moment it proposed was rejected",
  below_threshold: "its moments stayed below the quality threshold",
  ai_failed: "it did not answer; these clips come from automatic scoring",
  partial: "some parts were not judged yet",
};
function renderDiscovery(detail) {
  const box = $("#discovery-details");
  const selection = detail.selection || {};
  const d = selection.diagnostics;
  if (!d) {
    box.hidden = true;
    return;
  }
  const bad = !["ok"].includes(d.status);
  const fallback = selection.fallback && selection.fallback.added ? selection.fallback : null;
  const statusText = fallback && bad
    ? `${fallback.message}${["ai_failed", "partial"].includes(d.status) ? ` (${DISCOVERY_STATUS[d.status]})` : ""}`
    : DISCOVERY_STATUS[d.status] || d.status;
  $("#discovery-headline").innerHTML = `Discovery details · <span class="${bad ? "discovery-status-bad" : ""}">${escapeHTML(statusText)}</span> · ${d.raw_moments} moments found, ${d.strong + d.good} selected, ${d.needs_review} for review, ${d.rejected} rejected`;
  const cov = d.coverage || {};
  const sig = d.signals || {};
  const pct = (v) => (Number.isFinite(Number(v)) ? `${Math.round(Number(v) * 100)}%` : "–");
  const row = (label, value) => `<span>${escapeHTML(label)}: <b>${escapeHTML(String(value))}</b></span>`;
  const funnel = [
    row("Source", formatDuration(d.source_duration)),
    row("Transcript span", pct(cov.span_share)),
    row("Speech", pct(cov.speech_share)),
    row("Sentences read", `${cov.sentences_in_parts ?? "–"}/${cov.sentences ?? "–"}`),
    row("Parts judged", `${d.parts_judged}/${d.parts}`),
    row("From cache", d.parts_from_cache),
    row("Parts with no moments", d.parts_empty),
    row("Parts failed", d.parts_failed),
    row("Raw moments", d.raw_moments),
    row("Evaluated", d.evaluated),
    row("Scored", d.scored),
    row("Distinct", d.distinct),
    row("Strong", d.strong),
    row("Good", d.good),
    row("Needs review", d.needs_review),
    row("Rejected", d.rejected),
  ].join("");
  const reasons = Object.entries(d.rejection_reasons || {});
  const signals = [
    "transcript",
    sig.audio ? `audio loudness (${sig.audio_marked_lines} loud lines marked)` : "no audio timeline",
    sig.visual
      ? `visual check: ${sig.visual_model || "local detector"}${d.visual_check ? ` (${Object.entries(d.visual_check.statuses || {}).map(([k, v]) => `${v} ${k}`).join(", ")}; ${d.visual_check.moved_to_review} moved to review)` : ""}`
      : `no visual analysis${sig.visual_note ? ` (${sig.visual_note})` : ""}`,
    d.duration_rule ? `clip length ${d.duration_rule.min_len}–${d.duration_rule.max_len} s (${d.duration_rule.too_short} too short)` : null,
    sig.scene_labels ? `scene labels: ${sig.scene_labels}` : null,
  ].filter(Boolean);
  const shown = new Set((detail.candidates || []).map((c) => `${Number(c.start).toFixed(2)}-${Number(c.end).toFixed(2)}`));
  const review = (selection.review || []).filter((r) => !shown.has(`${Number(r.start).toFixed(2)}-${Number(r.end).toFixed(2)}`));
  const rejected = selection.rejected || [];
  const when = (r) => (r.start === null || r.start === undefined ? "" : `${clock(r.start)}–${clock(r.end)} `);
  $("#discovery-body").innerHTML =
    `<div class="funnel">${funnel}</div>` +
    `<h4>Threshold</h4><p>${escapeHTML(`Selected at ${Number(d.threshold ?? 0).toFixed(2)}+ = ${d.threshold_rule}; strong at ${d.strong_score}+; at most ${d.clip_cap} clips.`)}</p>` +
    `<h4>Signals used</h4><p>${escapeHTML(signals.join(" · "))}${d.topic ? escapeHTML(` · topic guidance: "${d.topic}"`) : ""}</p>` +
    (reasons.length
      ? `<h4>Rejection reasons</h4><ul>${reasons.map(([k, v]) => `<li>${v}× ${escapeHTML(k)}</li>`).join("")}</ul>`
      : "") +
    (review.length
      ? `<h4>Needs review (${review.length})</h4>${review
          .map(
            (r, i) =>
              `<div class="review-item"><span>${escapeHTML(`${when(r)}· ${formatDuration(r.duration)} · ${Number(r.overall).toFixed(1)}/10 · ${r.hook}`)}<br><small>${escapeHTML(r.why || "")}${r.reason ? escapeHTML(` — ${r.reason}`) : ""}</small></span>${r.candidate ? `<button type="button" data-add-review="${i}">Add to candidates</button>` : ""}</div>`,
          )
          .join("")}`
      : "") +
    (rejected.length
      ? `<h4>Rejected (${rejected.length})</h4><ul>${rejected
          .slice(0, 60)
          .map((r) => `<li>${escapeHTML(`${when(r)}${r.hook ? `${r.hook}: ` : ""}${r.reason}`)}</li>`)
          .join("")}</ul>`
      : "") +
    ((d.part_report || []).length
      ? `<h4>Parts</h4><ul>${d.part_report
          .map((p) => `<li>${escapeHTML(`${clock(p.start)}–${clock(p.end)} · ${p.status}${p.cached ? " (cache)" : ""} · ${p.stories} moment(s)${p.summary ? ` — ${p.summary}` : ""}`)}</li>`)
          .join("")}</ul>`
      : "");
  box.hidden = false;
  box.dataset.review = JSON.stringify(review.map((r) => r.candidate || null));
}
async function addReviewCandidate(index) {
  const list = JSON.parse($("#discovery-details").dataset.review || "[]");
  const item = list[index];
  if (!item) return;
  const candidates = [...state.detail.candidates, { ...item, rank: undefined }].sort(
    (a, b) => a.start - b.start,
  );
  state.detail.candidates = candidates;
  await saveCandidates(false);
  notice("Added to the clip candidates.");
  await selectProject(state.id);
}
function renderSelectionSummary(detail) {
  const box = $("#selection-summary");
  const selection = detail.selection || {};
  const candidates = detail.candidates || [];
  const scores = candidates
    .map((item) => Number(item.overall))
    .filter(Number.isFinite);
  const minScore = Number(
    selection.min_score ?? detail.project.options.min_score ?? 8,
  );
  const passing = Number.isFinite(Number(selection.passing))
    ? Number(selection.passing)
    : scores.filter((score) => score >= minScore).length;
  const scoreLow = Number.isFinite(Number(selection.score_min))
    ? Number(selection.score_min)
    : scores.length
      ? Math.min(...scores)
      : null;
  const scoreHigh = Number.isFinite(Number(selection.score_max))
    ? Number(selection.score_max)
    : scores.length
      ? Math.max(...scores)
      : null;
  const passingScores = scores.filter((score) => score >= minScore);
  const passLow = Number.isFinite(Number(selection.passing_score_min))
    ? Number(selection.passing_score_min)
    : passingScores.length
      ? Math.min(...passingScores)
      : null;
  const passHigh = Number.isFinite(Number(selection.passing_score_max))
    ? Number(selection.passing_score_max)
    : passingScores.length
      ? Math.max(...passingScores)
      : null;
  const durations = candidates
    .map((item) => Number(item.duration ?? item.end - item.start))
    .filter((value) => Number.isFinite(value) && value >= 0);
  const durationLow = Number.isFinite(Number(selection.duration_min))
    ? Number(selection.duration_min)
    : durations.length
      ? Math.min(...durations)
      : null;
  const durationHigh = Number.isFinite(Number(selection.duration_max))
    ? Number(selection.duration_max)
    : durations.length
      ? Math.max(...durations)
      : null;
  const lines = [];
  const diag = selection.diagnostics;
  // Minimum-three policy: lower-confidence suggestions with their real scores.
  const fallback = selection.fallback || null;
  if (fallback && fallback.added) {
    lines.push(fallback.message);
    lines.push(
      "Clips marked Lower confidence did not reach the normal quality bar; their scores are real. Review them before export.",
    );
  }
  if (fallback && fallback.limitation) lines.push(fallback.limitation);
  if (fallback && fallback.added && !passing) {
    if (scores.length)
      lines.push(`Scores ${Math.min(...scores).toFixed(1)}-${Math.max(...scores).toFixed(1)}.`);
    if (diag) lines.push(`AI judge: ${FALLBACK_JUDGE_STATUS[diag.status] || diag.status}. Open Discovery details below.`);
  } else if (!passing && diag && diag.status !== "below_threshold") {
    // Story mode: say what actually happened instead of blaming the score.
    lines.push(`${DISCOVERY_STATUS[diag.status] || diag.status}.`);
    if (diag.status === "partial" || diag.status === "ai_failed")
      lines.push(...(selection.warnings || []).slice(0, 3));
    lines.push("Open Discovery details below for every part and rejection.");
  } else if (!passing) {
    lines.push(
      scoreLow === null || scoreHigh === null
        ? "No scored candidates yet."
        : `Candidate scores ${scoreLow.toFixed(1)}-${scoreHigh.toFixed(1)}.`,
    );
    lines.push(
      `No clips at ${minScore.toFixed(1)}+. Lower the minimum score to review more.`,
    );
  } else {
    const range =
      passLow === null || passHigh === null
        ? ""
        : ` · passing scores ${passLow.toFixed(1)}-${passHigh.toFixed(1)}`;
    const length =
      durationLow === null || durationHigh === null
        ? ""
        : ` · ${formatDuration(durationLow)}-${formatDuration(durationHigh)}`;
    lines.push(`${passing} clips at ${minScore.toFixed(1)}+${range}${length}`);
    const limit = Number(selection.max_duration) || null;
    const rejected = (selection.rejected_too_long || []).length;
    if (limit)
      lines.push(
        `Length limit ${formatDuration(limit)}${rejected ? ` · ${rejected} clip(s) rejected: not self-contained within the limit` : ""}`,
      );
    const profile =
      CONTENT_PROFILE_LABELS[selection.content_profile] ||
      selection.content_profile;
    if (profile) lines.push(`Footage: ${profile}`);
  }
  if (passing && diag)
    lines.push(
      `Story mode · AI judge ${selection.judge} · ${diag.parts_judged}/${diag.parts} parts read · ${diag.strong} strong, ${diag.good} good, ${diag.needs_review} for review`,
    );
  if (passing && diag && diag.status === "partial")
    lines.push(
      `Incomplete: ${diag.parts_failed} part(s) were not judged (${(selection.warnings || [])[0] || "AI unavailable"}). Find / refresh clips later to finish them; judged parts are reused.`,
    );
  const judge = selection.highlights;
  if (judge) {
    const status = {
      ok: `AI judge ${judge.judge}: ${judge.judged} of ${judge.shortlisted} shortlisted clips judged`,
      partial: `AI judge ${judge.judge}: ${judge.judged} of ${judge.shortlisted} judged (${judge.reason})`,
      unavailable: `AI judge off: ${judge.reason} Using rule-based scores.`,
      invalid: `AI judge gave no usable answers. Using rule-based scores.`,
      off: `Rule-based scores on ${judge.shortlisted} shortlisted clips (no AI judge model set).`,
    }[judge.status];
    if (status) lines.push(status);
    const extra = [`at most ${judge.cap} clips`];
    if (judge.near_duplicates)
      extra.push(`${judge.near_duplicates} near-duplicate(s) removed`);
    if (judge.from_cache) extra.push(`${judge.from_cache} from cache`);
    lines.push(`Quality first: ${extra.join(" · ")}`);
  }
  const cuts = selection.boundaries;
  if (cuts && cuts.mode === "auto" && cuts.refined) {
    const parts = [];
    if (cuts.setup_added) parts.push(`${cuts.setup_added} got their setup`);
    if (cuts.payoff_added) parts.push(`${cuts.payoff_added} got their payoff`);
    if (cuts.shortened) parts.push(`${cuts.shortened} shortened`);
    if (cuts.trimmed) parts.push(`${cuts.trimmed} trimmed`);
    lines.push(
      `Auto length: ${parts.length ? parts.join(" · ") : "all clips already complete"} (max ${formatDuration(cuts.max_allowed)})`,
    );
  }
  box.textContent = lines.join("\n");
  box.hidden = false;
}
function renderDetail() {
  const detail = state.detail,
    p = detail.project,
    options = p.options;
  $("#project-id").textContent = `PROJECT / ${p.id}`;
  $("#project-title").textContent = state.detail?.display_title || projectName(p.source);
  if (state.view === "project")
    setCrumbs([{ label: "Projects", goto: "dashboard" }, { label: $("#project-title").textContent }]);
  $("#project-source").textContent = p.source;
  const player = $("#source-player");
  const hint = $("#player-hint");
  if (
    state.previewFile &&
    !detail.files.some((f) => f.url === state.previewFile.url)
  )
    state.previewFile = null; // deleted or replaced
  if (state.previewFile) {
    player.hidden = false;
    hint.hidden = true;
    if (player.getAttribute("src") !== state.previewFile.url)
      player.src = state.previewFile.url;
    setPlayerLabel(state.previewFile);
  } else if (detail.playable_source) {
    player.hidden = !detail.transcript;
    hint.hidden = !!detail.transcript;
    hint.textContent = "Prepare this project to preview the source.";
    const source = `/media/${p.id}/source`;
    if (detail.transcript && player.getAttribute("src") !== source)
      player.src = source;
    setPlayerLabel(detail.transcript ? { kind: "source" } : null);
  } else {
    setPlayerLabel(null);
    player.hidden = true;
    hint.hidden = false;
    hint.textContent = detail.transcript
      ? "Long source: press Watch on a clip to render a 480p preview from a downloaded section."
      : "Prepare this project to preview the source.";
  }
  const form = $("#settings-form");
  for (const [key, value] of Object.entries(options)) {
    const input = form.elements.namedItem(key);
    if (input) {
      if (input.type === "checkbox") input.checked = value;
      else input.value = value ?? "";
    }
  }
  form.elements.center1.value = options.centers[0];
  form.elements.center2.value = options.centers[1];
  form.elements.facecam_region.value = options.facecam
    ? JSON.stringify(options.facecam)
    : "";
  syncStreamSettings();
  const brand = options.brand
    ? basename(options.brand).replace(/\.json$/, "")
    : "";
  updateBrands(brand);
  $("#search-mode").value = options.semantic
    ? "semantic"
    : options.search
      ? "search"
      : "auto";
  $("#query").value = options.semantic || options.search || "";
  fillCaptionForm(savedCaptionStyle(), options.style);
  markCaptionPreset(options.style);
  $("#candidate-count").textContent = detail.candidates.length;
  const total = detail.candidates.length;
  const pageCount = Math.max(1, Math.ceil(total / CANDIDATES_PER_PAGE));
  state.candidatePage = Math.min(Math.max(0, state.candidatePage), pageCount - 1);
  const start = state.candidatePage * CANDIDATES_PER_PAGE;
  const visible = detail.candidates.slice(start, start + CANDIDATES_PER_PAGE);
  $("#candidates").innerHTML = visible.length
    ? visible
        .map((c, offset) => {
          const i = start + offset;
          const rank = Number.isFinite(Number(c.rank)) ? Number(c.rank) : i + 1;
          const duration = Number(c.duration ?? c.end - c.start);
          return `<article class="candidate" data-index="${i}"><input type="checkbox" aria-label="Select clip ${i + 1}" data-select="${i + 1}" ${state.selected.has(i + 1) ? "checked" : ""}><div><div class="candidate-title"><input aria-label="Clip ${i + 1} title" data-field="hook" value="${escapeHTML(c.hook)}"></div><div class="candidate-meta"><span class="score-pill" data-tier="${Number(c.overall) >= 8 ? "strong" : Number(c.overall) >= 6.5 ? "good" : "weak"}">${Number(c.overall).toFixed(1)}/10</span>${c.fallback ? ` <span class="scene-tag" data-confidence="low" title="${escapeHTML(c.fallback.why || "")}">${escapeHTML(c.fallback.label || "Lower confidence")}</span>` : ""} #${rank} · ${formatDuration(duration)}${c.similarity !== undefined ? " · SEMANTIC " + Number(c.similarity).toFixed(2) : ""}${c.scene ? ` · <span class="scene-tag" data-scene="${escapeHTML(c.scene)}">${escapeHTML(c.scene.replace("_", " "))}</span>` : ""}</div>${breakdownLine(c)}<div class="candidate-time"><label>Start (seconds)<input data-field="start" type="number" min="0" step="0.01" value="${c.start}"></label><label>End (seconds)<input data-field="end" type="number" min="0" step="0.01" value="${c.end}"></label></div><details class="candidate-reason"><summary>Why this clip</summary><p>${escapeHTML(c.reason || "")}</p><pre>${escapeHTML(JSON.stringify(c.score_parts || {}, null, 2))}</pre>${c.judge?.scores ? `<pre>${escapeHTML(JSON.stringify({ ai_judge: c.judge.model, verdict: c.judge.verdict, ai_score: c.judge.llm_score, rule_score: c.judge.rule_score, ...c.judge.scores }, null, 2))}</pre>` : ""}${c.evidence ? `<pre>${escapeHTML(JSON.stringify(c.evidence, null, 2))}</pre>` : ""}${c.boundaries?.notes?.length ? `<p>Length: ${escapeHTML(c.boundaries.notes.join("; "))}${Array.isArray(c.boundaries.original) && c.boundaries.original.length === 2 ? ` (was ${formatDuration(c.boundaries.original[1] - c.boundaries.original[0])})` : ""}</p>` : ""}</details></div><button type="button" data-play="${i}">▶ Watch</button></article>`;
        })
        .join("")
    : '<p class="muted">Find clips to see candidates here. You can adjust selection and timing before export.</p>';
  $("#candidate-page").textContent =
    `${total ? start + 1 : 0}–${Math.min(start + CANDIDATES_PER_PAGE, total)} of ${total}`;
  $("#candidates-prev").disabled = state.candidatePage === 0;
  $("#candidates-next").disabled = start + CANDIDATES_PER_PAGE >= total;
  renderSelectionSummary(detail);
  renderDiscovery(detail);
  renderWords();
  updateSelection();
  renderOutputs(detail);
  updateStatus(detail);
  setTab(state.tab);
}
function setTab(tab) {
  state.tab = tab;
  $("#clip-panel").hidden = tab !== "clips";
  $("#transcript-panel").hidden = tab !== "transcript";
  $("#caption-panel").hidden = tab !== "captions";
  $("#show-clips").setAttribute("aria-pressed", String(tab === "clips"));
  $("#show-transcript").setAttribute(
    "aria-pressed",
    String(tab === "transcript"),
  );
  $("#show-captions").setAttribute(
    "aria-pressed",
    String(tab === "captions"),
  );
  state.captionKey = "";
  updateCaptionOverlay(true);
}
function updateSelection() {
  $("#selection-count").textContent = `${state.selected.size} selected`;
}
function renderWords() {
  const start = state.page * 100,
    visible = state.words.slice(start, start + 100);
  $("#transcript-words").innerHTML = visible.length
    ? '<div class="word-header"><span></span><span>WORD</span><span>START (S)</span><span>END (S)</span></div>' +
      visible
        .map(
          (word, i) =>
            `<div class="word-row" data-word="${start + i}"><button data-seek="${start + i}" aria-label="Play word ${start + i + 1}">${start + i + 1}</button><input aria-label="Word ${start + i + 1}" data-word-field="word" value="${escapeHTML(word.word)}"><input aria-label="Word ${start + i + 1} start" data-word-field="start" type="number" min="0" step="0.01" value="${word.start}"><input aria-label="Word ${start + i + 1} end" data-word-field="end" type="number" min="0" step="0.01" value="${word.end}"></div>`,
        )
        .join("")
    : '<p class="muted">Prepare the project to get an editable transcript.</p>';
  $("#word-page").textContent =
    `${state.words.length ? start + 1 : 0}–${Math.min(start + 100, state.words.length)} of ${state.words.length} words`;
  $("#words-prev").disabled = state.page === 0;
  $("#words-next").disabled = start + 100 >= state.words.length;
  for (const el of document.querySelectorAll("#transcript-words input"))
    el.disabled = state.busy;
}
function renderOutputs(detail) {
  const videos = detail.files.filter((f) => f.name.endsWith(".mp4"));
  $("#output-count").textContent = `${videos.length} CLIPS`;
  $("#legacy-captions").hidden = !(detail.legacy_captions || []).length;
  const finals = videos.filter((f) => f.kind === "clips");
  $("#clip-tools").hidden = !finals.length;
  $("#share-project-open").hidden = !finals.length;
  const cleaned = detail.project.storage?.cleaned_at;
  $("#cleaned-note").hidden = !cleaned;
  if (cleaned)
    $("#cleaned-note").textContent = `Supporting files were cleaned up after upload (${formatSize(detail.project.storage.bytes_freed)} freed). The final clips below are kept; Find clips again to make new ones.`;
  $("#outputs").className = videos.length ? "output-grid" : "";
  // Re-render only on a real change: polling must not replace a button
  // between mouse down and up (the click would be lost) or clear checkboxes.
  const markup = videos.length
    ? videos
        .map((file) => {
          const stem = file.name.slice(0, -4),
            related = detail.files.filter(
              (f) =>
                f.kind === file.kind &&
                [stem + ".srt", stem + ".png", stem + ".meta.json"].includes(
                  f.name,
                ),
            );
          const pick =
            file.kind === "clips"
              ? `<label class="check clip-pick"><input type="checkbox" data-clip-select="${escapeHTML(file.name)}" aria-label="Select ${escapeHTML(file.name)} for deletion"> Select</label>`
              : "";
          const playing = state.previewFile?.url === file.url ? " playing" : "";
          const poster = related.find((f) => f.name.endsWith(".png"));
          const del =
            file.kind === "clips"
              ? `<button type="button" data-delete-clip="${escapeHTML(file.name)}">Delete…</button>`
              : "";
          return `<article class="output-card${playing}" data-file-url="${escapeHTML(file.url)}"><button type="button" class="output-play" data-load-file="${escapeHTML(file.url)}" aria-label="Play in player: ${escapeHTML(stem)}">${poster ? `<img src="${encodeURI(poster.url)}" alt="" loading="lazy" width="270" height="360">` : ""}<span class="play-label">▶ Play in player</span></button><div class="output-info">${pick}<p>${escapeHTML(file.kind === "previews" ? "DRAFT · " : "EXPORT · ")}${escapeHTML(stem)}</p><div class="output-links"><a href="${encodeURI(file.url)}" download>MP4 ↓</a>${related.map((f) => `<a href="${encodeURI(f.url)}" download>${f.name.endsWith(".srt") ? "SRT" : f.name.endsWith(".png") ? "POSTER" : "METADATA"} ↓</a>`).join("")}</div>${file.kind === "clips" ? publishControl(file.name) : ""}${file.kind === "clips" ? `<button type="button" data-share-clip="${escapeHTML(file.name)}">Share &amp; export…</button>` : ""}${del}</div></article>`;
        })
        .join("")
    : '<p class="muted">Choose candidates and make a preview or export.</p>';
  const box = $("#outputs");
  if (state.outputsMarkup !== markup || !box.firstElementChild) {
    box.innerHTML = markup;
    state.outputsMarkup = markup;
  }
}
async function saveCandidates(showNotice = true) {
  if (!state.detail.candidates.length)
    throw new Error("Find clips before exporting.");
  await api(`/api/projects/${state.id}/candidates`, {
    candidates: state.detail.candidates,
  });
  if (showNotice) notice("Clip edits saved.");
}
async function run(action, preview = false) {
  if (action === "render") {
    if (!state.selected.size) throw new Error("Select at least one clip.");
    await saveCandidates(false);
  }
  await api(`/api/projects/${state.id}/run`, {
    action,
    preview,
    pick:
      action === "render"
        ? [...state.selected].sort((a, b) => a - b).join(",")
        : null,
  });
  state.detail.busy = true;
  state.detail.project.status = "queued";
  state.detail.project.stage = action;
  updateStatus(state.detail);
  notice(
    action === "prepare"
      ? "Queued. Saved stages will be reused when their inputs match."
      : "Queued selected clips.",
  );
  await refreshProjects();
}
// ------------------------------------------------------------ navigation
// One function shows a view: Home (#new-view), a project's Clip Studio,
// Projects (#dashboard-view), Campaigns, Share & Export and Settings.
const VIEWS = {
  new: "#new-view",
  project: "#project-view",
  dashboard: "#dashboard-view",
  campaigns: "#campaigns-view",
  share: "#share-view",
  settings: "#settings-view",
};
const NAV_FOR = { new: "home", dashboard: "dashboard", campaigns: "campaigns",
  share: "share", settings: "settings", project: "project" };
// Breadcrumb in the top bar: where you are, and one click back up.
const CRUMB_LABELS = { new: "Home", dashboard: "Projects", campaigns: "Campaigns",
  share: "Share & Export", settings: "Settings" };
function setCrumbs(items) {
  const markup = `<ol>${items
    .map((item, i) =>
      i === items.length - 1 || !item.goto
        ? `<li><span aria-current="${i === items.length - 1 ? "page" : "false"}">${escapeHTML(item.label)}</span></li>`
        : `<li><button type="button" data-goto="${escapeHTML(item.goto)}"${item.arg ? ` data-goto-arg="${escapeHTML(item.arg)}"` : ""}>${escapeHTML(item.label)}</button></li>`)
    .join("")}</ol>`;
  const box = $("#breadcrumb");
  if (box.innerHTML !== markup) box.innerHTML = markup;
}
function showView(name) {
  const changed = state.view !== name;
  state.view = name;
  document.body.dataset.view = name;
  for (const [key, selector] of Object.entries(VIEWS)) $(selector).hidden = key !== name;
  for (const item of document.querySelectorAll("[data-nav]")) {
    const on = item.dataset.nav === NAV_FOR[name];
    item.classList.toggle("active", on);
    if (on) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  if (name === "new") setCrumbs([{ label: "Home" }]);
  else if (name === "project") setCrumbs([{ label: "Projects", goto: "dashboard" }, { label: $("#project-title").textContent || "Project" }]);
  else setCrumbs([{ label: "Home", goto: "home" }, { label: CRUMB_LABELS[name] || name }]);
  if (changed) window.scrollTo(0, 0);
}
async function showHome(focus = false) {
  state.id = null;
  showView("new");
  if (location.hash) history.replaceState(null, "", location.pathname);
  if (focus) $("#sources").focus();
  await refreshProjects();
  await loadOverview();
}
function goto(name, ...args) {
  const go = { home: showHome, dashboard: showDashboard, campaigns: showCampaigns,
    share: showShare, settings: showSettings }[name];
  return go ? go(...args) : null;
}
$("#new-project").addEventListener("click", () => {
  showHome(true).catch((e) => notice(e.message, true));
});
$("#open-home").addEventListener("click", safe(() => showHome()));
$("#projects").addEventListener(
  "click",
  safe(async (event) => {
    const menu = event.target.closest("[data-menu-for]");
    if (menu) return openProjectMenu(menu.dataset.menuFor, menu);
    const button = event.target.closest("[data-id]");
    if (button) await selectProject(button.dataset.id);
  }),
);
// Find clips. The form is "novalidate": its hidden recording options must
// never block it; sources are checked here and by the server.
$("#create-form").addEventListener("submit", (event) => {
  event.preventDefault();
  findClips(event.target).catch((error) =>
    notice(`Find clips failed: ${error.message}`, true),
  );
});
async function findClips(form) {
  if (state.submitting) return; // a second click while submitting
  const sources = $("#sources")
    .value.split(/\r?\n/)
    .map((s) => s.trim().replace(/^"|"$/g, ""))
    .filter(Boolean);
  if (!sources.length) {
    $("#sources").focus();
    throw new Error("Paste a video URL or a local file path first.");
  }
  const button = form.querySelector("button[type=submit]");
  const label = button.innerHTML;
  state.submitting = true;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "Submitting…";
  notice(
    `Submitting ${sources.length} source${sources.length === 1 ? "" : "s"} to Studio…`,
  );
  try {
    const options = newProjectOptions();
    const result = await api("/api/batch", { sources, options });
    const skipped = result.duplicates || [];
    const failed = result.errors || [];
    if (result.projects.length) await selectProject(result.projects[0].id);
    else if (skipped[0]?.project_id) await selectProject(skipped[0].project_id);
    const made = result.projects.length;
    const parts = [];
    if (made)
      parts.push(
        `Project created${made === 1 ? "" : ` (${made})`} · Find clips is queued; progress shows above.`,
      );
    if (skipped.length)
      parts.push(
        `${skipped.length} source${skipped.length === 1 ? " was" : "s were"} skipped: already in a project (no duplicate processing).`,
      );
    for (const item of failed) parts.push(`${item.source}: ${item.error}`);
    notice(parts.join(" "), !made || failed.length > 0);
    if (made) $("#sources").value = "";
  } finally {
    state.submitting = false;
    button.disabled = false;
    button.removeAttribute("aria-busy");
    button.innerHTML = label;
  }
}
$("#detect").addEventListener(
  "click",
  safe(async () => {
    const source = $("#sources")
      .value.split(/\r?\n/)
      .map((s) => s.trim().replace(/^"|"$/g, ""))
      .find(Boolean);
    if (!source) throw new Error("Add a video path or URL first.");
    const button = $("#detect");
    button.disabled = true;
    button.textContent = "Checking…";
    try {
      const result = await api("/api/detect", { source }, { timeout: 120000 });
      state.detected = result;
      $("#detect-result").hidden = false;
      $("#detect-label").textContent = result.label;
      $("#detect-title").textContent = result.title || "";
      $("#detect-message").textContent = result.message;
      $("#detect-record").hidden = !result.can_record;
    } finally {
      button.disabled = false;
      button.textContent = "Check source";
    }
  }),
);
$("#detect-record-start").addEventListener(
  "click",
  safe(async () => {
    if (!state.detected?.can_record) throw new Error("Check a live stream first.");
    const project = await api("/api/record", {
      source: state.detected.source,
      settings: recordingSettings($("#detect-record")),
      options: newProjectOptions(),
    });
    $("#detect-result").hidden = true;
    $("#sources").value = "";
    state.detected = null;
    await selectProject(project.id);
    notice("Recording started. Chopify finds clips when it finishes.");
  }),
);
$("#record-start").addEventListener("click", safe(startRecording));
$("#record-stop").addEventListener(
  "click",
  safe(async () => {
    await api(`/api/projects/${state.id}/record-stop`, {});
    notice("Stopping safely. The recording is kept and then processed.");
  }),
);
$("#record-finalize").addEventListener(
  "click",
  safe(async () => {
    await api(`/api/projects/${state.id}/record-finalize`, {});
    notice("Joining the recorded parts…");
    await selectProject(state.id);
  }),
);
$("#cancel-job").addEventListener(
  "click",
  safe(async () => {
    if (!(await askCancelJob())) return;
    await api(`/api/projects/${state.id}/cancel`, {});
    notice("Cancelling…");
  }),
);
$("#settings-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target,
      values = Object.fromEntries(new FormData(form));
    for (const key of ["min_len", "max_len"]) values[key] = Number(values[key]);
    values.max_clips =
      values.max_clips === "" ? null : Number(values.max_clips);
    values.min_score =
      values.min_score === "" ? null : Number(values.min_score);
    values.preferred_len = (values.preferred_len || "").trim() || null;
    values.tighten = form.elements.tighten.checked;
    values.loudnorm = form.elements.loudnorm.checked;
    values.highlights = form.elements.highlights.checked;
    values.hinglish_ai = form.elements.hinglish_ai.checked;
    values.centers = [Number(values.center1), Number(values.center2)];
    delete values.center1;
    delete values.center2;
    values.split_ratio =
      values.split_ratio === "" ? null : Number(values.split_ratio);
    values.gameplay_x =
      values.gameplay_x === "" ? null : Number(values.gameplay_x);
    values.facecam = values.facecam_region
      ? JSON.parse(values.facecam_region)
      : null;
    delete values.facecam_region;
    values.llm = values.llm.trim() || null;
    values.search = null;
    values.semantic = null;
    const mode = $("#search-mode").value;
    if (mode !== "auto") {
      if (!$("#query").value.trim())
        throw new Error("Enter a topic or keywords.");
      values[mode] = $("#query").value.trim();
    }
    await api(`/api/projects/${state.id}/settings`, values);
    notice(
      "Settings saved. Find clips again for search changes, or export with your new style.",
    );
  }),
);
$("#brand-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.target));
    const name = values.name;
    delete values.name;
    for (const key of ["font_size", "margin", "logo_width"])
      values[key] = Number(values[key]);
    values.logo = values.logo.trim() || null;
    await api("/api/brands", { name, preset: values });
    await config();
    $("#brand-select").value = name;
    notice("Brand preset saved. Save settings to apply it to this project.");
  }),
);
$("#candidates").addEventListener("input", (event) => {
  const selected = event.target.dataset.select;
  if (selected) {
    event.target.checked
      ? state.selected.add(Number(selected))
      : state.selected.delete(Number(selected));
    updateSelection();
  }
  const field = event.target.dataset.field;
  if (field) {
    const i = Number(event.target.closest("[data-index]").dataset.index);
    state.detail.candidates[i][field] =
      field === "hook" ? event.target.value : Number(event.target.value);
  }
});
let stopAt = null;
async function play(start, end = null) {
  const player = $("#source-player");
  stopAt = end;
  player.currentTime = start;
  await player.play();
}
async function watchCandidate(index) {
  const candidate = state.detail.candidates[index];
  if (state.detail.playable_source) {
    state.previewFile = null;
    renderDetail();
    await play(candidate.start, candidate.end);
    return;
  }
  if (state.busy || state.pendingPreview)
    throw new Error("Wait for the current job to finish.");
  const before = new Set(
    state.detail.files
      .filter((file) => file.kind === "previews" && file.name.endsWith(".mp4"))
      .map((file) => file.name),
  );
  state.pendingPreview = { index, before };
  state.previewFile = null;
  renderDetail();
  $("#player-hint").textContent =
    "Rendering this clip from its downloaded source section…";
  try {
    await saveCandidates(false);
    await api(`/api/projects/${state.id}/run`, {
      action: "render",
      preview: true,
      pick: String(index + 1),
    });
  } catch (error) {
    state.pendingPreview = null;
    renderDetail();
    throw error;
  }
  state.detail.busy = true;
  state.detail.project.status = "queued";
  state.detail.project.stage = "render";
  updateStatus(state.detail);
  notice("Rendering a 480p preview from a downloaded section…");
  await refreshProjects();
}
function setPlayerLabel(file) {
  const label = $("#player-label");
  label.hidden = !file;
  if (!file) return;
  const kind = file.kind === "previews" ? "preview" : file.kind === "clips" ? "export" : "source";
  label.dataset.kind = kind;
  label.textContent =
    kind === "preview"
      ? `PREVIEW · 480p draft (not the final export) · ${file.name}`
      : kind === "export"
        ? `FINAL EXPORT · ${file.name}`
        : "SOURCE VIDEO";
  for (const card of document.querySelectorAll("#outputs [data-file-url]"))
    card.classList.toggle("playing", card.dataset.fileUrl === file.url);
}
// The one shared player: Watch previews and rendered clips load here.
function loadPreview(file) {
  state.previewFile = file;
  stopAt = null;
  const player = $("#source-player");
  if (player.getAttribute("src") !== file.url) player.src = file.url;
  player.hidden = false;
  $("#player-hint").hidden = true;
  setPlayerLabel(file);
  player.currentTime = 0;
  player.play().catch(() => {});
  updateCaptionOverlay(true);
}
$("#source-player").addEventListener("timeupdate", () => {
  if (stopAt !== null && $("#source-player").currentTime >= stopAt) {
    $("#source-player").pause();
    stopAt = null;
  }
  updateCaptionOverlay();
});
$("#source-player").addEventListener("seeked", () =>
  updateCaptionOverlay(true),
);
// The stage takes the shape of what is playing (style.css): a 9:16 Short
// gets a tall stage, a 16:9 clip the usual one; the file is never changed.
function setPlayerShape() {
  const player = $("#source-player");
  const ratio = player.videoHeight ? player.videoWidth / player.videoHeight : 0;
  player.closest(".player-wrap").dataset.shape =
    !ratio ? "" : ratio < 0.9 ? "portrait" : ratio > 1.1 ? "landscape" : "square";
}
$("#source-player").addEventListener("loadedmetadata", () => {
  setPlayerShape();
  updateCaptionOverlay(true);
});
window.addEventListener("resize", () => {
  state.captionKey = "";
  updateCaptionOverlay(true);
});
$("#candidates").addEventListener(
  "click",
  safe(async (event) => {
    const button = event.target.closest("[data-play]");
    if (button) {
      await watchCandidate(Number(button.dataset.play));
    }
  }),
);
$("#discovery-body").addEventListener(
  "click",
  safe(async (event) => {
    const button = event.target.closest("[data-add-review]");
    if (button) await addReviewCandidate(Number(button.dataset.addReview));
  }),
);
$("#transcript-words").addEventListener("input", (event) => {
  const field = event.target.dataset.wordField;
  if (field) {
    const i = Number(event.target.closest("[data-word]").dataset.word);
    state.words[i][field] =
      field === "word" ? event.target.value : Number(event.target.value);
  }
});
$("#transcript-words").addEventListener(
  "click",
  safe(async (event) => {
    const button = event.target.closest("[data-seek]");
    if (button) await play(state.words[Number(button.dataset.seek)].start);
  }),
);
$("#words-prev").addEventListener("click", () => {
  state.page--;
  renderWords();
});
$("#words-next").addEventListener("click", () => {
  state.page++;
  renderWords();
});
$("#candidates-prev").addEventListener("click", () => {
  state.candidatePage = Math.max(0, state.candidatePage - 1);
  renderDetail();
});
$("#candidates-next").addEventListener("click", () => {
  state.candidatePage++;
  renderDetail();
});
$("#select-all").addEventListener("click", () => {
  state.selected = new Set(state.detail.candidates.map((_, i) => i + 1));
  renderDetail();
});
$("#select-none").addEventListener("click", () => {
  state.selected.clear();
  renderDetail();
});
$("#show-clips").addEventListener("click", () => setTab("clips"));
$("#show-transcript").addEventListener("click", () => setTab("transcript"));
$("#show-captions").addEventListener("click", () => setTab("captions"));
$("#caption-form").addEventListener("input", () => syncCaption());
$("#caption-preset").addEventListener("change", (event) =>
  applyCaptionPreset(event.target.value),
);
$("#caption-presets").addEventListener("click", (event) => {
  const button = event.target.closest("[data-caption-preset]");
  if (button) applyCaptionPreset(button.dataset.captionPreset);
});
$("#caption-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const caption = captionFromForm();
    const style = $("#caption-preset").value;
    await api(`/api/projects/${state.id}/settings`, { caption, style });
    state.detail.project.options.caption = caption;
    state.detail.project.options.style = style;
    state.captionDraft = caption;
    markCaptionPreset(style);
    notice("Caption style saved for this project.");
  }),
);
$("#save-caption-preset").addEventListener(
  "click",
  safe(async () => {
    if (!state.detail) throw new Error("Select a project first.");
    const name = $("#caption-preset-name").value.trim();
    if (!name) throw new Error("Name the preset first.");
    await api("/api/brands", { name, preset: captionFromForm() });
    await config();
    $("#brand-select").value = name;
    notice(
      "Caption preset saved. Choose it under Brand preset, then Save settings.",
    );
  }),
);
$("#caption-preview").addEventListener(
  "click",
  safe(async () => {
    if (!state.detail?.transcript) throw new Error("Prepare the project first.");
    if (state.detail.playable_source === false)
      throw new Error(
        "Long sources have no full player. Use Watch on a clip to render and play its preview.",
      );
    const candidates = state.detail.candidates;
    const selected = [...state.selected].sort((a, b) => a - b);
    const clip = candidates[(selected[0] || 1) - 1] || candidates[0];
    setTab("captions");
    const start = clip ? Number(clip.start) : state.words[0]?.start || 0;
    await play(start, start + 5);
  }),
);
$("#prepare").addEventListener(
  "click",
  safe(() => run("prepare")),
);
$("#preview").addEventListener(
  "click",
  safe(() => run("render", true)),
);
$("#render").addEventListener(
  "click",
  safe(() => run("render")),
);
$("#save-candidates").addEventListener(
  "click",
  safe(() => saveCandidates()),
);
$("#save-transcript").addEventListener(
  "click",
  safe(async () => {
    await api(`/api/projects/${state.id}/transcript`, { words: state.words });
    notice("Caption edits saved. Export clips to apply them.");
  }),
);
let polling = false;
setInterval(async () => {
  if (polling) return;
  polling = true;
  try {
    await refreshProjects();
    if (state.id && state.busy) {
      const id = state.id,
        detail = await api(`/api/projects/${id}`);
      if (id !== state.id) return;
      const finished = !detail.busy;
      updateStatus(detail);
      if (finished) {
        const pending = state.pendingPreview;
        state.detail = detail;
        state.words = structuredClone(detail.transcript?.words || []);
        if (!pending) {
          state.selected = new Set(detail.candidates.map((_, i) => i + 1));
          state.candidatePage = 0;
        }
        let match = null;
        if (pending) {
          const previews = detail.files.filter(
            (file) => file.kind === "previews" && file.name.endsWith(".mp4"),
          );
          const fresh = previews.filter(
            (file) => !pending.before.has(file.name),
          );
          const prefix = `${String(pending.index + 1).padStart(3, "0")}-`;
          const failed =
            !!detail.project.error || (detail.render_errors || []).length > 0;
          match =
            fresh.find((file) => file.name.startsWith(prefix)) ||
            fresh[0] ||
            (!failed
              ? previews.find((file) => file.name.startsWith(prefix))
              : null) ||
            null;
          state.pendingPreview = null;
          state.previewFile = match;
        }
        renderDetail();
        if (pending) {
          if (match) {
            loadPreview(match);
            notice("Preview rendered from a downloaded source section.");
          } else {
            notice(
              detail.project.error ||
                "Preview finished, but no clip was produced.",
              true,
            );
          }
        } else {
          notice(
            detail.project.error || "Project ready for review.",
            !!detail.project.error,
          );
        }
      }
    }
    const conn = $("#connection");
    if (conn.classList.contains("offline") || !conn.querySelector(".dot")) {
      conn.classList.remove("offline");
      conn.innerHTML = '<span class="dot"></span> Local session';
    }
    $("#connection-banner").hidden = true;
  } catch (error) {
    $("#connection").classList.add("offline");
    $("#connection").textContent = "Connection lost · restart Studio";
    const banner = $("#connection-banner");
    banner.hidden = false;
    banner.textContent =
      error.kind === "network" || error.kind === "timeout"
        ? `${error.message} Your projects are safe on disk.`
        : `Studio reported a problem: ${error.message}`;
  } finally {
    polling = false;
  }
}, 2000);
async function route() {
  const hash = location.hash;
  if (hash === "#dashboard" || hash === "#projects") await showDashboard();
  else if (hash.startsWith("#campaigns")) await showCampaigns();
  else if (hash.startsWith("#share")) await showShare(hash.split("/")[1] || null);
  else if (hash.startsWith("#settings")) await showSettings();
  else if (state.view !== "project") await showHome();
}
safe(async () => {
  await config();
  await refreshProjects();
  await route();
})();

/* ------------------------------------------------------------------ YouTube
   Phase 5. Nothing uploads without the user pressing "Upload to YouTube…"
   and confirming. Tokens never reach the browser. */
const UPLOAD_LABELS = {
  draft: "Draft – not uploaded",
  queued: "Approved – waiting to upload",
  uploading: "Uploading",
  uploaded: "Uploaded",
  quota_wait: "Waiting for YouTube quota",
  failed: "Upload failed",
  needs_attention: "Needs attention",
  cancelled: "Withdrawn",
};
// The server derives the label from the saved state ("Retry scheduled",
// "Processing on YouTube"...); drafts and approvals keep their longer text.
const uploadLabel = (u) =>
  ["draft", "queued"].includes(u.state) ? UPLOAD_LABELS[u.state] : u.label || UPLOAD_LABELS[u.state] || u.state;
// Where an upload is, from the saved queue: never a guess that it is moving.
function uploadFacts(u) {
  const mb = (bytes) => (bytes / 1048576).toFixed(1);
  const facts = [];
  if (u.bytes_sent && u.status !== "published" && u.status !== "processing")
    facts.push(`${Math.floor((100 * u.bytes_sent) / u.size)}% (${mb(u.bytes_sent)} of ${mb(u.size)} MB)`);
  if (u.last_progress_at && u.upload_state !== "uploaded") facts.push(`last progress ${relTime(u.last_progress_at)}`);
  if (u.attempts > 1) facts.push(`attempt ${u.attempts}`);
  if (u.next_attempt) facts.push(`next try ${formatReset(u.next_attempt)}`);
  if (u.visibility) facts.push(`visible as ${u.visibility}${u.privacy && u.privacy !== u.visibility ? ` (you chose ${u.privacy})` : ""}`);
  else if (u.upload_state === "uploaded") facts.push("visibility not confirmed by YouTube yet");
  else if (u.privacy) facts.push(`will be ${u.privacy}`);
  return facts.join(" · ");
}
// Continue the same upload. One that may already be on YouTube is only sent
// again after the user looked; returns null when they cancel.
async function retryUpload(id, uploadState) {
  const body = {};
  if (uploadState === "needs_attention") {
    const link = await askDialog({ title: "Is this video on your channel?",
      body: "Open YouTube Studio → Content and look for it. If it is there, paste its link. If it is not there, leave the field empty.",
      confirmText: "Continue", input: { label: "Link of the video (empty if it is not there)" } });
    if (link === null) return null;
    if (link) return api(`/api/uploads/${id}/resolve`, { url: link });
    if (!(await askDialog({ title: "Upload it again?",
      body: "Only if the video is NOT on your channel, or it will be there twice. Chopify looks at the channel once more first.",
      confirmText: "It is not there: upload again", danger: true }))) return null;
    body.confirm_absent = true;
  }
  return api(`/api/uploads/${id}/retry`, body);
}
state.youtube = null;
state.publishEntry = null;

function uploadFor(name) {
  return (state.youtube?.uploads || []).find(
    (u) => u.name === name && u.state !== "cancelled",
  );
}
function publishControl(name) {
  const entry = uploadFor(name);
  const status = entry
    ? `<span class="upload-chip upload-${entry.state}">${escapeHTML(
        uploadLabel(entry),
      )}${entry.stage === "uploading" ? ` ${Math.round((entry.progress || 0) * 100)}%` : ""}</span>`
    : "";
  const link =
    entry?.url && entry.state === "uploaded"
      ? `<a href="${encodeURI(entry.url)}" target="_blank" rel="noopener">Open on YouTube ↗</a>`
      : "";
  return `<div class="publish-row">${status}${link}<button type="button" data-publish="${escapeHTML(name)}">${entry ? "Details" : "Publish…"}</button></div>`;
}
function formatReset(seconds) {
  const date = new Date(seconds * 1000);
  return date.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
}
function renderYouTube() {
  const yt = state.youtube;
  if (!yt) return;
  const account = yt.account;
  const signin = account.signin;
  let text;
  if (!account.client_configured)
    text = "Add your Google OAuth client file to connect a channel.";
  else if (account.connected)
    text = `Connected: ${account.channel?.title || "YouTube channel"}`;
  else text = "Not connected.";
  if (signin && signin.state !== "connected") text += ` ${signin.message}`;
  if (account.error) text += ` ${account.error}`;
  $("#yt-status").textContent = text;
  $("#yt-client-form").hidden = account.client_configured && account.connected;
  $("#yt-connect").hidden = !account.client_configured || account.connected;
  $("#yt-disconnect").hidden = !account.connected;
  $("#yt-settings-form").hidden = !account.connected;
  const usage = yt.usage;
  const blocked = {
    upload_quota: "YouTube's upload quota is used up for today.",
    app_limit: "Chopify's daily upload limit is reached.",
  }[usage.blocked_by];
  $("#yt-usage").innerHTML = account.connected
    ? [
        `<li><strong>${usage.uploads_left_today}</strong> upload(s) can start today${blocked ? ` – ${escapeHTML(blocked)}` : ""}</li>`,
        `<li>Chopify limit: ${usage.uploads_started} of ${usage.max_uploads_per_day} uploads started</li>`,
        `<li>YouTube upload quota: ${usage.upload_calls} of ${usage.upload_quota_calls} videos.insert calls (each attempt counts)</li>`,
        `<li>YouTube quota for other calls: ${usage.general_units} of ${usage.general_quota_units} units</li>`,
        `<li>All reset at midnight Pacific Time (${escapeHTML(formatReset(usage.resets_at))} your time)</li>`,
      ].join("")
    : "";
  const form = $("#yt-settings-form");
  if (!form.contains(document.activeElement))
    for (const key of ["max_uploads_per_day", "upload_quota_calls", "general_quota_units", "privacy"])
      form.elements[key].value = yt.settings[key];
  if (state.detail) renderOutputs(state.detail);
  if (state.publishEntry && $("#publish-dialog").open) {
    const fresh = (yt.uploads || []).find((u) => u.id === state.publishEntry.id);
    if (fresh) showPublishState(fresh);
  }
}
async function loadYouTube() {
  const query = state.id ? `?project=${encodeURIComponent(state.id)}` : "";
  state.youtube = await api(`/api/youtube${query}`);
  renderYouTube();
}
function youtubeActive() {
  const yt = state.youtube;
  return (
    !!yt &&
    (yt.account.signin?.state === "waiting" ||
      yt.worker_busy ||
      (yt.uploads || []).some((u) => ["queued", "uploading"].includes(u.state)))
  );
}
let youtubeTick = 0;
setInterval(async () => {
  youtubeTick += 1;
  if (!state.youtube || (!youtubeActive() && youtubeTick % 10)) return;
  try {
    await loadYouTube();
  } catch {
    /* polling errors are shown on the next action */
  }
}, 2000);

function metadataFromForm() {
  const form = $("#publish-form");
  return {
    title: form.elements.title.value.trim(),
    description: form.elements.description.value,
    hashtags: form.elements.hashtags.value.split(/\s+/).filter(Boolean),
    tags: form.elements.tags.value.split(",").map((t) => t.trim()).filter(Boolean),
    privacy: form.elements.privacy.value,
    category_id: form.elements.category_id.value,
    made_for_kids: form.elements.made_for_kids.checked,
  };
}
function fillPublishForm(entry) {
  const form = $("#publish-form");
  const meta = entry.metadata || {};
  const select = form.elements.category_id;
  select.innerHTML = Object.entries(state.youtube.categories)
    .map(([id, name]) => `<option value="${escapeHTML(id)}">${escapeHTML(name)}</option>`)
    .join("");
  const tagLine = (meta.hashtags || []).map((h) => "#" + h).join(" ");
  form.elements.title.value = meta.title || "";
  // the hashtag line is shown in its own field and re-added on save
  form.elements.description.value = (meta.description || "")
    .replace(tagLine, "")
    .trim();
  form.elements.hashtags.value = (meta.hashtags || []).join(" ");
  form.elements.tags.value = (meta.tags || []).join(", ");
  form.elements.privacy.value = meta.privacy || "private";
  select.value = meta.category_id || "22";
  form.elements.made_for_kids.checked = !!meta.made_for_kids;
  $("#publish-source").textContent =
    meta.source === "ai" ? "AI DRAFT" : meta.source === "rules" ? "SIMPLE DRAFT" : "EDITED";
  $("#publish-clip").textContent = entry.name + (meta.note ? ` · ${meta.note}` : "");
}
function showPublishState(entry) {
  state.publishEntry = entry;
  const locked = ["queued", "uploading", "uploaded", "needs_attention"].includes(entry.state);
  for (const el of $("#publish-form").elements)
    if (el.tagName !== "BUTTON") el.disabled = locked;
  let text = uploadLabel(entry);
  if (entry.error) text += `: ${entry.error}`;
  if (entry.state === "uploaded") text += ` → ${entry.url}`;
  if (entry.next_attempt)
    text += ` (next try ${formatReset(entry.next_attempt)})`;
  $("#publish-state").textContent = text;
  const bar = $("#publish-progress");
  bar.hidden = !["uploading", "queued"].includes(entry.state);
  bar.value = entry.progress || 0;
  $("#publish-approve").hidden = locked;
  $("#publish-regenerate").hidden = locked;
  $("#publish-save").hidden = locked;
  $("#publish-retry").hidden =
    !["failed", "quota_wait", "needs_attention"].includes(entry.state) && !(entry.state === "queued" && entry.next_attempt);
  $("#publish-cancel").hidden = !["draft", "queued", "failed", "quota_wait"].includes(entry.state);
}
// The one YouTube upload dialog, from a project's clips or from Share & Export.
async function openPublish(name, regenerate = false, projectId = state.id) {
  if (!state.youtube) await loadYouTube();
  notice(regenerate ? "Writing title and description…" : "Preparing metadata…");
  const entry = await api(`/api/projects/${projectId}/publish`, { clip: name, regenerate });
  fillPublishForm(entry);
  showPublishState(entry);
  const dialog = $("#publish-dialog");
  if (!dialog.open) dialog.showModal();
  await loadYouTube();
}
$("#outputs").addEventListener(
  "click",
  safe(async (event) => {
    const button = event.target.closest("[data-publish]");
    if (button) await openPublish(button.dataset.publish);
    const share = event.target.closest("[data-share-clip]");
    if (share) await showShare(state.id, share.dataset.shareClip);
  }),
);
$("#share-project-open").addEventListener(
  "click",
  safe(() => showShare(state.id)),
);
$("#publish-close").addEventListener("click", () => $("#publish-dialog").close());
$("#publish-dialog").addEventListener("close", () => {
  if (state.view === "share") refreshShare().catch(() => {});
});
$("#publish-regenerate").addEventListener(
  "click",
  safe(async () => {
    const entry = await api(`/api/uploads/${state.publishEntry.id}/regenerate`, {});
    fillPublishForm(entry);
    showPublishState(entry);
  }),
);
$("#publish-save").addEventListener(
  "click",
  safe(async () => {
    const entry = await api(`/api/uploads/${state.publishEntry.id}/metadata`, {
      metadata: metadataFromForm(),
    });
    fillPublishForm(entry);
    showPublishState(entry);
    notice("Draft saved. Nothing was uploaded.");
  }),
);
$("#publish-approve").addEventListener(
  "click",
  safe(async () => {
    const meta = metadataFromForm();
    const channel = state.youtube?.account?.channel?.title || "your channel";
    const ok = await askDialog({
      title: `Upload to ${channel} as ${meta.privacy.toUpperCase()}?`,
      body: `"${meta.title}" will be sent to YouTube with visibility ${meta.privacy}.`,
      confirmText: "Upload",
    });
    if (!ok) return;
    const entry = await api(`/api/uploads/${state.publishEntry.id}/approve`, {
      metadata: meta,
      confirm: true,
    });
    showPublishState(entry);
    notice("Approved. Uploading in the background.");
    await loadYouTube();
  }),
);
$("#publish-retry").addEventListener(
  "click",
  safe(async () => {
    const entry = await retryUpload(state.publishEntry.id, state.publishEntry.state);
    if (!entry) return;
    showPublishState(entry);
    await loadYouTube();
  }),
);
$("#publish-cancel").addEventListener(
  "click",
  safe(async () => {
    showPublishState(await api(`/api/uploads/${state.publishEntry.id}/cancel`, {}));
    await loadYouTube();
  }),
);
$("#yt-client-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    await api("/api/youtube/client", { path: event.target.elements.path.value });
    event.target.reset();
    notice("Client file added. Now connect your channel.");
    await loadYouTube();
  }),
);
$("#yt-connect").addEventListener(
  "click",
  safe(async () => {
    await api("/api/youtube/connect", {});
    notice("Finish signing in in the browser tab that opened.");
    await loadYouTube();
  }),
);
$("#yt-disconnect").addEventListener(
  "click",
  safe(async () => {
    if (!(await askDialog({ title: "Disconnect YouTube?",
      body: "Chopify will revoke its access. Upload history is kept.",
      confirmText: "Disconnect", danger: true }))) return;
    await api("/api/youtube/disconnect", {});
    notice("YouTube disconnected.");
    await loadYouTube();
  }),
);
$("#yt-settings-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target;
    await api("/api/youtube/settings", {
      settings: {
        max_uploads_per_day: Number(form.elements.max_uploads_per_day.value),
        upload_quota_calls: Number(form.elements.upload_quota_calls.value),
        general_quota_units: Number(form.elements.general_quota_units.value),
        privacy: form.elements.privacy.value,
      },
    });
    notice("Upload settings saved.");
    await loadYouTube();
  }),
);

// ------------------------------------------------------------------
// Phase 6: automation dashboard (overview of every project and queue).
// ------------------------------------------------------------------
const STAGES = ["source", "transcribe", "discover", "select", "render", "upload"];
const STAGE_WORDS = {
  done: "done",
  active: "running",
  failed: "failed",
  pending: "not yet",
};
function relTime(seconds) {
  if (!seconds) return "";
  const delta = Date.now() / 1000 - seconds;
  if (delta < 60) return "just now";
  if (delta < 3600) return `${Math.round(delta / 60)} min ago`;
  if (delta < 86400) return `${Math.round(delta / 3600)} h ago`;
  return new Date(seconds * 1000).toLocaleDateString();
}
function dashCard(label, value, detail, tone = "") {
  return `<div class="dash-card ${tone}"><span>${escapeHTML(label)}</span><strong>${escapeHTML(String(value))}</strong><small>${escapeHTML(detail || "")}</small></div>`;
}
function renderOverview(data) {
  state.overview = data;
  const rows = data.projects;
  const failed = rows.filter((p) => ["failed", "interrupted"].includes(p.status));
  const running = data.jobs.active.filter((j) => j.state === "running");
  const queued = data.jobs.active.filter((j) => j.state === "queued");
  const up = data.uploads.counts || {};
  const usage = data.uploads.usage || {};
  $("#dash-cards").innerHTML = [
    dashCard("Running", running.length, running.map((j) => j.kind).join(", ") || "idle", running.length ? "live" : ""),
    dashCard("Queued", queued.length, data.jobs.paused.process ? "processing paused" : "waiting their turn", data.jobs.paused.process ? "warn" : ""),
    dashCard("Needs attention", failed.length, failed.length ? "see the red stages below" : "nothing failed", failed.length ? "bad" : ""),
    dashCard("Uploaded", up.uploaded || 0, `${up.queued || 0} approved · ${up.draft || 0} drafts`),
    dashCard("Uploads left today", usage.uploads_left_today ?? "–", data.jobs.paused.uploads ? "uploads paused" : `resets ${usage.resets_at ? formatReset(usage.resets_at) : ""}`, data.jobs.paused.uploads ? "warn" : ""),
    dashCard("New sources today", `${data.usage.new_sources}/${data.usage.limit}`, "from channel monitoring"),
  ].join("");
  $("#dash-project-count").textContent = `${rows.length} PROJECT${rows.length === 1 ? "" : "S"}`;
  renderDashRows();
  const pausedP = data.jobs.paused.process;
  const pausedU = data.jobs.paused.uploads;
  const pp = $("#dash-pause-processing");
  pp.textContent = pausedP ? "▶ Resume processing" : "❚❚ Pause processing";
  pp.setAttribute("aria-pressed", String(pausedP));
  pp.classList.toggle("primary", pausedP);
  const pu = $("#dash-pause-uploads");
  pu.textContent = pausedU ? "▶ Resume uploads" : "❚❚ Pause uploads";
  pu.setAttribute("aria-pressed", String(pausedU));
  pu.classList.toggle("primary", pausedU);
  // uploads
  const active = data.uploads.active || [];
  $("#dash-upload-summary").textContent = `${active.length} IN QUEUE`;
  $("#dash-uploads").innerHTML = active.length
    ? active
        .map(
          (u) =>
            `<li><span class="upload-chip upload-${escapeHTML(u.state)}">${escapeHTML(uploadLabel(u))}${u.stage === "uploading" ? ` ${Math.round((u.progress || 0) * 100)}%` : ""}</span> <span>${escapeHTML(u.metadata?.title || u.name)}</span>${u.error ? `<small class="dash-error">${escapeHTML(u.error)}</small>` : ""}<button type="button" class="link" data-dash-open="${escapeHTML(u.project_id)}">Open</button></li>`,
        )
        .join("")
    : `<li class="muted">No approved uploads waiting.</li>`;
  // jobs
  const jobs = [...data.jobs.active, ...data.jobs.recent].slice(0, 12);
  $("#dash-job-summary").textContent = `${data.jobs.active.length} ACTIVE`;
  $("#dash-jobs").innerHTML = jobs.length
    ? jobs
        .map(
          (j) =>
            `<li><span class="job-state job-${escapeHTML(j.state)}">${escapeHTML(j.waiting ? "paused" : j.state)}</span> <span>${escapeHTML(j.kind)} · ${escapeHTML(j.project_id)}</span><small class="muted">${escapeHTML(relTime(j.finished || j.started || j.created))}</small>${j.error ? `<small class="dash-error">${escapeHTML(j.error)}</small>` : ""}</li>`,
        )
        .join("")
    : `<li class="muted">No jobs since Studio started.</li>`;
  // monitoring + settings
  const s = data.settings;
  $("#dash-monitor-state").textContent = s.monitor_enabled
    ? data.monitor_next
      ? `ON · NEXT ${new Date(data.monitor_next * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
      : "ON"
    : "OFF";
  $("#dash-channels").innerHTML = data.channels.length
    ? data.channels
        .map(
          (c) =>
            `<li><span>${escapeHTML(c.label || c.url)}</span><small class="muted">${escapeHTML(c.last_check ? `checked ${relTime(c.last_check)} · ${c.found || 0} found` : "not checked yet")}</small>${c.inactive ? `<small class="dash-error">Inactive: ${escapeHTML(c.inactive_reason || "")}</small>` : c.own ? `<small class="muted">Your channel · official YouTube Data API · <a href="${escapeHTML(c.url)}" target="_blank" rel="noopener">open on YouTube</a></small>` : ""}${c.last_error ? `<small class="dash-error">${escapeHTML(c.last_error)}</small>` : ""}<button type="button" class="link" data-remove-channel="${escapeHTML(c.id)}">Remove</button></li>`,
        )
        .join("")
    : `<li class="muted">No channels monitored.</li>`;
  $("#dash-usage").textContent = `${data.usage.left} NEW SOURCES LEFT TODAY`;
  const form = $("#dash-settings-form");
  if (!form.contains(document.activeElement) && document.activeElement?.form !== form) {
    for (const input of form.elements) {
      if (!input.name) continue;
      const value = input.name === "aspect" ? s.new_project_options?.aspect || "9:16" : s[input.name];
      if (input.type === "checkbox") input.checked = !!value;
      else if (value !== undefined) input.value = value;
    }
  }
  // events
  $("#dash-events").innerHTML = data.events.length
    ? data.events
        .map(
          (e) =>
            `<li class="event-${escapeHTML(e.level)}"><time>${escapeHTML(new Date(e.time * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }))}</time><span>${escapeHTML(e.message)}${e.advice ? ` <em>${escapeHTML(e.advice)}</em>` : ""}</span>${e.project_id ? `<button type="button" class="link" data-dash-open="${escapeHTML(e.project_id)}">${escapeHTML(e.project_id)}</button>` : ""}</li>`,
        )
        .join("")
    : `<li class="muted">Nothing has happened yet.</li>`;
  updateDashBadge(data);
}
// Projects: search, status filter and sort happen in the page (no request).
const DASH_FILTERS = {
  all: () => true,
  active: (p) => p.busy || ["queued", "running", "recording"].includes(p.status),
  review: (p) => p.status === "review",
  complete: (p) => p.status === "complete",
  attention: (p) => ["failed", "interrupted", "cancelled"].includes(p.status),
};
const DASH_SORTS = {
  updated: (a, b) => (b.updated || b.created || 0) - (a.updated || a.created || 0),
  created: (a, b) => (b.created || 0) - (a.created || 0),
  title: (a, b) => dashName(a).localeCompare(dashName(b), undefined, { sensitivity: "base" }),
  clips: (a, b) => (b.clips || 0) - (a.clips || 0),
};
function renderDashRows() {
  const rows = state.overview?.projects || [];
  const query = $("#dash-search").value.trim().toLowerCase();
  const filter = DASH_FILTERS[$("#dash-filter").value] || DASH_FILTERS.all;
  const shown = rows
    .filter((p) => filter(p) && (!query || [dashName(p), p.title, p.source, p.id].some((v) => String(v || "").toLowerCase().includes(query))))
    .sort(DASH_SORTS[$("#dash-sort").value] || DASH_SORTS.updated);
  $("#dash-result-count").textContent = rows.length && shown.length !== rows.length ? `${shown.length} of ${rows.length} shown` : "";
  const markup = !rows.length
    ? `<tr><td colspan="9" class="muted">No projects yet. Paste a video on Home or monitor a channel to start one.</td></tr>`
    : shown.length
      ? shown.map(dashRow).join("")
      : `<tr><td colspan="9" class="muted">No projects match. Clear the search or choose another status.</td></tr>`;
  if (state.dashMarkup !== markup) {
    $("#dash-rows").innerHTML = markup;
    state.dashMarkup = markup;
  }
}
// Projects as a grid of cards (default) or as the detailed table.
function setDashLayout(layout) {
  const grid = layout !== "list";
  $("#dash-projects").classList.toggle("is-grid", grid);
  for (const b of document.querySelectorAll("[data-dash-layout]"))
    b.setAttribute("aria-pressed", String((b.dataset.dashLayout === "grid") === grid));
  try {
    localStorage.setItem("chopify.dashLayout", grid ? "grid" : "list");
  } catch {}
}
for (const b of document.querySelectorAll("[data-dash-layout]"))
  b.addEventListener("click", () => setDashLayout(b.dataset.dashLayout));
let savedDashLayout = "grid";
try {
  savedDashLayout = localStorage.getItem("chopify.dashLayout") || "grid";
} catch {}
setDashLayout(savedDashLayout);
for (const id of ["#dash-search", "#dash-filter", "#dash-sort"])
  $(id).addEventListener(id === "#dash-search" ? "input" : "change", () => renderDashRows());
// The project's name as Home and the sidebar show it (your own title when you
// renamed it); the source title stays available as a tooltip.
function dashName(p) {
  return String(p.display_title || p.title || p.source || p.id);
}
function projectTone(status) {
  if (["failed", "interrupted", "cancelled"].includes(status)) return "bad";
  if (["queued", "running", "recording"].includes(status)) return "live";
  if (status === "complete") return "done";
  return status === "review" ? "review" : "";
}
function dashRow(p) {
  const stages = STAGES.map((stage) => {
    const status = p.pipeline[stage];
    let extra = "";
    if (p.progress && p.progress.stage === stage && status === "active")
      extra = `<progress class="mini-bar" max="100" value="${Math.round(p.progress.fraction * 100)}" title="${escapeHTML(p.progress.detail || "")}">${Math.round(p.progress.fraction * 100)}%</progress>`;
    if (stage === "render" && p.clips)
      extra = `<small>${p.clips}${p.legacy_captions ? ` · ${p.legacy_captions} need re-export for Hinglish captions` : ""}</small>`;
    return `<td data-label="${escapeHTML(stage)}"><i class="stage-dot ${status}" title="${stage}: ${STAGE_WORDS[status] || status}"></i><span class="sr-only">${stage}: ${STAGE_WORDS[status] || status}</span>${extra}</td>`;
  }).join("");
  const canRetry = ["failed", "interrupted", "cancelled"].includes(p.status);
  const diagnosis = p.diagnosis
    ? `<div class="dash-diagnosis"><strong>Failed at ${escapeHTML(p.diagnosis.stage)}:</strong> ${escapeHTML(p.diagnosis.problem)} <span>${escapeHTML(p.diagnosis.advice)}</span></div>`
    : "";
  const name = dashName(p);
  const source = p.title && p.title !== name ? ` title="Source: ${escapeHTML(p.title)}"` : "";
  return `<tr class="${canRetry ? "row-bad" : ""}"><th scope="row"><div class="proj-cell">${projectThumb(p, name, projectTone(p.status))}<div class="proj-text"><button type="button" class="link dash-name" data-dash-open="${escapeHTML(p.id)}"${source}>${escapeHTML(name)}</button><small class="muted">${escapeHTML(p.id)} · ${escapeHTML(relTime(p.updated))}${p.clips ? ` · <span class="proj-clips">${p.clips} clip${p.clips === 1 ? "" : "s"}</span>` : ""}</small>${diagnosis}</div></div></th>${stages}<td><span class="status-chip status-${escapeHTML(p.status)}">${escapeHTML(p.status)}</span><small class="muted">${escapeHTML(p.stage || "")}</small></td><td class="dash-actions">${canRetry ? `<button type="button" data-dash-retry="${escapeHTML(p.id)}">Retry</button>` : ""}${p.busy ? `<button type="button" data-dash-cancel="${escapeHTML(p.id)}">Cancel</button>` : ""}</td></tr>`;
}
function updateDashBadge(data) {
  const bad = data.projects.filter((p) => ["failed", "interrupted"].includes(p.status)).length;
  const badge = $("#dash-badge");
  badge.hidden = !bad;
  badge.textContent = bad ? String(bad) : "";
}
// The overview feeds Projects (pipeline, jobs, uploads, activity), Home
// (channel monitoring) and Settings (automation). Each view also loads its
// own panels: Home the live sessions and video discovery, Settings AI and
// storage.
async function loadOverview() {
  renderOverview(await api("/api/overview"));
  state.overviewAt = Date.now();
  if (state.view === "new") {
    await loadLive().catch((error) => notice(`Live sessions unavailable: ${error.message}`, true));
    await loadWatchlist().catch(() => {});
  }
}
async function loadSettingsPanels() {
  await loadAI().catch((error) => aiShow(`AI settings unavailable: ${error.message}`, true));
  await loadStorage().catch((error) =>
    showStorageResult(`Storage information unavailable: ${error.message}`, true),
  );
}
async function showDashboard() {
  if (location.hash !== "#dashboard") history.replaceState(null, "", "#dashboard");
  state.id = null;
  showView("dashboard");
  await loadOverview();
  await refreshProjects();
}
// Settings show one section at a time (side navigation); every section and
// control stays in the page, and #settings/<section> links straight to one.
function settingsSection(id = null) {
  const sections = [...document.querySelectorAll("[data-settings-section]")];
  const target =
    sections.find((s) => s.id === id) ||
    sections.find((s) => s.id === state.settingsSection) ||
    sections[0];
  state.settingsSection = target.id;
  for (const s of sections) s.hidden = s !== target;
  let label = "";
  for (const b of document.querySelectorAll("[data-settings-jump]")) {
    const on = b.dataset.settingsJump === target.id;
    if (on) {
      b.setAttribute("aria-current", "true");
      label = b.textContent.trim();
    } else b.removeAttribute("aria-current");
  }
  const hash = `#settings/${target.id}`;
  if (state.view === "settings" && location.hash !== hash) history.replaceState(null, "", hash);
  if (state.view === "settings")
    setCrumbs([{ label: "Home", goto: "home" }, { label: "Settings", goto: "settings" }, { label }]);
  return target;
}
async function showSettings(section = null) {
  if (!location.hash.startsWith("#settings")) history.replaceState(null, "", "#settings");
  state.id = null;
  showView("settings");
  settingsSection(section || location.hash.split("/")[1] || null);
  await Promise.all([
    loadOverview(),
    loadSettingsPanels(),
    loadYouTube().catch((error) => notice(`YouTube status unavailable: ${error.message}`, true)),
    loadPublishingSettings().catch((error) => notice(`Publishing accounts unavailable: ${error.message}`, true)),
  ]);
}
$("#open-dashboard").addEventListener("click", safe(() => showDashboard()));
$("#open-settings").addEventListener("click", safe(() => showSettings()));
document.querySelector(".settings-nav").addEventListener("click", (event) => {
  const jump = event.target.closest("[data-settings-jump]");
  if (!jump) return;
  settingsSection(jump.dataset.settingsJump);
  jump.scrollIntoView({ block: "nearest", inline: "nearest" });
  const top = document.querySelector(".settings-sections").getBoundingClientRect().top;
  if (top < 0) window.scrollTo({ top: window.scrollY + top - 80 });
});
$("#dash-refresh").addEventListener("click", safe(loadOverview));
$("#dash-pause-processing").addEventListener(
  "click",
  safe(async () => {
    const paused = !state.overview?.jobs.paused.process;
    await api("/api/automation/pause", { target: "processing", paused });
    notice(paused ? "Processing paused. The running job finishes; nothing new starts." : "Processing resumed.");
    await loadOverview();
  }),
);
$("#dash-pause-uploads").addEventListener(
  "click",
  safe(async () => {
    const paused = !state.overview?.jobs.paused.uploads;
    await api("/api/automation/pause", { target: "uploads", paused });
    notice(paused ? "Uploads paused. An upload in progress finishes; approved clips wait." : "Uploads resumed.");
    await loadOverview();
  }),
);
// Delegated for every view: project links, retries and channels appear on
// Projects, Home and Settings.
document.querySelector("main").addEventListener(
  "click",
  safe(async (event) => {
    const go = event.target.closest("[data-goto]");
    if (go) return go.dataset.gotoArg ? goto(go.dataset.goto, go.dataset.gotoArg) : goto(go.dataset.goto);
    const open = event.target.closest("[data-dash-open]");
    if (open) return selectProject(open.dataset.dashOpen);
    const retry = event.target.closest("[data-dash-retry]");
    if (retry) {
      await api(`/api/projects/${retry.dataset.dashRetry}/retry`, {});
      notice("Queued again. Finished stages are reused.");
      return loadOverview();
    }
    const cancel = event.target.closest("[data-dash-cancel]");
    if (cancel) {
      if (!(await askCancelJob())) return;
      await api(`/api/projects/${cancel.dataset.dashCancel}/cancel`, {});
      notice("Cancelling…");
      return loadOverview();
    }
    const remove = event.target.closest("[data-remove-channel]");
    if (remove) {
      if (!(await askDialog({ title: "Stop monitoring this channel?",
        body: "Chopify stops checking it for new videos. Projects already made are kept.",
        confirmText: "Stop monitoring", danger: true }))) return;
      await api(`/api/automation/channels/${remove.dataset.removeChannel}/remove`, {});
      return loadOverview();
    }
  }),
);
$("#dash-channel-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    await api("/api/automation/channels", {
      url: $("#dash-channel-url").value.trim(),
      label: $("#dash-channel-label").value.trim(),
    });
    $("#dash-channel-url").value = "";
    $("#dash-channel-label").value = "";
    notice("Channel added. Its existing videos are skipped; new ones become projects.");
    await loadOverview();
  }),
);
$("#dash-check-now").addEventListener(
  "click",
  safe(async () => {
    await api("/api/automation/check", {});
    notice("Checking channels in the background…");
    setTimeout(() => loadOverview().catch(() => {}), 4000);
  }),
);
$("#dash-settings-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target;
    const current = state.overview?.settings || {};
    const settings = {
      monitor_enabled: form.elements.monitor_enabled.checked,
      record_live: form.elements.record_live.checked,
      resume_after_restart: form.elements.resume_after_restart.checked,
      monitor_interval_minutes: Number(form.elements.monitor_interval_minutes.value),
      max_new_sources_per_day: Number(form.elements.max_new_sources_per_day.value),
      new_source_action: form.elements.new_source_action.value,
      new_project_options: { ...(current.new_project_options || {}), aspect: form.elements.aspect.value },
    };
    await api("/api/automation/settings", { settings });
    notice("Automation settings saved.");
    await loadOverview();
  }),
);
let dashPolling = false;
setInterval(async () => {
  if (dashPolling) return;
  dashPolling = true;
  try {
    if (state.view === "dashboard" || state.view === "new") await loadOverview();
    else if (!state.overview || Date.now() - (state.overviewAt || 0) > 15000) {
      state.overviewAt = Date.now();
      updateDashBadge(await api("/api/overview"));
    }
  } catch (error) {
    /* shown by the main poller */
  } finally {
    dashPolling = false;
  }
}, 3000);

// ------------------------------------------------------------- storage
function formatSize(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(2)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${Math.round(n / 1024)} KB`;
}
function uploadBadge(state) {
  return state === "uploaded" ? "UPLOADED" : "NOT UPLOADED";
}
async function loadStorage() {
  const data = await api("/api/storage", undefined, { timeout: 60000 });
  state.storage = data;
  const t = data.totals;
  const cards = [
    ["Used by Chopify", data.chopify_bytes],
    ["Final clips (kept)", t.final_clips],
    ["Source media", t.source_media],
    ["Temporary + previews", t.temporary + t.previews],
    ["Transcripts + AI caches", t.transcripts_ai],
    ["Safe to reclaim now", data.reclaimable_bytes],
    ["Free on this drive", data.disk_free],
  ];
  $("#storage-cards").innerHTML = cards
    .map(
      ([label, value]) =>
        `<div class="dash-card"><span>${escapeHTML(label)}</span><strong>${value == null ? "–" : formatSize(value)}</strong></div>`,
    )
    .join("");
  $("#storage-clean-all").disabled = !data.eligible.length;
  $("#storage-rows").innerHTML = data.projects
    .map((row) => {
      const supporting = row.total_bytes - row.totals.final_clips - row.totals.kept_metadata;
      const cleaned = row.last_cleanup?.state === "done";
      const status = row.eligible
        ? "Eligible"
        : cleaned && !supporting
          ? `Cleaned (${formatSize(row.last_cleanup.total_bytes_freed)} freed)`
          : escapeHTML(row.reasons[0] || "Not eligible");
      return `<tr data-storage="${escapeHTML(row.project_id)}"><td>${escapeHTML(String(row.title || row.project_id).slice(0, 60))}<br><small>${escapeHTML(row.project_id)}${row.auto_cleanup ? " · auto" : ""}</small></td><td>${formatSize(row.total_bytes)}</td><td>${row.clips.length} · ${formatSize(row.totals.final_clips)}</td><td>${formatSize(supporting)}</td><td title="${escapeHTML(row.reasons.join("; "))}">${status}</td><td><button type="button" data-clean="${escapeHTML(row.project_id)}" ${row.eligible ? "" : "disabled"}>Clean up</button> <button type="button" data-delete-project="${escapeHTML(row.project_id)}" ${row.clips.length ? "" : "disabled"}>Delete clips…</button></td></tr>`;
    })
    .join("");
}
function showStorageResult(text, error = false) {
  const out = $("#storage-result");
  out.hidden = false;
  out.textContent = text;
  out.classList.toggle("error", error);
}
async function cleanUp(projectId) {
  const result = await api(
    "/api/storage/cleanup",
    projectId ? { project_id: projectId } : {},
    { timeout: 300000 },
  );
  if (projectId && !result.cleaned)
    showStorageResult(`Not cleaned: ${result.reasons.join("; ")}`, true);
  else if (projectId)
    showStorageResult(
      `Deleted ${result.files_deleted} supporting files, recovered ${formatSize(result.bytes_freed)}. Final clips kept.`,
    );
  else
    showStorageResult(
      `${result.projects_cleaned} project(s) cleaned: ${result.files_deleted} files deleted, ${formatSize(result.bytes_freed)} recovered. Final clips kept.`,
    );
  await loadStorage();
}
// Two steps: the server lists exactly what would go, the user confirms that
// list, and only then is the same list deleted.
async function deleteClips(projectId, names) {
  if (!names.length) throw new Error("Select the clips to delete.");
  const plan = await api(`/api/projects/${projectId}/delete-clips`, {
    files: names,
    confirm: false,
  });
  if (plan.blocked.length)
    throw new Error(`Cancel the upload first: ${plan.blocked.join(", ")}`);
  $("#delete-summary").textContent =
    `${plan.clips.length} clip(s), ${formatSize(plan.bytes)} will be released: ` +
    `${plan.uploaded} uploaded, ${plan.not_uploaded} NOT uploaded.`;
  $("#delete-list").innerHTML = plan.clips
    .map(
      (c) =>
        `<li class="${c.upload_state === "uploaded" ? "uploaded" : "not-uploaded"}"><strong>${uploadBadge(c.upload_state)}</strong> ${escapeHTML(c.name)} · ${formatSize(c.bytes)}<br><small>${c.files.map(escapeHTML).join(", ")}</small></li>`,
    )
    .join("");
  const dialog = $("#delete-dialog");
  $("#delete-confirm").checked = false;
  $("#delete-go").disabled = true;
  const choice = await new Promise((resolve) => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue), { once: true });
    dialog.showModal();
  });
  if (choice !== "delete" || !$("#delete-confirm").checked) {
    notice("Nothing was deleted.");
    return null;
  }
  const result = await api(`/api/projects/${projectId}/delete-clips`, {
    files: names,
    confirm: true,
    confirmed: plan.clips.map((c) => c.name),
  });
  notice(`Deleted ${result.files_deleted} file(s), released ${formatSize(result.bytes_freed)}.`);
  return result;
}
$("#delete-confirm").addEventListener("change", (event) => {
  $("#delete-go").disabled = !event.target.checked;
});
$("#storage-refresh").addEventListener("click", safe(loadStorage));
$("#storage-clean-all").addEventListener("click", safe(() => cleanUp(null)));
$("#storage-rows").addEventListener(
  "click",
  safe(async (event) => {
    const clean = event.target.closest("[data-clean]");
    if (clean) return cleanUp(clean.dataset.clean);
    const del = event.target.closest("[data-delete-project]");
    if (del) {
      const row = state.storage.projects.find((p) => p.project_id === del.dataset.deleteProject);
      if (await deleteClips(row.project_id, row.clips.map((c) => c.name))) await loadStorage();
    }
  }),
);
function selectedClipNames() {
  return [...document.querySelectorAll("#outputs [data-clip-select]:checked")].map(
    (el) => el.dataset.clipSelect,
  );
}
async function deleteFromProject(names) {
  if (await deleteClips(state.id, names)) await selectProject(state.id);
}
$("#delete-selected-clips").addEventListener(
  "click",
  safe(() => deleteFromProject(selectedClipNames())),
);
$("#delete-all-clips").addEventListener(
  "click",
  safe(() =>
    deleteFromProject(
      state.detail.files
        .filter((f) => f.kind === "clips" && f.name.endsWith(".mp4"))
        .map((f) => f.name),
    ),
  ),
);

$("#outputs").addEventListener(
  "click",
  safe(async (event) => {
    const play = event.target.closest("[data-load-file]");
    if (play) {
      const file = state.detail.files.find((f) => f.url === play.dataset.loadFile);
      if (file) {
        loadPreview(file);
        $("#source-player").scrollIntoView({ block: "nearest" });
      }
      return;
    }
    const del = event.target.closest("[data-delete-clip]");
    if (del) await deleteFromProject([del.dataset.deleteClip]);
  }),
);

// Selected vs queued vs rendering vs rendered vs failed, never mixed up.
function renderClipCounts(detail) {
  const out = $("#clip-counts");
  const c = detail.clip_counts;
  out.hidden = !c;
  if (!c) return;
  const selected = state.selected ? state.selected.size : c.selected;
  const parts = [`${selected ?? 0} selected`];
  if (c.queued) parts.push(`${c.queued} queued for export`);
  if (c.rendering) parts.push(`${c.rendering} rendering now`);
  parts.push(`${c.rendered} exported`);
  if (c.failed) parts.push(`${c.failed} failed`);
  if (c.previews) parts.push(`${c.previews} preview draft(s)`);
  out.textContent = parts.join(" · ");
}

// ------------------------------------------------------------------ AI
const CAPABILITY_LABELS = {
  transcribe: "Transcription",
  generate: "Text & JSON (clip judging, titles)",
  vision: "Image analysis",
};
function aiShow(text, error = false) {
  const out = $("#ai-result");
  out.hidden = false;
  out.textContent = text;
  out.classList.toggle("error", error);
}
function aiModelOptions(provider, capability, current) {
  const models = (provider?.models || []).filter((m) =>
    m.capabilities.includes(capability),
  );
  const ids = models.map((m) => m.id);
  if (current && !ids.includes(current)) ids.push(current);
  return ids
    .map((id) => {
      const m = models.find((x) => x.id === id);
      const price = m ? ` · ${m.pricing}` : "";
      return `<option value="${escapeHTML(id)}" ${id === current ? "selected" : ""}>${escapeHTML(id + price)}</option>`;
    })
    .join("");
}
function renderAI(data) {
  state.ai = data;
  const s = data.settings;
  const form = $("#ai-mode-form");
  form.elements.free_only.checked = s.free_only;
  form.elements.paid_calls.checked = s.paid_calls;
  form.elements.daily_paid_budget_usd.value = s.daily_paid_budget_usd;
  form.elements.monthly_paid_budget_usd.value = s.monthly_paid_budget_usd;
  form.elements.local_fallback.checked = s.local_fallback;
  const env = data.env;
  const lim = env.limits;
  // .env sets the ceilings: Studio can be stricter, never looser.
  form.elements.free_only.disabled = lim.free_only;
  form.elements.paid_calls.disabled = !lim.paid_calls;
  form.elements.daily_paid_budget_usd.max = lim.daily_paid_budget_usd;
  form.elements.monthly_paid_budget_usd.max = lim.monthly_paid_budget_usd;
  form.elements.daily_paid_budget_usd.disabled = lim.daily_paid_budget_usd <= 0;
  form.elements.monthly_paid_budget_usd.disabled = lim.monthly_paid_budget_usd <= 0;
  const locks = [
    lim.free_only ? `free-only is required by ${env.vars.free_only}=true` : "",
    lim.paid_calls ? "" : `paid calls are off by ${env.vars.paid_calls}=false`,
    `budgets at most $${lim.daily_paid_budget_usd}/day and $${lim.monthly_paid_budget_usd}/month`,
  ].filter(Boolean);
  const legacy = data.legacy_keys.exists
    ? `<p class="error">An older encrypted key file from Phase 1 exists (${escapeHTML(data.legacy_keys.path)}${data.legacy_keys.providers.length ? `, holding keys for ${escapeHTML(data.legacy_keys.providers.join(", "))}` : ""}). It is no longer read: put those keys in .env. The file was not changed or deleted.</p>`
    : "";
  $("#ai-env").innerHTML = `<p class="hint"><strong>API keys and spending limits come from</strong> <code>${escapeHTML(env.path)}</code> ${env.exists ? "(found)" : "(not found: copy .env.example to .env)"}. Studio never shows or stores full keys. <strong>Restart Studio after editing .env.</strong> Windows environment variables with the same name win over .env.</p>
    <p class="hint">From .env: ${escapeHTML(locks.join("; "))}.</p>
    ${env.error ? `<p class="error">${escapeHTML(env.error)}</p>` : ""}
    ${env.bad_lines.length ? `<p class="error">.env lines ${escapeHTML(env.bad_lines.join(", "))} could not be read and were ignored.</p>` : ""}
    ${legacy}`;
  $("#ai-summary").textContent = s.free_only
    ? "FREE-ONLY"
    : s.paid_calls
      ? `PAID ALLOWED · $${data.spent.day.toFixed(2)} TODAY`
      : "PAID CALLS OFF";
  const byName = Object.fromEntries(data.providers.map((p) => [p.name, p]));
  $("#ai-routes").innerHTML = data.capabilities
    .map((cap) => {
      const route = s.routes[cap] || {};
      const usable = data.providers.filter((p) =>
        p.name === "openrouter"
          ? cap !== "transcribe"
          : p.name === "local"
            ? cap !== "vision"
            : p.models.some((m) => m.capabilities.includes(cap)),
      );
      const providerSelect = `<select data-route-provider="${cap}"><option value="">None</option>${usable
        .map(
          (p) =>
            `<option value="${p.name}" ${p.name === route.provider ? "selected" : ""}>${escapeHTML(p.title)}</option>`,
        )
        .join("")}</select>`;
      const chosen = byName[route.provider];
      const modelField =
        route.provider === "openrouter" || route.provider === "local" && cap === "generate"
          ? `<input data-route-model="${cap}" value="${escapeHTML(route.model || "")}" placeholder="model id" />`
          : `<select data-route-model="${cap}">${aiModelOptions(chosen, cap, route.model)}</select>`;
      return `<label>${CAPABILITY_LABELS[cap]}${providerSelect}${modelField}</label>`;
    })
    .join("");
  $("#ai-providers").innerHTML = data.providers
    .map((p) => {
      const key =
        p.name === "local"
          ? "No key needed"
          : p.key.configured
            ? `Key configured · …${escapeHTML(p.key.last4)} (${p.key.source === "environment" ? `Windows environment variable ${escapeHTML(p.key.env)}` : `${escapeHTML(p.key.env)} in .env`})`
            : `No key: add ${escapeHTML(p.key.env)}=… to .env, then restart Studio`;
      const rl = p.rate_limits;
      const limits = rl
        ? `<p class="hint">Account limits (from ${escapeHTML(p.title)}'s last response): ${rl.remaining_requests ?? "?"}/${rl.limit_requests ?? "?"} requests, ${rl.remaining_tokens ?? "?"}/${rl.limit_tokens ?? "?"} tokens left.</p>`
        : "";
      const limited = p.last_limited
        ? `<p class="error">Paused by a rate/free-tier limit ${relTime(p.last_limited.ts)}: ${escapeHTML(p.last_limited.error || "")}</p>`
        : "";
      const health = p.health
        ? `${p.health.ok ? "Healthy" : "Problem"}: ${escapeHTML(p.health.detail)} · ${relTime(p.health.checked)}`
        : "Not checked yet";
      const extra =
        p.name === "groq"
          ? `<p class="hint" data-groq-plan="${escapeHTML(p.settings.billing)}">Groq plan: <strong>${p.settings.billing === "free_plan" ? "Free (no charges; free-tier rate limits apply)" : p.settings.billing === "paid" ? "Developer (paid, blocked while free-only is on)" : "Unknown (treated as paid and blocked)"}</strong> · set by ${escapeHTML(data.env.vars.groq_plan)} in .env. Chopify never upgrades your plan.</p>
             ${p.settings.zdr_confirmed_at ? `<p class="hint">Zero Data Retention confirmed ${relTime(p.settings.zdr_confirmed_at)}. <button type="button" class="link" data-ai-revoke="groq:zdr">Withdraw</button></p>` : `<label class="check"><input type="checkbox" data-zdr-check /> I turned on Zero Data Retention in Groq Console &gt; Settings &gt; Data Controls (Groq has no API to check this)</label><button type="button" data-ai-confirm="groq:zdr">Confirm for real recordings</button>`}`
          : p.name === "gemini"
            ? `<label>Gemini tier<select data-gemini-tier><option value="free" ${p.settings.tier === "free" ? "selected" : ""}>Free (synthetic test data only)</option><option value="paid" ${p.settings.tier === "paid" ? "selected" : ""}>Paid</option></select></label>`
            : p.name === "nvidia"
              ? `<p class="hint">Trial: internal evaluation with synthetic data only. Never used for projects or as a fallback.</p><label>Approved trial models (comma-separated, only after reading each model card's terms)<input data-ai-models value="${escapeHTML((p.settings.models || []).join(", "))}" placeholder="none approved" /></label>`
              : "";
      return `<article class="ai-provider" data-provider="${p.name}">
        <header><strong>${escapeHTML(p.title)}</strong>
          <label class="check"><input type="checkbox" data-ai-enabled ${p.enabled ? "checked" : ""} ${p.name === "local" ? "" : ""}/> Enabled</label></header>
        <p class="hint">${escapeHTML(p.role)}</p>
        <p class="ai-privacy" data-state="${escapeHTML(p.privacy.real_media)}">Privacy: real recordings ${escapeHTML(p.privacy.real_media)} — ${escapeHTML(p.privacy.detail)} <a href="${escapeHTML(p.terms_url || "#")}" target="_blank" rel="noopener">terms</a></p>
        <p class="hint" data-ai-key-status>${key}</p>
        ${extra}${limits}${limited}
        <div class="dash-inline"><button type="button" data-ai-health>Check health</button><small>${health}</small></div>
      </article>`;
    })
    .join("");
  $("#ai-usage-rows").innerHTML = data.usage.length
    ? data.usage
        .map(
          (u) =>
            `<tr><td>${escapeHTML(u.provider)}</td><td>${escapeHTML(u.model)}</td><td>${escapeHTML(u.capability)}</td><td>${u.requests}</td><td>${u.failed} / ${u.blocked} / ${u.limited}</td><td>${u.audio_minutes}</td><td>${u.input_tokens} / ${u.output_tokens}</td><td>$${Number(u.cost_usd).toFixed(4)}</td><td>${u.avg_latency_ms ?? "–"} ms</td><td>${u.free ? "free" : "paid"}</td></tr>`,
        )
        .join("")
    : '<tr><td colspan="10" class="muted">No AI requests yet.</td></tr>';
}
async function loadAI() {
  renderAI(await api("/api/ai"));
}
async function aiPost(action, body) {
  const result = await api(`/api/ai/${action}`, body, { timeout: 60000 });
  if (result.providers) renderAI(result);
  else await loadAI();
  return result;
}
$("#ai-mode-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target;
    const routes = {};
    for (const cap of state.ai.capabilities) {
      const provider = form.querySelector(`[data-route-provider="${cap}"]`).value || null;
      const model = form.querySelector(`[data-route-model="${cap}"]`)?.value || null;
      routes[cap] = { provider, model: provider ? model : null };
    }
    const providers = {};
    for (const card of document.querySelectorAll("#ai-providers [data-provider]")) {
      const name = card.dataset.provider;
      providers[name] = { enabled: card.querySelector("[data-ai-enabled]").checked };
      const models = card.querySelector("[data-ai-models]");
      if (models)
        providers[name].models = models.value
          .split(",")
          .map((m) => m.trim())
          .filter(Boolean);
      const tier = card.querySelector("[data-gemini-tier]");
      if (tier) providers[name].tier = tier.value;
    }
    await aiPost("settings", {
      free_only: form.elements.free_only.disabled || form.elements.free_only.checked,
      paid_calls: !form.elements.paid_calls.disabled && form.elements.paid_calls.checked,
      daily_paid_budget_usd: Number(form.elements.daily_paid_budget_usd.value) || 0,
      monthly_paid_budget_usd: Number(form.elements.monthly_paid_budget_usd.value) || 0,
      local_fallback: form.elements.local_fallback.checked,
      routes,
      providers,
    });
    aiShow("AI settings saved. New projects use these routes; existing projects keep theirs.");
  }),
);
$("#ai-routes").addEventListener("change", (event) => {
  const cap = event.target.dataset.routeProvider;
  if (!cap) return;
  state.ai.settings.routes[cap] = { provider: event.target.value || null, model: null };
  renderAI(state.ai);
});
$("#ai-providers").addEventListener(
  "click",
  safe(async (event) => {
    const card = event.target.closest("[data-provider]");
    if (!card) return;
    const provider = card.dataset.provider;
    if (event.target.matches("[data-ai-health]")) {
      const result = await aiPost("health", { provider });
      aiShow(`${provider}: ${result.ok ? "healthy" : "problem"} — ${result.detail}`, !result.ok);
    } else if (event.target.matches("[data-ai-confirm]")) {
      if (!card.querySelector("[data-zdr-check]")?.checked)
        throw new Error("Tick the box first: confirm you turned on Zero Data Retention.");
      const [p, what] = event.target.dataset.aiConfirm.split(":");
      await aiPost("confirm", { provider: p, what, confirm: true });
      aiShow("Groq Zero Data Retention confirmed. Real recordings may now be sent to Groq.");
    } else if (event.target.matches("[data-ai-revoke]")) {
      const [p, what] = event.target.dataset.aiRevoke.split(":");
      await aiPost("confirm", { provider: p, what, revoke: true });
      aiShow("Confirmation withdrawn: real recordings are no longer sent there.");
    }
  }),
);

// ------------------------------------------- project administration (Phase 3)
async function askCancelJob() {
  return askDialog({
    title: "Cancel this project's job?",
    body: "A recording is stopped and kept. Clips already made are kept.",
    confirmText: "Cancel job",
    danger: true,
  });
}
function openProjectMenu(projectId, anchor) {
  const menu = $("#project-menu");
  state.menuProject = projectId;
  const box = anchor.getBoundingClientRect();
  menu.style.top = `${Math.round(box.bottom + window.scrollY + 4)}px`;
  menu.style.left = `${Math.round(Math.max(8, Math.min(box.left, window.innerWidth - 230)))}px`;
  menu.hidden = false;
  menu.querySelector("button").focus();
}
function closeProjectMenu() {
  $("#project-menu").hidden = true;
}
document.addEventListener("click", (event) => {
  if (!event.target.closest("#project-menu, [data-menu-for], #project-actions"))
    closeProjectMenu();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") closeProjectMenu();
});
$("#project-actions").addEventListener("click", (event) => {
  if (state.id) openProjectMenu(state.id, event.currentTarget);
});
function projectTitleFor(id) {
  if (state.detail?.project?.id === id) return state.detail.display_title;
  const row = document.querySelector(`#projects [data-id="${id}"] strong`);
  return row ? row.textContent : "this project";
}
$("#project-menu").addEventListener(
  "click",
  safe(async (event) => {
    const item = event.target.closest("[data-menu]");
    if (!item) return;
    const id = state.menuProject;
    closeProjectMenu();
    const action = item.dataset.menu;
    if (action === "rename") {
      const title = await askDialog({
        title: "Rename project",
        input: { label: "Project name", value: projectTitleFor(id) },
        confirmText: "Rename",
        validate: (v) => (!v ? "Enter a name." : v.length > 120 ? "Use at most 120 characters." : ""),
      });
      if (!title) return;
      await api(`/api/projects/${id}/rename`, { title });
      notice(`Renamed to "${title}".`);
      state.projectMarkup = "";
      await refreshProjects();
      if (state.id === id) await selectProject(id);
    } else if (action === "open-folder") {
      const result = await api(`/api/projects/${id}/open-folder`, {});
      notice(`Opened ${result.opened}`);
    } else if (action === "storage") {
      const plan = await api(`/api/projects/${id}/storage`);
      const rows = Object.entries(plan.totals || {})
        .filter(([, bytes]) => bytes > 0)
        .map(([name, bytes]) => `<li>${escapeHTML(STORAGE_LABELS[name] || name)}: <strong>${formatSize(bytes)}</strong></li>`)
        .join("");
      await askDialog({
        title: `Storage · ${projectTitleFor(id)}`,
        html: `<p>Total ${formatSize(plan.total_bytes || 0)} on disk.</p><ul class="delete-list">${rows || "<li>No files.</li>"}</ul><p class="hint">Final clips are never deleted automatically. Supporting files can be cleaned up from Dashboard → Storage after the clips are uploaded.</p>`,
        confirmText: "Close",
      });
    } else if (action === "delete") {
      await deleteProjectFlow(id);
    }
  }),
);
const STORAGE_LABELS = {
  final_clips: "Final clips",
  kept_metadata: "Project metadata and history",
  source_media: "Source media and downloads",
  previews: "Previews",
  transcripts_ai: "Transcripts, captions and AI caches",
  temporary: "Temporary and intermediate files",
};
async function deleteProjectFlow(id) {
  const plan = await api(`/api/projects/${id}/delete-plan`, {});
  if (plan.blockers.length) throw new Error(plan.blockers.join(" "));
  const clips = plan.final_clips.length;
  const name = projectTitleFor(id);
  const keep = await askDialog({
    title: `Delete "${name}"?`,
    html: `<p>This removes the project from Studio: source media, transcripts, previews and caches (${plan.other_files} file(s), ${formatSize(plan.other_bytes)}).</p>
      <p><strong>Your ${clips} final clip(s) (${formatSize(plan.final_bytes)}) are kept</strong> in <code>${escapeHTML(plan.folder)}\\clips</code>. Upload history is kept.</p>
      ${plan.links.length ? `<p class="hint">${plan.links.length} link(s) inside the folder are removed as links only; their targets are not touched.</p>` : ""}
      ${clips ? `<p class="hint">To delete the final clips too, choose "Delete clips too".</p>` : ""}`,
    confirmText: "Delete project, keep clips",
    danger: true,
  });
  if (keep) {
    const result = await api(`/api/projects/${id}/delete`, { mode: "project", confirm: true });
    return afterDelete(id, `Project deleted. ${result.final_clips_kept} final clip(s) kept.`);
  }
  if (!clips) return notice("Nothing was deleted.");
  const typed = await askDialog({
    title: `Also delete ${clips} final clip(s)?`,
    html: `<p class="error">This permanently deletes the finished MP4 files too. It cannot be undone. Videos already on YouTube are not changed.</p>`,
    input: { label: `Type ${clips} to confirm`, placeholder: String(clips) },
    confirmText: "Delete clips too",
    danger: true,
    validate: (v) => (v === String(clips) ? "" : `Type ${clips} to confirm.`),
  });
  if (!typed) return notice("Nothing was deleted.");
  const result = await api(`/api/projects/${id}/delete`, {
    mode: "everything", confirm: true, confirm_clips: Number(typed),
  });
  return afterDelete(id, `Project and ${clips} clip(s) deleted (${formatSize(result.bytes_freed)}).`);
}
async function afterDelete(id, message) {
  notice(message);
  state.projectMarkup = "";
  if (state.id === id) {
    state.id = null;
    await showHome(true);
  }
  await refreshProjects();
}
function renderSourceSlots(info) {
  const out = $("#source-slots");
  if (!info) {
    out.hidden = true;
    return;
  }
  const s = info.settings;
  out.hidden = false;
  out.textContent = `Sources ${info.active}/${s.max_sources} active${info.waiting ? ` · ${info.waiting} waiting` : ""} · render ${info.stages.render.running}/${info.stages.render.slots}${info.paused_reason ? ` · paused: ${info.paused_reason}` : ""}`;
}

// --------------------------------------------------------- live sessions (Phase 5)
const LIVE_KINDS = { obs_folder: "OBS folder", srt: "SRT", url: "Direct URL" };
function renderLive(data) {
  const active = data.sessions.filter((s) => s.state === "active").length;
  $("#live-summary").textContent = `${active} ACTIVE`;
  $("#live-sessions").innerHTML = data.sessions.length
    ? data.sessions
        .map(
          (s) => `<article class="live-session" data-live="${s.project_id}" data-state="${escapeHTML(s.state)}">
        <strong>${escapeHTML(LIVE_KINDS[s.kind] || s.kind)} · ${escapeHTML(s.source)}</strong>
        <span class="status">${escapeHTML(s.state)}</span>
        <small>${escapeHTML(s.message || "")} · buffer ${formatDuration(s.buffered_seconds || 0)} (${s.segments} segments, ${formatSize(s.bytes || 0)}) · ${s.pins} pinned · ${s.reconnects || 0} reconnects</small>
        ${(s.candidates || []).length ? `<ul class="live-candidates">${s.candidates.map((c) => `<li data-state="${escapeHTML(c.state)}">${formatDuration(c.peak)} · ${escapeHTML(c.state.replace("_", " "))}${c.score != null ? ` · ${Number(c.score).toFixed(1)}/10` : ""}${c.latency_seconds ? ` · ready in ${formatDuration(c.latency_seconds)}` : ""}${c.error && c.state === "ai_waiting" ? ` · ${escapeHTML(c.error)}` : ""}</li>`).join("")}</ul>` : ""}
        ${s.state === "active" ? `<button type="button" data-live-stop="${s.project_id}">Stop</button>` : ""}
      </article>`,
        )
        .join("")
    : '<p class="muted">No live sessions yet.</p>';
}
async function loadLive() {
  renderLive(await api("/api/live"));
}
$("#live-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target;
    const result = await api("/api/live/start", {
      kind: form.elements.kind.value,
      source: form.elements.source.value.trim(),
      title: form.elements.title.value.trim() || null,
    });
    notice(`Live session started: ${result.title || result.source}.`);
    await loadLive();
    await refreshProjects();
  }),
);
$("#live-sessions").addEventListener(
  "click",
  safe(async (event) => {
    const stop = event.target.closest("[data-live-stop]");
    if (!stop) return;
    const ok = await askDialog({
      title: "Stop this live session?",
      body: "Recording stops. Buffered footage, marked moments and finished clips are kept.",
      confirmText: "Stop session",
      danger: true,
    });
    if (!ok) return;
    await api(`/api/live/${stop.dataset.liveStop}/stop`, {});
    notice("Live session stopped.");
    await loadLive();
  }),
);

// -------------------------------------------- consent-based publishing (Phase 7)
async function loadConsent() {
  if (!state.id) return null;
  const data = await api(`/api/projects/${state.id}/consent`);
  const c = data.consent;
  $("#autopublish-status").textContent = c
    ? `On: ${c.visibility.toUpperCase()} to ${c.channel_title || c.channel_id}, up to ${c.daily_limit}/day.`
    : "Off: clips are uploaded only when you approve each one.";
  $("#autopublish-open").textContent = c ? "Turn off auto-publish" : "Auto-publish…";
  $("#autopublish-open").dataset.on = c ? "1" : "";
  state.consent = data;
  return data;
}
function consentChoices(form) {
  const visibility = form.querySelector("[name=visibility]:checked")?.value;
  const kids = form.querySelector("[name=made_for_kids]:checked")?.value;
  return {
    channel_id: form.elements.channel_id.value,
    visibility,
    public_confirmed: visibility === "public" && form.elements.public_word.value.trim() === "PUBLIC",
    made_for_kids: kids === "yes" ? true : kids === "no" ? false : null,
    region_code: form.elements.region_code.value.trim().toUpperCase(),
    game: form.elements.game.value.trim(),
    title_template: form.elements.title_template.value,
    description_template: form.elements.description_template.value,
    daily_limit: Number(form.elements.daily_limit.value),
    min_score: Number(form.elements.min_score.value),
    category_id: "20",
    confirm: form.elements.confirm.checked,
  };
}
$("#autopublish-open").addEventListener(
  "click",
  safe(async (event) => {
    const data = state.consent || (await loadConsent());
    if (event.currentTarget.dataset.on) {
      const ok = await askDialog({
        title: "Turn off auto-publish?",
        body: "Waiting clips, also those waiting for a retry, go back to draft and need your approval. An upload that is running finishes, but is not retried. Clips YouTube may already have are only looked for. Videos on YouTube are not changed.",
        confirmText: "Turn off",
        danger: true,
      });
      if (!ok) return;
      const result = await api(`/api/projects/${state.id}/consent-revoke`, {});
      notice(`Auto-publish turned off. ${result.withdrawn} waiting upload(s) withdrawn.${result.checking ? ` ${result.checking} may already be on YouTube or be uploading: Chopify only checks them.` : ""}`);
      return loadConsent();
    }
    if (!data.channel) throw new Error("Connect your YouTube channel first (Publish > Connect).");
    const dialog = $("#consent-dialog");
    const form = $("#consent-form");
    form.elements.channel_id.innerHTML = `<option value="">Choose…</option><option value="${escapeHTML(data.channel.id)}">${escapeHTML(data.channel.title || data.channel.id)}</option>`;
    form.querySelectorAll("[type=radio]").forEach((r) => (r.checked = false));
    form.elements.confirm.checked = false;
    form.elements.public_word.value = "";
    $("#consent-public").hidden = true;
    $("#consent-error").hidden = true;
    $("#consent-preview").textContent = "";
    $("#consent-note").textContent = data.note;
    dialog.showModal();
  }),
);
$("#consent-form").addEventListener("change", (event) => {
  if (event.target.name === "visibility")
    $("#consent-public").hidden = event.target.value !== "public";
});
$("#consent-form").addEventListener(
  "submit",
  safe(async (event) => {
    const action = event.submitter?.value;
    if (action === "cancel") return;
    event.preventDefault();
    const form = event.target;
    const choices = consentChoices(form);
    const error = $("#consent-error");
    error.hidden = true;
    try {
      if (action === "preview") {
        const p = await api(`/api/projects/${state.id}/consent-preview`, choices);
        $("#consent-preview").textContent = `Example: "${p.title}" — ${p.description}`;
        return;
      }
      await api(`/api/projects/${state.id}/consent`, choices);
    } catch (problem) {
      error.textContent = problem.message;
      error.hidden = false;
      return;
    }
    $("#consent-dialog").close("save");
    notice(`Auto-publish is on (${choices.visibility}).`);
    await loadConsent();
  }),
);

// ------------------------------------------------------ discovery (Phase 8)
function discoverCard(item, inList) {
  return `<article class="discover-item" data-video="${escapeHTML(item.id)}">
    <a href="${escapeHTML(item.url)}" target="_blank" rel="noopener">${item.thumbnail ? `<img src="${escapeHTML(item.thumbnail)}" alt="" loading="lazy" width="120" height="68">` : ""}</a>
    <div><a href="${escapeHTML(item.url)}" target="_blank" rel="noopener"><strong>${escapeHTML(item.title)}</strong></a>
    <small><a href="https://www.youtube.com/channel/${escapeHTML(item.channel_id)}" target="_blank" rel="noopener">${escapeHTML(item.channel_title)}</a>${item.live === "live" ? " · LIVE" : ""} · on YouTube${item.has_project ? " · already a project" : ""}</small>
    ${inList ? `<button type="button" data-discover-remove="${escapeHTML(item.id)}">Remove</button>` : `<button type="button" data-discover-add="${escapeHTML(item.id)}">Add to list</button>`}</div>
  </article>`;
}
function renderDiscover(result) {
  state.discover = result;
  $("#discover-usage").textContent = `${result.usage.search_left} SEARCHES LEFT TODAY`;
  const attribution = $("#discover-attribution");
  attribution.hidden = false;
  attribution.textContent = `${result.attribution}${result.cached ? " (cached under 1 hour)" : ""}`;
  $("#discover-results").innerHTML = result.items.length
    ? result.items.map((item) => discoverCard(item, false)).join("")
    : '<p class="muted">No results.</p>';
}
async function loadWatchlist() {
  const result = await api("/api/discover/watch");
  state.watch = result.items;
  $("#discover-watch").innerHTML = result.items.length
    ? result.items.map((item) => discoverCard(item, true)).join("")
    : '<p class="muted">Nothing saved yet.</p>';
}
$("#discover-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const form = event.target;
    const params = new URLSearchParams({
      q: form.elements.q.value.trim(),
      order: form.elements.order.value,
      region: form.elements.region.value.trim().toUpperCase(),
    });
    if (form.elements.live.checked) params.set("live", "1");
    renderDiscover(await api(`/api/discover?${params}`));
  }),
);
$("#discover-popular").addEventListener(
  "click",
  safe(async () => {
    const region = $("#discover-form").elements.region.value.trim().toUpperCase();
    renderDiscover(await api(`/api/discover/popular?region=${encodeURIComponent(region)}`));
  }),
);
document.addEventListener(
  "click",
  safe(async (event) => {
    const add = event.target.closest("[data-discover-add]");
    const remove = event.target.closest("[data-discover-remove]");
    if (add) {
      const item = (state.discover?.items || []).find((i) => i.id === add.dataset.discoverAdd);
      await api("/api/discover/add", { item });
      notice("Saved to your list (link only; nothing is downloaded).");
      await loadWatchlist();
    } else if (remove) {
      await api("/api/discover/remove", { id: remove.dataset.discoverRemove });
      await loadWatchlist();
    }
  }),
);

/* --------------------------------------------------------------- Campaigns
   Phase 10: campaign profiles and their files. Profiles live in Chopify's
   user configuration folder; uploads are copies, the originals are never
   touched. Nothing here changes clipping, rendering or publishing yet. */
const campaignState = { list: [], current: null, dirty: false, types: [] };

async function showCampaigns(id = null) {
  if (!location.hash.startsWith("#campaigns")) history.replaceState(null, "", "#campaigns");
  state.id = null;
  showView("campaigns");
  await loadCampaignList();
  const wanted = id || location.hash.split("/")[1] || campaignState.current?.id;
  if (wanted && campaignState.list.some((c) => c.id === wanted)) await openCampaign(wanted);
  else showCampaignForm(null);
}
$("#open-campaigns").addEventListener("click", safe(() => showCampaigns()));

async function loadCampaignList() {
  const data = await api("/api/campaigns");
  campaignState.list = data.campaigns;
  campaignState.types = data.types;
  $("#campaign-count").textContent = String(data.campaigns.length);
  renderCampaignList();
}
function renderCampaignList() {
  const nav = $("#campaign-list");
  if (!campaignState.list.length) {
    nav.innerHTML = '<p class="muted">No campaigns yet.</p>';
    return;
  }
  nav.innerHTML = campaignState.list
    .map((c) => {
      if (c.error)
        return `<p class="error">A campaign folder could not be read (${escapeHTML(c.id)}): ${escapeHTML(c.error)}</p>`;
      const icon = c.logo
        ? `<img src="/campaign-asset/${c.id}/${c.logo}" alt="" width="32" height="32" />`
        : '<span class="campaign-dot"></span>';
      const current = campaignState.current?.id === c.id;
      return `<button type="button" class="campaign-item" data-campaign="${c.id}" aria-current="${current}">
        ${icon}<span>${escapeHTML(c.name)}<small>${c.platforms.map(platformLabel).join(" · ") || "No platform"} · ${c.assets} file(s)</small></span></button>`;
    })
    .join("");
}
function platformLabel(p) {
  return { youtube: "YouTube", tiktok: "TikTok", instagram: "Instagram", x: "X" }[p] || p;
}
async function confirmLeaveCampaign() {
  if (!campaignState.dirty) return true;
  return Boolean(
    await askDialog({
      title: "Discard unsaved changes?",
      body: "This campaign has changes that are not saved yet.",
      confirmText: "Discard changes",
      danger: true,
    }),
  );
}
$("#campaign-list").addEventListener(
  "click",
  safe(async (event) => {
    const item = event.target.closest("[data-campaign]");
    if (!item || !(await confirmLeaveCampaign())) return;
    await openCampaign(item.dataset.campaign);
  }),
);
async function openCampaign(id) {
  const data = await api(`/api/campaigns/${id}`);
  history.replaceState(null, "", `#campaigns/${id}`);
  const another = reqState.campaign !== data.id;
  showCampaignForm(data);
  // A campaign opened from the list shows its next incomplete step (its
  // completed steps stay one click away); re-showing the same campaign keeps
  // the step the user is on.
  if (another) await goToCampaignStep(nextCampaignStep(data));
}
function showCampaignForm(data) {
  campaignState.current = data;
  campaignState.dirty = false;
  $("#campaign-dirty").hidden = true;
  $("#campaign-error").hidden = true;
  $("#campaign-empty").hidden = Boolean(data);
  const form = $("#campaign-form");
  form.hidden = !data;
  if (!data || data.id !== reqState.campaign) resetRequirements(data);
  else campaignTab(currentCampaignTab());
  renderCampaignList();
  if (!data) return;
  $("#campaign-form-title").textContent = data.name;
  $("#campaign-meta").textContent = `ID ${data.id} · saved ${new Date(data.updated * 1000).toLocaleString()}`;
  form.elements.name.value = data.name;
  form.elements.url.value = data.url;
  for (const box of form.querySelectorAll("[name=platform]")) box.checked = data.platforms.includes(box.value);
  form.elements.brief.value = data.brief;
  form.elements.source_urls.value = data.sources.urls.join("\n");
  form.elements.channels.value = data.sources.channels.join("\n");
  form.elements.mentions.value = data.requirements.mentions.join(" ");
  form.elements.hashtags.value = data.requirements.hashtags.join(" ");
  form.elements.caption_template.value = data.requirements.caption_template;
  form.elements.notes.value = data.notes;
  renderCampaignAssets(data);
}
function campaignFields() {
  const form = $("#campaign-form");
  const words = (v) => v.split(/[\s,]+/).filter(Boolean);
  const lines = (v) => v.split(/\r?\n/).map((x) => x.trim()).filter(Boolean);
  return {
    name: form.elements.name.value.trim(),
    url: form.elements.url.value.trim(),
    platforms: [...form.querySelectorAll("[name=platform]:checked")].map((b) => b.value),
    brief: form.elements.brief.value, // kept exactly as pasted
    sources: { urls: lines(form.elements.source_urls.value), channels: lines(form.elements.channels.value) },
    requirements: {
      mentions: words(form.elements.mentions.value),
      hashtags: words(form.elements.hashtags.value),
      caption_template: form.elements.caption_template.value,
    },
    notes: form.elements.notes.value,
  };
}
function renderCampaignAssets(data) {
  const logo = data.assets.find((a) => a.id === data.logo);
  $("#campaign-logo").innerHTML = logo
    ? `<img src="/campaign-asset/${data.id}/${logo.id}" alt="Campaign logo" />
       <p class="hint">${escapeHTML(logo.name)} · ${formatSize(logo.size)}${logo.width ? ` · ${logo.width}×${logo.height}` : ""}${logo.transparent ? " · transparent" : logo.width ? " · no transparency" : ""}
       <button type="button" data-asset-remove="${logo.id}">Remove logo</button></p>`
    : '<p class="muted">No logo yet.</p>';
  const refs = data.assets.filter((a) => a.id !== data.logo);
  $("#campaign-files").innerHTML = refs.length
    ? refs
        .map((a) => {
          const url = `/campaign-asset/${data.id}/${a.id}`;
          const thumb = a.kind === "image" ? `<img src="${url}" alt="" width="48" height="36" />` : `<span class="file-kind">${escapeHTML(a.kind.toUpperCase())}</span>`;
          return `<li>${thumb}<span class="file-name"><a href="${url}" target="_blank" rel="noopener">${escapeHTML(a.name)}</a><br /><span class="hint">${formatSize(a.size)} · ${escapeHTML(a.kind)}</span></span>
            <button type="button" data-asset-remove="${a.id}" aria-label="Remove ${escapeHTML(a.name)}">Remove</button></li>`;
        })
        .join("")
    : '<li class="muted">No reference files yet.</li>';
}
function markCampaignDirty() {
  if (!campaignState.current) return;
  campaignState.dirty = true;
  $("#campaign-dirty").hidden = false;
}
$("#campaign-form").addEventListener("input", (event) => {
  if (event.target.type !== "file") markCampaignDirty();
});
$("#campaign-form").addEventListener("change", (event) => {
  if (event.target.name === "platform") markCampaignDirty();
});
function campaignError(message) {
  const box = $("#campaign-error");
  box.textContent = message;
  box.hidden = !message;
}

$("#campaign-new").addEventListener(
  "click",
  safe(async () => {
    if (!(await confirmLeaveCampaign())) return;
    const name = await askDialog({
      title: "New campaign",
      input: { label: "Campaign name", placeholder: "For example: Summer gaming campaign" },
      confirmText: "Create",
      validate: (v) => (v ? "" : "Give the campaign a name."),
    });
    if (!name) return;
    const data = await api("/api/campaigns", { fields: { name } });
    await loadCampaignList();
    await openCampaign(data.id);
    notice(`Campaign "${data.name}" created.`);
  }),
);
let campaignSaving = false;
$("#campaign-form").addEventListener(
  "submit",
  safe(async (event) => {
    event.preventDefault();
    const current = campaignState.current;
    if (!current || campaignSaving) return;      // one save at a time
    campaignSaving = true;
    const button = $("#campaign-save");
    button.disabled = true;
    button.setAttribute("aria-busy", "true");
    campaignError("");
    try {
      const wasComplete = !profileMissing(current).length;
      const sent = campaignFields();
      let data;
      try {
        data = await api(`/api/campaigns/${current.id}/save`, {
          fields: sent,
          revision: current.revision,
        });
      } catch (error) {
        return campaignError(error.message);      // stay, keep every edit
      }
      // Typing during the save is kept (and stays unsaved), never advanced past.
      const typedSince = JSON.stringify(campaignFields()) !== JSON.stringify(sent);
      if (typedSince) keepCampaignEdits(data);
      else showCampaignForm(data);
      await loadCampaignList();
      const missing = profileMissing(data);
      if (missing.length) {
        notice("Campaign saved.");
        campaignError(`Saved. To continue to Requirements, add ${missing.join(", ").replace(/, ([^,]*)$/, " and $1")}.`);
      } else if (!wasComplete && !typedSince && campaignState.current?.id === data.id) {
        await goToCampaignStep("requirements");
        notice("Profile complete. Next: analyze the brief and approve the requirements.");
      } else {
        notice("Campaign saved.");
      }
    } finally {
      campaignSaving = false;
      button.disabled = false;
      button.removeAttribute("aria-busy");
    }
  }),
);
$("#campaign-duplicate").addEventListener(
  "click",
  safe(async () => {
    const current = campaignState.current;
    if (!current || !(await confirmLeaveCampaign())) return;
    const data = await api(`/api/campaigns/${current.id}/duplicate`, {});
    await loadCampaignList();
    await openCampaign(data.id);
    notice(`Duplicated as "${data.name}" with ${data.assets.length} file(s).`);
  }),
);
$("#campaign-remove").addEventListener(
  "click",
  safe(async () => {
    const current = campaignState.current;
    if (!current) return;
    const typed = await askDialog({
      title: `Remove "${current.name}"?`,
      html: `<p>This removes the campaign profile and Chopify's stored copies of its ${current.assets.length} file(s). Your original files elsewhere are not touched, and no project or clip is changed.</p>`,
      input: { label: "Type the campaign name to confirm", placeholder: current.name },
      confirmText: "Remove campaign",
      danger: true,
      validate: (v) => (v === current.name ? "" : "Type the campaign name exactly to confirm."),
    });
    if (!typed) return notice("Nothing was removed.");
    await api(`/api/campaigns/${current.id}/remove`, { confirm: true });
    campaignState.current = null;
    campaignState.dirty = false;
    history.replaceState(null, "", "#campaigns");
    await loadCampaignList();
    showCampaignForm(null);
    notice(`Campaign "${current.name}" removed.`);
  }),
);
$("#campaign-files").parentElement.addEventListener(
  "click",
  safe(async (event) => {
    const button = event.target.closest("[data-asset-remove]");
    const current = campaignState.current;
    if (!button || !current) return;
    const asset = current.assets.find((a) => a.id === button.dataset.assetRemove);
    if (!asset) return;
    const ok = await askDialog({
      title: `Remove "${asset.name}"?`,
      body: "Chopify deletes its stored copy of this file. The original file you uploaded from is not touched.",
      confirmText: "Remove file",
      danger: true,
    });
    if (!ok) return;
    const data = await api(`/api/campaigns/${current.id}/assets/${asset.id}/remove`, { confirm: true });
    keepCampaignEdits(data);
    await loadCampaignList();
  }),
);
// Asset changes bump the revision; keep any unsaved typing in the form.
function keepCampaignEdits(data) {
  const dirty = campaignState.dirty;
  const fields = dirty ? campaignFields() : null;
  showCampaignForm(data);
  if (dirty) {
    const form = $("#campaign-form");
    form.elements.name.value = fields.name;
    form.elements.url.value = fields.url;
    for (const box of form.querySelectorAll("[name=platform]")) box.checked = fields.platforms.includes(box.value);
    form.elements.brief.value = fields.brief;
    form.elements.source_urls.value = fields.sources.urls.join("\n");
    form.elements.channels.value = fields.sources.channels.join("\n");
    form.elements.mentions.value = fields.requirements.mentions.join(" ");
    form.elements.hashtags.value = fields.requirements.hashtags.join(" ");
    form.elements.caption_template.value = fields.requirements.caption_template;
    form.elements.notes.value = fields.notes;
    markCampaignDirty();
  }
}
async function uploadCampaignFile(file, role) {
  const current = campaignState.current;
  const query = new URLSearchParams({ name: file.name, role });
  let response;
  try {
    response = await fetch(`/api/campaigns/${current.id}/upload?${query}`, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream", "X-Chopify-Token": state.token },
      body: file,
    });
  } catch {
    throw new Error(`"${file.name}" could not be sent. Check that Studio is still running.`);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Upload failed (${response.status}).`);
  return data.campaign;
}
async function uploadCampaignFiles(files, role) {
  const status = $("#campaign-upload-status");
  const problems = [];
  let added = 0;
  for (const [index, file] of [...files].entries()) {
    status.textContent = `Uploading ${index + 1} of ${files.length}: ${file.name}…`;
    try {
      keepCampaignEdits(await uploadCampaignFile(file, role));
      added += 1;
    } catch (error) {
      problems.push(error.message);
    }
  }
  status.textContent = added ? `${added} file(s) added.` : "";
  await loadCampaignList();
  if (problems.length) campaignError(problems.join(" "));
}
$("#cf-logo-file").addEventListener(
  "change",
  safe(async (event) => {
    const files = event.target.files;
    if (files.length) await uploadCampaignFiles(files, "logo");
    event.target.value = "";
  }),
);
$("#cf-ref-files").addEventListener(
  "change",
  safe(async (event) => {
    const files = event.target.files;
    if (files.length) await uploadCampaignFiles(files, "reference");
    event.target.value = "";
  }),
);
window.addEventListener("beforeunload", (event) => {
  if (state.view === "campaigns" && campaignState.dirty) event.preventDefault();
});

/* ------------------------------------------------- Campaign requirements
   Phase 11: Analyze Campaign Brief -> Review -> Approve. The original brief
   is never changed; only approved requirements are used later. */
const reqState = { data: null, view: "draft", doc: null, dirty: false, poll: null, campaign: null };
const REQ_TYPE = { hard: "Hard constraint", soft: "Soft preference", info: "Informational" };
const REQ_VERIFY = { automatic: "Automatic", ai_assisted: "AI-assisted", manual: "Manual" };
const REQ_STATUS = { confirmed: "Confirmed", ambiguous: "Ambiguous", requires_clarification: "Requires clarification" };

function campaignTab(name) {
  const open = Boolean(campaignState.current);
  for (const [tab, panel, key] of [["#tab-profile", "#campaign-form", "profile"],
    ["#tab-requirements", "#campaign-req", "requirements"], ["#tab-production", "#campaign-prod", "production"]]) {
    $(tab).setAttribute("aria-selected", String(name === key));
    $(panel).hidden = name !== key || !open;
  }
  if (name !== "production") clearTimeout(prodState.poll);
  renderCampaignSteps();
}

/* Campaign steps: Profile -> Requirements -> Production. A step is complete
   when it is saved: Profile when the saved campaign has a name, a brief and a
   platform (Requirements analyses the brief for those platforms);
   Requirements when they are approved (only approved requirements are used).
   Only a successful save that completes a step opens the next one. */
const CAMPAIGN_STEPS = ["profile", "requirements", "production"];
function profileMissing(c) {
  const missing = [];
  if (!c?.name?.trim()) missing.push("a name");
  if (!c?.brief?.trim()) missing.push("the campaign brief");
  if (!c?.platforms?.length) missing.push("at least one platform");
  return missing;
}
function requirementsApproved(c) {
  if (reqState.campaign === c?.id && reqState.data) return Boolean(reqState.data.approved);
  return Boolean(c?.requirements_review?.approved);
}
function campaignStepsDone(c) {
  return { profile: !profileMissing(c).length, requirements: requirementsApproved(c), production: false };
}
function nextCampaignStep(c) {
  const done = campaignStepsDone(c);
  return CAMPAIGN_STEPS.find((step) => !done[step]);
}
function renderCampaignSteps() {
  const c = campaignState.current;
  const line = $("#campaign-steps");
  line.hidden = !c;
  if (!c) return;
  const done = campaignStepsDone(c);
  const next = nextCampaignStep(c);
  CAMPAIGN_STEPS.forEach((step, i) => {
    const tab = $(`#tab-${step}`);
    tab.dataset.state = done[step] ? "done" : step === next ? "current" : "todo";
    tab.querySelector(".step-mark").textContent = done[step] ? "✓" : String(i + 1);
    tab.querySelector(".step-state").textContent =
      done[step] ? " (complete)" : step === next ? " (next step)" : "";
  });
  line.textContent = !done.profile
    ? "Step 1 of 3 · Profile: add the campaign name, brief and platforms, then save."
    : !done.requirements
      ? "Profile complete · Step 2 of 3 · Requirements: analyze the brief, review and approve."
      : "Profile and Requirements complete · Step 3 of 3 · Production: add videos and find campaign clips.";
}
// Open a step without the leave-confirmations: used after a successful save
// (nothing is unsaved then) and when a campaign is opened.
async function goToCampaignStep(step) {
  campaignTab(step);
  if (step === "requirements") await loadRequirements();
  if (step === "production") await loadProduction();
}
function currentCampaignTab() {
  return !$("#campaign-req").hidden ? "requirements" : !$("#campaign-prod").hidden ? "production" : "profile";
}
$("#tab-profile").addEventListener("click", safe(async () => {
  if (!(await confirmLeaveRequirements())) return;
  campaignTab("profile");
}));
$("#tab-requirements").addEventListener("click", safe(async () => {
  if (!(await confirmLeaveCampaign())) return;
  campaignTab("requirements");
  await loadRequirements();
}));
async function confirmLeaveRequirements() {
  if (!reqState.dirty) return true;
  return Boolean(await askDialog({
    title: "Discard unsaved requirement changes?",
    body: "Your edits to the requirements are not saved yet.",
    confirmText: "Discard changes", danger: true,
  }));
}
// Called from showCampaignForm (Phase 10) whenever a campaign is shown.
function resetRequirements(data) {
  clearTimeout(reqState.poll);
  Object.assign(reqState, { data: null, doc: null, dirty: false, view: "draft", campaign: data?.id || null });
  $("#campaign-tabs").hidden = !data;
  campaignTab("profile");
  const summary = data?.requirements_review;
  const badge = summary?.approved ? "approved" : summary?.draft ? "draft" : "";
  $("#tab-req-badge").textContent = badge;
  $("#tab-req-badge").className = `req-badge ${badge}`;
}

async function loadRequirements() {
  const id = campaignState.current?.id;
  if (!id) return;
  const data = await api(`/api/campaigns/${id}/requirements`);
  if (campaignState.current?.id !== id) return;
  reqState.data = data;
  if (!data.draft) reqState.view = "approved";
  else if (!data.approved) reqState.view = "draft";
  const doc = reqState.view === "draft" ? data.draft : data.approved;
  reqState.doc = doc ? structuredClone(doc) : null;
  reqState.dirty = false;
  renderRequirements();
  renderCampaignSteps();
  if (data.job?.status === "running") pollAnalysis();
}

function renderRequirements() {
  const data = reqState.data;
  const doc = reqState.doc;
  const editable = reqState.view === "draft" && Boolean(data.draft);
  const running = data.job?.status === "running";
  $("#req-route").textContent = data.route;
  const labels = { not_analyzed: "Not analyzed", draft: "Draft - awaiting review", approved: "Approved" };
  let stateText = labels[data.status];
  if (data.approved && data.draft) stateText = `Approved (version ${data.approved.approved_version}) · a new draft is awaiting review`;
  else if (data.approved) stateText = `Approved · version ${data.approved.approved_version}`;
  $("#req-state").textContent = stateText;
  $("#req-state").className = `req-state ${data.status}`;
  const banner = [];
  if (data.brief_changed.draft && reqState.view === "draft") banner.push("The brief or reference files changed since this draft was analysed. Analyse again to include the changes.");
  if (data.brief_changed.approved && reqState.view === "approved") banner.push("The brief changed after these requirements were approved. Analyse it again and approve the new draft when ready.");
  if (data.approved && data.draft) banner.push("The approved requirements stay in use until you approve the new draft.");
  const analysis = (reqState.view === "draft" ? data.draft : data.approved)?.analysis;
  if (analysis?.incomplete_parts?.length)
    banner.push(`${analysis.incomplete_parts.length} part(s) of ${analysis.incomplete_parts.map((x) => x.source).filter((v, i, a) => a.indexOf(v) === i).join(", ")} could not be analysed by the AI; their lines are listed under "Unclassified instructions" for review. Analyse again later to retry them.`);
  const incomplete = (reqState.doc?.requirements || []).filter((r) => r.missing?.length).length;
  if (incomplete) banner.push(`${incomplete} requirement(s) came back with missing fields and are marked "requires clarification" - review them before approving.`);
  if (data.job?.status === "failed") banner.push(`The last analysis failed: ${data.job.error}`);
  else if (data.job?.status === "done" && data.job.message) banner.push(data.job.message);
  $("#req-banner").hidden = !banner.length;
  $("#req-banner").innerHTML = banner.map((b) => `<p>${escapeHTML(b)}</p>`).join("");

  $("#req-analyze").disabled = running;
  $("#req-analyze").textContent = data.draft || data.approved ? "Analyze again" : "Analyze Campaign Brief";
  $("#req-save").hidden = !editable;
  $("#req-save").disabled = !reqState.dirty || running;
  $("#req-approve").hidden = !editable;
  $("#req-approve").disabled = running;
  $("#req-discard").hidden = !editable;
  $("#req-edit-approved").hidden = !(data.approved && !data.draft);
  $("#req-dirty").hidden = !reqState.dirty;
  $("#req-view-switch").hidden = !(data.draft && data.approved);
  for (const radio of document.querySelectorAll("[name=req-view]")) radio.checked = radio.value === reqState.view;
  $("#req-filter-row").hidden = !doc;

  if (!doc) {
    $("#req-counts").innerHTML = "";
    $("#req-conflicts").innerHTML = "";
    $("#req-sources").innerHTML = "";
    $("#req-body").innerHTML = running ? "" :
      '<p class="muted">Not analyzed yet. Save the campaign brief, then press <strong>Analyze Campaign Brief</strong>.</p>';
    return;
  }
  const reqs = doc.requirements;
  const open = doc.conflicts.filter((c) => !c.resolved).length;
  const low = reqs.filter((r) => r.confidence < 0.6).length;
  const count = (s) => reqs.filter((r) => r.status === s).length;
  $("#req-counts").innerHTML = `
    <span class="req-count confirmed"><strong>${count("confirmed")}</strong> confirmed</span>
    <span class="req-count ambiguous"><strong>${count("ambiguous")}</strong> ambiguous</span>
    <span class="req-count requires_clarification"><strong>${count("requires_clarification")}</strong> need clarification</span>
    <span class="req-count conflict"><strong>${open}</strong> open conflict(s)</span>
    <span class="req-count"><strong>${low}</strong> low confidence</span>
    <span class="req-count"><strong>${reqs.length}</strong> total</span>`;
  renderConflicts(doc, editable);
  renderRequirementSections(doc, editable);
  const a = doc.analysis || {};
  const used = (a.sources || []).map((s) => `${escapeHTML(s.name)} (${s.parts} part${s.parts === 1 ? "" : "s"}${s.truncated ? ", truncated" : ""})`);
  const skipped = (a.skipped || []).map((s) => `<li>${escapeHTML(s.name)}: ${escapeHTML(s.reason)}</li>`).join("");
  const warnings = (a.warnings || []).map((w) => `<li>${escapeHTML(w)}</li>`).join("");
  $("#req-sources").innerHTML = `<p>Analysed: ${used.join(", ") || "-"} · ${a.calls ?? 0} AI request(s), ${a.cached_parts ?? 0} reused from cache · route ${escapeHTML(a.route || "")}</p>
    ${skipped ? `<details><summary>Files not read (${(a.skipped || []).length})</summary><ul>${skipped}</ul></details>` : ""}
    ${warnings ? `<details><summary>Analysis notes (${(a.warnings || []).length})</summary><ul>${warnings}</ul></details>` : ""}`;
}

function reqById(id) {
  return reqState.doc.requirements.find((r) => r.id === id);
}
function renderConflicts(doc, editable) {
  const box = $("#req-conflicts");
  if (!doc.conflicts.length) {
    box.innerHTML = "";
    return;
  }
  box.innerHTML = `<h3>Conflicts</h3>` + doc.conflicts.map((c) => {
    const items = c.requirement_ids.map(reqById).filter(Boolean);
    const list = items.map((r) => `<li><span>${escapeHTML(r.instruction)}</span>
        ${r.quote ? `<blockquote>${escapeHTML(r.quote)}</blockquote>` : ""}
        ${editable && !c.resolved && items.length > 1 ? `<button type="button" data-keep="${r.id}" data-conflict="${c.id}">Keep this, remove the others</button>` : ""}</li>`).join("");
    const quotes = !items.length && c.quotes.length ? `<ul>${c.quotes.map((q) => `<li><blockquote>${escapeHTML(q)}</blockquote></li>`).join("")}</ul>` : "";
    return `<div class="req-conflict ${c.resolved ? "resolved" : ""}" data-conflict-card="${c.id}">
      <p><strong>${c.resolved ? "Resolved" : "Conflict"}:</strong> ${escapeHTML(c.reason)}</p>
      ${list ? `<ul>${list}</ul>` : ""}${quotes}
      ${c.resolved ? `<p class="hint">${escapeHTML(c.resolution || "Marked as resolved.")}</p>` : ""}
      ${editable ? (c.resolved
        ? `<button type="button" data-reopen="${c.id}">Reopen</button>`
        : `<button type="button" data-both="${c.id}">Both apply / resolved…</button>`) : ""}
    </div>`;
  }).join("");
}

const SECTION_OF = (key) => key.split(".")[0];
function renderRequirementSections(doc, editable) {
  const tax = reqState.data.taxonomy;
  const filter = $("#req-filter").value;
  const shown = (r) =>
    filter === "all" ||
    (filter === "hard" && r.type === "hard") ||
    (filter === "attention" && (r.status !== "confirmed" || r.confidence < 0.6 || r.edited || !r.quote_found));
  $("#req-body").innerHTML = tax.sections.map(([section, sectionLabel]) => {
    const cats = tax.categories.filter((c) => SECTION_OF(c.key) === section);
    const inSection = doc.requirements.filter((r) => SECTION_OF(r.category) === section);
    const attention = inSection.filter((r) => r.status !== "confirmed").length;
    const body = cats.map((cat) => {
      const items = doc.requirements.filter((r) => r.category === cat.key);
      const visible = items.filter(shown);
      if (!items.length && cat.key === "restrictions.unclassified") return "";
      const rows = visible.map((r) => requirementHTML(r, editable, tax)).join("");
      return `<div class="req-category">
        <div class="req-category-head"><h4>${escapeHTML(cat.label)}</h4>
          ${editable ? `<button type="button" data-add="${cat.key}">＋ Add</button>` : ""}</div>
        ${items.length ? rows || '<p class="muted">Hidden by the filter.</p>' : '<p class="muted req-unspecified">Unspecified - the brief does not say.</p>'}
      </div>`;
    }).join("");
    return `<details class="req-section" open><summary>${escapeHTML(sectionLabel)}
      <span class="hint">${inSection.length} requirement(s)${attention ? ` · ${attention} need attention` : ""}</span></summary>${body}</details>`;
  }).join("");
}
function chip(cls, text) {
  return `<span class="req-chip ${cls}">${escapeHTML(text)}</span>`;
}
function valueText(value) {
  return Array.isArray(value) ? value.join(" ") : String(value ?? "");
}
function requirementHTML(r, editable, tax) {
  const quoteNote = r.quote_found === "exact" ? "" : r.quote_found === "approximate"
    ? '<p class="hint">Closest matching line of the source (the AI quoted it slightly differently).</p>'
    : r.quote ? '<p class="error">This quotation was not found in the source text.</p>' : '<p class="hint">No quotation.</p>';
  const head = `<summary>${chip(r.status, REQ_STATUS[r.status])}${chip(r.type, REQ_TYPE[r.type])}
      ${chip("verify", REQ_VERIFY[r.verification])}${chip(r.confidence < 0.6 ? "low" : "conf", `${Math.round(r.confidence * 100)}%`)}
      ${r.applies_to.length ? chip("scope", r.applies_to.map(platformLabel).join(", ")) : ""}
      ${r.origin === "user" ? chip("user", "Added by you") : r.edited ? chip("user", "Edited") : ""}
      <span class="req-text">${escapeHTML(r.instruction)}</span>
      <span class="req-value">${escapeHTML(valueText(r.value))}</span></summary>`;
  const quote = `<div class="req-quote"><strong>Original quotation</strong> <span class="hint">(${escapeHTML(r.source.name)})</span>
      ${r.quote ? `<blockquote>${escapeHTML(r.quote)}</blockquote>` : ""}${quoteNote}
      ${r.missing?.length ? `<p class="error">Missing or invalid from the AI: ${escapeHTML(r.missing.join(", "))}</p>` : ""}
      ${r.notes.length ? `<ul class="hint">${r.notes.map((n) => `<li>${escapeHTML(n)}</li>`).join("")}</ul>` : ""}</div>`;
  if (!editable) return `<details class="req-item" data-req="${r.id}">${head}${quote}</details>`;
  const options = (map, current) => Object.entries(map).map(([k, v]) => `<option value="${k}" ${k === current ? "selected" : ""}>${escapeHTML(v)}</option>`).join("");
  const categories = tax.categories.map((c) => `<option value="${c.key}" ${c.key === r.category ? "selected" : ""}>${escapeHTML(c.label)}</option>`).join("");
  const scopes = ["youtube", "tiktok", "instagram", "x"].map((p) => `<label><input type="checkbox" data-field="applies_to" value="${p}" ${r.applies_to.includes(p) ? "checked" : ""} /> ${platformLabel(p)}</label>`).join("");
  return `<details class="req-item" data-req="${r.id}">${head}${quote}
    <div class="req-edit">
      <label>Instruction<textarea data-field="instruction" rows="2">${escapeHTML(r.instruction)}</textarea></label>
      <label>Normalized value<input data-field="value" value="${escapeHTML(valueText(r.value))}" /></label>
      <div class="req-edit-row">
        <label>Category<select data-field="category">${categories}</select></label>
        <label>Type<select data-field="type">${options(REQ_TYPE, r.type)}</select></label>
        <label>Verification<select data-field="verification">${options(REQ_VERIFY, r.verification)}</select></label>
        <label>Status<select data-field="status">${options(REQ_STATUS, r.status)}</select></label>
      </div>
      <label>Quotation from the brief (optional for your own requirements)<textarea data-field="quote" rows="2">${escapeHTML(r.quote)}</textarea></label>
      <fieldset class="req-scope"><legend>Applies only to (none = every platform)</legend>${scopes}</fieldset>
      <button type="button" class="danger" data-remove="${r.id}">Remove requirement</button>
    </div></details>`;
}

function markReqDirty() {
  reqState.dirty = true;
  $("#req-dirty").hidden = false;
  $("#req-save").disabled = false;
}
// Field edits update the working copy without re-rendering (keeps focus).
$("#req-body").addEventListener("change", (event) => {
  const field = event.target.dataset.field;
  const row = event.target.closest("[data-req]");
  if (!field || !row) return;
  const r = reqById(row.dataset.req);
  if (field === "applies_to") {
    r.applies_to = [...row.querySelectorAll('[data-field="applies_to"]:checked')].map((b) => b.value);
  } else {
    r[field] = event.target.value;
  }
  if (field === "category") renderRequirements();
  markReqDirty();
});
$("#req-body").addEventListener("input", (event) => {
  const field = event.target.dataset.field;
  const row = event.target.closest("[data-req]");
  if (!field || !row || field === "applies_to") return;
  reqById(row.dataset.req)[field] = event.target.value;
  markReqDirty();
});
$("#req-body").addEventListener("click", safe(async (event) => {
  const add = event.target.closest("[data-add]");
  const remove = event.target.closest("[data-remove]");
  if (add) {
    const id = `new_${Date.now().toString(36)}`;
    reqState.doc.requirements.push({
      id, category: add.dataset.add, instruction: "New requirement", value: "", type: "hard",
      verification: "manual", confidence: 1, quote: "", quote_found: false, applies_to: [],
      source: { id: "brief", name: "Campaign brief" }, status: "confirmed", origin: "user",
      edited: true, notes: [],
    });
    markReqDirty();
    renderRequirements();
    const row = document.querySelector(`[data-req="${id}"]`);
    row.open = true;
    row.querySelector('[data-field="instruction"]').select();
  } else if (remove) {
    const r = reqById(remove.dataset.remove);
    const ok = await askDialog({
      title: "Remove this requirement?",
      body: `"${r.instruction}" is removed from the draft when you save (it stays in the version history).`,
      confirmText: "Remove", danger: true,
    });
    if (!ok) return;
    reqState.doc.requirements = reqState.doc.requirements.filter((x) => x.id !== r.id);
    markReqDirty();
    renderRequirements();
  }
}));
$("#req-conflicts").addEventListener("click", safe(async (event) => {
  const keep = event.target.closest("[data-keep]");
  const both = event.target.closest("[data-both]");
  const reopen = event.target.closest("[data-reopen]");
  const doc = reqState.doc;
  if (keep) {
    const conflict = doc.conflicts.find((c) => c.id === keep.dataset.conflict);
    const kept = reqById(keep.dataset.keep);
    const drop = conflict.requirement_ids.filter((id) => id !== kept.id);
    doc.requirements = doc.requirements.filter((r) => !drop.includes(r.id));
    conflict.requirement_ids = [kept.id];
    conflict.resolved = true;
    conflict.resolution = `Kept: ${kept.instruction}`;
  } else if (both) {
    const note = await askDialog({
      title: "Mark this conflict as resolved",
      input: { label: "How is it resolved? (for example: both apply on different platforms)", placeholder: "Both apply" },
      confirmText: "Mark resolved",
      validate: (v) => (v ? "" : "Describe the resolution."),
    });
    if (!note) return;
    const conflict = doc.conflicts.find((c) => c.id === both.dataset.both);
    conflict.resolved = true;
    conflict.resolution = note;
  } else if (reopen) {
    const conflict = doc.conflicts.find((c) => c.id === reopen.dataset.reopen);
    conflict.resolved = false;
    conflict.resolution = null;
  } else return;
  markReqDirty();
  renderRequirements();
}));
$("#req-filter").addEventListener("change", () => renderRequirements());
for (const radio of document.querySelectorAll("[name=req-view]")) {
  radio.addEventListener("change", safe(async () => {
    if (!(await confirmLeaveRequirements())) {
      renderRequirements();
      return;
    }
    reqState.view = radio.value;
    const doc = reqState.view === "draft" ? reqState.data.draft : reqState.data.approved;
    reqState.doc = doc ? structuredClone(doc) : null;
    reqState.dirty = false;
    renderRequirements();
  }));
}
function reqError(message) {
  $("#req-error").textContent = message;
  $("#req-error").hidden = !message;
}
async function saveRequirements() {
  const id = campaignState.current.id;
  const doc = reqState.doc;
  const draft = await api(`/api/campaigns/${id}/requirements/save`, {
    revision: doc.revision,
    requirements: doc.requirements.map((r) => ({ ...r, id: r.id.startsWith("new_") ? null : r.id })),
    conflicts: doc.conflicts.map((c) => ({ id: c.id, resolved: c.resolved, resolution: c.resolution })),
  });
  reqState.dirty = false;
  await loadRequirements();
  return draft;
}
let reqBusy = false;                 // one requirements save/approval at a time
$("#req-save").addEventListener("click", safe(async () => {
  if (reqBusy) return;
  reqBusy = true;
  reqError("");
  try {
    await saveRequirements();
    notice("Requirements saved.");
  } catch (error) {
    reqError(error.message);
  } finally {
    reqBusy = false;
  }
}));
$("#req-approve").addEventListener("click", safe(async () => {
  if (reqBusy) return;
  reqBusy = true;
  $("#req-approve").setAttribute("aria-busy", "true");
  reqError("");
  try {
    if (reqState.dirty) await saveRequirements();
    const doc = reqState.data.draft;
    const open = doc.conflicts.filter((c) => !c.resolved).length;
    if (open) return reqError(`Resolve the ${open} conflict(s) before approving.`);
    const unclear = doc.requirements.filter((r) => r.status !== "confirmed").length;
    const ok = await askDialog({
      title: "Approve these requirements?",
      html: `<p>${doc.requirements.length} requirement(s) become the approved campaign requirements used by later steps.</p>
        ${unclear ? `<p class="error">${unclear} requirement(s) are still ambiguous or need clarification.</p>` : ""}`,
      confirmText: "Approve",
    });
    if (!ok) return;
    const id = campaignState.current.id;
    let replace = false;
    for (;;) {
      try {
        await api(`/api/campaigns/${id}/requirements/approve`, { revision: doc.revision, replace_approved: replace });
        break;
      } catch (error) {
        if (error.body?.needs_confirmation !== "approved_exists" || replace) throw error;
        const yes = await askDialog({ title: "Replace the approved requirements?", body: error.message, confirmText: "Replace", danger: true });
        if (!yes) return;
        replace = true;
      }
    }
    reqState.view = "approved";
    await loadRequirements();
    await loadCampaignList();
    // Approving completes the step: Production is next.
    if (campaignState.current?.id === id && reqState.data?.approved) {
      await goToCampaignStep("production");
      notice("Requirements approved. Next: add videos and find campaign clips.");
    } else {
      notice("Requirements approved.");
    }
  } catch (error) {
    reqError(error.message);
  } finally {
    reqBusy = false;
    $("#req-approve").removeAttribute("aria-busy");
  }
}));
$("#req-edit-approved").addEventListener("click", safe(async () => {
  await api(`/api/campaigns/${campaignState.current.id}/requirements/edit-approved`, {});
  reqState.view = "draft";
  await loadRequirements();
}));
$("#req-discard").addEventListener("click", safe(async () => {
  const ok = await askDialog({
    title: "Discard this draft?",
    body: "The draft is removed from review (a copy stays in the version history). Approved requirements are not affected.",
    confirmText: "Discard draft", danger: true,
  });
  if (!ok) return;
  await api(`/api/campaigns/${campaignState.current.id}/requirements/discard`, { confirm: true });
  reqState.view = "approved";
  await loadRequirements();
}));
$("#req-analyze").addEventListener("click", safe(async () => {
  reqError("");
  if (campaignState.dirty) return reqError("Save the campaign profile first, so the analysis reads your latest brief.");
  if (!(await confirmLeaveRequirements())) return;
  const id = campaignState.current.id;
  let replace = false;
  for (;;) {
    try {
      await api(`/api/campaigns/${id}/requirements/analyze`, { replace_draft: replace });
      break;
    } catch (error) {
      if (error.body?.needs_confirmation !== "draft_modified" || replace) return reqError(error.message);
      const yes = await askDialog({ title: "Replace your edited draft?", body: error.message, confirmText: "Analyse again", danger: true });
      if (!yes) return;
      replace = true;
    }
  }
  await loadRequirements();
  pollAnalysis();
}));
function pollAnalysis() {
  clearTimeout(reqState.poll);
  const id = campaignState.current?.id;
  const progress = $("#req-progress");
  const tick = async () => {
    if (campaignState.current?.id !== id) return;
    let data;
    try {
      data = await api(`/api/campaigns/${id}/requirements`);
    } catch (error) {
      progress.textContent = error.message;
      reqState.poll = setTimeout(tick, 3000);
      return;
    }
    const job = data.job;
    if (job?.status === "running") {
      progress.hidden = false;
      progress.textContent = `${job.message}${job.total ? ` · ${job.done} of ${job.total} parts` : ""}…`;
      reqState.data = { ...reqState.data, job };
      $("#req-analyze").disabled = true;
      reqState.poll = setTimeout(tick, 1500);
      return;
    }
    progress.hidden = true;
    if (job?.status === "done") reqState.view = data.draft ? "draft" : "approved";
    await loadRequirements();
    await loadCampaignList();
  };
  tick();
}

/* -------------------------------------------------- Campaign production
   Phases 12-15: videos -> campaign-aware discovery -> edit & brand ->
   compliance -> publish -> submission tracking. Uses real projects and jobs. */
const prodState = { data: null, poll: null, open: new Set(), selected: {} };

async function loadProduction() {
  const id = campaignState.current?.id;
  if (!id) return;
  const data = await api(`/api/campaigns/${id}/production`);
  if (campaignState.current?.id !== id) return;
  prodState.data = data;
  renderProduction();
  clearTimeout(prodState.poll);
  if (data.projects.some((p) => p.busy || ["queued", "running"].includes(p.status)) || productionBusy(data)) {
    prodState.poll = setTimeout(() => {
      if (!$("#campaign-prod").hidden) loadProduction().catch(() => {});
    }, 2000);
  }
}
let productionBusy = function (data) {
  return (data.publications || []).some((p) => ["queued", "uploading"].includes(p.upload?.state));
};
function prodError(message) {
  $("#prod-error").textContent = message;
  $("#prod-error").hidden = !message;
}
function clock(seconds) {
  const s = Math.max(0, Number(seconds) || 0);
  const m = Math.floor(s / 60);
  return `${m}:${(s - m * 60).toFixed(1).padStart(4, "0")}`;
}
function renderProduction() {
  const data = prodState.data;
  const c = data.campaign;
  const label = { approved: `Approved requirements (version ${c.requirements_version})`, draft: "Unapproved draft requirements", none: "No analysed requirements" };
  $("#prod-source").textContent = label[c.requirements_source];
  $("#prod-source").className = `req-state ${c.requirements_source === "approved" ? "approved" : "draft"}`;
  const [low, high] = data.duration_limits;
  const notes = [...c.notes];
  if (low || high) notes.push(`Campaign clip length: ${low ? `at least ${low} s` : ""}${low && high ? ", " : ""}${high ? `at most ${high} s` : ""}.`);
  $("#prod-notes").hidden = !notes.length;
  $("#prod-notes").innerHTML = notes.map((n) => `<p>${escapeHTML(n)}</p>`).join("");
  $("#prod-link-select").innerHTML = '<option value="">Choose a project</option>' + data.other_projects
    .map((p) => `<option value="${p.id}">${escapeHTML(p.title || p.id)}${p.linked_to ? " (linked to another campaign)" : ""}</option>`).join("");
  $("#prod-projects").innerHTML = data.projects.length
    ? data.projects.map(projectCardHTML).join("")
    : '<p class="muted">No videos yet. Add a video or link an existing project.</p>';
  if (typeof renderProductionLater === "function") renderProductionLater(data);
}
function projectCardHTML(p) {
  const running = p.busy || ["queued", "running"].includes(p.status);
  const progress = p.progress && p.progress.total ? ` · ${p.progress.done}/${p.progress.total}` : "";
  const cand = p.candidates;
  const items = cand.items;
  const stale = items.length && !cand.campaign_selection;
  const open = prodState.open.has(p.id);
  const selected = prodState.selected[p.id] || new Set();
  const rows = items.map((it) => {
    const chips = [
      ...it.matched.map((m) => `<span class="req-chip confirmed" title="${escapeHTML(m.instruction)}">✓ ${escapeHTML(m.ref)} ${escapeHTML(m.category.split(".")[1])}</span>`),
      ...it.unmet.map((m) => `<span class="req-chip requires_clarification" title="${escapeHTML(m.instruction)}">✗ ${escapeHTML(m.ref)} ${escapeHTML(m.category.split(".")[1])}</span>`),
    ].join(" ");
    const evidence = it.evidence.map((e) => `<blockquote><span class="hint">${clock(e.start)}</span> ${escapeHTML(e.text)}</blockquote>`).join("");
    return `<details class="prod-cand" data-cand="${p.id}:${it.number}">
      <summary><input type="checkbox" data-pick="${p.id}" value="${it.number}" ${selected.has(it.number) ? "checked" : ""} aria-label="Select clip ${it.number}" />
        <span class="prod-rank">#${it.rank ?? "-"}</span>
        <span class="req-text">${escapeHTML(it.title || "Clip")}</span>
        <span class="hint">${clock(it.start)}-${clock(it.end)} · ${it.duration.toFixed(1)} s</span>
        ${chip("conf", `score ${Number(it.score).toFixed(1)}`)}
        ${it.fallback ? chip("ambiguous", "Lower confidence") : ""}
        ${it.relevance != null ? chip(it.relevance >= 6 ? "confirmed" : "ambiguous", `campaign fit ${it.relevance}/10`) : ""}
      </summary>
      <p>${escapeHTML(it.explanation || "")}</p>
      ${chips ? `<p>${chips}</p>` : ""}
      ${evidence ? `<div><strong>Transcript evidence</strong>${evidence}</div>` : '<p class="hint">No transcript evidence was cited for this clip.</p>'}
      ${it.notes.length ? `<ul class="hint">${it.notes.map((n) => `<li>${escapeHTML(n)}</li>`).join("")}</ul>` : ""}
      ${it.story_score != null ? `<p class="hint">Story score ${it.story_score} · requirement coverage ${Math.round((it.coverage || 0) * 100)}%</p>` : ""}
    </details>`;
  }).join("");
  const warnings = (cand.selection.warnings || []).map((w) => `<li>${escapeHTML(w)}</li>`).join("");
  return `<div class="prod-project" data-project="${p.id}">
    <div class="prod-project-head">
      <div><strong>${escapeHTML(p.title || p.id)}</strong>
        <span class="hint">${escapeHTML(p.status || "")}${p.stage ? ` · ${escapeHTML(p.stage)}` : ""}${progress}</span></div>
      <div class="campaign-actions">
        <button type="button" data-discover="${p.id}" ${running ? "disabled" : ""}>${items.length ? "Find campaign clips again" : "Find campaign clips"}</button>
        <a href="#project/${p.id}" data-open-project="${p.id}">Open project</a>
        <button type="button" data-unlink="${p.id}" ${running ? "disabled" : ""}>Unlink</button>
      </div>
    </div>
    ${p.error ? `<p class="error">${escapeHTML(p.error)}</p>` : ""}
    ${stale ? '<p class="req-banner">These candidates were found without this campaign. Press "Find campaign clips" to rank them for the campaign.</p>' : ""}
    ${items.length ? `<details class="prod-cands" data-cands="${p.id}" ${open ? "open" : ""}><summary>${items.length} candidate clip(s), best first${cand.selection.threshold != null ? ` · quality floor ${cand.selection.threshold}` : ""}</summary>
      ${rows}
      ${warnings ? `<details><summary>Discovery notes</summary><ul>${warnings}</ul></details>` : ""}
      <div class="campaign-actions"><button type="button" class="primary" data-render="${p.id}" ${running ? "disabled" : ""}>Render selected for this campaign</button>
        <span class="hint">Uses the campaign's edit &amp; brand settings below.</span></div>
    </details>` : running ? "" : '<p class="muted">No candidates yet.</p>'}
  </div>`;
}
$("#campaign-prod").addEventListener("toggle", (event) => {
  const box = event.target.closest?.("[data-cands]");
  if (!box || event.target !== box) return;
  if (box.open) prodState.open.add(box.dataset.cands);
  else prodState.open.delete(box.dataset.cands);
}, true);
$("#campaign-prod").addEventListener("change", (event) => {
  const pick = event.target.closest("[data-pick]");
  if (!pick) return;
  const set = (prodState.selected[pick.dataset.pick] ||= new Set());
  if (pick.checked) set.add(Number(pick.value));
  else set.delete(Number(pick.value));
});
$("#campaign-prod").addEventListener("click", safe(async (event) => {
  const id = campaignState.current?.id;
  const target = event.target;
  if (target.closest("[data-pick]")) {
    event.stopPropagation();          // ticking a box does not open the details
    return;
  }
  const discover = target.closest("[data-discover]");
  const unlink = target.closest("[data-unlink]");
  const openProject = target.closest("[data-open-project]");
  prodError("");
  try {
    if (discover) {
      await api(`/api/campaigns/${id}/discover`, { project_id: discover.dataset.discover });
      notice("Campaign-aware discovery queued.");
      prodState.open.add(discover.dataset.discover);
      await loadProduction();
    } else if (unlink) {
      const ok = await askDialog({ title: "Unlink this video?", body: "The project and its clips stay; it is only no longer part of this campaign.", confirmText: "Unlink" });
      if (!ok) return;
      await api(`/api/campaigns/${id}/associate`, { project_id: unlink.dataset.unlink, link: false });
      await loadProduction();
    } else if (openProject) {
      event.preventDefault();
      if (typeof openProjectById === "function") await openProjectById(openProject.dataset.openProject);
      else location.hash = `#project/${openProject.dataset.openProject}`;
    } else if (typeof productionClick === "function") {
      await productionClick(event);
    }
  } catch (error) {
    prodError(error.message);
  }
}));
// Add a new video to the campaign, then open the project the server created
// (its returned ID, never a guess). One request at a time: a second click
// while it runs does nothing, and a retry after success gets the same project.
let prodAdding = false;
$("#prod-add-video").addEventListener("click", safe(async () => {
  if (prodAdding) return;
  prodError("");
  const source = $("#prod-source-input").value.trim();
  if (!source) return prodError("Enter a video file path or URL.");
  const button = $("#prod-add-video");
  const label = button.textContent;
  prodAdding = true;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  button.textContent = "Adding video…";
  let project;
  try {
    project = await api(`/api/campaigns/${campaignState.current.id}/videos`, { source });
  } catch (error) {
    prodError(error.message);
    return;
  } finally {
    prodAdding = false;
    button.disabled = false;
    button.removeAttribute("aria-busy");
    button.textContent = label;
  }
  if (!project || !project.id) {
    await loadProduction();
    return prodError("The video was added, but the server did not return its project. Open it from the list below.");
  }
  $("#prod-source-input").value = "";
  prodState.open.add(project.id);
  notice(project.existing
    ? "This video is already part of the campaign; opening its project."
    : "Video added; campaign-aware discovery started.");
  await openProjectById(project.id);
}));
$("#prod-link").addEventListener("click", safe(async () => {
  prodError("");
  const projectId = $("#prod-link-select").value;
  if (!projectId) return prodError("Choose a project to link.");
  try {
    await api(`/api/campaigns/${campaignState.current.id}/associate`, { project_id: projectId });
    notice("Project linked. Press \"Find campaign clips\" to rank its clips for this campaign.");
    await loadProduction();
  } catch (error) {
    prodError(error.message);
  }
}));

$("#tab-production").addEventListener("click", safe(async () => {
  if (!(await confirmLeaveCampaign()) || !(await confirmLeaveRequirements())) return;
  campaignTab("production");
  await loadProduction();
}));
async function openProjectById(id) {
  await selectProject(id);
}

/* Phase 13: campaign edit & brand settings, rendering, rendered clips. */
const renderState = { info: null, campaign: null, dirty: false };
async function loadRenderSettings(force = false) {
  const id = campaignState.current?.id;
  if (!force && renderState.campaign === id && renderState.info) return renderState.info;
  renderState.info = await api(`/api/campaigns/${id}/render-settings`);
  renderState.campaign = id;
  renderState.dirty = false;
  return renderState.info;
}
function renderProductionLater(data) {
  loadRenderSettings().then(renderSettingsPanel).catch((e) => prodError(e.message));
  renderClipsPanel(data);
  if (typeof renderHistoryPanel === "function") renderHistoryPanel(data);
}
function opt(values, current, labels = {}) {
  return values.map((v) => `<option value="${v}" ${v === current ? "selected" : ""}>${escapeHTML(labels[v] || v)}</option>`).join("");
}
function renderSettingsPanel(info) {
  const box = $("#prod-render-settings");
  if (renderState.dirty && box.innerHTML) return;          // keep the user's edits
  const s = info.settings;
  const src = info.sources;
  const from = (key) => (src[key] ? `<span class="hint" title="${escapeHTML(src[key])}">from the requirements</span>` : "");
  box.innerHTML = `<h3>3. Edit &amp; brand</h3>
    ${info.notes.length ? `<div class="req-banner">${info.notes.map((n) => `<p>${escapeHTML(n)}</p>`).join("")}</div>` : ""}
    <form id="prod-settings-form" class="prod-grid" novalidate>
      <label>Aspect ratio ${from("aspect")}<select name="aspect">${opt(["9:16", "16:9", "1:1"], s.aspect)}</select></label>
      <label>Resolution ${from("resolution")}<input name="resolution" value="${escapeHTML(s.resolution || "")}" placeholder="standard (1080x1920 for 9:16)" /></label>
      <label>Logo ${from("logo")}<select name="logo.enabled">${opt(["on", "off"], s.logo.enabled ? "on" : "off")}</select></label>
      <label>Logo position ${from("logo.position")}<select name="logo.position">${opt(["top-left", "top-right", "top-center", "bottom-left", "bottom-right", "bottom-center"], s.logo.position)}</select></label>
      <label>Logo width (% of frame)<input name="logo.width_pct" type="number" min="5" max="40" value="${s.logo.width_pct}" /></label>
      <label>Logo margin (%)<input name="logo.margin_pct" type="number" min="0" max="15" value="${s.logo.margin_pct}" /></label>
      <label>Logo shown ${from("logo.timing")}<select name="logo.timing">${opt(["whole", "start", "end"], s.logo.timing, { whole: "whole clip", start: "first seconds", end: "last seconds" })}</select></label>
      <label>Logo seconds<input name="logo.seconds" type="number" min="1" max="120" value="${s.logo.seconds}" /></label>
      <label>Logo opacity (%)<input name="logo.opacity" type="number" min="10" max="100" value="${s.logo.opacity}" /></label>
      <label>Hashtags go in ${from("text.hashtags_in")}<select name="text.hashtags_in">${opt(["description", "video"], s.text.hashtags_in, { description: "post description", video: "the video (on screen)" })}</select></label>
      <label>Mentions go in ${from("text.mentions_in")}<select name="text.mentions_in">${opt(["description", "video"], s.text.mentions_in, { description: "post description", video: "the video (on screen)" })}</select></label>
      <label>On-screen text (whole clip)<input name="text.banner" maxlength="200" value="${escapeHTML(s.text.banner)}" placeholder="${escapeHTML(info.required_text.join(" "))}" /></label>
      <label>On-screen text position<select name="text.banner_position">${opt(["top", "bottom"], s.text.banner_position)}</select></label>
      <label>Intro text<input name="text.intro_text" maxlength="200" value="${escapeHTML(s.text.intro_text)}" /></label>
      <label>Intro seconds<input name="text.intro_seconds" type="number" min="1" max="15" value="${s.text.intro_seconds}" /></label>
      <label>Outro text<input name="text.outro_text" maxlength="200" value="${escapeHTML(s.text.outro_text)}" /></label>
      <label>Outro seconds<input name="text.outro_seconds" type="number" min="1" max="15" value="${s.text.outro_seconds}" /></label>
    </form>
    <div class="campaign-actions">
      <button type="button" id="prod-settings-save" class="primary">Save edit settings</button>
      <button type="button" id="prod-settings-reset">Use the requirements' defaults</button>
      <span class="hint">${info.saved ? "Your saved settings" : "Derived from the requirements"} · captions use the project's caption style · Roman Hinglish captions are kept.</span>
    </div>`;
}
function settingsFromForm() {
  const form = $("#prod-settings-form");
  const v = (name) => form.elements[name].value;
  const n = (name) => Number(v(name));
  return {
    aspect: v("aspect"), resolution: v("resolution").trim() || null,
    logo: { enabled: v("logo.enabled") === "on", position: v("logo.position"), width_pct: n("logo.width_pct"),
      margin_pct: n("logo.margin_pct"), timing: v("logo.timing"), seconds: n("logo.seconds"), opacity: n("logo.opacity") },
    text: { hashtags_in: v("text.hashtags_in"), mentions_in: v("text.mentions_in"), banner: v("text.banner"),
      banner_position: v("text.banner_position"), intro_text: v("text.intro_text"), intro_seconds: n("text.intro_seconds"),
      outro_text: v("text.outro_text"), outro_seconds: n("text.outro_seconds") },
  };
}
$("#prod-render-settings").addEventListener("input", () => { renderState.dirty = true; });
function clipPoster(p, clip) {
  return `/media/${p.id}/clips/${encodeURIComponent(clip.name.replace(/\.mp4$/, ".png"))}`;
}
function renderClipsPanel(data) {
  const active = document.activeElement;
  if (active && $("#prod-clips").contains(active) && ["INPUT", "TEXTAREA", "SELECT"].includes(active.tagName)) {
    return;                       // the user is typing: the next refresh redraws it
  }
  const clips = data.projects.flatMap((p) => p.clips.map((clip) => ({ p, clip })));
  $("#prod-clips").innerHTML = `<h3>Campaign clips (${clips.length})</h3>` + (clips.length
    ? clips.sort((a, b) => b.clip.modified - a.clip.modified).map(({ p, clip }) => {
      const c = clip.campaign || {};
      const url = `/media/${p.id}/clips/${encodeURIComponent(clip.name)}`;
      return `<div class="prod-clip" data-clip="${p.id}/${escapeHTML(clip.name)}">
        <div class="prod-clip-head"><img src="${clipPoster(p, clip)}" alt="" loading="lazy" width="90" height="160" />
          <div class="prod-clip-body"><strong>${escapeHTML(c.candidate?.title || clip.title || clip.name)}</strong>
            <p class="hint">${escapeHTML(p.title || p.id)} · ${clip.duration != null ? `${Number(clip.duration).toFixed(1)} s` : ""} · ${formatSize(clip.size)} · rendered ${new Date((c.rendered_at || clip.modified) * 1000).toLocaleString()}
              · ${escapeHTML(c.settings?.aspect || "")}${c.settings?.logo?.enabled ? " · logo" : ""}</p>
            <p><a href="${url}" target="_blank" rel="noopener">Watch clip</a> · <span class="hint">${escapeHTML(clip.name)}</span></p>
            ${typeof clipExtraHTML === "function" ? clipExtraHTML(data, p, clip) : ""}
          </div></div></div>`;
    }).join("")
    : '<p class="muted">No campaign clips yet. Select candidates above and press "Render selected for this campaign".</p>');
}
async function productionClick(event) {
  const id = campaignState.current.id;
  const render = event.target.closest("[data-render]");
  if (render) {
    const pick = [...(prodState.selected[render.dataset.render] || [])];
    if (!pick.length) return prodError("Tick the candidates to render first.");
    if (renderState.dirty) return prodError("Save the edit settings first.");
    await api(`/api/campaigns/${id}/render`, { project_id: render.dataset.render, pick });
    notice(`Rendering ${pick.length} campaign clip(s).`);
    prodState.selected[render.dataset.render] = new Set();
    await loadProduction();
    return;
  }
  if (event.target.closest("#prod-settings-save")) {
    const info = await api(`/api/campaigns/${id}/render-settings`, { settings: settingsFromForm(), revision: renderState.info.revision });
    renderState.info = info;
    renderState.dirty = false;
    renderSettingsPanel(info);
    notice("Edit settings saved. New renders use them; existing clips are not changed.");
    return;
  }
  if (event.target.closest("#prod-settings-reset")) {
    const ok = await askDialog({ title: "Use the requirements' defaults?", body: "Your saved edit settings are replaced by the settings derived from the campaign requirements (a copy of the old ones is kept).", confirmText: "Use defaults" });
    if (!ok) return;
    renderState.info = await api(`/api/campaigns/${id}/render-settings`, { reset: true });
    renderState.dirty = false;
    renderSettingsPanel(renderState.info);
    return;
  }
  if (typeof productionClickLater === "function") await productionClickLater(event);
}

/* Phase 14: compliance checker results on each campaign clip. */
const STATUS_CLASS = { pass: "status-pass", needs_fix: "status-fail", manual_check: "status-manual",
  not_specified: "status-na", unable_to_verify: "status-unknown" };
const METHOD_LABEL = { measured: "measured in the video", ocr: "read on screen (OCR)", metadata: "from render/post metadata",
  transcript: "AI, from the transcript only", manual: "needs a person", none: "-" };
function complianceHTML(p, clip) {
  const c = clip.compliance || {};
  const job = c.job;
  const report = c.report;
  const running = job?.status === "running";
  const key = `${p.id}/${clip.name}`;
  let head = '<span class="hint">Not checked yet.</span>';
  if (report) {
    const n = report.counts;
    head = `<strong class="${report.overall === "pass" ? "status-pass" : report.overall === "needs_fix" ? "status-fail" : "status-manual"}">${escapeHTML(report.overall_label)}</strong>
      <span class="hint">${n.pass} pass · ${n.needs_fix} need fixing · ${n.manual_check} manual · ${n.unable_to_verify} unable to verify · ${n.not_specified} not specified · checked ${new Date(report.created * 1000).toLocaleString()}</span>
      ${report.stale ? `<p class="req-banner">This report is out of date: ${escapeHTML(report.stale_reasons.join(" "))} Check again.</p>` : ""}`;
  }
  const rows = report ? report.results.map((r) => `<tr>
      <td class="${STATUS_CLASS[r.status]}"><strong>${escapeHTML(r.status_label)}</strong></td>
      <td><strong>${escapeHTML(r.label || r.category)}</strong>${r.instruction ? `<br /><span class="hint">${escapeHTML(r.instruction)}</span>` : ""}
        ${r.applies_to?.length ? `<br /><span class="hint">only for ${escapeHTML(r.applies_to.join(", "))}</span>` : ""}</td>
      <td>${escapeHTML(r.explanation)}${r.evidence.length ? `<ul class="hint">${r.evidence.map((e) => `<li>${escapeHTML(e)}</li>`).join("")}</ul>` : ""}
        ${r.fix ? `<p><strong>Fix:</strong> ${escapeHTML(r.fix)}</p>` : ""}</td>
      <td class="hint">${escapeHTML(METHOD_LABEL[r.method] || r.method)}</td></tr>`).join("") : "";
  return `<div class="prod-compliance"><h4>Compliance</h4>${head}
    ${job?.status === "failed" ? `<p class="error">The check failed: ${escapeHTML(job.message)}</p>` : ""}
    ${running ? `<p class="hint">Checking… ${escapeHTML(job.message || "")}</p>` : ""}
    <div class="campaign-actions"><button type="button" data-check="${escapeHTML(key)}" ${running ? "disabled" : ""}>${report ? "Check again" : "Run compliance check"}</button>
      ${report?.overall === "needs_fix" ? '<span class="hint">Fix the settings in Edit &amp; brand (or pick another candidate), render again, then check the new clip.</span>' : ""}</div>
    ${report ? `<details class="prod-report"><summary>Full report (${report.results.length} checks)</summary>
      <p class="hint">${escapeHTML(report.disclaimer)} Requirements: ${escapeHTML(report.requirements_source)}${report.requirements_version ? ` v${escapeHTML(String(report.requirements_version))}` : ""}.</p>
      <table><thead><tr><th>Result</th><th>Requirement</th><th>Explanation and evidence</th><th>How checked</th></tr></thead><tbody>${rows}</tbody></table>
      ${report.informational.length ? `<p class="hint">Informational (not checked): ${report.informational.map((i) => escapeHTML(i.instruction)).join(" · ")}</p>` : ""}
      ${report.notes.length ? `<ul class="hint">${report.notes.map((n) => `<li>${escapeHTML(n)}</li>`).join("")}</ul>` : ""}
    </details>` : ""}</div>`;
}
function clipExtraHTML(data, p, clip) {
  return complianceHTML(p, clip) + (typeof publishHTML === "function" ? publishHTML(data, p, clip) : "");
}
const productionBusyBase = productionBusy;
productionBusy = function (data) {
  return productionBusyBase(data) || data.projects.some((p) => p.clips.some((c) => c.compliance?.job?.status === "running"));
};
async function productionClickLater(event) {
  const id = campaignState.current.id;
  const checkButton = event.target.closest("[data-check]");
  if (checkButton) {
    const [project, ...rest] = checkButton.dataset.check.split("/");
    await api(`/api/campaigns/${id}/compliance`, { project_id: project, clip: rest.join("/") });
    notice("Compliance check started.");
    await loadProduction();
    return;
  }
  if (typeof productionClickPublish === "function") await productionClickPublish(event);
}

/* Phase 15: publishing (existing YouTube queue / manual export) and tracking. */
const PUB_STATE = { queued: "Queued", uploading: "Uploading", uploaded: "Uploaded to YouTube",
  failed: "Upload failed", needs_attention: "Needs attention", quota_wait: "Waiting for YouTube quota", cancelled: "Cancelled", draft: "Draft",
  ready_for_manual_upload: "Ready for manual upload", published: "Published (recorded manually)" };
const SUB_LABEL = { not_started: "Not submitted", pending: "Submission pending", submitted: "Submitted to the campaign" };
function publishHTML(data, p, clip) {
  const t = clip.tracking;
  const key = `${p.id}/${clip.name}`;
  if (!t) {
    return `<div class="prod-publish"><h4>Publish</h4>
      <button type="button" data-pub-prepare="${escapeHTML(key)}">Prepare publishing</button>
      <span class="hint">Drafts the title and description from the campaign. Nothing is uploaded.</span></div>`;
  }
  const meta = t.metadata;
  const platforms = data.publishing.platforms;
  const yt = t.publications.find((x) => x.platform === "youtube" && x.mode === "api");
  const locked = yt && ["queued", "uploading", "uploaded", "needs_attention"].includes(yt.state);
  const pubs = t.publications.map((x) => `<li><strong>${escapeHTML(platforms[x.platform])}</strong>
      (${x.mode === "api" ? "uploaded by Chopify" : "manual"}): ${escapeHTML((x.state === "uploaded" && x.label) || PUB_STATE[x.state] || x.state)}
      ${x.state === "uploading" && x.progress != null ? ` ${Math.round(x.progress * 100)}%` : ""}
      ${x.url ? ` · <a href="${escapeHTML(x.url)}" target="_blank" rel="noopener">${escapeHTML(x.url)}</a> <button type="button" data-copy="${escapeHTML(x.url)}">Copy URL</button>` : ""}
      ${x.published_at ? ` · ${new Date(x.published_at * 1000).toLocaleString()}` : ""}
      ${x.error ? `<br /><span class="error">${escapeHTML(x.error)}</span>` : ""}
      ${x.package ? `<br /><span class="hint">Package: ${escapeHTML(x.package)}</span>` : ""}</li>`).join("");
  const platform = t.platform || "youtube";
  const youtubePanel = platform === "youtube" ? (data.youtube.connected
    ? `<label>Visibility<select data-pub-privacy="${escapeHTML(key)}">${data.publishing.privacy.map((v) => `<option value="${v}" ${v === meta.privacy ? "selected" : ""}>${v}</option>`).join("")}</select></label>
       <button type="button" class="primary" data-pub-youtube="${escapeHTML(key)}" ${locked ? "disabled" : ""}>Publish to YouTube…</button>
       ${yt && ["queued", "quota_wait", "failed"].includes(yt.state) ? `<button type="button" data-pub-cancel="${escapeHTML(key)}">Cancel upload</button>` : ""}
       ${yt && ["failed", "quota_wait", "needs_attention"].includes(yt.state) ? `<button type="button" data-pub-retry="${escapeHTML(key)}">${yt.state === "needs_attention" ? "Check again" : "Retry"}</button>` : ""}
       <span class="hint">Channel: ${escapeHTML(data.youtube.channel?.title || "connected")}. Scheduling is not supported by Chopify's YouTube integration; uploads start now (as ${escapeHTML(meta.privacy)}).</span>`
    : `<p class="req-banner">YouTube is not connected${data.youtube.client_configured ? "" : " (no OAuth client file yet)"}. Open a project's YouTube panel to connect your channel; nothing is uploaded until then.${data.youtube.error ? ` ${escapeHTML(data.youtube.error)}` : ""}</p>`)
    : `<button type="button" data-pub-export="${escapeHTML(key)}">Prepare ${escapeHTML(platforms[platform])} export package</button>
       <span class="hint">Chopify has no official ${escapeHTML(platforms[platform])} upload integration: publish manually, then record the URL.</span>`;
  const anyUrl = t.publications.find((x) => x.url)?.url;
  const reviewOptions = { pending: "External review pending", accepted: "Accepted", rejected: "Rejected", changes_requested: "Changes requested" };
  return `<div class="prod-publish" data-pub="${escapeHTML(key)}"><h4>Publish</h4>
    ${t.metadata_notes?.length ? `<ul class="hint">${t.metadata_notes.map((n) => `<li>${escapeHTML(n)}</li>`).join("")}</ul>` : ""}
    <div class="prod-grid">
      <label>Title<input data-meta="title" maxlength="100" value="${escapeHTML(meta.title)}" ${locked ? "disabled" : ""} /></label>
      <label>Hashtags (YouTube)<input data-meta="hashtags" value="${escapeHTML((meta.hashtags || []).join(" "))}" ${locked ? "disabled" : ""} /></label>
      <label>Platform<select data-meta="platform" ${locked ? "disabled" : ""}>${Object.entries(platforms).map(([k, v]) => `<option value="${k}" ${k === platform ? "selected" : ""}>${escapeHTML(v)}${data.publishing.api_platforms.includes(k) ? "" : " (manual)"}</option>`).join("")}</select></label>
    </div>
    <label>Description / caption<textarea data-meta="description" rows="4" ${locked ? "disabled" : ""}>${escapeHTML(meta.description)}</textarea></label>
    <div class="campaign-actions">
      <button type="button" data-pub-save="${escapeHTML(key)}" ${locked ? "disabled" : ""}>Save metadata</button>
      <button type="button" data-copy-field="description">Copy caption</button>
      <button type="button" data-pub-regenerate="${escapeHTML(key)}" ${locked ? "disabled" : ""}>Draft again from the campaign</button>
    </div>
    <div class="campaign-actions">${youtubePanel}</div>
    ${pubs ? `<ul>${pubs}</ul>` : ""}
    ${platform !== "youtube" || (yt && yt.state !== "uploaded") ? "" : ""}
    <div class="prod-add"><label>Published URL (manual or elsewhere)
      <input data-record-url="${escapeHTML(key)}" placeholder="https://…" /></label>
      <button type="button" data-pub-record="${escapeHTML(key)}">Save URL</button></div>
    <h4>Campaign submission</h4>
    <p>${escapeHTML(SUB_LABEL[t.submission.status])}${t.submission.submitted_at ? ` · ${new Date(t.submission.submitted_at * 1000).toLocaleString()}` : ""}
      · ${escapeHTML(t.stage.review_label)}${t.review.note ? `: ${escapeHTML(t.review.note)}` : ""}</p>
    <div class="campaign-actions">
      ${data.publishing.campaign_url ? `<a href="${escapeHTML(data.publishing.campaign_url)}" target="_blank" rel="noopener">Open campaign submission page</a>` : '<span class="hint">No campaign URL in the profile.</span>'}
      ${anyUrl ? `<button type="button" data-copy="${escapeHTML(anyUrl)}">Copy published URL</button>` : ""}
      ${t.submission.status !== "submitted" ? `<button type="button" data-pub-submitted="${escapeHTML(key)}" ${anyUrl ? "" : "disabled"}>Mark submission done</button>` : ""}
    </div>
    ${t.submission.status === "submitted" ? `<div class="prod-add"><label>External review result (from the campaign)
      <select data-review="${escapeHTML(key)}">${Object.entries(reviewOptions).map(([k, v]) => `<option value="${k}" ${k === t.review.status ? "selected" : ""}>${v}</option>`).join("")}</select></label>
      <label>Note<input data-review-note="${escapeHTML(key)}" value="${escapeHTML(t.review.note || "")}" /></label>
      <button type="button" data-pub-review="${escapeHTML(key)}">Save review result</button></div>` : ""}
  </div>`;
}
function renderHistoryPanel(data) {
  const rows = data.history.map((h) => {
    const s = h.stage;
    const pub = s.published.map((x) => `<a href="${escapeHTML(x.url)}" target="_blank" rel="noopener">${escapeHTML(data.publishing.platforms[x.platform])}</a>${x.label ? ` (${escapeHTML(x.label)})` : ""}`).join(", ");
    return `<tr><td>${escapeHTML(h.title || h.clip)}${h.clip_exists ? "" : ' <span class="error">(file missing)</span>'}</td>
      <td>${s.render_completed ? "✓" : "-"}</td><td>${escapeHTML(s.compliance || "-")}${s.compliance_stale ? " (out of date)" : ""}</td>
      <td>${pub || (s.publication_pending ? "pending" : s.publication_failed ? "failed" : "-")}</td>
      <td>${escapeHTML(SUB_LABEL[s.submission])}</td><td>${escapeHTML(s.review_label)}</td>
      <td class="hint">${new Date((h.updated || h.created) * 1000).toLocaleString()}</td></tr>`;
  }).join("");
  $("#prod-history").innerHTML = `<h3>Publishing history</h3>` + (rows
    ? `<div class="prod-history"><table><thead><tr><th>Clip</th><th>Rendered</th><th>Compliance</th><th>Published</th><th>Submission</th><th>Review</th><th>Updated</th></tr></thead><tbody>${rows}</tbody></table></div>`
    : '<p class="muted">Nothing published for this campaign yet.</p>');
}
function pubFields(key) {
  const box = document.querySelector(`[data-pub="${CSS.escape(key)}"]`);
  const get = (name) => box.querySelector(`[data-meta="${name}"]`).value;
  return {
    platform: get("platform"),
    metadata: { title: get("title"), description: get("description"),
      hashtags: get("hashtags").split(/[\s,]+/).map((x) => x.replace(/^#/, "")).filter(Boolean),
      privacy: box.querySelector("[data-pub-privacy]")?.value },
  };
}
async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    notice("Copied.");
  } catch {
    await askDialog({ title: "Copy this", input: { label: "Select and copy", value: text }, confirmText: "Done" });
  }
}
async function productionClickPublish(event) {
  const id = campaignState.current.id;
  const t = event.target;
  const on = (attr) => t.closest(`[${attr}]`)?.getAttribute(attr);
  let key;
  if ((key = on("data-copy"))) return copyText(key);
  if (t.closest("[data-copy-field]")) {
    const box = t.closest("[data-pub]");
    return copyText(box.querySelector('[data-meta="description"]').value);
  }
  if ((key = on("data-pub-prepare")) || (key = on("data-pub-regenerate"))) {
    const [project, ...rest] = key.split("/");
    if (on("data-pub-regenerate") && !(await askDialog({ title: "Draft the metadata again?", body: "Your edits to the title and description are replaced by a new draft from the campaign.", confirmText: "Draft again" }))) return;
    await api(`/api/campaigns/${id}/publish/prepare`, { project_id: project, clip: rest.join("/"), regenerate: Boolean(on("data-pub-regenerate")) });
  } else if ((key = on("data-pub-save"))) {
    const f = pubFields(key);
    await api(`/api/campaigns/${id}/publish/metadata`, { key, metadata: f.metadata, platform: f.platform });
    notice("Metadata saved.");
  } else if ((key = on("data-pub-youtube"))) {
    const f = pubFields(key);
    const ok = await askDialog({
      title: "Upload this clip to YouTube?",
      html: `<p>"${escapeHTML(f.metadata.title)}" is uploaded to your connected channel as <strong>${escapeHTML(f.metadata.privacy)}</strong>.</p><p class="hint">The saved title and description are used. Uploads continue in the background and resume after a restart.</p>`,
      confirmText: "Upload to YouTube",
    });
    if (!ok) return;
    await api(`/api/campaigns/${id}/publish/metadata`, { key, metadata: f.metadata, platform: "youtube" });
    await api(`/api/campaigns/${id}/publish/youtube`, { key, privacy: f.metadata.privacy, confirm: true });
    notice("Upload queued.");
  } else if ((key = on("data-pub-cancel"))) {
    await api(`/api/campaigns/${id}/publish/cancel`, { key });
  } else if ((key = on("data-pub-retry"))) {
    await api(`/api/campaigns/${id}/publish/retry`, { key });
  } else if ((key = on("data-pub-export"))) {
    const f = pubFields(key);
    await api(`/api/campaigns/${id}/publish/metadata`, { key, metadata: f.metadata, platform: f.platform });
    const result = await api(`/api/campaigns/${id}/publish/export`, { key, platform: f.platform });
    await askDialog({ title: `${result.package.platform_name} package ready`,
      html: `<p>Upload <code>${escapeHTML(result.package.video)}</code> to ${escapeHTML(result.package.platform_name)} and paste this caption:</p><pre class="prod-caption">${escapeHTML(result.package.caption)}</pre><p class="hint">Saved as a text file next to the project's clips. Then record the post URL here.</p>`,
      confirmText: "Done" });
  } else if ((key = on("data-pub-record"))) {
    const box = t.closest("[data-pub]");
    const url = box.querySelector("[data-record-url]").value.trim();
    await api(`/api/campaigns/${id}/publish/record`, { key, platform: pubFields(key).platform, url });
    notice("Published URL saved.");
  } else if ((key = on("data-pub-submitted"))) {
    const ok = await askDialog({ title: "Mark the campaign submission as done?", body: "Record this after you submitted the published URL on the campaign's page. The review result stays pending until you enter it.", confirmText: "Mark submitted" });
    if (!ok) return;
    await api(`/api/campaigns/${id}/publish/submission`, { key, status: "submitted" });
  } else if ((key = on("data-pub-review"))) {
    const box = t.closest("[data-pub]");
    await api(`/api/campaigns/${id}/publish/review`, { key, status: box.querySelector("[data-review]").value, note: box.querySelector("[data-review-note]").value });
    notice("Review result saved.");
  } else {
    return;
  }
  await loadProduction();
}
const productionBusyCompliance = productionBusy;
productionBusy = function (data) {
  return productionBusyCompliance(data) || data.projects.some((p) => p.clips.some((c) =>
    (c.tracking?.publications || []).some((x) => ["queued", "uploading"].includes(x.state) ||
      (x.status === "processing" && x.published_at > Date.now() / 1000 - 3600))));   // until YouTube confirms it
};

// ---- streamer / gameplay layout settings
function syncStreamSettings() {
  const form = $("#settings-form");
  const box = $("#stream-settings");
  if (!form || !box) return;
  box.hidden = form.elements.layout.value !== "stream";
  const region = form.elements.facecam_region.value;
  const status = $("#stream-status");
  if (region && !status.dataset.result)
    status.textContent = `Facecam marked by hand: ${region}. "Use detection" removes it.`;
}
$("#settings-form").elements.layout.addEventListener("change", syncStreamSettings);
function showFacecamResult(result) {
  const cam = result.facecam || {};
  const status = $("#stream-status");
  status.dataset.result = "1";
  status.textContent = cam.found
    ? `Facecam ${cam.method === "manual" ? "marked by hand" : `detected (${cam.method}, confidence ${Math.round((cam.confidence || 0) * 100)}%)`}: x ${cam.region[0]}, y ${cam.region[1]}, w ${cam.region[2]}, h ${cam.region[3]}.`
    : `Facecam not found: ${cam.reason || "no stable face"}. Press "Mark facecam" and drag a rectangle around the webcam.`;
  if (result.tracking) status.textContent += ` Gameplay: ${result.tracking}.`;
}
$("#facecam-detect").addEventListener(
  "click",
  safe(async () => {
    notice("Looking for the facecam in frames across the video…");
    const result = await api(`/api/projects/${state.id}/layout-detect`, {}, { timeout: 300000 });
    showFacecamResult(result);
    if (result.frame) $("#facecam-frame").src = result.frame;
  }),
);
$("#facecam-clear").addEventListener("click", () => {
  $("#settings-form").elements.facecam_region.value = "";
  $("#facecam-box").hidden = true;
  $("#stream-status").textContent =
    "Automatic facecam detection will be used. Press Save settings.";
});
$("#facecam-mark").addEventListener(
  "click",
  safe(async () => {
    const picker = $("#facecam-picker");
    picker.hidden = false;
    if (!$("#facecam-frame").getAttribute("src")) {
      const result = await api(`/api/projects/${state.id}/layout-frame`, {}, { timeout: 120000 });
      $("#facecam-frame").src = result.frame;
    }
  }),
);
(function facecamDrag() {
  const stage = document.querySelector(".facecam-stage");
  if (!stage) return;
  let origin = null;
  const box = $("#facecam-box");
  const point = (event) => {
    const r = stage.getBoundingClientRect();
    return {
      x: Math.min(1, Math.max(0, (event.clientX - r.left) / r.width)),
      y: Math.min(1, Math.max(0, (event.clientY - r.top) / r.height)),
    };
  };
  const draw = (a, b) => {
    const x = Math.min(a.x, b.x), y = Math.min(a.y, b.y);
    const w = Math.abs(a.x - b.x), h = Math.abs(a.y - b.y);
    Object.assign(box.style, {
      left: `${x * 100}%`, top: `${y * 100}%`, width: `${w * 100}%`, height: `${h * 100}%`,
    });
    box.hidden = false;
    return { x, y, w, h };
  };
  stage.addEventListener("pointerdown", (event) => {
    origin = point(event);
    try {
      stage.setPointerCapture(event.pointerId);
    } catch {
      // synthetic or already released pointer: dragging still works
    }
  });
  stage.addEventListener("pointermove", (event) => {
    if (origin) draw(origin, point(event));
  });
  stage.addEventListener("pointerup", (event) => {
    if (!origin) return;
    const r = draw(origin, point(event));
    origin = null;
    if (r.w < 0.03 || r.h < 0.03) return;
    const round = (v) => Math.round(v * 10000) / 10000;
    const region = { x: round(r.x), y: round(r.y), w: round(r.w), h: round(r.h) };
    $("#settings-form").elements.facecam_region.value = JSON.stringify(region);
    $("#stream-status").textContent = `Facecam marked: ${JSON.stringify(region)}. Press Save settings to keep it.`;
  });
})();
$("#layout-preview").addEventListener(
  "click",
  safe(async () => {
    notice("Rendering a layout preview with the saved settings…");
    const result = await api(`/api/projects/${state.id}/layout-preview`, {}, { timeout: 300000 });
    const img = $("#layout-preview-image");
    img.src = result.image;
    img.hidden = false;
    showFacecamResult(result);
  }),
);

/* ------------------------------------------------------- Share & Export
   One place to send a rendered clip to YouTube, Instagram, TikTok and X.
   Publish… goes through each platform's official API (YouTube through the
   existing upload queue) after a review dialog and your confirmation; a
   platform is shown as published only when it confirmed the post.
   "Export packages" is the manual fallback: files to post yourself. */
const shareState = { spec: null, pub: null, project: null, data: null, clip: null,
  platforms: new Set(), textFor: null, busy: false, preparing: [], jobs: [],
  custom: {}, creator: null, tiktokMode: "draft" };
const SHARE_ICONS = {
  youtube: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="2" y="5" width="20" height="14" rx="4" fill="#ff3d3d"/><path d="M10 9l5 3-5 3z" fill="#fff"/></svg>',
  instagram: '<svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="5.5" fill="none" stroke="#f77ab4" stroke-width="2"/><circle cx="12" cy="12" r="4.2" fill="none" stroke="#f77ab4" stroke-width="2"/><circle cx="17.3" cy="6.7" r="1.3" fill="#f77ab4"/></svg>',
  tiktok: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3v11.2a3.3 3.3 0 1 1-3.3-3.3" fill="none" stroke="#5ee6e6" stroke-width="2.4" stroke-linecap="round"/><path d="M14 3c.4 2.6 2.3 4.4 5 4.6" fill="none" stroke="#ff5b7f" stroke-width="2.4" stroke-linecap="round"/></svg>',
  x: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 4l16 16M20 4L4 20" stroke="#eef0e9" stroke-width="2.4" stroke-linecap="round"/></svg>',
};
const SHARE_ORDER = ["youtube", "instagram", "tiktok", "x"];
const ACTIVE_JOB = ["ready", "queued", "uploading", "processing", "rate_limited"];
function shareIcon(platform) {
  return `<span class="share-icon">${SHARE_ICONS[platform] || ""}</span>`;
}
function shareChip(status, label) {
  return `<span class="share-chip share-${escapeHTML(status)}">${escapeHTML(label || status)}</span>`;
}
// Character counting, identical to share.py (tests compare the two).
// X: NFC; code points in X_LIGHT weigh 1 (Latin, Indian scripts), others 2;
// an emoji counts 2 however many code points it has; a link counts 23 (a
// bare domain the larger of 23 and its own length).
const X_LIGHT = [[0, 4351], [8192, 8205], [8208, 8223], [8242, 8247]];
const X_SCHEME_URL = /\b(?:https?:\/\/|www\.)[^\s]+/gi;
const X_BARE_URL = /(?<![\w@./-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+(?:com|net|org|info|io|co|in|gg|tv|me|ly|be|us|uk|app|dev|xyz|ai|ca|de|fr|jp)(?![\w-])(?:\/[^\s]*)?/gi;
const X_SEQUENCE = new Set([0xfe0e, 0xfe0f, 0x20e3]);
const isPictographic = (cp) =>
  (cp >= 0x1f000 && cp <= 0x1faff) || (cp >= 0x2600 && cp <= 0x27bf) ||
  (cp >= 0x2300 && cp <= 0x23ff) || (cp >= 0x2b00 && cp <= 0x2bff);
const isModifier = (cp) =>
  X_SEQUENCE.has(cp) || (cp >= 0x1f3fb && cp <= 0x1f3ff) || (cp >= 0xe0020 && cp <= 0xe007f);
function emojiAt(cps, i) {
  const n = cps.length, cp = cps[i];
  if (cp >= 0x1f1e6 && cp <= 0x1f1ff)
    return i + 1 < n && cps[i + 1] >= 0x1f1e6 && cps[i + 1] <= 0x1f1ff ? 2 : 1;
  if (!(isPictographic(cp) || (i + 1 < n && X_SEQUENCE.has(cps[i + 1])))) return 0;
  let j = i + 1;
  while (j < n && isModifier(cps[j])) j++;
  while (j + 1 < n && cps[j] === 0x200d && isPictographic(cps[j + 1])) {
    j += 2;
    while (j < n && isModifier(cps[j])) j++;
  }
  return j - i;
}
function xWeighted(text) {
  const cps = [...text].map((c) => c.codePointAt(0));
  let total = 0;
  for (let i = 0; i < cps.length; ) {
    const size = emojiAt(cps, i);
    if (size) {
      total += 2;
      i += size;
      continue;
    }
    total += X_LIGHT.some(([a, b]) => cps[i] >= a && cps[i] <= b) ? 1 : 2;
    i++;
  }
  return total;
}
function xLength(text) {
  text = String(text || "").normalize("NFC");
  const spans = [
    ...[...text.matchAll(X_SCHEME_URL)].map((m) => [m.index, m.index + m[0].length, true]),
    ...[...text.matchAll(X_BARE_URL)].map((m) => [m.index, m.index + m[0].length, false]),
  ].sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  let total = 0, pos = 0;
  for (const [start, end, scheme] of spans) {
    if (start < pos) continue;
    total += xWeighted(text.slice(pos, start));
    total += scheme ? 23 : Math.max(23, xWeighted(text.slice(start, end)));
    pos = end;
  }
  return total + xWeighted(text.slice(pos));
}
// UTF-16 code units (JavaScript's own string length): TikTok's unit, and a
// conservative count for Instagram.
const utf16Length = (text) => String(text || "").length;
const hashtagsIn = (text) =>
  String(text || "").match(/(?<![\p{L}\p{M}\p{N}_#&])#(?=[^\s#])[^\s#,.!?;:()[\]{}<>"']+/gu) || [];
function shareText() {
  const form = $("#share-text-form");
  return {
    title: form.elements.title.value.trim(),
    caption: form.elements.caption.value.trim(),
    hashtags: form.elements.hashtags.value.split(/\s+/).map((h) => h.replace(/^#/, "")).filter(Boolean),
  };
}
function postText(platform, text) {
  const tags = text.hashtags.map((h) => "#" + h).join(" ");
  const body = platform === "x" ? text.title : [text.title, text.caption].filter(Boolean).join("\n\n");
  return [body, tags].filter(Boolean).join("\n\n");
}
function connectionOf(platform) {
  return shareState.pub?.connections?.[platform] || null;
}
function modeText(platform, conn) {
  if (!conn) return "";
  if (conn.provider === "rizamo") return "Through Rizamo (free plan) · Rizamo confirms the post";
  if (conn.provider === "manual") return "Manual export only: Chopify prepares the package, you post it yourself";
  if (platform === "youtube") return "Direct upload · existing upload queue";
  if (platform === "tiktok")
    return conn.mode === "direct" ? "Direct Post (audited app)" : "Draft upload · you post it in TikTok";
  if (platform === "x") return `Direct publish · about $${conn.cost?.post_usd ?? "0.015"} per post`;
  return "Direct publish";
}

// ------------------------------------------------------------ loading
async function showShare(projectId = null, clipName = null) {
  state.id = null;
  showView("share");
  history.replaceState(null, "", projectId ? `#share/${projectId}` : "#share");
  const [data, pub] = await Promise.all([api("/api/share"), api("/api/publishing")]);
  shareState.spec = data;
  shareState.pub = pub;
  const select = $("#share-project");
  const withClips = data.projects.filter((p) => p.clips > 0);
  select.innerHTML =
    `<option value="">${withClips.length ? "Choose a project" : "No project has rendered clips yet"}</option>` +
    withClips
      .map((p) => `<option value="${escapeHTML(p.id)}">${escapeHTML(p.title)} · ${p.clips} clip${p.clips === 1 ? "" : "s"}</option>`)
      .join("");
  const wanted = projectId || shareState.project || (withClips.length === 1 ? withClips[0].id : "");
  select.value = withClips.some((p) => p.id === wanted) ? wanted : "";
  if (projectId && select.value !== projectId)
    notice("That project has no rendered clips yet. Export clips first, then share them.", true);
  if (shareState.project !== (select.value || null)) shareState.textFor = null;
  shareState.project = select.value || null;
  if (clipName) shareState.clip = clipName;
  const yt = connectionOf("youtube");
  $("#share-youtube-account").innerHTML = yt?.state === "connected"
    ? `YouTube uploads go to <strong>${escapeHTML(yt.account?.name || "your channel")}</strong>. Accounts and developer apps for every platform: <button type="button" class="link" data-goto="settings" data-goto-arg="settings-publishing">Settings → Publishing accounts</button>.`
    : `Connect accounts in <button type="button" class="link" data-goto="settings" data-goto-arg="settings-publishing">Settings → Publishing accounts</button>. A platform that is not connected can still get a manual export package.`;
  renderShareDestinations();
  renderShareHistory(data.history, pub.jobs);
  await loadShareProject();
}
async function loadShareProject() {
  const id = shareState.project;
  if (!id) {
    shareState.data = null;
    shareState.clip = null;
    shareState.jobs = [];
    renderShareClips();
    await loadShareText();
    renderShareDestinations();
    renderShareResults();
    return;
  }
  const data = await api(`/api/projects/${id}/share`);
  if (shareState.project !== id) return;
  shareState.data = data;
  if (!data.clips.some((c) => c.name === shareState.clip))
    shareState.clip = data.clips.length === 1 ? data.clips[0].name : null;
  renderShareClips();
  await loadShareText();
  await loadShareJobs();
  renderShareDestinations();
  renderShareResults();
}
async function loadShareJobs() {
  if (!shareState.project || !shareState.clip) {
    shareState.jobs = [];
    return;
  }
  const result = await api(`/api/projects/${shareState.project}/publish-jobs?clip=${encodeURIComponent(shareState.clip)}`);
  shareState.jobs = result.jobs;
}
async function refreshShare() {
  if (state.view !== "share") return;
  const [overview, pub] = await Promise.all([api("/api/share"), api("/api/publishing")]);
  shareState.pub = pub;
  renderShareHistory(overview.history, pub.jobs);
  if (!shareState.project) {
    renderShareDestinations();
    return;
  }
  const data = await api(`/api/projects/${shareState.project}/share`);
  shareState.data = data;
  await loadShareJobs();
  renderShareClips();
  renderShareDestinations();
  renderShareResults();
}
function currentShareClip() {
  return shareState.data?.clips.find((c) => c.name === shareState.clip) || null;
}
function latestJob(platform) {
  return [...shareState.jobs].filter((j) => j.platform === platform)
    .sort((a, b) => (b.updated || 0) - (a.updated || 0))[0] || null;
}

// ------------------------------------------------------------ rendering
function renderShareClips() {
  const clips = shareState.data?.clips || [];
  $("#share-clip-count").textContent = shareState.data ? `${clips.length} CLIP${clips.length === 1 ? "" : "S"}` : "";
  const markup = clips.length
    ? clips
        .map((c) => {
          const on = c.name === shareState.clip;
          const chips = SHARE_ORDER.map((p) => {
            const d = c.destinations[p];
            return d && d.status !== "not_prepared"
              ? `<span class="mini-dest share-${escapeHTML(d.status)}" title="${escapeHTML(`${shareState.spec.platforms[p].name}: ${d.label}`)}">${shareIcon(p)}<span class="sr-only">${escapeHTML(`${shareState.spec.platforms[p].name}: ${d.label}`)}</span></span>`
              : "";
          }).join("");
          return `<button type="button" role="radio" aria-checked="${on}" class="share-clip${on ? " selected" : ""}" data-share-pick="${escapeHTML(c.name)}">${c.poster ? `<img src="${encodeURI(c.poster)}" alt="" loading="lazy" width="54" height="72">` : '<span class="share-noposter" aria-hidden="true">▶</span>'}<span class="share-clip-text"><strong>${escapeHTML(c.title)}</strong><small>${c.duration ? formatDuration(c.duration) : ""}${c.bytes ? ` · ${formatSize(c.bytes)}` : ""}</small><span class="mini-dests">${chips}</span></span></button>`;
        })
        .join("")
    : `<p class="muted">${shareState.project ? "This project has no rendered clips." : "Choose a project with rendered clips."}</p>`;
  if (shareState.clipsMarkup !== markup) {
    $("#share-clips").innerHTML = markup;
    shareState.clipsMarkup = markup;
  }
}
function renderShareDestinations() {
  if (!shareState.spec) return;
  const markup = SHARE_ORDER.map((p) => {
    const info = shareState.spec.platforms[p];
    const conn = connectionOf(p);
    const on = shareState.platforms.has(p);
    const account = conn?.account?.name ? `<span class="share-account">@${escapeHTML(String(conn.account.name).replace(/^@/, ""))}</span>` : "";
    const why = conn && conn.state !== "connected" ? `<small class="share-why">${escapeHTML(conn.reason || "")}</small>` : `<small>${escapeHTML(modeText(p, conn))}</small>`;
    return `<button type="button" class="share-dest${on ? " selected" : ""}" aria-pressed="${on}" data-share-dest="${p}">${shareIcon(p)}<span class="share-dest-text"><strong>${escapeHTML(info.name)} ${account}</strong>${conn ? shareChip(`conn-${conn.state}`, conn.label) : ""}<small class="share-provider">${escapeHTML(p === "youtube" ? "YouTube (your channel)" : conn?.provider_name || "")}</small>${why}</span><span class="share-check" aria-hidden="true">${on ? "✓" : ""}</span></button>`;
  }).join("");
  if (shareState.destMarkup !== markup) {
    $("#share-destinations").innerHTML = markup;
    shareState.destMarkup = markup;
  }
  const count = shareState.platforms.size;
  $("#share-dest-count").textContent = count ? `${count} SELECTED` : "NONE SELECTED";
  renderPlatformSettings();
  updateShareSummary();
}
async function loadShareText() {
  const clip = shareState.clip;
  const form = $("#share-text-form");
  if (!clip || !shareState.project) {
    form.reset();
    shareState.textFor = null;
    shareState.custom = {};
    $("#share-text-source").textContent = "";
    renderPlatformSettings();
    updateShareSummary();
    return;
  }
  const key = `${shareState.project}/${clip}`;
  if (shareState.textFor === key) return;
  const text = await api(`/api/projects/${shareState.project}/share-text?clip=${encodeURIComponent(clip)}`);
  if (`${shareState.project}/${shareState.clip}` !== key) return;
  shareState.textFor = key;
  shareState.custom = {};
  form.elements.title.value = text.title || "";
  form.elements.caption.value = text.caption || "";
  form.elements.hashtags.value = (text.hashtags || []).join(" ");
  $("#share-text-source").textContent = text.source === "youtube_draft" ? "FROM YOUR YOUTUBE DRAFT" : "SUGGESTED · EDIT FREELY";
  renderPlatformSettings(true);
  updateShareSummary();
}
// Per-platform text starts as the common text; once you edit it, it is yours.
function platformText(p) {
  const field = document.querySelector(`[data-ptext="${p}"]`);
  return field ? field.value : postText(p, shareText());
}
function renderPlatformSettings(reset = false) {
  const box = $("#share-platform-settings");
  const chosen = SHARE_ORDER.filter((p) => shareState.platforms.has(p));
  const keep = {};
  for (const el of box.querySelectorAll("[data-popt]")) keep[el.dataset.popt] = el.type === "checkbox" ? el.checked : el.value;
  const ytConn = connectionOf("youtube");
  const tk = connectionOf("tiktok");
  const parts = chosen.map((p) => {
    const name = shareState.spec.platforms[p].name;
    const text = shareState.custom[p] && !reset ? shareState.custom[p] : postText(p, shareText());
    const label = p === "x" ? "Post text" : p === "youtube" ? "Description (with hashtags)" : "Caption";
    let extra = "";
    if (p === "youtube")
      extra = `<div class="pair"><label>Privacy<select data-popt="youtube.privacy"><option value="private">Private</option><option value="unlisted">Unlisted</option><option value="public">Public</option></select></label><label class="check"><input type="checkbox" data-popt="youtube.made_for_kids"> Made for kids</label></div>`;
    if (p === "instagram")
      extra = `<label class="check"><input type="checkbox" data-popt="instagram.share_to_feed" checked> Also show the Reel in the feed</label>`;
    if (p === "tiktok" && tk?.provider === "rizamo" && tk?.can_publish && shareState.tiktokMode !== "direct") {
      // Through Rizamo TikTok always posts with the creator's own choices.
      shareState.tiktokMode = "direct";
      setTimeout(() => loadCreatorInfo(), 0);
    }
    if (p === "tiktok") {
      const direct = tk?.direct_post?.enabled;
      const viaRizamo = tk?.provider === "rizamo";
      extra = `<fieldset class="tiktok-mode"><legend>How to send it</legend><label class="check"><input type="radio" name="tiktok-mode" value="draft" data-popt="tiktok.mode.draft" ${shareState.tiktokMode !== "direct" ? "checked" : ""}> Upload a draft to my TikTok inbox (I finish and post it in TikTok)</label><label class="check"><input type="radio" name="tiktok-mode" value="direct" data-popt="tiktok.mode.direct" ${shareState.tiktokMode === "direct" ? "checked" : ""} ${direct ? "" : "disabled"}> Post directly${direct ? "" : " (not available: " + escapeHTML(tk?.direct_post?.reason || "") + ")"}</label></fieldset>`;
      if (direct && shareState.tiktokMode === "direct") {
        const c = shareState.creator;
        extra += c
          ? `<p class="hint">Posting as <strong>${escapeHTML(c.creator_nickname || c.creator_username || "")}</strong></p><label>Who can see this post<select data-popt="tiktok.privacy_level" required><option value="">Choose…</option>${(c.privacy_level_options || []).map((o) => `<option value="${escapeHTML(o)}">${escapeHTML(o.replaceAll("_", " ").toLowerCase())}</option>`).join("")}</select></label><label class="check"><input type="checkbox" data-popt="tiktok.allow_comment" ${c.comment_disabled ? "disabled" : "checked"}> Allow comments</label><label class="check"><input type="checkbox" data-popt="tiktok.allow_duet" ${c.duet_disabled ? "disabled" : ""}> Allow Duet</label><label class="check"><input type="checkbox" data-popt="tiktok.allow_stitch" ${c.stitch_disabled ? "disabled" : ""}> Allow Stitch</label><label class="check"><input type="checkbox" data-popt="tiktok.brand_organic"> Promotes my own brand or business</label><label class="check"><input type="checkbox" data-popt="tiktok.brand_content"> Paid partnership (branded content)</label>${viaRizamo ? `<p class="hint">${escapeHTML(tk.video_privacy || "")}</p><fieldset class="tiktok-ai"><legend>AI-generated content</legend><label class="check"><input type="radio" name="tiktok-ai" data-popt="tiktok.ai_yes"> Yes, this video is AI-generated</label><label class="check"><input type="radio" name="tiktok-ai" data-popt="tiktok.ai_no"> No</label></fieldset>` : ""}<label class="check"><input type="checkbox" data-popt="tiktok.consent"> ${escapeHTML(tk.consent || "")}</label>`
          : '<p class="hint">Loading your TikTok creator settings…</p>';
      }
    }
    if (p === "x") extra = `<p class="hint">${escapeHTML(connectionOf("x")?.cost?.note || "")}</p>`;
    return `<fieldset class="platform-settings" data-platform-settings="${p}"><legend>${shareIcon(p)} ${escapeHTML(name)}</legend><label>${label}<textarea rows="${p === "x" ? 3 : 4}" data-ptext="${p}">${escapeHTML(text)}</textarea></label><p class="hint" data-pcount="${p}"></p>${extra}</fieldset>`;
  }).join("");
  box.innerHTML = parts;
  for (const [key, value] of Object.entries(keep)) {
    const el = box.querySelector(`[data-popt="${CSS.escape(key)}"]`);
    if (el && !el.disabled) {
      if (el.type === "checkbox" || el.type === "radio") el.checked = value;
      else el.value = value;
    }
  }
  if (!("youtube.privacy" in keep) && box.querySelector('[data-popt="youtube.privacy"]'))
    box.querySelector('[data-popt="youtube.privacy"]').value = ytConn?.default_privacy || "private";
  updatePlatformCounters();
}
function updatePlatformCounters() {
  for (const p of SHARE_ORDER) {
    const out = document.querySelector(`[data-pcount="${p}"]`);
    if (!out) continue;
    const text = platformText(p);
    let msg = "";
    let ok = true;
    if (p === "x") {
      const n = xLength(text);
      ok = n <= 280;
      msg = `${n}/280 (X counting; standard accounts)`;
    } else if (p === "youtube") {
      const title = shareText().title;
      ok = title.length <= 100;
      msg = `Title ${title.length}/100 · description sent with #Shorts`;
    } else {
      const n = utf16Length(text);
      const tags = hashtagsIn(text).length;
      ok = n <= 2200 && (p !== "instagram" || tags <= 30);
      msg = `${n}/2200${p === "instagram" ? ` · ${tags}/30 hashtags` : ""}`;
    }
    out.textContent = msg + (ok ? "" : " · over the limit");
    out.classList.toggle("over", !ok);
  }
}
function updateShareSummary() {
  if (!shareState.spec) return;
  const clip = currentShareClip();
  const chosen = SHARE_ORDER.filter((p) => shareState.platforms.has(p));
  const text = shareText();
  const counters = [];
  for (const p of chosen) {
    if (p === "youtube") counters.push({ ok: text.title.length <= 100, text: `YouTube title ${text.title.length}/100` });
    else if (p === "x") {
      const n = xLength(postText("x", text));
      counters.push({ ok: n <= 280, text: `X post ${n}/280` });
    } else {
      const body = postText(p, text);
      const n = utf16Length(body);
      const tags = hashtagsIn(body).length;
      counters.push({ ok: n <= 2200, text: `${shareState.spec.platforms[p].name} caption ${n}/2200` });
      if (p === "instagram") counters.push({ ok: tags <= 30, text: `Instagram hashtags ${tags}/30` });
    }
  }
  $("#share-counters").innerHTML = counters
    .map((c) => `<li class="${c.ok ? "" : "over"}">${escapeHTML(c.text)}${c.ok ? "" : " · over the limit"}</li>`)
    .join("");
  const publishable = chosen.filter((p) => connectionOf(p)?.can_publish);
  const base = !!clip && chosen.length > 0 && !!text.title && !shareState.busy;
  const exportable = chosen.filter((p) => p !== "youtube");
  const prep = $("#share-prepare");
  prep.disabled = !(base && exportable.length);
  prep.textContent = shareState.busy && shareState.preparing.length
    ? "Preparing…"
    : `Export package${exportable.length === 1 ? "" : "s"}${exportable.length ? ` (${exportable.length})` : ""}`;
  const pub = $("#share-publish");
  pub.disabled = !(base && publishable.length);
  pub.textContent = publishable.length > 1 ? `Publish to ${publishable.length}…` : publishable.length === 1
    ? `Publish to ${shareState.spec.platforms[publishable[0]].name}…` : "Publish…";
  const blocked = chosen.filter((p) => !connectionOf(p)?.can_publish).map((p) => shareState.spec.platforms[p].name);
  $("#share-summary").textContent = !clip
    ? "Choose a clip first."
    : !chosen.length
      ? "Choose one or more destinations."
      : !text.title
        ? "Add a title."
        : blocked.length
          ? `${blocked.join(", ")}: not ready to publish (see the card). You can still export a manual package.`
          : "Publish… shows every post for review before anything is sent.";
}
function jobBlock(job) {
  if (!job) return "";
  const progress = typeof job.progress === "number" && job.state === "uploading"
    ? `<progress max="1" value="${job.progress}"></progress>` : "";
  const link = job.result?.url
    ? `<a href="${encodeURI(job.result.url)}" target="_blank" rel="noopener">Open post ↗</a>` : "";
  const id = job.result?.post_id ? `<span class="hint">ID ${escapeHTML(job.result.post_id)}</span>` : "";
  const actions = [];
  if (["failed", "rate_limited", "needs_attention"].includes(job.state) && !job.remote?.provider_failed)
    actions.push(`<button type="button" data-job-retry="${escapeHTML(job.id)}" data-job-state="${escapeHTML(job.state)}">Retry</button>`);
  if (job.state === "unknown_publication_status") {
    actions.push(`<button type="button" data-job-retry="${escapeHTML(job.id)}" data-job-state="${escapeHTML(job.state)}">Check again</button>`);
  }
  if (["ready", "queued", "rate_limited", "failed", "needs_attention"].includes(job.state))
    actions.push(`<button type="button" data-job-cancel="${escapeHTML(job.id)}">Cancel</button>`);
  return `<div class="job-block"><div class="share-result-head"><span class="share-mode api">Publishing</span>${shareChip(job.state, job.label)}${link}${id}</div><p class="hint">${escapeHTML(job.detail || "")}</p>${progress}${job.error && job.state !== "published" ? `<p class="error">${escapeHTML(job.error)}</p>` : ""}${actions.length ? `<div class="share-actions">${actions.join("")}</div>` : ""}</div>`;
}
function uploadRetryButton(u) {
  return u.can_retry
    ? `<button type="button" data-upload-retry="${escapeHTML(u.upload_id)}" data-upload-state="${escapeHTML(u.upload_state)}">${u.upload_state === "needs_attention" ? "Resolve…" : u.bytes_sent ? "Resume" : "Retry"}</button>`
    : "";
}
async function onUploadRetry(event) {
  const button = event.target.closest("[data-upload-retry]");
  if (!button) return false;
  if (await retryUpload(button.dataset.uploadRetry, button.dataset.uploadState)) {
    notice("Saved. The same upload continues.");
    await refreshShare();
  }
  return true;
}
$("#share-history").addEventListener("click", safe(onUploadRetry));
function renderShareResults() {
  const clip = currentShareClip();
  const box = $("#share-results");
  if (!clip) {
    box.innerHTML = '<p class="muted">Choose a clip to see where it is published or prepared.</p>';
    return;
  }
  const pid = shareState.project;
  box.innerHTML = SHARE_ORDER.map((p) => {
    const info = shareState.spec.platforms[p];
    const job = latestJob(p);
    const preparing = shareState.preparing.includes(p);
    const d = preparing ? { status: "preparing", label: "Preparing" } : clip.destinations[p];
    let pkg = "";
    if (p === "youtube") {
      if (d.upload_id)
        pkg = `<div class="pkg-block"><div class="share-result-head"><span class="share-mode">Upload queue</span>${shareChip(d.status, d.label)}${d.url ? `<a href="${encodeURI(d.url)}" target="_blank" rel="noopener">Open on YouTube ↗</a>` : ""}</div><p class="hint">${escapeHTML(uploadFacts(d))}</p>${d.status === "uploading" ? `<progress max="1" value="${d.progress || 0}"></progress>` : ""}${d.error ? `<p class="error">${escapeHTML(d.error)}</p>` : ""}<div class="share-actions">${uploadRetryButton(d)}<button type="button" data-share-youtube="${escapeHTML(clip.name)}">Upload details…</button></div></div>`;
    } else if (d.status !== "not_prepared" || preparing) {
      const base = `/media/${encodeURIComponent(pid)}/share/${encodeURIComponent(clip.name.slice(0, -4))}/${p}/`;
      const caption = d.files?.caption || "caption.txt";
      const files = ["ready", "needs_attention"].includes(d.status)
        ? `<div class="share-actions"><button type="button" data-share-copy="${p}" data-file="${escapeHTML(base + caption)}">Copy ${p === "x" ? "post text" : "caption"}</button><button type="button" data-share-folder="${p}">Open folder</button><a href="${encodeURI(clip.url)}" download>Video ↓</a><a href="${base + caption}" download>${p === "x" ? "Post text" : "Caption"} ↓</a>${d.files?.cover ? `<a href="${base}cover.png" download>Cover ↓</a>` : ""}<a href="${base}post.json" download>Metadata ↓</a><a href="${base}README.txt" download>Instructions ↓</a><a href="${encodeURI(info.upload_url)}" target="_blank" rel="noopener">Open ${escapeHTML(info.name)} ↗</a></div>`
        : "";
      const warnings = (d.warnings || []).length ? `<ul class="share-warnings">${d.warnings.map((w) => `<li>${escapeHTML(w)}</li>`).join("")}</ul>` : "";
      pkg = `<div class="pkg-block"><div class="share-result-head"><span class="share-mode">Manual export package</span>${shareChip(d.status, d.label)}</div><p class="hint">${["ready", "needs_attention"].includes(d.status) ? `Files to post yourself on ${escapeHTML(info.name)}; this is not a published post.` : escapeHTML(d.note || "")}</p>${warnings}${d.status === "failed" && d.error ? `<p class="error">${escapeHTML(d.error)}</p>` : ""}${files}</div>`;
    }
    // A YouTube job only follows its upload: show the upload itself.
    const body = (p === "youtube" && d.upload_id ? "" : jobBlock(job)) + pkg || `<p class="hint">Not published or prepared yet.</p>`;
    return `<article class="share-result" data-result="${p}">${shareIcon(p)}<div class="share-result-body"><div class="share-result-head"><strong>${escapeHTML(info.name)}</strong></div>${body}</div></article>`;
  }).join("");
}
function renderShareHistory(items, jobs = []) {
  const spec = shareState.spec;
  // A YouTube job and its upload are one publication: one row, from the upload.
  const uploads = new Set(items.map((i) => i.upload_id).filter(Boolean));
  const published = new Set(jobs.map((j) => j.remote?.upload_id).filter(Boolean));
  const rows = [
    ...jobs.filter((j) => !uploads.has(j.remote?.upload_id)).map((j) => ({ method: "Published through Chopify (API)", at: j.updated, platform: j.platform, title: j.options?.title || j.options?.metadata?.title || "", clip: j.clip, project_id: j.project_id, project_title: j.project_id, status: j.state, label: j.label, url: j.result?.url, error: j.state === "published" ? null : j.error })),
    ...items.map((i) => ({ ...i, method: i.platform !== "youtube" ? "Export package" : published.has(i.upload_id) ? "Share & Export · YouTube API upload" : "Project upload queue · YouTube API upload" })),
  ].sort((a, b) => (b.at || 0) - (a.at || 0));
  $("#share-history-count").textContent = `${rows.length} ITEM${rows.length === 1 ? "" : "S"}`;
  $("#share-history").innerHTML = rows.length
    ? rows
        .map((i) => `<tr><td>${escapeHTML(relTime(i.at))}</td><td class="share-history-dest">${shareIcon(i.platform)} ${escapeHTML(spec?.platforms[i.platform]?.name || i.platform)}</td><td>${escapeHTML(i.title || i.clip || "")}<small class="muted">${escapeHTML(i.clip || "")}</small></td><td><button type="button" class="link" data-dash-open="${escapeHTML(i.project_id || "")}">${escapeHTML(i.project_title || i.project_id || "")}</button></td><td>${shareChip(i.status, i.label)}${i.url ? ` <a href="${encodeURI(i.url)}" target="_blank" rel="noopener">Open ↗</a>` : ""} ${uploadRetryButton(i)}${i.upload_id ? `<small class="muted">${escapeHTML(uploadFacts(i))}</small>` : ""}<small class="muted">${escapeHTML(i.method)}</small>${i.error ? `<small class="dash-error">${escapeHTML(i.error)}</small>` : ""}</td></tr>`)
        .join("")
    : '<tr><td colspan="5" class="muted">Nothing shared yet.</td></tr>';
}

// ------------------------------------------------------------ actions
function readOption(key) {
  const el = document.querySelector(`[data-popt="${CSS.escape(key)}"]`);
  if (!el) return undefined;
  return el.type === "checkbox" || el.type === "radio" ? el.checked : el.value;
}
function destinations() {
  const text = shareText();
  return SHARE_ORDER.filter((p) => shareState.platforms.has(p) && connectionOf(p)?.can_publish).map((p) => {
    const body = platformText(p);
    if (p === "youtube")
      return { platform: p, options: { title: text.title, metadata: { title: text.title, description: body, hashtags: text.hashtags, tags: [], privacy: readOption("youtube.privacy") || "private", made_for_kids: !!readOption("youtube.made_for_kids") } } };
    if (p === "instagram") return { platform: p, options: { title: text.title, caption: body, share_to_feed: readOption("instagram.share_to_feed") !== false } };
    if (p === "x") return { platform: p, options: { title: text.title, text: body } };
    const direct = shareState.tiktokMode === "direct";
    return { platform: p, options: direct ? {
      mode: "direct", title: body, privacy_level: readOption("tiktok.privacy_level") || "",
      disable_comment: !readOption("tiktok.allow_comment"), disable_duet: !readOption("tiktok.allow_duet"),
      disable_stitch: !readOption("tiktok.allow_stitch"), brand_organic: !!readOption("tiktok.brand_organic"),
      brand_content: !!readOption("tiktok.brand_content"), consent: !!readOption("tiktok.consent"),
      ai_generated: readOption("tiktok.ai_yes") ? true : readOption("tiktok.ai_no") ? false : null }
      : { mode: "draft", title: text.title } };
  });
}
async function publishFlow() {
  const clip = currentShareClip();
  const dests = destinations();
  if (!clip || !dests.length) return;
  $("#share-error").hidden = true;
  const review = await api("/api/publishing/review", { project_id: shareState.project, clip: clip.name, destinations: dests });
  const checks = review.checks || {};
  const rows = dests.map((d) => {
    const conn = connectionOf(d.platform);
    const problems = checks[d.platform] || [];
    const name = shareState.spec.platforms[d.platform].name;
    const preview = d.platform === "youtube" ? `${d.options.metadata.title}\n\n${d.options.metadata.description}` : d.options.caption ?? d.options.text ?? d.options.title ?? "";
    const settings = d.platform === "youtube" ? `Privacy: ${d.options.metadata.privacy}${d.options.metadata.made_for_kids ? " · made for kids" : ""}`
      : d.platform === "instagram" ? `Reel${d.options.share_to_feed ? " · also in the feed" : ""}`
        : d.platform === "tiktok" ? (d.options.mode === "direct" ? `${conn?.provider === "rizamo" ? "Posts publicly through Rizamo" : "Direct Post"} · ${d.options.privacy_level || "privacy not chosen"}${d.options.ai_generated === true ? " · AI-generated" : ""}` : "Draft to your TikTok inbox: you finish and post it in TikTok")
          : `Charged to your X developer account: about $${conn?.cost?.post_usd ?? "0.015"}`;
    return `<section class="review-item${problems.length ? " blocked" : ""}">${shareIcon(d.platform)}<div><h3>${escapeHTML(name)} <span class="share-account">${escapeHTML(review.accounts?.[d.platform]?.name ? "@" + String(review.accounts[d.platform].name).replace(/^@/, "") : "")}</span></h3><p class="hint">${escapeHTML(modeText(d.platform, conn))} · ${escapeHTML(settings)}</p><pre class="review-text">${escapeHTML(preview)}</pre>${problems.length ? `<ul class="share-warnings">${problems.map((x) => `<li>${escapeHTML(x)}</li>`).join("")}</ul><p class="hint">Skipped: fix this first.</p>` : ""}</div></section>`;
  });
  const ready = dests.filter((d) => !(checks[d.platform] || []).length);
  $("#publish-review-clip").textContent = `${clip.title} · ${clip.name}`;
  $("#publish-review-body").innerHTML = rows.join("");
  $("#publish-review-error").hidden = true;
  const go = $("#publish-review-go");
  go.disabled = !ready.length;
  go.textContent = ready.length > 1 ? `Publish to ${ready.length}` : ready.length ? `Publish to ${shareState.spec.platforms[ready[0].platform].name}` : "Nothing to publish";
  const dialog = $("#publish-review");
  dialog.returnValue = "";
  dialog.showModal();
  const answer = await new Promise((resolve) => dialog.addEventListener("close", () => resolve(dialog.returnValue), { once: true }));
  if (answer !== "publish" || !ready.length) return;
  shareState.busy = true;
  updateShareSummary();
  try {
    const result = await api("/api/publishing/publish", { project_id: shareState.project, clip: clip.name, destinations: ready, review_token: review.review_token, confirm: true }, { timeout: 120000 });
    const lines = Object.entries(result.results).map(([p, r]) => `${shareState.spec.platforms[p].name}: ${r.queued ? "started" : r.duplicate ? "already published or in progress (not sent again)" : (r.problems || []).join(" ")}`);
    notice(lines.join(" · "));
  } catch (error) {
    $("#share-error").textContent = error.message;
    $("#share-error").hidden = false;
  } finally {
    shareState.busy = false;
  }
  await refreshShare();
  updateShareSummary();
}
async function prepareShare() {
  const clip = currentShareClip();
  const platforms = SHARE_ORDER.filter((p) => shareState.platforms.has(p) && p !== "youtube");
  if (!clip || !platforms.length) return;
  $("#share-error").hidden = true;
  shareState.busy = true;
  shareState.preparing = platforms;
  updateShareSummary();
  renderShareResults();
  try {
    const result = await api(`/api/projects/${shareState.project}/share`, {
      clip: clip.name, platforms, text: shareText(),
    }, { timeout: 120000 });
    const failed = Object.entries(result.results).filter(([, r]) => r.status === "failed");
    const ok = platforms.length - failed.length;
    notice(
      failed.length
        ? `${ok} of ${platforms.length} packages prepared. ${failed.map(([p, r]) => `${shareState.spec.platforms[p].name}: ${r.error}`).join(" · ")}`
        : `Export packages prepared for ${platforms.map((p) => shareState.spec.platforms[p].name).join(", ")}. Nothing was posted.`,
      failed.length > 0,
    );
  } catch (error) {
    $("#share-error").textContent = error.message;
    $("#share-error").hidden = false;
  } finally {
    shareState.busy = false;
    shareState.preparing = [];
  }
  await refreshShare();
  updateShareSummary();
}
async function loadCreatorInfo() {
  shareState.creator = null;
  renderPlatformSettings();
  try {
    shareState.creator = await api("/api/publishing/tiktok/creator-info", {});
  } catch (error) {
    notice(`TikTok creator settings: ${error.message}`, true);
    shareState.tiktokMode = "draft";
  }
  renderPlatformSettings();
}
$("#open-share").addEventListener("click", safe(() => showShare()));
$("#share-project").addEventListener(
  "change",
  safe(async (event) => {
    shareState.project = event.target.value || null;
    shareState.clip = null;
    shareState.textFor = null;
    history.replaceState(null, "", shareState.project ? `#share/${shareState.project}` : "#share");
    await loadShareProject();
  }),
);
$("#share-clips").addEventListener(
  "click",
  safe(async (event) => {
    const pick = event.target.closest("[data-share-pick]");
    if (!pick) return;
    shareState.clip = pick.dataset.sharePick;
    renderShareClips();
    await loadShareText();
    await loadShareJobs();
    renderShareDestinations();
    renderShareResults();
    document.querySelector(`[data-share-pick="${CSS.escape(shareState.clip)}"]`)?.focus();
  }),
);
$("#share-destinations").addEventListener("click", (event) => {
  const dest = event.target.closest("[data-share-dest]");
  if (!dest) return;
  const p = dest.dataset.shareDest;
  if (shareState.platforms.has(p)) shareState.platforms.delete(p);
  else shareState.platforms.add(p);
  renderShareDestinations();
  document.querySelector(`[data-share-dest="${p}"]`)?.focus();
});
$("#share-text-form").addEventListener("input", () => {
  renderPlatformSettings();
  updateShareSummary();
});
$("#share-text-form").addEventListener("submit", (event) => event.preventDefault());
$("#share-platform-settings").addEventListener("input", (event) => {
  const p = event.target.dataset.ptext;
  if (p) shareState.custom[p] = event.target.value;
  updatePlatformCounters();
});
$("#share-platform-settings").addEventListener("change", safe(async (event) => {
  if (event.target.name === "tiktok-mode") {
    shareState.tiktokMode = event.target.value;
    if (shareState.tiktokMode === "direct") await loadCreatorInfo();
    else renderPlatformSettings();
  }
}));
$("#share-prepare").addEventListener("click", safe(prepareShare));
$("#share-publish").addEventListener("click", safe(publishFlow));
$("#share-results").addEventListener(
  "click",
  safe(async (event) => {
    const yt = event.target.closest("[data-share-youtube]");
    if (yt) return openPublish(yt.dataset.shareYoutube, false, shareState.project);
    const copy = event.target.closest("[data-share-copy]");
    if (copy) {
      const response = await fetch(copy.dataset.file);
      if (!response.ok) throw new Error("The package file is missing; prepare it again.");
      return copyText((await response.text()).trim());
    }
    const folder = event.target.closest("[data-share-folder]");
    if (folder) {
      await api(`/api/projects/${shareState.project}/share-folder`, {
        clip: shareState.clip, platform: folder.dataset.shareFolder,
      });
      return notice("Package folder opened.");
    }
    if (await onUploadRetry(event)) return;
    const retry = event.target.closest("[data-job-retry]");
    if (retry) {
      let checked = false;
      if (retry.dataset.jobState === "needs_attention") {
        checked = await askDialog({ title: "Did you check the platform?",
          body: "Chopify lost the platform's answer to this post. Retry only if the post is NOT on your account, or it will be posted twice.",
          confirmText: "I checked: retry", danger: true });
        if (!checked) return;
      }
      await api(`/api/publishing/jobs/${retry.dataset.jobRetry}/retry`, { confirm_checked: checked === true });
      notice(retry.dataset.jobState === "unknown_publication_status" ? "Checking the post in Rizamo." : "Queued again.");
      return refreshShare();
    }
    const cancel = event.target.closest("[data-job-cancel]");
    if (cancel) {
      await api(`/api/publishing/jobs/${cancel.dataset.jobCancel}/cancel`, {});
      notice("Publishing cancelled.");
      return refreshShare();
    }
  }),
);
setInterval(() => {
  if (state.view !== "share") return;
  if (shareState.jobs.some((j) => ACTIVE_JOB.includes(j.state)) || youtubeActive())
    refreshShare().catch(() => {});
}, 3000);

// ---------------------------------------------- Settings: publishing accounts
const PUB_FIELDS = {
  instagram: [["app_id", "Instagram App ID", false], ["app_secret", "Instagram App secret", true]],
  instagram_unified: [["app_id", "Meta App ID", false], ["app_secret", "Meta App secret", true],
    ["config_id", "Configuration ID (Facebook Login for Business)", false],
    ["redirect_url", "HTTPS redirect URL (saved in the configuration)", false]],
  tiktok: [["client_key", "Client key", false], ["client_secret", "Client secret", true]],
  x: [["client_id", "OAuth 2.0 Client ID", false], ["client_secret", "Client secret (confidential clients only)", true]],
};
// Rizamo (free plan: 2 accounts) and the publishing route of each platform.
const RZ_NETWORKS = { instagram: "Instagram", tiktok: "TikTok" };
function renderRizamoSettings(pub) {
  const rz = pub.rizamo || {};
  const routes = pub.routes || {};
  const accounts = Object.entries(RZ_NETWORKS).map(([n, name]) => {
    const a = rz.accounts?.[n];
    const full = (rz.account_count || 0) >= (rz.max_accounts || 2);
    if (n === "tiktok") return `<li>${shareIcon(n)} <strong>${name}</strong> ${a ? `@${escapeHTML(a.handle || a.name || a.id)} · counts toward the 2 free accounts, never published to <button type="button" class="danger" data-rz-remove="${escapeHTML(a.id)}">Disconnect</button>` : "manual export only (not connected through Rizamo)"}</li>`;
    return `<li>${shareIcon(n)} <strong>${name}</strong> ${a ? `@${escapeHTML(a.handle || a.name || a.id)} · ${escapeHTML(a.status || "")}${a.billing && a.billing !== "active" ? ` · billing: ${escapeHTML(a.billing)}` : ""} <button type="button" class="danger" data-rz-remove="${escapeHTML(a.id)}">Disconnect</button>${a.status !== "connected" ? ` <button type="button" data-rz-connect="${n}">Reconnect</button>` : ""}` : `not connected <button type="button" class="primary" data-rz-connect="${n}" ${!rz.configured || full ? "disabled" : ""}>Connect ${name}</button>`}</li>`;
  }).join("");
  const others = (rz.others || []).length ? `<p class="error">Other accounts in this Rizamo team: ${escapeHTML(rz.others.map((o) => `${o.network} @${o.handle || ""}`).join(", "))}. They count toward the 2 free accounts.</p>` : "";
  const plan = rz.configured ? (rz.free_plan ? `Free plan: ${rz.account_count || 0} of ${rz.max_accounts || 2} free accounts used.` : `<span class="error">${escapeHTML(rz.cost_problem || "Not on the free plan.")}</span>`) : "Add your API key to start.";
  const profiles = (rz.profiles || []).length > 1 ? `<label>Rizamo profile<select name="profile_id">${rz.profiles.map((p) => `<option value="${escapeHTML(p.id)}" ${p.id === rz.profile_id ? "selected" : ""}>${escapeHTML(p.name || p.id)}</option>`).join("")}</select></label>` : "";
  const route = (p, choices, nativeOff = false) => `<label>${escapeHTML(p === "x" ? "X" : p[0].toUpperCase() + p.slice(1))}<select data-route="${p}">${choices.map(([v, label]) => `<option value="${v}" ${routes[p] === v ? "selected" : ""} ${v === "native" && ((p === "x" && routes.zero_cost) || nativeOff) ? "disabled" : ""}>${label}</option>`).join("")}</select></label>`;
  return `<article class="pub-account" data-pub="rizamo"><div class="share-result-head"><strong>Rizamo</strong>${shareChip(rz.configured && !rz.error ? (rz.free_plan ? "conn-connected" : "conn-not_eligible") : "conn-needs_configuration", rz.configured ? (rz.error ? "Error" : rz.free_plan ? "Free plan" : "Not free") : "Needs configuration")}</div>
<p class="hint">Publishes Instagram Reels through Rizamo's free plan (first 2 accounts free, no card). You authorize the account in Rizamo's official connect flow; Chopify never asks for your Instagram password. TikTok stays a manual export. Chopify refuses to connect a third account, because Rizamo would charge for it.</p>
<p class="hint">${plan}${rz.checked_at ? ` · checked ${escapeHTML(relTime(rz.checked_at))}` : ""}</p>${rz.error ? `<p class="error">${escapeHTML(rz.error)}</p>` : ""}
<form data-rz-form autocomplete="off"><label>API key<input name="api_key" type="password" autocomplete="new-password" placeholder="${escapeHTML(rz.api_key ? `saved ${rz.api_key} · leave empty to keep` : "rz_live_…")}"></label>${profiles}<div class="share-actions"><button type="submit">Save and validate</button>${rz.configured ? '<button type="button" data-rz-refresh>Refresh accounts</button><button type="button" data-pub-remove="rizamo">Forget key</button>' : ""}</div></form>
<ul class="rz-accounts">${accounts}</ul>${others}
<fieldset class="routes"><legend>Publishing routes</legend>${route("instagram", [["rizamo", "Rizamo (free)"], ["native", "My Meta app (official API)"]])}${route("tiktok", [["manual", "Manual export (default)"], ["native", "My TikTok app (inbox draft, disabled)"]], !pub.route_rules?.tiktok_native)}${route("x", [["manual", "Manual export (free)"], ["native", "My X app (paid API credits)"]])}<label class="check"><input type="checkbox" data-route="zero_cost" ${routes.zero_cost ? "checked" : ""}> Zero-cost mode (never publish to X)</label><p class="hint">YouTube always uses your YouTube account (Settings → YouTube account).</p></fieldset></article>`.replaceAll("\n", "");
}
function renderPublishingSettings(pub) {
  const box = $("#publishing-accounts");
  if (!pub || box.contains(document.activeElement)) return;
  box.innerHTML = renderRizamoSettings(pub) + ["instagram", "tiktok", "x"].map((p) => {
    const c = pub.connections[p].native || pub.connections[p];
    const app = c.app || {};
    const unified = p === "instagram" && c.login_method === "unified";
    const method = p === "instagram" ? `<label>Login method<select name="login_method" data-pub-method><option value="unified" ${unified ? "selected" : ""}>Unified Login (Facebook Login for Business) · new Meta apps</option><option value="instagram" ${unified ? "" : "selected"}>Instagram Login · older Meta apps</option></select></label>` : "";
    const fields = method + PUB_FIELDS[unified ? "instagram_unified" : p].map(([key, label, secret]) => `<label>${escapeHTML(label)}<input name="${key}" ${secret ? 'type="password" autocomplete="new-password"' : 'autocomplete="off"'} placeholder="${escapeHTML(secret ? (app[key] ? `saved ${app[key]} · leave empty to keep` : "") : "")}" value="${secret ? "" : escapeHTML(app[key] || "")}"></label>`).join("");
    let extra = "";
    if (p === "tiktok")
      extra = `<label class="check"><input type="checkbox" name="direct_post_audited" ${app.direct_post_audited ? "checked" : ""}> My TikTok app passed TikTok's audit for Direct Post and serves a public audience</label><p class="hint">${escapeHTML(c.direct_post?.reason || "")}</p>`;
    if (p === "x")
      extra = `<p class="hint">${escapeHTML(c.cost?.note || "")}</p><label class="check"><input type="checkbox" name="costs_acknowledged" ${app.costs_acknowledged ? "checked" : ""}> I understand X charges my developer account for each post Chopify publishes</label>`;
    const account = c.account?.name ? `<strong>@${escapeHTML(String(c.account.name).replace(/^@/, ""))}</strong>${c.account.type ? ` · ${escapeHTML(c.account.type)}` : ""}` : "No account connected";
    const via = p === "instagram" && c.account_login ? ` · via ${c.account_login === "unified" ? "Unified Login" : "Instagram Login"}` : "";
    const choose = p === "instagram" && (c.accounts || []).length > 1 ? `<label>Instagram account to publish to<select data-pub-account>${c.accounts.map((a) => `<option value="${escapeHTML(a.id)}" ${a.id === c.account?.id ? "selected" : ""}>@${escapeHTML(String(a.name || a.id))}</option>`).join("")}</select></label>` : "";
    const finishBox = unified ? `<details class="disclosure" open><summary>After signing in: paste the address you landed on</summary><p class="hint">Meta sends you to your HTTPS redirect URL, not to Studio. Copy the whole address from the browser's address bar (it contains <code>code=</code> and <code>state=</code>) and paste it here within 10 minutes.</p><label>Address after sign-in<input name="ig_redirect" type="password" autocomplete="off" placeholder="https://…?code=…&amp;state=…"></label><button type="button" data-pub-code="instagram">Finish connecting</button></details>` : "";
    const token = p === "instagram" ? `${finishBox}<details class="disclosure"><summary>Or paste a token from the Meta App Dashboard</summary><p class="hint">${unified ? "Instagram &gt; API setup with Unified login &gt; Generate access tokens (your account must be an Instagram Tester)." : "Instagram &gt; API setup with Instagram business login &gt; Generate token."}</p><label>Access token<input name="ig_token" type="password" autocomplete="off"></label><button type="button" data-pub-token="instagram">Use this token</button></details>${choose}` : "";
    const redirectHint = unified ? "Redirect URL saved in your Meta configuration (must be HTTPS; Meta does not send you back to Studio):" : "Redirect URI to register:";
    return `<article class="pub-account" data-pub="${p}"><div class="share-result-head">${shareIcon(p)}<strong>${escapeHTML(c.name)}</strong>${shareChip(`conn-${c.state}`, c.label)}</div><p class="hint">${account}${via}. ${escapeHTML(c.reason || "")}</p>${c.approval ? `<p class="hint">Platform approval: ${escapeHTML(c.approval)}</p>` : ""}${c.redirect_uri ? `<p class="hint">${redirectHint} <code>${escapeHTML(c.redirect_uri)}</code></p>` : ""}<form data-pub-form="${p}" autocomplete="off">${fields}${extra}<div class="share-actions"><button type="submit">Save</button><button type="button" class="primary" data-pub-connect="${p}">${c.account ? "Reconnect" : "Connect"}</button>${c.account ? `<button type="button" class="danger" data-pub-disconnect="${p}">Disconnect</button>` : ""}<button type="button" data-pub-remove="${p}">Remove app settings</button></div></form>${token}<p class="hint">Requires: ${escapeHTML((c.requires || []).join(" · "))}. Setup: ${escapeHTML(c.setup || "")}</p></article>`;
  }).join("");
  const host = pub.hosting || {};
  const form = $("#hosting-form");
  // Only Instagram Login (older Meta apps) needs public hosting; Unified Login
  // uploads Reels straight to Meta. Saved hosting stays visible so it can be removed.
  const igRoute = pub.routes?.instagram || "native";
  const igNative = pub.connections.instagram?.native || pub.connections.instagram;
  const needHosting = (igRoute === "native" && igNative?.needs_hosting !== false) || host.configured;
  if (!form.contains(document.activeElement) && !needHosting)
    form.innerHTML = `<p class="hint">${igRoute === "rizamo" ? "Not needed: Instagram publishes through Rizamo, which receives the clip directly." : "Not needed: your Instagram setup uses Unified Login, which uploads Reels straight to Meta."} Media hosting is only used with Instagram Login (older Meta apps) on the native route.</p>`;
  else if (!form.contains(document.activeElement))
    form.innerHTML = `<div class="pair"><label>Endpoint (https)<input name="endpoint" value="${escapeHTML(host.endpoint || "")}" placeholder="https://<account>.r2.cloudflarestorage.com"></label><label>Bucket<input name="bucket" value="${escapeHTML(host.bucket || "")}"></label></div><div class="pair"><label>Region<input name="region" value="${escapeHTML(host.region || "")}" placeholder="auto or us-east-1"></label><label>Folder prefix<input name="prefix" value="${escapeHTML(host.prefix || "chopify-temp/")}"></label></div><div class="pair"><label>Access key ID<input name="access_key_id" autocomplete="off" value="${escapeHTML(host.access_key_id || "")}"></label><label>Secret access key<input name="secret_access_key" type="password" autocomplete="new-password" placeholder="${escapeHTML(host.secret_access_key ? `saved ${host.secret_access_key} · leave empty to keep` : "")}"></label></div><div class="pair"><label>Link lifetime (hours)<input name="url_hours" type="number" min="1" max="168" value="${escapeHTML(host.url_hours || 6)}"></label><label class="check"><input type="checkbox" name="virtual_host" ${host.virtual_host ? "checked" : ""}> Virtual-hosted URLs (bucket.endpoint)</label></div><p class="hint">${host.configured ? `Configured. ${host.hosted_now || 0} clip(s) hosted right now.` : "Not configured: Instagram publishing stays off."}</p><div class="share-actions"><button type="submit">Save media hosting</button>${host.configured ? '<button type="button" data-pub-remove="media_host">Remove</button>' : ""}</div>`;
}
async function loadPublishingSettings() {
  const pub = await api("/api/publishing");
  shareState.pub = pub;
  renderPublishingSettings(pub);
}
$("#publishing-accounts").addEventListener("submit", safe(async (event) => {
  event.preventDefault();
  const form = event.target;
  if (form.matches("[data-rz-form]")) {
    const values = {};
    const key = form.elements.api_key.value.trim();
    if (key) values.api_key = key;
    if (form.elements.profile_id) values.profile_id = form.elements.profile_id.value;
    await api("/api/publishing/rizamo/configure", { values });
    form.reset();
    notice("Rizamo key validated and saved (encrypted).");
    return loadPublishingSettings();
  }
  const p = form.dataset.pubForm;
  const values = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    values[el.name] = el.type === "checkbox" ? el.checked : el.value.trim();
  }
  await api(`/api/publishing/${p}/configure`, { values });
  form.reset();
  notice(`${p === "x" ? "X" : p[0].toUpperCase() + p.slice(1)} settings saved (secrets encrypted).`);
  await loadPublishingSettings();
}));
$("#publishing-accounts").addEventListener("click", safe(async (event) => {
  const connect = event.target.closest("[data-pub-connect]");
  if (connect) {
    const result = await api(`/api/publishing/${connect.dataset.pubConnect}/connect`, {});
    window.open(result.url, "_blank", "noopener");
    const viaPage = connect.dataset.pubConnect === "instagram" && shareState.pub?.connections?.instagram?.login_method === "unified";
    notice(viaPage ? "Sign in with Meta in the tab that opened, then paste the address you land on under Instagram." : "Finish signing in in the tab that opened, then come back here.");
    return;
  }
  const disconnect = event.target.closest("[data-pub-disconnect]");
  if (disconnect) {
    if (!(await askDialog({ title: "Disconnect this account?", body: "Chopify deletes its saved access (and revokes it where the platform allows). Published posts stay.", confirmText: "Disconnect", danger: true }))) return;
    await api(`/api/publishing/${disconnect.dataset.pubDisconnect}/disconnect`, {});
    notice("Disconnected.");
    return loadPublishingSettings();
  }
  const remove = event.target.closest("[data-pub-remove]");
  if (remove) {
    if (!(await askDialog({ title: "Remove these app settings?", body: "The saved IDs and secrets for this app are deleted from this computer.", confirmText: "Remove", danger: true }))) return;
    await api(`/api/publishing/${remove.dataset.pubRemove}/remove`, {});
    notice("Removed.");
    return loadPublishingSettings();
  }
  const rzConnect = event.target.closest("[data-rz-connect]");
  if (rzConnect) {
    const result = await api("/api/publishing/rizamo/connect", { network: rzConnect.dataset.rzConnect });
    window.open(result.url, "_blank", "noopener");
    notice("Authorize the account in Rizamo's tab (within 30 minutes), then press Refresh accounts here.");
    return;
  }
  if (event.target.closest("[data-rz-refresh]")) {
    await api("/api/publishing/rizamo/refresh", {});
    notice("Rizamo accounts refreshed.");
    return loadPublishingSettings();
  }
  const rzRemove = event.target.closest("[data-rz-remove]");
  if (rzRemove) {
    if (!(await askDialog({ title: "Disconnect this account in Rizamo?", body: "Rizamo removes the account from your team: it stops publishing and is no longer counted. Posts already on Instagram or TikTok stay.", confirmText: "Disconnect", danger: true }))) return;
    await api("/api/publishing/rizamo/remove-account", { id: rzRemove.dataset.rzRemove });
    notice("Account removed from Rizamo.");
    return loadPublishingSettings();
  }
  const finish = event.target.closest("[data-pub-code]");
  if (finish) {
    const input = finish.closest("details").querySelector("[name=ig_redirect]");
    const result = await api("/api/publishing/instagram/code", { url: input.value.trim() });
    input.value = "";
    notice(`Instagram account @${result.username} connected${result.accounts > 1 ? ` (${result.accounts} accounts shared; choose one below)` : ""}.`);
    return loadPublishingSettings();
  }
  const token = event.target.closest("[data-pub-token]");
  if (token) {
    const input = token.closest("details").querySelector("[name=ig_token]");
    await api("/api/publishing/instagram/token", { token: input.value.trim() });
    input.value = "";
    notice("Instagram account connected with your token.");
    return loadPublishingSettings();
  }
}));
$("#publishing-accounts").addEventListener("change", safe(async (event) => {
  const routeEl = event.target.closest("[data-route]");
  if (routeEl) {
    const key = routeEl.dataset.route;
    event.target.blur();
    await api("/api/publishing/routing/configure", { values: { [key]: routeEl.type === "checkbox" ? routeEl.checked : routeEl.value } });
    notice("Publishing route saved.");
    return loadPublishingSettings();
  }
  const method = event.target.closest("[data-pub-method]");
  const account = event.target.closest("[data-pub-account]");
  if (!method && !account) return;
  event.target.blur();
  if (method) {
    await api("/api/publishing/instagram/configure", { values: { login_method: method.value } });
    notice(method.value === "unified" ? "Instagram uses Unified Login for new connections. A connected account keeps working." : "Instagram uses Instagram Login for new connections. A connected account keeps working.");
  } else {
    const result = await api("/api/publishing/instagram/account", { id: account.value });
    notice(`Chopify publishes to @${result.username}.`);
  }
  return loadPublishingSettings();
}));
$("#hosting-form").addEventListener("submit", safe(async (event) => {
  event.preventDefault();
  const form = event.target;
  const values = {};
  for (const el of form.elements) {
    if (!el.name) continue;
    values[el.name] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value.trim();
  }
  await api("/api/publishing/media_host/configure", { values });
  notice("Media hosting saved (the secret key is encrypted).");
  await loadPublishingSettings();
}));
$("#hosting-form").addEventListener("click", safe(async (event) => {
  const remove = event.target.closest("[data-pub-remove]");
  if (!remove) return;
  if (!(await askDialog({ title: "Remove media hosting?", body: "Instagram publishing stops until hosting is configured again.", confirmText: "Remove", danger: true }))) return;
  await api("/api/publishing/media_host/remove", {});
  await loadPublishingSettings();
}));
