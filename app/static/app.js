"use strict";

// Settings form layout. Keys match config.py; ranges come from the server.
const FIELDS = [
  { section: "Service" },
  { key: "enabled", type: "bool", label: "Service enabled", help: "When off, alerts are neither checked nor forwarded." },
  { key: "printguard_url", type: "text", label: "PrintGuard address", help: "For example http://192.168.1.10:8010" },
  { key: "printguard_token", type: "secret", label: "PrintGuard API token", help: "Only needed once PrintGuard has API tokens. Read scope is enough." },

  { section: "Schedule" },
  { key: "idle_interval_min", type: "int", label: "While all printers are off, check whether one is switched on every (minutes)" },
  { key: "active_interval_s", type: "int", label: "While a printer is on, look for new alerts every (seconds)" },
  { key: "min_check_interval_min", type: "int", label: "Minimum time between AI checks of one printer (minutes)", help: "Alerts in between wait and are covered by the next check." },
  { key: "max_checks_per_hour", type: "int", label: "Maximum AI checks per hour", help: "Above this, alerts are forwarded without an AI check so a real failure is never missed." },

  { section: "AI" },
  { key: "model", type: "text", label: "Claude model", list: ["opus", "sonnet", "haiku"], help: "An alias (opus, sonnet, haiku) or a full model ID." },
  { key: "effort", type: "select", label: "Effort" },
  { key: "ai_timeout_s", type: "int", label: "Timeout (seconds)" },
  { key: "model_preview", type: "bool", label: "Show Claude a drawing of the sliced print (Bambu Lab printers)", help: "Once per print the service downloads the print's sliced file from the printer and draws what should be on the plate, supports included. Set the printer's access code on its card under Printers." },
  { key: "claude_oauth_token", type: "secret", label: "Claude Code token", help: "Run “claude setup-token” on a computer where you are signed in to your Claude subscription, then paste the token here." },

  { section: "Notifications" },
  { key: "pushbullet_token", type: "secret", label: "Pushbullet access token" },
  { key: "notify_unsure", type: "bool", label: "Notify when the AI is unsure" },
  { key: "notify_ai_errors", type: "bool", label: "Notify when the AI check fails", help: "The alert is sent unchecked, so a real failure is not missed when Claude is unavailable." },
  { key: "attach_photo", type: "bool", label: "Attach the photo to notifications" },

  { section: "History" },
  { key: "keep_checks", type: "int", label: "Checks to keep in the log" },
];

const MODES = { active: "Printer on: polling for alerts", idle: "All printers off", paused: "Paused", error: "Error", starting: "Starting" };
const ACTIONS = {
  notified: "Notification sent",
  suppressed: "No notification",
  skipped: "Not checked",
  not_configured: "Not sent: Pushbullet token missing",
  notify_failed: "Notification failed",
  none: "Test only",
};

const IMAGE_LABELS = {
  alert: ["alert", "Photo that triggered the alert"],
  current: ["latest", "Latest photo"],
  expected: ["sliced", "Drawing of the sliced print at this progress"],
  finished: ["finished", "The slicer's picture of the finished parts"],
};

const state = { settings: null, status: null, checks: [] };
const monitorCards = new Map();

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

// Status and printers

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
  renderMonitors(status.monitors || [], status.now);
}

function renderMonitors(rows, now) {
  const box = $("monitors");
  if (!rows.length) {
    monitorCards.clear();
    box.replaceChildren(h("p", { class: "muted placeholder", text: state.status.mode === "paused" ? "The service is paused." : "No monitors found in PrintGuard yet." }));
    return;
  }
  const ids = new Set(rows.map((row) => row.id));
  for (const [id, card] of monitorCards) {
    if (!ids.has(id)) { card.root.remove(); monitorCards.delete(id); }
  }
  if (box.querySelector(":scope > p.placeholder")) box.replaceChildren();
  for (const row of rows) {
    let card = monitorCards.get(row.id);
    if (!card) {
      card = buildMonitorCard(row);
      monitorCards.set(row.id, card);
      box.append(card.root);
    }
    updateMonitorCard(card, row, now);
  }
}

