"use strict";

// Form layouts. Keys match config.py; number ranges come from the server.
const SETTINGS_FIELDS = [
  { section: "Service" },
  { key: "enabled", type: "bool", label: "Service enabled", help: "When off, alerts are neither checked nor forwarded." },
  { key: "printguard_url", type: "text", label: "PrintGuard address", help: "For example http://192.168.1.10:8010" },
  { key: "printguard_token", type: "secret", label: "PrintGuard API token", help: "Only needed once PrintGuard has API tokens. Read scope is enough." },

  { section: "Schedule" },
  { key: "idle_interval_min", type: "int", label: "While all printers are off, check whether one is switched on every (minutes)" },
  { key: "active_interval_s", type: "int", label: "While a printer is on, look for new alerts every (seconds)" },
  { key: "min_check_interval_min", type: "int", label: "Minimum time between AI checks of one printer (minutes)", help: "Alerts in between wait and are covered by the next check." },
  { key: "max_checks_per_hour", type: "int", label: "Maximum AI checks per hour", help: "What happens to alerts above this is set under Notifications." },

  { section: "AI" },
  { key: "claude_oauth_token", type: "secret", label: "Claude Code token", help: "Run “claude setup-token” on a computer where you are signed in to your Claude subscription, then paste the token here." },
  { key: "model", type: "text", label: "Claude model", list: ["opus", "sonnet", "haiku"], help: "An alias (opus, sonnet, haiku) or a full model ID." },
  { key: "effort", type: "select", label: "Effort" },
  { key: "ai_timeout_s", type: "int", label: "Timeout (seconds)" },
  { key: "model_preview", type: "bool", label: "Show Claude a drawing of the sliced print (Bambu Lab printers)", help: "Once per print the service downloads the print's sliced file from the printer and draws what should be on the plate, supports included. Set the printer's access code under Printers." },

  { section: "History" },
  { key: "keep_checks", type: "int", label: "Checks to keep in the log" },
];

const NOTIFY_FIELDS = [
  { section: "Pushbullet" },
  { key: "pushbullet_token", type: "secret", label: "Pushbullet access token" },
  { key: "attach_photo", type: "bool", label: "Attach the photo to notifications" },

  { section: "When to notify" },
  { key: "on_unsure", type: "choice", label: "When Claude is unsure", options: [
    ["recheck", "Check again a few minutes later, and notify me only if it is still unsure"],
    ["send", "Notify me"],
    ["log", "Only log it"],
  ] },
  { key: "on_limit", type: "choice", label: "When the hourly limit of AI checks is reached", options: [
    ["wait", "Wait for the next free check, then check the alert"],
    ["send", "Send the alert unchecked"],
    ["log", "Only log it"],
  ], help: "Waiting can delay a real failure until a check is free, at most an hour." },
  { key: "on_error", type: "choice", label: "When the AI check fails (Claude unavailable, usage limit reached, no photo)", options: [
    ["send", "Send the alert unchecked"],
    ["retry", "Try again a few minutes later, up to 3 times, then send it unchecked"],
    ["log", "Only log it"],
  ], help: "With “Only log it” a real failure goes unnoticed while Claude is unavailable." },
  { key: "skip_zero_progress", type: "bool", label: "Ignore alerts at 0% (heating and levelling, nothing printed yet)", help: "They do not use up AI checks; they are logged as skipped." },
];

const TABS = ["overview", "checks", "printers", "notifications", "settings"];
const MODES = { active: "Printer on", idle: "All printers off", paused: "Paused", error: "Error", starting: "Starting" };
const ACTIONS = {
  notified: "Notification sent",
  suppressed: "No notification",
  skipped: "Not checked",
  not_configured: "Not sent: Pushbullet token missing",
  notify_failed: "Notification failed",
  none: "Test only",
  retry_later: "Trying again later",
  recheck_later: "Checking again in a few minutes",
};
const WAITING = {
  limit: "waiting for a free AI check (hourly limit)",
  retry: "the AI check failed, trying again",
  recheck: "Claude was unsure, checking again",
};
const IMAGE_LABELS = {
  alert: ["alert", "Photo that triggered the alert"],
  current: ["latest", "Latest photo"],
  expected: ["sliced", "Drawing of the sliced print at this progress"],
  finished: ["finished", "The slicer's picture of the finished parts"],
};
const FILTERS = {
  all: () => true,
  notified: (check) => check.action === "notified",
  quiet: (check) => check.kind !== "skipped" && check.verdict === "ok",
  skipped: (check) => check.kind === "skipped",
};