function buildMonitorCard(row) {
  const card = {};
  card.title = h("h3");
  card.badge = h("span", { class: "pill" });
  card.line = h("p", { class: "line" });
  card.bar = h("div", { class: "bar" }, h("div"));
  card.score = h("p", { class: "line muted" });
  card.queue = h("p", { class: "line" });
  card.toggle = h("input", { type: "checkbox", id: `ai-${row.id}` });
  card.toggle.addEventListener("change", () => saveMonitor(row.id, { ai_check: card.toggle.checked }, card.toggle));
  card.notes = h("textarea", { rows: 3, maxlength: 2000, placeholder: "For example: the camera looks at the bed from the front; the plate has a logo and strong reflections." });
  card.notes.addEventListener("input", () => { card.notesDirty = true; });
  const saveNotes = h("button", { type: "button", class: "secondary small", text: "Save notes" });
  saveNotes.addEventListener("click", async () => {
    await saveMonitor(row.id, { notes: card.notes.value }, saveNotes);
    card.notesDirty = false;
  });
  card.code = h("input", { type: "password", autocomplete: "new-password", spellcheck: "false", placeholder: "Printer access code" });
  const saveCode = h("button", { type: "button", class: "secondary small", text: "Save code" });
  saveCode.addEventListener("click", async () => {
    if (!card.code.value.trim()) return;
    await saveSettingsPatch({ printer_codes: { [card.printerId]: card.code.value.trim() } }, saveCode);
    card.code.value = "";
  });
  card.removeCode = h("button", { type: "button", class: "secondary small", text: "Remove" });
  card.removeCode.addEventListener("click", () => {
    if (window.confirm("Remove the saved access code of this printer?")) saveSettingsPatch({ printer_codes: { [card.printerId]: null } }, card.removeCode);
  });
  card.previewLine = h("p", { class: "line small" });
  card.azimuth = h("input", { type: "number", min: -90, max: 90, step: 5, class: "narrow" });
  card.elevation = h("input", { type: "number", min: 5, max: 85, step: 5, class: "narrow" });
  const saveView = h("button", { type: "button", class: "secondary small", text: "Save view" });
  saveView.addEventListener("click", async () => {
    await saveMonitor(row.id, { view_azimuth: Number(card.azimuth.value), view_elevation: Number(card.elevation.value) }, saveView);
    card.viewDirty = false;
  });
  for (const input of [card.azimuth, card.elevation]) input.addEventListener("input", () => { card.viewDirty = true; });
  card.bambu = h("div", { class: "stack-box" },
    h("p", { class: "label", text: "Model preview" }),
    card.previewLine,
    h("div", { class: "with-button" }, card.code, saveCode, card.removeCode),
    h("div", { class: "with-button small" }, "Camera angle: left/right", card.azimuth, "\u00b0, height", card.elevation, "\u00b0", saveView),
    h("p", { class: "help", text: "The access code is shown on the printer under its network settings. The angle sets the first view of the drawing; negative is left of the plate's centre." }));
  card.test = h("button", { type: "button", class: "secondary", text: "Test AI on the current frame" });
  card.test.addEventListener("click", () => testAi(row.id, card.test));
  card.root = h("article", { class: "card" },
    h("div", { class: "card-head" }, card.title, card.badge),
    card.line, card.bar, card.score, card.queue,
    h("label", { class: "inline", for: `ai-${row.id}` }, card.toggle, " Check this printer's alerts with AI"),
    h("label", { class: "stack" }, "Notes for the AI about this camera view", card.notes),
    card.bambu,
    h("div", { class: "card-actions" }, saveNotes, card.test),
  );
  return card;
}

function updateMonitorCard(card, row, now) {
  card.title.textContent = row.printer === row.name ? row.name : `${row.printer} · ${row.name}`;
  const watching = row.enabled && row.watching;
  card.badge.textContent = !row.enabled ? "Monitor off" : watching ? "Watching a print" : row.printer_on ? "Printer on" : "Printer off";
  card.badge.className = `pill ${!row.enabled ? "paused" : watching ? "active" : row.printer_on ? "warn" : "idle"}`;
  const parts = [];
  if (row.printer_online === false) parts.push("printer offline");
  else if (row.printer_status) parts.push(row.printer_status);
  if (row.progress !== null && row.progress !== undefined && row.printer_status === "printing") parts.push(`${Math.round(row.progress)}%`);
  if (row.job) parts.push(row.job);
  card.line.textContent = parts.join(" · ") || "No printer linked";
  const showBar = row.printer_status === "printing" && typeof row.progress === "number";
  card.bar.hidden = !showBar;
  if (showBar) card.bar.firstChild.style.width = `${Math.min(Math.max(row.progress, 0), 100)}%`;
  card.score.textContent = typeof row.score === "number"
    ? `Detector score now ${row.score.toFixed(2)}${typeof row.threshold === "number" ? ` (alert threshold ${row.threshold.toFixed(2)})` : ""}`
    : "";
  const queue = [];
  if (row.pending) queue.push(`${row.pending} alert${row.pending === 1 ? "" : "s"} waiting for a check`);
  if (row.next_check_at && row.next_check_at > now) queue.push(`next AI check allowed ${relative(row.next_check_at, now)}`);
  card.queue.textContent = queue.join(" · ");
  card.queue.hidden = !queue.length;
  card.printerId = row.printer_id;
  card.bambu.hidden = row.provider !== "bambu";
  card.previewLine.textContent = previewText(row);
  card.previewLine.className = `line small ${row.preview && row.preview.state === "error" ? "bad-text" : ""}`;
  card.removeCode.hidden = !row.code_set;
  card.code.placeholder = row.code_set ? "Access code saved. Type a new one to replace it." : "Printer access code";
  if (!card.viewDirty && row.view && document.activeElement !== card.azimuth && document.activeElement !== card.elevation) {
    card.azimuth.value = row.view[0];
    card.elevation.value = row.view[1];
  }
  if (document.activeElement !== card.toggle) card.toggle.checked = row.ai_check;
  if (!card.notesDirty && document.activeElement !== card.notes) card.notes.value = row.notes || "";
}

function previewText(row) {
  if (row.provider !== "bambu") return "";
  if (state.settings && !state.settings.model_preview) return "Off in Settings, so Claude sees only the camera.";
  if (!row.code_set) return "Enter the printer's access code so Claude also sees a drawing of the sliced print.";
  const p = row.preview;
  if (!p) return "Ready: the sliced file is fetched when the next print starts.";
  if (p.state === "fetching") return `Downloading the sliced file of \u201c${p.job}\u201d\u2026`;
  if (p.state === "ready") return `Ready for \u201c${p.job}\u201d: ${p.moves.toLocaleString("en-GB")} moves, ${p.supports ? "with supports" : "no supports"}, ${p.height} mm tall.`;
  return `Failed for \u201c${p.job}\u201d: ${p.error}`;
}

async function saveSettingsPatch(patch, control) {
  control.disabled = true;
  try {
    state.settings = await api("/api/settings", "PUT", patch);
    toast("Saved", "good");
    setTimeout(refreshStatus, 800);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    control.disabled = false;
  }
}

async function saveMonitor(id, patch, control) {
  control.disabled = true;
  try {
    state.settings = await api("/api/settings", "PUT", { monitors: { [id]: patch } });
    toast("Saved", "good");
    setTimeout(refreshStatus, 800);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    control.disabled = false;
  }
}

async function testAi(id, button) {
  button.disabled = true;
  const label = button.textContent;
  button.textContent = "Asking Claude…";
  try {
    const check = await api("/api/test/ai", "POST", { monitor_id: id });
    if (check.error) toast(`AI check failed: ${check.error}`, "error");
    else toast(`AI says ${check.verdict}: ${check.reason}`, check.verdict === "ok" ? "good" : "warn");
    await refreshChecks();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
    button.textContent = label;
  }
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
  const box = $("checks");
  const showSkipped = $("show-skipped").checked;
  const checks = state.checks.filter((check) => showSkipped || check.kind !== "skipped");
  if (!checks.length) {
    box.replaceChildren(h("p", { class: "muted", text: "No checks yet." }));
    return;
  }
  box.replaceChildren(...checks.map(checkRow));
}