const state = { settings: null, status: null, checks: [], filter: "all" };
const overviewCards = new Map();
const printerCards = new Map();

const $ = (id) => document.getElementById(id);

function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false || child === "") continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

async function api(path, method = "GET", body) {
  const options = { method, headers: {} };
  if (method !== "GET") {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body ?? {});
  }
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

let toastTimer;
function toast(message, kind = "info") {
  const node = $("toast");
  node.textContent = message;
  node.className = `toast ${kind}`;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, kind === "error" ? 9000 : 4000);
}

function clock(ts) {
  if (!ts) return "–";
  const date = new Date(ts * 1000);
  const today = date.toDateString() === new Date().toDateString();
  const options = today
    ? { hour: "2-digit", minute: "2-digit", second: "2-digit" }
    : { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };
  return date.toLocaleString("en-GB", options);
}

function relative(ts, now) {
  if (!ts) return "–";
  const diff = ts - now;
  const abs = Math.abs(diff);
  const text = abs < 60 ? `${Math.round(abs)} s` : abs < 3600 ? `${Math.round(abs / 60)} min` : `${(abs / 3600).toFixed(1)} h`;
  return diff >= 0 ? `in ${text}` : `${text} ago`;
}

const pct = (value) => `${Math.round(value * 100)}%`;

async function guarded(control, action) {
  control.disabled = true;
  try {
    await action();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    control.disabled = false;
  }
}

// Tabs

function showTab(name) {
  const tab = TABS.includes(name) ? name : "overview";
  for (const button of document.querySelectorAll("[data-tab]")) {
    const active = button.dataset.tab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  }
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== tab;
}

// Status bar and overview

function renderStatus() {
  const status = state.status;
  if (!status) return;
  const mode = $("mode");
  mode.textContent = MODES[status.mode] || status.mode;
  mode.className = `pill ${status.mode}`;
  const bits = [];
  if (status.last_poll) bits.push(`Last poll ${relative(status.last_poll, status.now)}`);
  if (status.next_poll && status.next_poll > status.now) bits.push(`next ${relative(status.next_poll, status.now)}`);
  if (state.settings) bits.push(`AI checks in the last hour: ${status.ai_runs_last_hour} of ${state.settings.max_checks_per_hour}`);
  if (status.claude_version === null || status.claude_version === undefined) bits.push("looking for Claude Code…");
  else bits.push(status.claude_version ? `Claude Code ${status.claude_version}` : "Claude Code not found");
  $("poll-meta").textContent = bits.join(" · ");
  const banner = $("error-banner");
  banner.hidden = !status.error;
  banner.textContent = status.error ? `PrintGuard: ${status.error}` : "";
  const rows = status.monitors || [];
  syncCards($("monitors"), overviewCards, rows, buildOverviewCard, (card, row) => updateOverviewCard(card, row, status.now));
  syncCards($("printer-settings"), printerCards, rows, buildPrinterCard, updatePrinterCard);
}

function syncCards(box, cards, rows, build, update) {
  if (!rows.length) {
    cards.clear();
    const text = state.status.mode === "paused" ? "The service is paused." : "No monitors found in PrintGuard yet.";
    box.replaceChildren(h("p", { class: "muted placeholder", text }));
    return;
  }
  const ids = new Set(rows.map((row) => row.id));
  for (const [id, card] of cards) {
    if (!ids.has(id)) { card.root.remove(); cards.delete(id); }
  }
  if (box.querySelector(":scope > p.placeholder")) box.replaceChildren();
  for (const row of rows) {
    let card = cards.get(row.id);
    if (!card) {
      card = build(row);
      cards.set(row.id, card);
      box.append(card.root);
    }
    update(card, row);
  }
}

function printerTitle(row) {
  return row.printer === row.name ? row.name : `${row.printer} · ${row.name}`;
}