function checkRow(check) {
  const [label, tone] = checkBadge(check);
  const thumbs = (check.images || []).map((name) => {
    const [label, title] = IMAGE_LABELS[name] || [name, name];
    return h("a", { href: `/api/checks/${check.id}/${name}.jpg`, target: "_blank", rel: "noopener", class: "thumb", title },
      h("img", { src: `/api/checks/${check.id}/${name}.jpg`, alt: label, loading: "lazy" }),
      h("span", { text: label }));
  });
  const details = [];
  if (check.alerts) details.push(`${check.alerts} alert${check.alerts === 1 ? "" : "s"}${typeof check.top_score === "number" ? `, top score ${check.top_score.toFixed(2)}` : ""}`);
  if (typeof check.confidence === "number") details.push(`${pct(check.confidence)} sure`);
  if (check.duration_s) details.push(`${check.duration_s.toFixed(0)} s`);
  if (check.model) details.push(check.model);
  if (typeof check.cost_usd === "number") details.push(`≈ $${check.cost_usd.toFixed(3)} at API prices`);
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

// Settings form

function renderSettings() {
  const form = $("settings");
  const cfg = state.settings;
  form.replaceChildren();
  let fieldset = null;
  for (const field of FIELDS) {
    if (field.section) {
      fieldset = h("fieldset", {}, h("legend", { text: field.section }));
      form.append(fieldset);
    } else {
      fieldset.append(fieldRow(field, cfg));
    }
  }
  form.append(h("div", { class: "form-actions" }, h("button", { type: "submit", text: "Save settings" })));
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
  if (field.type === "select") {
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

async function saveSettings(event) {
  event.preventDefault();
  const form = event.target;
  const patch = {};
  for (const field of FIELDS) {
    if (!field.key) continue;
    const input = form.elements[field.key];
    if (field.type === "bool") patch[field.key] = input.checked;
    else if (field.type === "int") patch[field.key] = Number(input.value);
    else if (field.type === "secret") { if (input.value.trim()) patch[field.key] = input.value.trim(); }
    else patch[field.key] = input.value.trim();
  }
  try {
    state.settings = await api("/api/settings", "PUT", patch);
    renderSettings();
    toast("Settings saved", "good");
    setTimeout(refreshStatus, 800);
  } catch (error) {
    toast(error.message, "error");
  }
}

async function removeSecret(key) {
  if (!window.confirm("Remove this saved token?")) return;
  try {
    state.settings = await api("/api/settings", "PUT", { [key]: null });
    renderSettings();
    toast("Token removed", "good");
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
    state.checks = await api("/api/checks?limit=100");
    renderChecks();
  } catch (error) {
    /* the status bar already shows that the service is unreachable */
  }
}

async function start() {
  $("settings").addEventListener("submit", saveSettings);
  $("show-skipped").addEventListener("change", renderChecks);
  $("poll-now").addEventListener("click", async () => {
    try {
      await api("/api/poll", "POST");
      toast("Checking PrintGuard now");
      setTimeout(() => { refreshStatus(); refreshChecks(); }, 1500);
    } catch (error) {
      toast(error.message, "error");
    }
  });
  $("test-notify").addEventListener("click", async (event) => {
    event.target.disabled = true;
    try {
      await api("/api/test/notify", "POST");
      toast("Test notification sent", "good");
    } catch (error) {
      toast(error.message, "error");
    } finally {
      event.target.disabled = false;
    }
  });
  try {
    state.settings = await api("/api/settings");
    renderSettings();
  } catch (error) {
    toast(error.message, "error");
  }
  await Promise.all([refreshStatus(), refreshChecks()]);
  setInterval(() => { if (!document.hidden) refreshStatus(); }, 5000);
  setInterval(() => { if (!document.hidden) refreshChecks(); }, 15000);
}

start();