function buildOverviewCard(row) {
  const card = {};
  card.title = h("h3");
  card.badge = h("span", { class: "pill" });
  card.line = h("p", { class: "line" });
  card.bar = h("div", { class: "bar" }, h("div"));
  card.score = h("p", { class: "line muted small" });
  card.queue = h("p", { class: "line warn-text" });
  card.preview = h("p", { class: "line small" });
  card.test = h("button", { type: "button", class: "secondary small", text: "Test AI on the current frame" });
  card.test.addEventListener("click", () => testAi(row.id, card.test));
  card.root = h("article", { class: "card" },
    h("div", { class: "card-head" }, card.title, card.badge),
    card.line, card.bar, card.score, card.queue, card.preview,
    h("div", { class: "card-actions" }, card.test));
  return card;
}

function updateOverviewCard(card, row, now) {
  card.title.textContent = printerTitle(row);
  const watching = row.enabled && row.watching;
  card.badge.textContent = !row.enabled ? "Monitor off" : watching ? "Watching a print" : row.printer_on ? "Printer on" : "Printer off";
  card.badge.className = `pill ${!row.enabled ? "paused" : watching ? "active" : row.printer_on ? "warn" : "idle"}`;
  const parts = [];
  if (row.printer_online === false) parts.push("printer offline");
  else if (row.printer_status) parts.push(row.printer_status);
  if (typeof row.progress === "number" && row.printer_status === "printing") parts.push(`${Math.round(row.progress)}%`);
  if (row.job) parts.push(row.job);
  card.line.textContent = parts.join(" · ") || "No printer linked";
  const showBar = row.printer_status === "printing" && typeof row.progress === "number";
  card.bar.hidden = !showBar;
  if (showBar) card.bar.firstChild.style.width = `${Math.min(Math.max(row.progress, 0), 100)}%`;
  card.score.textContent = typeof row.score === "number"
    ? `Detector score now ${row.score.toFixed(2)}${typeof row.threshold === "number" ? ` (alert at ${row.threshold.toFixed(2)})` : ""}${row.ai_check ? "" : " · AI check off for this printer"}`
    : "";
  const queue = [];
  if (row.pending) queue.push(`${row.pending} alert${row.pending === 1 ? "" : "s"} ${WAITING[row.waiting] || "waiting for a check"}`);
  if (row.pending && row.next_check_at && row.next_check_at > now) queue.push(`next check ${relative(row.next_check_at, now)}`);
  card.queue.textContent = queue.join(" · ");
  card.queue.hidden = !queue.length;
  const preview = previewText(row);
  card.preview.textContent = preview ? `Model preview: ${preview}` : "";
  card.preview.hidden = !preview;
  card.preview.className = `line small ${row.preview && row.preview.state === "error" ? "bad-text" : "muted"}`;
}

function previewText(row) {
  if (row.provider !== "bambu") return "";
  if (state.settings && !state.settings.model_preview) return "off in Settings, so Claude sees only the camera.";
  if (!row.code_set) return "no access code yet, so Claude sees only the camera. Set it under Printers.";
  const p = row.preview;
  if (!p) return "ready; the sliced file is fetched when the next print starts.";
  if (p.state === "fetching") return `downloading the sliced file of “${p.job}”…`;
  if (p.state === "ready") return `ready for “${p.job}” (${p.moves.toLocaleString("en-GB")} moves, ${p.supports ? "with supports" : "no supports"}, ${p.height} mm tall).`;
  return `failed for “${p.job}”: ${p.error}`;
}

// Printers tab

function buildPrinterCard(row) {
  const card = {};
  card.title = h("h3");
  card.toggle = h("input", { type: "checkbox", id: `ai-${row.id}` });
  card.toggle.addEventListener("change", () => guarded(card.toggle, () => saveSettings({ monitors: { [row.id]: { ai_check: card.toggle.checked } } })));
  card.notes = h("textarea", { rows: 4, maxlength: 2000, placeholder: "For example: the camera looks at the bed from the front; the plate has a logo and strong reflections." });
  card.notes.addEventListener("input", () => { card.notesDirty = true; });
  const saveNotes = h("button", { type: "button", class: "secondary small", text: "Save notes" });
  saveNotes.addEventListener("click", () => guarded(saveNotes, async () => {
    await saveSettings({ monitors: { [row.id]: { notes: card.notes.value } } });
    card.notesDirty = false;
  }));
  card.code = h("input", { type: "password", autocomplete: "new-password", spellcheck: "false" });
  const saveCode = h("button", { type: "button", class: "secondary small", text: "Save code" });
  saveCode.addEventListener("click", () => guarded(saveCode, async () => {
    if (!card.code.value.trim()) return;
    await saveSettings({ printer_codes: { [card.printerId]: card.code.value.trim() } });
    card.code.value = "";
  }));
  card.removeCode = h("button", { type: "button", class: "secondary small", text: "Remove" });
  card.removeCode.addEventListener("click", () => {
    if (window.confirm("Remove the saved access code of this printer?")) guarded(card.removeCode, () => saveSettings({ printer_codes: { [card.printerId]: null } }));
  });
  card.codeState = h("span");
  card.previewLine = h("p", { class: "help" });
  buildCameraControls(card, row);
  card.bambu = h("fieldset", {},
    h("legend", { text: "Model preview (Bambu Lab)" }),
    h("div", { class: "row" },
      h("label", {}, "Printer access code", card.codeState),
      h("div", { class: "with-button" }, card.code, saveCode, card.removeCode),
      h("p", { class: "help", text: "Shown on the printer under its network settings." })),
    card.previewLine);
  card.noFiles = h("p", { class: "help", text: "Drawings need the print's sliced file, which the service can fetch only from Bambu Lab printers so far." });
  card.cameraSet = h("fieldset", {}, h("legend", { text: "Camera for the drawing" }), card.noFiles, card.cameraBox);
  card.root = h("article", { class: "card" },
    h("div", { class: "card-head" }, card.title),
    h("label", { class: "inline", for: `ai-${row.id}` }, card.toggle, " Check this printer's alerts with AI"),
    h("p", { class: "help", text: "When off, its alerts are sent without a check." }),
    h("label", { class: "stack" }, "Notes for the AI about this camera view", card.notes),
    h("div", { class: "card-actions" }, saveNotes),
    card.bambu,
    card.cameraSet);
  return card;
}

function updatePrinterCard(card, row) {
  card.title.textContent = printerTitle(row);
  card.printerId = row.printer_id;
  card.bambu.hidden = row.provider !== "bambu";
  card.codeState.textContent = row.code_set ? " ✓ saved" : " not set";
  card.codeState.className = row.code_set ? "saved" : "missing";
  card.code.placeholder = row.code_set ? "Saved. Type a new one to replace it." : "Access code";
  card.removeCode.hidden = !row.code_set;
  const preview = previewText(row);
  card.previewLine.textContent = preview ? `Status: ${preview}` : "";
  card.previewLine.className = `help ${row.preview && row.preview.state === "error" ? "bad-text" : ""}`;
  card.noFiles.hidden = row.provider === "bambu";
  updateCameraControls(card, row);
  if (document.activeElement !== card.toggle) card.toggle.checked = row.ai_check;
  if (!card.notesDirty && document.activeElement !== card.notes) card.notes.value = row.notes || "";
}

const CAMERA_FIELDS = [
  ["x", "Position left/right (mm)", 1], ["y", "Front/back (mm)", 1], ["z", "Height (mm)", 1],
  ["yaw", "Looks towards (\u00b0, 0 = back, 90 = right)", 0.5], ["pitch", "Tilt (\u00b0, negative = down)", 0.5], ["roll", "Roll (\u00b0)", 0.5],
  ["hfov", "Field of view (\u00b0, whole frame)", 0.5], ["k1", "Lens distortion (negative = wide angle)", 0.01],
];

function presetLabel(id) {
  const preset = (state.settings?.camera_presets || []).find((p) => p.id === id);
  return preset ? preset.label : id;
}

function buildCameraControls(card, row) {
  card.camSelect = h("select", {});
  card.camDrops = h("input", { type: "checkbox", id: `drops-${row.id}` });
  card.camInputs = {};
  const grid = h("div", { class: "camera-grid" });
  for (const [key, label, step] of CAMERA_FIELDS) {
    const input = h("input", { type: "number", step, class: "narrow" });
    input.addEventListener("input", () => { card.camDirty = true; card.camSelect.value = "custom"; fillNote(card, "custom"); });
    card.camInputs[key] = input;
    grid.append(h("label", { class: "stack" }, label, input));
  }
  card.camSelect.addEventListener("change", () => { card.camDirty = true; fillCamera(card, card.camSelect.value, card.lastRow); });
  card.camDrops.addEventListener("change", () => { card.camDirty = true; card.camSelect.value = "custom"; fillNote(card, "custom"); });
  const save = h("button", { type: "button", class: "secondary small", text: "Save camera" });
  save.addEventListener("click", () => guarded(save, async () => {
    const choice = card.camSelect.value;
    const camera = { preset: choice };
    if (choice === "custom") {
      for (const [key] of CAMERA_FIELDS) camera[key] = Number(card.camInputs[key].value);
      camera.bed_drops = card.camDrops.checked;
    }
    await saveSettings({ monitors: { [row.id]: { camera } } });
    card.camDirty = false;
  }));
  card.camNote = h("p", { class: "help" });
  card.cameraBox = h("div", { class: "row" },
    card.camSelect,
    card.camNote,
    h("label", { class: "inline", for: `drops-${row.id}` }, card.camDrops, " The bed moves down during a print (camera fixed to the frame)"),
    h("p", { class: "help", text: "Yes on Bambu Lab X1, P1, P2 and H2 and on Prusa Core One and XL. No on bed slingers such as the Bambu Lab A1 and the Prusa MK4 and MINI, where the print head rises instead." }),
    h("details", {}, h("summary", { text: "Camera position and lens" }),
      h("p", { class: "help", text: "Millimetres from the front left corner of the printable area; height from the plate at the first layer. Changing a value switches to Custom." }),
      grid),
    h("div", { class: "card-actions" }, save));
}

function fillNote(card, choice, preset) {
  card.camNote.textContent = choice === "custom" ? "Custom values."
    : preset ? (preset.measured ? "Measured from photos of this camera model." : "An estimate of where the stock camera sits. Adjust it if the drawing does not line up with the photos.") : "";
}

function fillCamera(card, choice, row) {
  const presets = state.settings?.camera_presets || [];
  const id = choice === "auto" ? row?.camera?.auto : choice;
  const preset = presets.find((p) => p.id === id);
  const values = choice === "custom" || !preset ? row?.camera : preset;
  if (!values) return;
  for (const [key] of CAMERA_FIELDS) card.camInputs[key].value = Number(values[key]).toFixed(key === "k1" ? 3 : 1);
  card.camDrops.checked = Boolean(values.bed_drops);
  fillNote(card, choice, preset);
}

function updateCameraControls(card, row) {
  card.lastRow = row;
  if (!row.camera) return;
  const options = [["auto", `Automatic: ${presetLabel(row.camera.auto)}`], ...(state.settings?.camera_presets || []).map((p) => [p.id, p.label]), ["custom", "Custom (set below)"]];
  if (card.camSelect.options.length !== options.length) {
    card.camSelect.replaceChildren(...options.map(([value, text]) => h("option", { value, text })));
  } else {
    card.camSelect.options[0].textContent = options[0][1];
  }
  if (card.camDirty || card.cameraBox.contains(document.activeElement)) return;
  card.camSelect.value = row.camera.choice;
  fillCamera(card, row.camera.choice, row);
}

async function testAi(id, button) {
  const label = button.textContent;
  button.textContent = "Asking Claude…";
  await guarded(button, async () => {
    const check = await api("/api/test/ai", "POST", { monitor_id: id });
    if (check.error) toast(`AI check failed: ${check.error}`, "error");
    else toast(`AI says ${check.verdict}: ${check.reason}`, check.verdict === "ok" ? "good" : "warn");
    await refreshChecks();
  });
  button.textContent = label;
}

// Check log

function checkBadge(check) {
  const prefix = check.kind === "test" ? "Test: " : "";
  if (check.kind === "skipped") return ["Skipped", "muted"];
  if (check.kind === "forwarded") return ["Sent without AI check", "warn"];
  if (check.error) return [`${prefix}AI check failed`, "bad"];
  if (check.verdict === "failure") return [`${prefix}Failure`, "bad"];
  if (check.verdict === "unsure") return [`${prefix}Unsure`, "warn"];
  if (check.verdict === "ok") return [`${prefix}False alarm`, "good"];
  return [check.kind, "muted"];
}

function renderChecks() {
  for (const chip of document.querySelectorAll("[data-filter]")) chip.classList.toggle("active", chip.dataset.filter === state.filter);
  const shown = state.checks.filter(FILTERS[state.filter] || FILTERS.all);
  $("checks").replaceChildren(...(shown.length ? shown.map(checkRow) : [h("p", { class: "muted", text: "Nothing here yet." })]));
  const latest = state.checks.filter((check) => check.kind !== "skipped").slice(0, 3);
  $("latest-checks").replaceChildren(...(latest.length ? latest.map(checkRow) : [h("p", { class: "muted", text: "No checks yet." })]));
}

function checkRow(check) {
  const [label, tone] = checkBadge(check);
  const thumbs = (check.images || []).map((name) => {
    const [text, title] = IMAGE_LABELS[name] || [name, name];
    return h("a", { href: `/api/checks/${check.id}/${name}.jpg`, target: "_blank", rel: "noopener", class: "thumb", title },
      h("img", { src: `/api/checks/${check.id}/${name}.jpg`, alt: text, loading: "lazy" }),
      h("span", { text }));
  });
  const details = [];
  if (check.alerts) details.push(`${check.alerts} alert${check.alerts === 1 ? "" : "s"}${typeof check.top_score === "number" ? `, top score ${check.top_score.toFixed(2)}` : ""}`);
  if (typeof check.progress === "number") details.push(`at ${Math.round(check.progress)}%`);
  if (typeof check.confidence === "number") details.push(`${pct(check.confidence)} sure`);
  if (check.duration_s) details.push(`${check.duration_s.toFixed(0)} s`);
  if (check.model) details.push(check.model);
  const action = ACTIONS[check.action] || check.action;
  return h("article", { class: "check" },
    h("div", { class: "thumbs" }, thumbs.length ? thumbs : h("div", { class: "thumb empty", text: "no photo" })),
    h("div", { class: "check-body" },
      h("div", { class: "check-head" },
        h("span", { class: `pill ${tone}`, text: label }),
        h("strong", { text: check.printer || check.monitor || "" }),
        h("span", { class: "muted", text: clock(check.ts) })),
      check.reason && h("p", { text: check.reason }),
      check.error && h("p", { class: "bad-text", text: check.error }),
      check.note && h("p", { class: "muted", text: check.note }),
      h("p", { class: "muted small" }, [action, check.notify_error && `(${check.notify_error})`, ...details].filter(Boolean).join(" · "))));
}

// Settings forms

function renderForm(form, fields) {
  const cfg = state.settings;
  form.replaceChildren();
  let fieldset = null;
  for (const field of fields) {
    if (field.section) {
      fieldset = h("fieldset", {}, h("legend", { text: field.section }));
      form.append(fieldset);
    } else {
      fieldset.append(fieldRow(field, cfg));
    }
  }
  form.append(h("div", { class: "form-actions" }, h("button", { type: "submit", text: "Save" })));
}

function renderForms() {
  renderForm($("settings-form"), SETTINGS_FIELDS);
  renderForm($("notify-form"), NOTIFY_FIELDS);
}

function fieldRow(field, cfg) {
  const id = `f-${field.key}`;
  const help = field.help && h("p", { class: "help", text: field.help });
  if (field.type === "bool") {
    const input = h("input", { type: "checkbox", id, name: field.key });
    input.checked = Boolean(cfg[field.key]);
    return h("div", { class: "row" }, h("label", { class: "inline", for: id }, input, ` ${field.label}`), help);
  }
  if (field.type === "secret") {
    const saved = cfg.secrets[field.key];
    const input = h("input", { type: "password", id, name: field.key, placeholder: saved ? "Saved. Type a new one to replace it." : "Not set", autocomplete: "new-password", spellcheck: "false" });
    const clear = saved && h("button", { type: "button", class: "secondary small", text: "Remove", onclick: () => removeSecret(field.key) });
    const problem = (cfg.secret_problems || {})[field.key];
    return h("div", { class: "row" },
      h("label", { for: id }, field.label, saved ? h("span", { class: "saved", text: " ✓ saved" }) : h("span", { class: "missing", text: " not set" })),
      h("div", { class: "with-button" }, input, clear),
      problem && h("p", { class: "help bad-text", text: `The saved token ${problem}.` }), help);
  }
  let input;
  if (field.type === "choice") {
    input = h("select", { id, name: field.key }, field.options.map(([value, text]) => h("option", { value, text })));
  } else if (field.type === "select") {
    input = h("select", { id, name: field.key }, (cfg.efforts || []).map((value) => h("option", { value, text: value })));
  } else if (field.type === "int") {
    const [min, max] = cfg.limits[field.key];
    input = h("input", { type: "number", id, name: field.key, min, max, step: 1, required: true });
  } else {
    input = h("input", { type: "text", id, name: field.key, list: field.list ? `${id}-list` : null, spellcheck: "false", required: true });
  }
  input.value = cfg[field.key];
  const list = field.list && h("datalist", { id: `${id}-list` }, field.list.map((value) => h("option", { value })));
  return h("div", { class: "row" }, h("label", { for: id, text: field.label }), input, list, help);
}

async function saveSettings(patch) {
  state.settings = await api("/api/settings", "PUT", patch);
  toast("Saved", "good");
  setTimeout(refreshStatus, 800);
}

function submitForm(fields) {
  return async (event) => {
    event.preventDefault();
    const form = event.target;
    const patch = {};
    for (const field of fields) {
      if (!field.key) continue;
      const input = form.elements[field.key];
      if (field.type === "bool") patch[field.key] = input.checked;
      else if (field.type === "int") patch[field.key] = Number(input.value);
      else if (field.type === "secret") { if (input.value.trim()) patch[field.key] = input.value.trim(); }
      else patch[field.key] = input.value.trim();
    }
    const button = form.querySelector("button[type=submit]");
    await guarded(button, async () => {
      await saveSettings(patch);
      renderForms();
    });
  };
}

async function removeSecret(key) {
  if (!window.confirm("Remove this saved token?")) return;
  try {
    await saveSettings({ [key]: null });
    renderForms();
  } catch (error) {
    toast(error.message, "error");
  }
}

// Refresh

async function refreshStatus() {
  try {
    state.status = await api("/api/status");
    renderStatus();
  } catch (error) {
    $("mode").textContent = "Service unreachable";
    $("mode").className = "pill error";
  }
}

async function refreshChecks() {
  try {
    state.checks = await api("/api/checks?limit=200");
    renderChecks();
  } catch (error) {
    /* the status pill already shows that the service is unreachable */
  }
}

async function start() {
  for (const button of document.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => { location.hash = button.dataset.tab; });
  }
  window.addEventListener("hashchange", () => showTab(location.hash.slice(1)));
  showTab(location.hash.slice(1));
  for (const chip of document.querySelectorAll("[data-filter]")) {
    chip.addEventListener("click", () => { state.filter = chip.dataset.filter; renderChecks(); });
  }
  $("settings-form").addEventListener("submit", submitForm(SETTINGS_FIELDS));
  $("notify-form").addEventListener("submit", submitForm(NOTIFY_FIELDS));
  $("poll-now").addEventListener("click", (event) => guarded(event.target, async () => {
    await api("/api/poll", "POST");
    toast("Checking PrintGuard now");
    setTimeout(() => { refreshStatus(); refreshChecks(); }, 1500);
  }));
  $("test-notify").addEventListener("click", (event) => guarded(event.target, async () => {
    await api("/api/test/notify", "POST");
    toast("Test notification sent", "good");
  }));
  try {
    state.settings = await api("/api/settings");
    renderForms();
  } catch (error) {
    toast(error.message, "error");
  }
  await Promise.all([refreshStatus(), refreshChecks()]);
  setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000);
  setInterval(() => { if (!document.hidden) refreshChecks(); }, 15000);
}

start();
