// Lumine 2 Control Panel: the page's script.
//
// Loaded in <head> without defer: the first lines apply the saved theme before
// the page is painted. Everything else waits for DOMContentLoaded.
//
// Rules (see docs/DEVELOPMENT.md): every text comes from strings.json, nodes are
// built with createElement/textContent only (window titles, client output and
// model thoughts are untrusted), and every /api request carries the token.
"use strict";

const STORE = "lumine2-panel";

(function applySavedThemeBeforePaint() {
  let choice = "system";
  try {
    const stored = JSON.parse(localStorage.getItem(STORE) || "{}");
    if (stored && (stored.theme === "light" || stored.theme === "dark")) choice = stored.theme;
  } catch (error) { /* the default */ }
  const dark = choice === "dark" ||
    (choice === "system" && window.matchMedia && matchMedia("(prefers-color-scheme: dark)").matches);
  const root = document.documentElement;
  root.dataset.theme = dark ? "dark" : "light";
  // Hidden until the texts of the chosen language are in place; never for long.
  root.classList.add("booting");
  setTimeout(() => root.classList.remove("booting"), 2500);
})();

// The access token travels in the address once; afterwards it is only sent as a header.
const TOKEN = new URLSearchParams(location.search).get("token") || "";
if (location.search) {
  try { history.replaceState(null, "", location.pathname + location.hash); } catch (error) { /* keep it */ }
}

const TARGETS = ["window", "process", "manual"];
const THEMES = ["system", "light", "dark"];
const FRAME_SIZES = ["", "1280x720", "960x540", "864x480", "640x360", "auto"];
const STEP_LINE = /^\[[^\]]+\] Step: \d+,/;
const LOG_LIMIT = 2000;
const STEP_LIMIT = 200;
const THOUGHT_CARDS = 4;
const SASH_THOUGHTS = 15;
const SASH_VISIBLE_FRAMES = 12;
const HEALTH_HISTORY = 180;
const DEFAULTS = { delay: "5", steps: "0", monitor: "1" };

// Setting names used by the server (details.field), mapped to the inputs and their labels.
const FIELD_INPUTS = {
  game: "game", instruction: "instruction", process_name: "process", window_id: "window-list",
  target: "target", server_url: "server", start_delay: "delay", max_steps: "steps",
  monitor_index: "monitor", log_name: "log-name", model_name: "model-name", api_key: "api-key",
  request_timeout: "timeout", max_tokens: "tokens", frame_size: "frame-size",
  mouse_pause_ms: "mouse-pause", path: "client-path-input",
};
const FIELD_LABELS = {
  game: "game.prompt", instruction: "game.instruction", process_name: "window.process",
  server_url: "server.address", start_delay: "run.countdown", max_steps: "run.steps",
  monitor_index: "run.monitor", log_name: "run.log", model_name: "model.name", api_key: "model.key",
  request_timeout: "model.timeout", max_tokens: "model.tokens", frame_size: "capture.frame",
  mouse_pause_ms: "capture.mouse_pause",
};
// Refusals that belong to one setting even when the server names no field.
const CODE_FIELDS = {
  game: "game", instruction: "instruction", window: "window_id", window_gone: "window_id",
  window_process: "window_id", process: "process_name", target: "target",
  server_url: "server_url", log_name: "log_name", frame_size: "frame_size", client_path: "path",
};
const MORE_FIELDS = new Set(["start_delay", "max_steps", "monitor_index", "log_name", "model_name",
  "api_key", "request_timeout", "max_tokens", "frame_size", "mouse_pause_ms"]);

const $ = (id) => document.getElementById(id);
const darkQuery = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : null;

let options = null;            // the answer of /api/options
let strings = {};
let lang = "en";
let saved = null;              // what is remembered in localStorage
let loaded = false, closed = false, offline = false, clicking = false;
let alertState = null;

// The run being followed. One polling loop: poll() never runs twice at once.
let state = { status: "idle", run: 0, kind: null, steps: 0 };
let pollTimer = null, polling = false, pollAgain = false, failures = 0;
let shownRun = null, nextLine = 0, lastStep = 0;
let lines = [], steps = [], thoughtTotal = 0, errorTotal = 0, stageVersion = 0, drawnVersion = -1;
let drawnLastStep = 0, watchedActive = false, installResult = null, expectedRun = null;
let rateSamples = [], firstStepAt = null;
let health = null, healthHistory = [], lastHealthAt = 0;
let thoughtFollow = true, frameFollow = true;
let follow = true;

let windowsResult = { windows: [] }, windowsLoaded = false, windowsLoading = false, windowsAt = 0;
let selectedWindow = null, windowPicked = false;
let serverResult = null, serverSeq = 0, serverTimer = null;
let editingClient = false, browsing = false, installing = false;
let updatesResult = null, updatesChecking = false, updatesFailed = false, updateStarting = false;
let updateResult = null, restarting = false;
let controlBusy = false;
let displayResult = null, displaySeq = 0, displayTimer = null, displayFixing = false, displayFixText = "";
const flashTimers = {};

// --- Texts ---------------------------------------------------------------------

function t(key, params) {
  let text = (strings[lang] || {})[key];
  if (text === undefined) text = (strings.en || {})[key];
  if (text === undefined) {
    console.warn("Missing text:", key);
    text = key;
  }
  return params ? text.replace(/\{(\w+)\}/g, (match, name) => (params[name] ?? match)) : text;
}

function setText(element, text) {
  if (element.textContent !== text) element.textContent = text;
}

function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

// --- Server --------------------------------------------------------------------

// `timeout` in ms: a panel that stopped answering must not hold a request (and with it
// the polling loop) forever. 0 waits as long as it takes (the folder dialog).
async function api(path, body, timeout = 10_000) {
  const request = { headers: { "X-Lumine-Token": TOKEN }, cache: "no-store" };
  if (body !== undefined) {
    request.method = "POST";
    request.headers["Content-Type"] = "application/json";
    request.body = JSON.stringify(body);
  }
  const controller = new AbortController();
  const timer = timeout ? setTimeout(() => controller.abort(), timeout) : null;
  request.signal = controller.signal;
  let response, data;
  try {
    response = await fetch(path, request);
    data = await response.json().catch(() => ({}));
  } catch (error) {
    const failure = new Error(error.message || "network");
    failure.info = { code: "network", details: {} };
    throw failure;
  } finally {
    clearTimeout(timer);
  }
  if (!response.ok) {
    const failure = new Error(data.error || `HTTP ${response.status}`);
    failure.info = { code: data.code || "", details: data.details || {} };
    throw failure;
  }
  return data;
}

// The translation of a refusal, filled with its details, or the server's English text.
function errorText(error) {
  const info = error.info || {};
  const key = `error.${info.code}`;
  if (!info.code || (strings.en || {})[key] === undefined) return error.message;
  const details = { ...info.details };
  if (details.field) details.field = FIELD_LABELS[details.field] ? t(FIELD_LABELS[details.field]) : details.field;
  if (info.code === "internal") details.message = error.message;
  return t(key, details);
}

// --- Remembered settings ---------------------------------------------------------

// What the browser kept may come from another version of the page or be edited by
// hand: only values of the expected kind are used, anything else falls back to its default.
function restore() {
  const record = (value) => (value && typeof value === "object" && !Array.isArray(value) ? value : {});
  let stored = {};
  try { stored = JSON.parse(localStorage.getItem(STORE) || "{}"); } catch (error) { /* defaults */ }
  stored = record(stored);
  const text = (value, limit = 200) =>
    (typeof value === "string" && value.length <= limit && !/[\r\n]/.test(value) ? value : "");
  const number = (value, low, high, whole) => {
    const raw = typeof value === "number" ? String(value) : typeof value === "string" ? value.trim() : "";
    if (!(whole ? /^\d+$/ : /^\d+(\.\d+)?$/).test(raw)) return "";
    const parsed = Number(raw);
    return parsed >= low && parsed <= high ? raw : "";
  };
  const texts = (value, limit) => Object.fromEntries(Object.entries(record(value))
    .filter(([name, entry]) => typeof entry === "string" && entry.length <= limit && name.length <= 100)
    .slice(0, 200));
  const server = text(stored.server, 500);
  const logName = text(stored.logName, 100);
  saved = {
    lang: text(stored.lang, 20), theme: THEMES.includes(stored.theme) ? stored.theme : "system",
    game: text(stored.game, 100), target: TARGETS.includes(stored.target) ? stored.target : TARGETS[0],
    server: /^https?:\/\/\S+$/i.test(server) ? server : "",
    delay: number(stored.delay, 0, 600, false), steps: number(stored.steps, 0, 10_000_000, true),
    monitor: number(stored.monitor, 1, 16, true),
    logName: /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/.test(logName) ? logName : "",
    modelName: text(stored.modelName), timeout: number(stored.timeout, 1, 3600, false),
    tokens: number(stored.tokens, 1, 100_000, true),
    frameSize: FRAME_SIZES.includes(stored.frameSize) ? stored.frameSize : "",
    crop: stored.crop !== false, mousePause: number(stored.mousePause, 0, 60_000, false),
    showSteps: stored.showSteps !== false,
    instructions: texts(stored.instructions, 4000), processNames: texts(stored.processNames, 200),
  };
}

function remember() {
  if (!loaded || !saved) return;
  const game = $("game").value;
  Object.assign(saved, {
    lang, game, target: chosenTarget(), server: $("server").value.trim(), delay: $("delay").value.trim(),
    steps: $("steps").value.trim(), monitor: $("monitor").value.trim(), logName: $("log-name").value.trim(),
    modelName: $("model-name").value.trim(), timeout: $("timeout").value.trim(),
    tokens: $("tokens").value.trim(), frameSize: $("frame-size").value, crop: $("crop-window").checked,
    mousePause: $("mouse-pause").value.trim(), showSteps: $("show-steps").checked,
  });
  if (game) {
    const entry = gameEntry();
    const instruction = $("instruction").value;
    if (instruction.trim() && instruction !== entry.instruction) saved.instructions[game] = instruction;
    else delete saved.instructions[game];
    const process = $("process").value.trim();
    if (process && process !== entry.process_name) saved.processNames[game] = process;
    else delete saved.processNames[game];
  }
  // The API key is never stored.
  try { localStorage.setItem(STORE, JSON.stringify(saved)); } catch (error) { /* not kept */ }
}

// --- Theme and language ------------------------------------------------------------

function applyTheme() {
  const choice = saved.theme;
  const dark = choice === "dark" || (choice === "system" && darkQuery && darkQuery.matches);
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  for (const radio of document.querySelectorAll('input[name="theme"]')) radio.checked = radio.value === choice;
}

// The saved language, else the browser's first language the panel knows, else English.
function pickLanguage() {
  const known = Object.keys(strings);
  if (known.includes(saved.lang)) return saved.lang;
  for (const wanted of navigator.languages || [navigator.language || "en"]) {
    const exact = known.find((code) => code.toLowerCase() === wanted.toLowerCase());
    const base = known.find((code) => code.split("-")[0].toLowerCase() === wanted.split("-")[0].toLowerCase());
    if (exact || base) return exact || base;
  }
  return "en";
}

function applyLanguage() {
  document.documentElement.lang = lang;
  document.title = `Lumine 2 · ${t("app.title")}`;
  for (const element of document.querySelectorAll("[data-i18n]")) element.textContent = t(element.dataset.i18n);
  for (const element of document.querySelectorAll("[data-i18n-placeholder]")) element.placeholder = t(element.dataset.i18nPlaceholder);
  for (const element of document.querySelectorAll("[data-i18n-title]")) element.title = t(element.dataset.i18nTitle);
  for (const element of document.querySelectorAll("[data-i18n-aria]")) element.setAttribute("aria-label", t(element.dataset.i18nAria));
  $("log").dataset.empty = t("log.empty");
  $("footer-version").textContent = t("footer.version", { version: options.version });
  fillGames();
  drawnVersion = -1;
  renderAll();
}

// --- Options ------------------------------------------------------------------------

const clientOptions = () => new Set((options && options.client.options) || []);
const gameEntry = () => (options.games || []).find((game) => game.name === $("game").value) || {};
const chosenTarget = () => (document.querySelector('input[name="target"]:checked') || {}).value || TARGETS[0];
const active = () => state.status !== "idle";
const installRunning = () => active() && state.kind === "install";
const updateRunning = () => active() && state.kind === "update";

function readableGame(name) {
  const parts = name.split("_").filter(Boolean);
  let tag = "";
  if (parts.length > 1 && /^(en|cn|zh|tw|jp|ja|kr|ko|de|fr|es|ru)$/i.test(parts[parts.length - 1])) {
    tag = parts.pop().toUpperCase();
  }
  const title = parts.map((word) => word.charAt(0).toUpperCase() + word.slice(1)).join(" ");
  return { title: title || name, tag };
}

function gameTitle(name) {
  const { title, tag } = readableGame(name);
  return tag ? `${title} (${tag})` : title;
}

function fillGames() {
  const select = $("game"), previous = select.value || saved.game;
  select.replaceChildren();
  for (const game of options.games) select.add(new Option(gameTitle(game.name), game.name));
  if (options.games.some((game) => game.name === previous)) select.value = previous;
}

function applyOptions(fresh) {
  const previousGame = $("game").value;
  options = fresh;
  strings = fresh.strings || strings;
  const language = $("language");
  if (!language.options.length) {
    for (const [code, table] of Object.entries(strings)) language.add(new Option(table._name || code, code));
  }
  language.value = lang;
  fillGames();
  if ($("game").value !== previousGame || !$("instruction").value.trim()) showGame();

  const defaults = fresh.defaults || {};
  if (!$("server").value.trim()) $("server").value = saved.server || defaults.server_url || "";
  $("model-name").placeholder = defaults.model_name || "";
  $("timeout").placeholder = defaults.request_timeout != null ? String(defaults.request_timeout) : "";
  $("tokens").placeholder = defaults.max_tokens != null ? String(defaults.max_tokens) : "";

  const has = clientOptions(), onWindows = fresh.platform === "windows";
  $("frame-size-field").hidden = !has.has("--frame-size");
  $("crop-field").hidden = !(onWindows && has.has("--no-crop-window"));
  $("mouse-pause-field").hidden = !(onWindows && has.has("--user-mouse-pause-ms"));
  $("capture-group").hidden = $("frame-size-field").hidden && $("crop-field").hidden && $("mouse-pause-field").hidden;
  $("monitor-field").hidden = fresh.session === "wayland";
}

function showGame() {
  const game = gameEntry();
  $("instruction").value = saved.instructions[game.name] || game.instruction || "";
  $("process").value = saved.processNames[game.name] || game.process_name || "";
  selectedWindow = null;
  windowPicked = false;
  preselectWindow();
}

// --- Setup: client ----------------------------------------------------------------------

function clientStatus() {
  const client = options.client;
  if (installRunning() || installing) return "installing";
  if (!client.found) return "missing";
  if (!client.installed) return "not_installed";
  if (client.error) return "error";
  return "ready";
}

function setStep(name, mark, label) {
  const step = $(`step-${name}`);
  if (step.dataset.state !== mark) step.dataset.state = mark;
  setText($(`${name}-state`), label);
}

function renderClient() {
  const client = options.client, status = clientStatus();
  const marks = { ready: "done", installing: "busy", missing: "attention", not_installed: "attention", error: "error" };
  const labels = {
    ready: t("step.done"), installing: t("client.state.installing"), missing: t("step.attention"),
    not_installed: t("client.state.not_installed"), error: t("step.error"),
  };
  setStep("client", marks[status], labels[status]);
  const texts = {
    ready: t("client.text.ready"), installing: t("client.text.installing"), missing: t("client.text.missing"),
    not_installed: client.can_install ? t("client.text.not_installed") : t("client.text.no_installer"),
    error: t("client.text.error", { message: client.error || "" }),
  };
  setText($("client-text"), editingClient && client.found ? t("client.text.change") : texts[status]);

  const pathBox = $("client-path");
  if (pathBox.dataset.path !== client.path) {
    pathBox.dataset.path = client.path;
    pathBox.title = client.path;
    pathBox.replaceChildren(node("span", "path-inner", client.path));
  }
  $("client-path-row").hidden = !client.found || editingClient;
  $("client-folder").hidden = client.found && !editingClient;
  $("client-cancel").hidden = !client.found;
  $("client-browse").hidden = !options.can_browse;
  $("client-browse").disabled = browsing;
  $("client-change").disabled = active();

  const showInstall = (client.found && !client.installed && client.can_install) || status === "installing" ||
    (installResult && client.found);
  $("client-install").hidden = !showInstall;
  $("client-install-button").hidden = !(client.found && !client.installed && client.can_install) || status === "installing";
  setText($("client-install-button"), installResult && !(installResult.ok && client.installed)
    ? t("client.install_again") : t("client.install"));
  $("client-install-button").disabled = active() || installing;
  const installStatus = $("client-install-status");
  installStatus.dataset.tone = status === "installing" ? "busy"
    : installResult ? (installResult.ok && client.installed ? "ok" : "bad") : "";
  setText(installStatus, status === "installing" ? t("client.installing")
    : installResult ? (!installResult.ok ? t("client.install_failed", { code: installResult.code })
      : client.installed ? t("client.installed") : t("client.install_incomplete"))
      : t("client.install.note"));
  $("client-recheck-row").hidden = !(client.found && !editingClient &&
    (status === "error" || (status === "not_installed" && !client.can_install)));

  const config = $("config-error");
  config.hidden = !options.config_error;
  if (options.config_error) setText(config, t("config.error", { message: options.config_error }));
}

async function useClientFolder(path) {
  const input = $("client-path-input");
  const value = (path ?? input.value).trim();
  clearFieldErrors();
  if (!value) {
    showFieldError("path", t("client.folder.empty"));
    input.focus();
    return;
  }
  $("client-use").disabled = true;
  try {
    const fresh = await api("/api/client", { path: value });
    editingClient = false;
    installResult = null;
    input.value = "";
    applyOptions(fresh);
    renderAll();
    loadWindows();
    checkServer();
  } catch (error) {
    showFieldError(CODE_FIELDS[error.info?.code] || "path", errorText(error));
  } finally {
    $("client-use").disabled = false;
  }
}

async function browseFolder() {
  if (browsing) return;
  browsing = true;
  renderClient();
  try {
    const { path } = await api("/api/browse", { title: t("client.browse.title") }, 0);
    if (path === null) {
      options.can_browse = false;
      setText($("client-path-input-error"), t("client.browse.none"));
      $("client-path-input-error").hidden = false;
    } else if (path) {
      $("client-path-input").value = path;
      await useClientFolder(path);
    }
  } catch (error) {
    showFieldError("path", errorText(error));
  } finally {
    browsing = false;
    renderClient();
  }
}

async function install() {
  clearAlert();
  installing = true;
  installResult = null;
  renderAll();
  try {
    const snapshot = await api("/api/install", {}, 30_000);
    expectedRun = snapshot.run;
    applyStatus(snapshot);
    $("log-panel").open = true;
  } catch (error) {
    showAlert(t("alert.install_failed"), errorText(error));
  } finally {
    installing = false;
    renderAll();
    poll();
  }
}

async function reloadOptions() {
  try {
    applyOptions(await api("/api/options"));
  } catch (error) { /* the next poll reports a lost connection */ }
  renderAll();
}

// --- Setup: model server ------------------------------------------------------------

function scheduleServerCheck() {
  clearTimeout(serverTimer);
  serverResult = $("server").value.trim() ? { pending: true } : { empty: true };
  renderServer();
  render();
  serverTimer = setTimeout(checkServer, 800);
}

async function checkServer() {
  clearTimeout(serverTimer);
  const url = $("server").value.trim(), sequence = ++serverSeq;
  if (!url) {
    serverResult = { empty: true };
  } else {
    serverResult = { checking: true };
    renderServer();
    render();
    let result;
    try {
      result = await api("/api/check-server", { server_url: url });
    } catch (error) {
      result = { ok: false, code: "invalid", text: errorText(error) };
    }
    if (sequence !== serverSeq) return;
    serverResult = result;
  }
  renderServer();
  render();
}

function shortGpu(name) {
  return name.replace(/^NVIDIA\s+/i, "").replace(/^GeForce\s+/i, "").trim() || name;
}

function renderServer() {
  const result = serverResult || { pending: true };
  let mark = "todo", label = t("step.todo"), text = "", detail = "";
  const chips = [];
  if (result.empty) {
    mark = "attention"; label = t("step.attention"); text = t("server.text.empty");
  } else if (result.pending || result.checking) {
    mark = "busy"; label = t("server.state.checking");
  } else if (result.ok) {
    mark = "done"; label = t("server.state.ok");
    text = t(result.code === "reasoning" ? "server.text.reasoning" : "server.text.instant");
    chips.push(["chip " + (result.code === "reasoning" ? "chip-think" : "chip-blue"),
      t(result.code === "reasoning" ? "server.mode.reasoning" : "server.mode.instant"), ""]);
    if (result.gpu) chips.push(["chip chip-gpu", shortGpu(result.gpu), result.gpu]);
    if (result.busy === true) {
      chips.push(["chip chip-gold", t("server.busy"), ""]);
      text += " " + t("server.text.busy");
    }
  } else if (result.code === "unreachable") {
    mark = "error"; label = t("server.state.unreachable");
    text = t("server.unreachable", { address: result.address }) + " " + t("server.unreachable.fix");
    detail = result.detail || "";
  } else if (result.code === "other") {
    mark = "error"; label = t("server.state.other");
    text = t("server.other", { address: result.address }) + " " + t("server.other.fix");
  } else {
    mark = "error"; label = t("step.error"); text = result.text || "";
  }
  setStep("server", mark, label);
  const chipBox = $("server-chips");
  const signature = JSON.stringify(chips);
  if (chipBox.dataset.signature !== signature) {
    chipBox.dataset.signature = signature;
    chipBox.replaceChildren(...chips.map(([className, label, title]) => {
      const chip = node("span", className, label);
      if (title) chip.title = title;
      return chip;
    }));
  }
  setText($("server-text"), text);
  $("server-detail").hidden = !detail;
  setText($("server-detail"), detail);
  $("server-check").disabled = !!result.checking;
  setText($("server-check"), result.checking ? t("server.checking") : t("server.check"));
  const fallback = options.defaults && options.defaults.server_url;
  $("server-default").hidden = !fallback || $("server").value.trim() === fallback;
}

// --- Setup: game and window --------------------------------------------------------------

function renderGame() {
  const games = options.games || [];
  const hasGames = games.length > 0;
  $("game-fields").hidden = !hasGames;
  $("game-empty").hidden = hasGames;
  if (!hasGames) {
    setStep("game", options.client.found ? "error" : "todo", options.client.found ? t("step.error") : t("step.todo"));
    setText($("game-empty"), options.client.found ? t("game.none") : t("game.wait_client"));
    return;
  }
  const entry = gameEntry();
  const meta = $("game-meta"), signature = `${lang}|${entry.name}|${entry.process_name}`;
  if (meta.dataset.signature !== signature) {
    meta.dataset.signature = signature;
    const parts = [document.createTextNode(t("game.meta.prompt") + " "), node("code", "", entry.name || "")];
    if (entry.process_name) {
      parts.push(document.createTextNode(` · ${t("game.meta.program")} `), node("code", "", entry.process_name));
    }
    meta.replaceChildren(...parts);
  }
  const instruction = $("instruction").value;
  $("instruction-reset").disabled = instruction === (entry.instruction || "");
  if (!instruction.trim()) setStep("game", "attention", t("step.attention"));
  else setStep("game", "done", t("step.done"));
}

async function loadWindows() {
  if (windowsLoading || closed) return;
  windowsLoading = true;
  windowsAt = Date.now();
  $("window-refresh").disabled = true;
  try {
    windowsResult = await api("/api/windows");
  } catch (error) {
    windowsResult = { windows: [], error: errorText(error) };
  }
  windowsLoading = false;
  windowsLoaded = true;
  $("window-refresh").disabled = false;
  if (selectedWindow !== null && !(windowsResult.windows || []).some((entry) => entry.id === selectedWindow)) {
    selectedWindow = null;
    windowPicked = false;
  }
  preselectWindow();
  renderWindows();
  render();
  scheduleDisplayCheck(0);
}

// Choose the window of the game's program, unless the user picked one.
function preselectWindow() {
  if (windowPicked && selectedWindow !== null) return;
  const wanted = $("process").value.trim().toLowerCase() || (gameEntry().process_name || "").toLowerCase();
  const match = wanted && (windowsResult.windows || []).find((entry) => (entry.process || "").toLowerCase() === wanted);
  selectedWindow = match ? match.id : null;
}

function windowMatches(entry) {
  const wanted = (gameEntry().process_name || "").toLowerCase();
  return !!wanted && (entry.process || "").toLowerCase() === wanted;
}

function renderWindows() {
  const list = $("window-list"), found = windowsResult.windows || [];
  const listFailed = !!windowsResult.error;
  const items = [];
  if (!windowsLoaded) {
    items.push(listState(t("window.loading"), ""));
  } else if (listFailed) {
    items.push(listState(t("window.error.title"), `${windowsResult.error}\n${t("window.error.fix")}`));
  } else if (!found.length) {
    items.push(listState(t("window.empty.title"), t("window.empty.text")));
  } else {
    for (const entry of found) {
      const row = node("label", "win");
      const radio = node("input");
      radio.type = "radio";
      radio.name = "window-pick";
      radio.value = String(entry.id);
      radio.checked = entry.id === selectedWindow;
      const textBox = node("span", "win-text");
      const title = node("span", entry.title ? "win-title" : "win-title untitled", entry.title || t("window.untitled"));
      title.title = entry.title || "";
      const owner = entry.process || entry.wm_class || "";
      const meta = node("span", "win-meta", owner || t("window.no_program"));
      textBox.append(title, meta);
      row.append(radio, textBox);
      if (windowMatches(entry)) row.append(node("span", "chip chip-match", t("window.match")));
      items.push(row);
    }
  }
  list.replaceChildren(...items);

  // Without a window list, only "the window in front" can work.
  for (const value of ["window", "process"]) {
    const radio = document.querySelector(`input[name="target"][value="${value}"]`);
    radio.disabled = listFailed;
  }
  if (listFailed && chosenTarget() !== "manual") {
    document.querySelector('input[name="target"][value="manual"]').checked = true;
  }
  const notice = $("window-notice");
  notice.hidden = !listFailed;
  setText(notice, listFailed ? `${t("window.error.title")}: ${windowsResult.error} ${t("window.error.fix")}` : "");
  renderTarget();
}

function listState(title, text) {
  const box = node("div", "list-state");
  box.append(node("strong", "", title));
  if (text) box.append(node("span", "", text));
  return box;
}

function renderTarget() {
  const target = chosenTarget();
  $("pane-window").hidden = target !== "window";
  $("pane-process").hidden = target !== "process";
  $("pane-manual").hidden = target !== "manual";
  setText($("manual-hint"), t("window.manual.hint", { seconds: delaySeconds() }));
  const hints = [];
  if (options.platform === "windows") hints.push(t("window.hint.windows"));
  else hints.push(t("window.hint.linux"));
  if (options.session === "wayland") hints.push(t("run.wayland"));
  if (target === "window" && options.client.found && !clientOptions().has("--window-id") && options.client.installed) {
    hints.push(t("window.old_client"));
  }
  setText($("window-hint"), hints.join(" "));

  if (target === "window") {
    if (selectedWindow !== null) setStep("window", "done", t("step.done"));
    else if (!windowsLoaded) setStep("window", "busy", t("window.state.loading"));
    else setStep("window", "attention", t("step.attention"));
  } else if (target === "process") {
    setStep("window", $("process").value.trim() ? "done" : "attention",
      $("process").value.trim() ? t("step.done") : t("step.attention"));
  } else {
    setStep("window", "done", t("step.done"));
  }
}

// --- Setup: display and mouse ----------------------------------------------------------

// The window a run would play in, as the server finds it from the settings.
function displaySettings() {
  return { target: chosenTarget(), window_id: selectedWindow, process_name: $("process").value.trim() };
}

function scheduleDisplayCheck(delay = 400) {
  clearTimeout(displayTimer);
  displayTimer = setTimeout(checkDisplay, delay);
}

async function checkDisplay() {
  clearTimeout(displayTimer);
  if (!loaded || closed || active()) return;
  const sequence = ++displaySeq;
  if (!displayResult) displayResult = { checking: true };
  renderDisplay();
  let result;
  try {
    result = await api("/api/display", displaySettings(), 20_000);
  } catch (error) {
    result = { checks: [], error: errorText(error) };
  }
  if (sequence !== displaySeq) return;
  displayResult = result;
  renderDisplay();
  render();
}

const displayWarnings = () => ((displayResult && displayResult.checks) || []).filter((item) => item.level === "warn");

function renderDisplay() {
  const list = $("display-list");
  const result = displayResult || { checking: true };
  const signature = JSON.stringify([lang, result, displayFixing, displayFixText]);
  $("display-recheck").disabled = !!result.checking || displayFixing;
  if (list.dataset.signature === signature) return;
  list.dataset.signature = signature;
  const items = [];
  const item = (tone, text) => {
    const entry = node("li", "check-item", "");
    entry.dataset.tone = tone;
    entry.append(node("span", "check-text", text));
    items.push(entry);
    return entry;
  };
  if (result.checking) {
    item("busy", t("display.checking"));
  } else if (result.error) {
    item("bad", t("display.error", { message: result.error }));
  } else {
    const checks = result.checks || [];
    for (const check of checks) {
      const entry = item(check.level === "warn" ? "warn" : "info", t(`display.${check.code}`, check.details || {}));
      if (check.fix) {
        const row = node("span", "check-fix");
        const button = node("button", "btn btn-small", displayFixing ? t("display.fixing") : t(`display.fix.${check.fix}`));
        button.type = "button";
        button.dataset.fix = check.fix;
        button.disabled = displayFixing || active();
        row.append(button);
        if (displayFixText) row.append(node("span", "inline-status", displayFixText));
        entry.append(row);
      }
    }
    if (!checks.some((check) => check.level === "warn" || check.code === "no_window")) {
      item("ok", t("display.ok"));
    } else if (displayFixText && !checks.some((check) => check.fix)) {
      item("ok", displayFixText);
    }
  }
  list.replaceChildren(...items);
}

async function fixDisplay(fix) {
  if (displayFixing) return;
  displayFixing = true;
  displayFixText = "";
  renderDisplay();
  try {
    await api("/api/display/fix", { fix }, 30_000);
    displayFixText = t("display.fixed");
  } catch (error) {
    displayFixText = errorText(error);
  } finally {
    displayFixing = false;
  }
  await checkDisplay();
}

// --- Updates ------------------------------------------------------------------------------

async function loadUpdates({ fetch = true, force = false } = {}) {
  if (updatesChecking || closed) return;
  updatesChecking = true;
  renderUpdates();
  try {
    updatesResult = await api("/api/updates", { fetch, force }, 180_000);
    updatesFailed = false;
  } catch (error) {
    updatesFailed = true;
  } finally {
    updatesChecking = false;
  }
  renderUpdates();
  render();
}

function shortDate(iso) {
  const date = new Date(iso || "");
  return Number.isNaN(date.getTime()) ? "?" : date.toLocaleDateString(lang, { year: "numeric", month: "short", day: "numeric" });
}

// What one part's row says, and whether it offers the Update button.
function updateRow(part) {
  const status = part.status;
  let chip = ["chip chip-gpu", t("updates.chip.current")], note = "";
  if (part.same_as) {
    chip = null;
    note = t("updates.status.same_as");
  } else if (status === "behind") {
    chip = ["chip chip-gold", t("updates.chip.behind")];
    note = t("updates.status.behind", { count: part.behind, date: shortDate(part.latest && part.latest.date) });
  } else if (status === "diverged") {
    chip = ["chip chip-think", t("updates.chip.manual")];
    note = t("updates.status.diverged", { ahead: part.ahead, behind: part.behind });
  } else if (status !== "current") {
    chip = ["chip", t("updates.chip.unknown")];
    const key = status === "missing" && part.id === "server" ? "updates.status.missing_server"
      : status === "error" ? "updates.status.error" : `updates.status.${status}`;
    note = t(key, { message: part.error || "" });
  }
  const notes = [note];
  if (part.fetch_error && status !== "error") notes.push(t("updates.fetch_failed", { message: part.fetch_error }));
  if (part.dirty && (status === "behind" || status === "diverged")) notes.push(t("updates.dirty"));
  if (updateResult && updateResult.part === part.id) {
    notes.push(!updateResult.ok ? t("updates.failed", { code: updateResult.code })
      : part.id === "panel" ? t("updates.done.panel")
        : part.id === "server" ? t("updates.done.server") : t("updates.done"));
  }
  return { chip, notes: notes.filter(Boolean), canUpdate: !!part.can_update };
}

function renderUpdates() {
  const result = updatesResult;
  const parts = (result && result.components) || [];
  const available = parts.filter((part) => part.can_update).length;
  let sub = t("updates.sub.unchecked");
  if (updatesChecking) sub = t("updates.checking");
  else if (updatesFailed) sub = t("updates.sub.failed");
  else if (result) sub = available ? t("updates.sub.available", { count: available }) : t("updates.sub.current");
  setText($("updates-sub"), sub);
  const chip = $("updates-chip");
  chip.hidden = !available;
  setText(chip, available ? String(available) : "");
  $("updates-badge").hidden = !available && !(result && result.restart_needed);
  setText($("updates-badge-text"), available ? t("updates.badge") : t("updates.badge_restart"));

  const busy = active() || updateStarting || restarting;
  const list = $("update-list");
  const signature = JSON.stringify([lang, parts, updateResult, busy, updatesChecking, state.label]);
  if (list.dataset.signature !== signature) {
    list.dataset.signature = signature;
    list.replaceChildren(...parts.map((part) => {
      const row = node("li", "update-row");
      row.dataset.status = part.status;
      const text = node("div", "update-text");
      const { chip: rowChip, notes, canUpdate } = updateRow(part);
      const head = node("div", "update-head");
      const name = node("span", "update-name", t(`updates.name.${part.id}`));
      name.title = part.folder || part.path || "";
      head.append(name);
      if (rowChip) head.append(node("span", rowChip[0], rowChip[1]));
      text.append(head);
      if (part.installed) {
        text.append(node("span", "update-meta", t("updates.installed", {
          commit: part.installed.commit.slice(0, 7), date: shortDate(part.installed.date) })));
      }
      for (const line of notes) text.append(node("span", "update-note", line));
      row.append(text);
      const side = node("div", "update-side");
      if (canUpdate) {
        const running = updateRunning() && state.label === part.id;
        const button = node("button", "btn btn-small btn-accent", running ? t("updates.updating") : t("updates.update"));
        button.type = "button";
        button.dataset.part = part.id;
        button.disabled = busy || updatesChecking;
        side.append(button);
      }
      row.append(side);
      return row;
    }));
  }
  $("updates-check").disabled = updatesChecking || busy;
  setText($("updates-check"), updatesChecking ? t("updates.checking") : t("updates.check"));
  setText($("updates-checked"), result && result.fetched_at
    ? t("updates.checked", { time: new Date(result.fetched_at * 1000).toLocaleTimeString(lang, { hour: "2-digit", minute: "2-digit" }) })
    : "");

  const restartNeeded = !!(result && result.restart_needed);
  $("updates-restart").hidden = !restartNeeded && !restarting;
  setText($("updates-restart-text"), restarting ? t("updates.restarting")
    : result && result.can_restart ? t("updates.restart_needed") : t("updates.restart_manual"));
  $("updates-restart-button").hidden = !(result && result.can_restart) || restarting;
  $("updates-restart-button").disabled = busy;
}

async function startUpdate(part) {
  if (updateStarting) return;
  clearAlert();
  updateStarting = true;
  updateResult = null;
  renderAll();
  try {
    const snapshot = await api("/api/update", { component: part }, 30_000);
    expectedRun = snapshot.run;
    applyStatus(snapshot);
    $("log-panel").open = true;
  } catch (error) {
    showAlert(t("alert.update_failed"), errorText(error));
    loadUpdates({ fetch: false });
  } finally {
    updateStarting = false;
    renderAll();
    poll();
  }
}

// The panel replaces itself and keeps its address and token; the page waits for it and
// loads again, which brings the new page files.
async function restartPanel() {
  if (restarting) return;
  clearAlert();
  const before = options.instance;
  try {
    await api("/api/restart", {}, 10_000);
  } catch (error) {
    showAlert(t("alert.restart_failed"), errorText(error));
    return;
  }
  restarting = true;
  renderAll();
  const deadline = Date.now() + 60_000;
  while (Date.now() < deadline) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    try {
      const fresh = await api("/api/options", undefined, 3000);
      if (fresh.instance && fresh.instance !== before) {
        location.replace(`/?token=${encodeURIComponent(TOKEN)}`);
        return;
      }
    } catch (error) { /* not back yet */ }
  }
  restarting = false;
  showAlert(t("alert.restart_failed"), t("updates.restart_failed"));
  renderAll();
}

// --- More options --------------------------------------------------------------------

function renderMore() {
  setText($("api-key-hint"), t(options.defaults && options.defaults.api_key_set ? "model.key.hint_set" : "model.key.hint"));
}

function delaySeconds() {
  const value = Number($("delay").value);
  return $("delay").value.trim() !== "" && Number.isFinite(value) ? value : Number(DEFAULTS.delay);
}

function numberOrDefault(id, fallback) {
  const raw = $(id).value.trim();
  if (raw === "") return fallback;
  const value = Number(raw);
  return Number.isFinite(value) ? value : raw;  // the server then names the field
}

function settings() {
  const has = clientOptions();
  const result = {
    game: $("game").value, instruction: $("instruction").value, target: chosenTarget(),
    window_id: selectedWindow, process_name: $("process").value.trim(),
    server_url: $("server").value.trim(),
    start_delay: numberOrDefault("delay", Number(DEFAULTS.delay)),
    max_steps: numberOrDefault("steps", Number(DEFAULTS.steps)),
    monitor_index: numberOrDefault("monitor", Number(DEFAULTS.monitor)),
    log_name: $("log-name").value.trim() || null, model_name: $("model-name").value.trim() || null,
    api_key: $("api-key").value || null, request_timeout: numberOrDefault("timeout", null),
    max_tokens: numberOrDefault("tokens", null),
  };
  if (has.has("--frame-size") && $("frame-size").value) result.frame_size = $("frame-size").value;
  if (!$("crop-field").hidden && !$("crop-window").checked) result.crop_window = false;
  if (!$("mouse-pause-field").hidden) result.mouse_pause_ms = numberOrDefault("mouse-pause", null);
  return result;
}

async function writeClipboard(text) {
  try {
    if (!navigator.clipboard) throw new Error("no clipboard");
    await navigator.clipboard.writeText(text);
    return true;
  } catch (error) {
    // Older way, for pages the browser does not let use the clipboard API.
    const area = node("textarea", "visually-hidden");
    area.value = text;
    area.setAttribute("readonly", "");
    document.body.append(area);
    area.select();
    let copied = false;
    try { copied = document.execCommand("copy"); } catch (failure) { copied = false; }
    area.remove();
    return copied;
  }
}

function flash(id, key, restoreKey) {
  clearTimeout(flashTimers[id]);
  setText($(id), t(key));
  $(id).dataset.flash = "true";
  flashTimers[id] = setTimeout(() => {
    setText($(id), t(restoreKey));
    delete $(id).dataset.flash;
  }, 2200);
}

function selectContents(element) {
  const range = document.createRange();
  range.selectNodeContents(element);
  const selection = getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

async function copyCommand() {
  clearAlert();
  clearFieldErrors();
  try {
    const { command } = await api("/api/command", settings());
    $("command").textContent = command;
    $("command-out").hidden = false;
    const copied = await writeClipboard(command);
    setText($("command-note"), t(copied ? "command.copied_note" : "command.manual_note"));
    if (copied) flash("copy-command-text", "command.copied", "command.copy");
    else selectContents($("command"));
  } catch (error) {
    reportRefusal(error, "alert.command_failed");
  }
}

// --- Errors ------------------------------------------------------------------------------

function showAlert(title, text, tone) {
  alertState = { title, text, tone: tone || "bad" };
  renderAlert();
}

function clearAlert() {
  alertState = null;
  renderAlert();
}

function renderAlert() {
  const box = $("alert");
  box.hidden = !alertState;
  if (!alertState) return;
  box.dataset.tone = alertState.tone;
  setText($("alert-title"), alertState.title || "");
  setText($("alert-text"), alertState.text || "");
}

function showFieldError(field, text) {
  const id = FIELD_INPUTS[field];
  if (!id) return false;
  const message = $(`${id}-error`), input = $(id);
  if (!message) return false;
  message.textContent = text;
  message.hidden = false;
  if (input && input.matches("input, select, textarea")) {
    input.setAttribute("aria-invalid", "true");
    input.setAttribute("aria-errormessage", message.id);
  }
  if (MORE_FIELDS.has(field)) $("more").open = true;
  const focusTarget = input && input.matches("input, select, textarea") ? input
    : document.querySelector('input[name="window-pick"]') || document.querySelector('input[name="target"]:checked');
  if (focusTarget && !focusTarget.disabled) {
    focusTarget.focus({ preventScroll: true });
    focusTarget.scrollIntoView({ block: "center", behavior: "smooth" });
  }
  return true;
}

function clearFieldError(id) {
  const message = $(`${id}-error`), input = $(id);
  if (message) message.hidden = true;
  if (input) {
    input.removeAttribute("aria-invalid");
    input.removeAttribute("aria-errormessage");
  }
}

function clearFieldErrors() {
  for (const id of Object.values(FIELD_INPUTS)) clearFieldError(id);
}

// A refusal is shown next to the setting it is about, and in the alert.
function reportRefusal(error, titleKey) {
  const info = error.info || {};
  const field = info.details && info.details.field ? info.details.field : CODE_FIELDS[info.code];
  const text = errorText(error);
  if (field) showFieldError(field, text);
  showAlert(t(titleKey), text);
}

// --- Run ------------------------------------------------------------------------------

function blockReason() {
  if (!loaded) return t("reason.loading");
  if (closed) return t("reason.closed");
  if (offline) return t("reason.offline");
  const client = options.client;
  if (installRunning() || installing) return t("reason.installing");
  if (updateRunning() || updateStarting || restarting) return t("reason.updating");
  if (!client.found) return t("reason.client");
  if (!client.installed) return t("reason.install");
  if (client.error) return t("reason.client_error");
  if (!options.games.length || !$("game").value) return t("reason.game");
  if (!$("instruction").value.trim()) return t("reason.instruction");
  if (!$("server").value.trim()) return t("reason.server");
  const target = chosenTarget();
  if (target === "window" && selectedWindow === null) return t("reason.window");
  if (target === "process" && !$("process").value.trim()) return t("reason.process");
  return "";
}

// What the panel shows as the state of the run.
function phase() {
  if (!loaded) return "loading";
  if (closed) return "closed";
  if (offline) return "offline";
  if (state.kind === "install") {
    if (active()) return "installing";
  } else if (state.kind === "update") {
    if (active()) return "updating";
  } else if (state.status === "stopping") {
    return "stopping";
  } else if (state.status === "running") {
    return state.steps > 0 || steps.length ? "running" : "starting";
  } else if (state.run > 0 && shownRun === state.run && state.kind === "client") {
    if (state.stopped_by_panel) return "stopped";
    return state.exit_code === 0 ? "finished" : "failed";
  }
  return blockReason() ? "blocked" : "ready";
}

const PILL_TONES = {
  loading: "neutral", closed: "neutral", offline: "bad", installing: "live", updating: "live",
  starting: "live",
  running: "live", stopping: "warn", stopped: "neutral", finished: "ok", failed: "bad", blocked: "warn",
  ready: "ok",
};

function clock(seconds) {
  const total = Math.max(0, Math.floor(seconds)), hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60), rest = String(total % 60).padStart(2, "0");
  return hours ? `${hours}:${String(minutes).padStart(2, "0")}:${rest}` : `${minutes}:${rest}`;
}

function elapsedSeconds() {
  if (!state.started_at || state.kind !== "client" || shownRun !== state.run) return null;
  return (state.ended_at || Date.now() / 1000) - state.started_at;
}

function stepRate() {
  if (state.kind !== "client" || !state.steps) return null;
  if (active()) {
    if (rateSamples.length < 2) return null;
    const first = rateSamples[0], last = rateSamples[rateSamples.length - 1];
    const seconds = (last.at - first.at) / 1000;
    return seconds >= 1.5 ? (last.step - first.step) / seconds : null;
  }
  const start = firstStepAt || state.started_at;
  const seconds = (state.ended_at || 0) - start;
  return seconds > 0 ? state.steps / seconds : null;
}

function renderClock() {
  const elapsed = elapsedSeconds();
  setText($("stat-elapsed"), elapsed === null ? "–" : clock(elapsed));
}

function render() {
  if (!options) return;
  const current = phase(), reason = blockReason();
  const control = $("control");
  control.dataset.phase = current;
  const stopAction = state.status === "running" || state.status === "stopping";
  control.dataset.action = stopAction ? "stop" : "start";

  const game = state.label && state.kind === "client" ? gameTitle(state.label) : "";
  const count = state.steps || 0;
  const titles = {
    loading: [t("status.loading.title"), ""],
    closed: [t("status.closed.title"), t("status.closed.text")],
    offline: [t("status.offline.title"), t("status.offline.text")],
    installing: [t("status.installing.title"), state.message || t("status.installing.text")],
    updating: current === "updating" ? [t("status.updating.title", { part: t(`updates.name.${state.label}`) }),
      state.message || t("status.updating.text")] : ["", ""],
    starting: [t("status.starting.title", { game }), state.message || t("status.starting.text")],
    running: [t("status.running.title", { game }), t("status.running.text")],
    stopping: [t("status.stopping.title"), t("status.stopping.text")],
    stopped: [t("status.stopped.title"), t("status.stopped.text", { count })],
    finished: [t("status.finished.title"), t("status.finished.text", { count })],
    failed: [t("status.failed.title"), state.message
      ? t("status.failed.message", { message: state.message })
      : t("status.failed.text", { code: state.exit_code ?? "?" })],
    blocked: [t("status.blocked.title"), t("status.blocked.text")],
    ready: [t("status.ready.title"), t("status.ready.text")],
  };
  const [title, detail] = titles[current];
  setText($("status-title"), title);
  setText($("status-detail"), detail);

  let reasonText = "", warn = false;
  if (stopAction && state.kind === "client") reasonText = t("hint.hotkey");
  else if (stopAction && state.kind === "update") reasonText = t("reason.updating");
  else if (stopAction) reasonText = t("hint.install_stop");
  else if (reason && !["loading", "closed", "offline"].includes(current)) reasonText = reason;
  else if (current === "ready" || current === "stopped" || current === "finished" || current === "failed") {
    if (serverResult && serverResult.ok === false && serverResult.code !== "invalid") {
      reasonText = t("hint.server_warn");
      warn = true;
    } else if (displayWarnings().length) {
      reasonText = t("hint.display_warn");
      warn = true;
    } else {
      reasonText = t("hint.ready", { seconds: delaySeconds() });
    }
  }
  control.dataset.blocked = String(!stopAction && !!reason);
  control.dataset.warn = String(warn);
  setText($("run-reason"), reasonText);

  const pill = $("state-pill");
  pill.dataset.tone = PILL_TONES[current];
  setText($("state-pill-text"), t(`pill.${current}`));

  const button = $("run-button");
  setText($("run-button-text"), state.status === "stopping" ? t("button.stopping")
    : stopAction ? (state.kind === "install" ? t("button.cancel_install")
      : state.kind === "update" ? t("button.updating") : t("button.stop")) : t("button.start"));
  // An update is not cancelled halfway: git and the installer finish on their own.
  button.disabled = clicking || closed || !loaded || offline || state.status === "stopping" ||
    (stopAction && state.kind === "update") || (!stopAction && !!reason);

  renderClock();
  setText($("stat-steps"), state.kind === "client" && shownRun === state.run && state.run ? String(count) : "–");
  const rate = stepRate();
  setText($("stat-rate"), rate === null ? "–" : rate.toFixed(1));
  setText($("stat-rate-unit"), rate === null ? "" : t("stat.rate_unit"));
  setText($("stat-mode"), serverResult && serverResult.ok
    ? t(serverResult.code === "reasoning" ? "server.mode.reasoning" : "server.mode.instant") : "–");
  renderLive();

  const locked = active() || installing || updateStarting || restarting || closed || clicking;
  $("setup-fields").disabled = locked;
  $("more-fields").disabled = locked;
  $("quit").disabled = closed;

  const done = ["client", "server", "game", "window"].filter((name) => $(`step-${name}`).dataset.state === "done").length;
  setText($("setup-progress"), t("setup.progress", { done, total: 4 }));
  renderStage();
}

function renderAll() {
  if (!options) return;
  renderClient();
  renderServer();
  renderGame();
  renderWindows();
  renderDisplay();
  renderUpdates();
  renderMore();
  renderAlert();
  renderLogMeta();
  render();
}

// --- Live commands: pause, resume, a hint (clients with --stdin-commands) -------------

function renderLive() {
  const controls = state.controls || {};
  const shown = state.kind === "client" && state.status === "running" && !!controls.available;
  const box = $("live");
  box.hidden = !shown;
  if (!shown) return;
  box.dataset.paused = controls.paused ? "true" : "false";
  const blocked = controlBusy || closed || offline;
  setText($("pause-button-text"), t(controls.paused ? "live.resume" : "live.pause"));
  $("pause-button").disabled = blocked;
  $("hint-send").disabled = blocked || !$("hint-input").value.trim();
  $("hint-clear").hidden = !controls.hint;
  $("hint-clear").disabled = blocked;
  setText($("live-state"), t(controls.paused ? "live.paused" : "live.running"));
  $("hint-current").hidden = !controls.hint;
  setText($("hint-current"), controls.hint ? t("live.hint.active", { hint: controls.hint }) : "");
}

async function sendControl(body) {
  if (controlBusy) return;
  controlBusy = true;
  clearAlert();
  render();
  try {
    applyStatus(await api("/api/control", body, 10_000));
    if (body.action === "hint") $("hint-input").value = "";
  } catch (error) {
    reportRefusal(error, "alert.control_failed");
  } finally {
    controlBusy = false;
    render();
  }
}

function togglePause() {
  sendControl({ action: state.controls && state.controls.paused ? "resume" : "pause" });
}

function sendHint() {
  const text = $("hint-input").value.trim();
  if (text) sendControl({ action: "hint", text });
}

async function runOrStop() {
  if (clicking) return;
  clicking = true;
  clearAlert();
  clearFieldErrors();
  render();
  const stopping = state.status === "running";
  let refusal = null;
  try {
    if (stopping) {
      applyStatus(await api("/api/stop", {}, 20_000));
    } else {
      remember();
      const snapshot = await api("/api/start", settings(), 30_000);
      expectedRun = snapshot.run;
      applyStatus(snapshot);
    }
  } catch (error) {
    refusal = error;
  } finally {
    clicking = false;
    render();
    poll();
  }
  if (refusal) {     // after render(): the settings are editable again and can take the focus
    if (!stopping && refusal.info && refusal.info.code === "window_gone") loadWindows();
    reportRefusal(refusal, stopping ? "alert.stop_failed" : "alert.start_failed");
  }
}

// Status fields of an answer from start/stop/install. Its lines and steps are
// left to poll(), which alone keeps count of what has been shown.
function applyStatus(snapshot) {
  const { lines: ignoredLines, step_records: ignoredSteps, next_line: ignoredNext, ...status } = snapshot;
  if (status.run !== state.run) watchedActive = false;
  state = { ...state, ...status };
  render();
}

function resetRun(run) {
  shownRun = run;
  nextLine = 0;
  lastStep = 0;
  lines = [];
  steps = [];
  thoughtTotal = 0;
  errorTotal = 0;
  rateSamples = [];
  firstStepAt = null;
  health = null;
  healthHistory = [];
  lastHealthAt = 0;
  thoughtFollow = true;
  frameFollow = true;
  drawnLastStep = 0;
  stageVersion += 1;
  watchedActive = false;
  $("log").replaceChildren();
  follow = true;
  $("log-follow").hidden = true;
}

async function poll() {
  clearTimeout(pollTimer);
  pollTimer = null;
  if (closed) return;
  if (polling) {           // a request is on its way: ask again as soon as it is back
    pollAgain = true;
    return;
  }
  polling = true;
  pollAgain = false;
  let delay = 1500;
  try {
    let fresh = await api(`/api/state?after=${nextLine}&after_step=${lastStep}`, undefined, 5000);
    if (fresh.run !== shownRun) {   // another run: show it from its first line
      resetRun(fresh.run);
      fresh = await api("/api/state?after=0&after_step=0", undefined, 5000);
      if (fresh.run !== shownRun) resetRun(fresh.run);
    }
    takeSnapshot(fresh);
    if (state.kind === "client" && active() && Date.now() - lastHealthAt >= 900) {
      await refreshHealth();
    }
    failures = 0;
    if (offline) {
      offline = false;
      clearAlert();
      loadWindows();
    }
    delay = active() ? 400 : 1500;
  } catch (error) {
    failures += 1;
    if (failures >= 2 && !offline && !restarting) {
      offline = true;
      showAlert(t("status.offline.title"), t("status.offline.text"), "warn");
    }
    delay = 3000;
  } finally {
    polling = false;
  }
  render();
  if (closed) return;
  clearTimeout(pollTimer);
  pollTimer = setTimeout(poll, pollAgain ? 0 : delay);
  pollAgain = false;
}

function takeSnapshot(fresh) {
  const wasInstall = state.kind === "install";
  const { lines: freshLines, step_records: records, next_line: next, ...status } = fresh;
  state = status;
  nextLine = next;
  appendLines(freshLines || []);
  const added = (records || []).filter((record) => record.step > lastStep);
  if (added.length) {
    for (const record of added) {
      if (record.thought) thoughtTotal += 1;
      if (record.error) errorTotal += 1;
    }
    steps.push(...added);
    if (steps.length > STEP_LIMIT) steps.splice(0, steps.length - STEP_LIMIT);
    lastStep = added[added.length - 1].step;
    stageVersion += 1;
    const now = Date.now();
    if (firstStepAt === null && active()) firstStepAt = now / 1000;
    rateSamples.push({ at: now, step: lastStep });
    rateSamples = rateSamples.filter((sample) => now - sample.at <= 10_000);
  }
  if (active()) {
    if (!watchedActive && (state.kind === "install" || state.kind === "update")) $("log-panel").open = true;
    watchedActive = true;
  } else if (watchedActive || state.run === expectedRun) {   // the run this page watched has ended
    watchedActive = false;
    expectedRun = null;
    if (state.kind === "update") {
      updateResult = { part: state.label, ok: state.exit_code === 0, code: state.exit_code ?? "?" };
      if (!updateResult.ok) $("log-panel").open = true;
      loadUpdates({ fetch: false });
      reloadOptions();
    } else if (state.kind === "install" || wasInstall) {
      installResult = { ok: state.exit_code === 0, code: state.exit_code ?? "?" };
      reloadOptions();
    } else if (!state.stopped_by_panel && state.exit_code !== 0) {
      $("log-panel").open = true;
    }
    stageVersion += 1;
  }
}

// --- Run monitor -------------------------------------------------------------------------

// "W Shift" -> two keycaps; anything that does not look like keys stays plain text.
function keyParts(action) {
  const parts = action.trim().split(/\s+/).filter(Boolean);
  const keyLike = parts.length > 0 && parts.length <= 8 && parts.every((part) => /^[\p{L}\p{N}+\-_.'/]{1,14}$/u.test(part));
  return keyLike ? parts : null;
}

function formatTokens(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "–";
  if (n >= 1e6) return `${(n / 1e6).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}K`;
  return String(Math.round(n));
}

function formatLimit(value) {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "128K";
  if (n >= 1024 * 1024) return `${Math.round(n / (1024 * 1024))}M`;
  if (n >= 1024) return `${Math.round(n / 1024)}K`;
  return String(Math.round(n));
}

function pad2(value) {
  return String(Math.max(0, Math.round(value))).padStart(2, "0");
}

function shotSrc(frame) {
  return `/api/frame/${encodeURIComponent(frame)}.jpg?token=${encodeURIComponent(TOKEN)}`;
}

function frameNode(frame, step) {
  if (frame) {
    const image = node("img", "sash-shot");
    image.src = shotSrc(frame);
    image.alt = "";
    image.loading = "lazy";
    image.decoding = "async";
    return image;
  }
  const blank = node("span", "sash-blank");
  if (step) blank.append(node("span", "sash-step", t("stage.step_n", { step })));
  return blank;
}

async function refreshHealth() {
  lastHealthAt = Date.now();
  try {
    const answer = await api("/api/server-health", { server_url: $("server").value }, 1500);
    if (!answer || !answer.ok || !answer.health) return;
    health = answer.health;
    const kv = Number(health.kv_seq);
    if (Number.isFinite(kv)) {
      healthHistory.push({ at: Date.now(), tokens: kv });
      if (healthHistory.length > HEALTH_HISTORY) {
        healthHistory.splice(0, healthHistory.length - HEALTH_HISTORY);
      }
    }
  } catch (error) {
    // The run continues; the SASH header simply keeps its last values.
  }
}

function drawSashChart(info) {
  const canvas = $("sash-chart");
  if (!canvas) return;
  const width = canvas.clientWidth, height = canvas.clientHeight;
  if (!width || !height) return;
  const ratio = Math.min(window.devicePixelRatio || 1, 2);
  if (canvas.width !== Math.round(width * ratio) || canvas.height !== Math.round(height * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
  }
  const pen = canvas.getContext("2d");
  if (!pen) return;
  pen.setTransform(ratio, 0, 0, ratio, 0, 0);
  pen.clearRect(0, 0, width, height);
  const max = Number.isFinite(info.max_len) && info.max_len > 0 ? info.max_len : 131072;
  let points = healthHistory.slice(-120).map((item) => item.tokens);
  if (!points.length) {
    const current = Number.isFinite(info.kv_seq) ? info.kv_seq : 0;
    points = [current, current];
  }
  if (points.length === 1) points = [points[0], points[0]];
  const padTop = 10, padBottom = 12;
  const x = (index) => (index / (points.length - 1)) * width;
  const y = (tokens) => height - padBottom
    - Math.max(0, Math.min(1, tokens / max)) * (height - padTop - padBottom);

  pen.lineWidth = 1;
  pen.strokeStyle = "rgba(148, 163, 184, .12)";
  for (let row = 1; row <= 3; row += 1) {
    const py = padTop + (height - padTop - padBottom) * row / 4;
    pen.beginPath();
    pen.moveTo(0, py);
    pen.lineTo(width, py);
    pen.stroke();
  }
  for (let col = 1; col < 12; col += 1) {
    const px = width * col / 12;
    pen.beginPath();
    pen.moveTo(px, padTop);
    pen.lineTo(px, height - padBottom);
    pen.stroke();
  }

  const gradient = pen.createLinearGradient(0, padTop, 0, height);
  gradient.addColorStop(0, "rgba(91, 149, 255, .3)");
  gradient.addColorStop(1, "rgba(91, 149, 255, .02)");
  pen.beginPath();
  pen.moveTo(0, height - padBottom);
  points.forEach((tokens, index) => pen.lineTo(x(index), y(tokens)));
  pen.lineTo(width, height - padBottom);
  pen.closePath();
  pen.fillStyle = gradient;
  pen.fill();

  pen.beginPath();
  points.forEach((tokens, index) => {
    if (index === 0) pen.moveTo(x(index), y(tokens));
    else pen.lineTo(x(index), y(tokens));
  });
  pen.strokeStyle = "#5b95ff";
  pen.lineWidth = 1.8;
  pen.lineJoin = "round";
  pen.stroke();

  const last = points[points.length - 1];
  pen.beginPath();
  pen.arc(x(points.length - 1), y(last), 2.4, 0, Math.PI * 2);
  pen.fillStyle = "#8db4ff";
  pen.fill();

  pen.fillStyle = "rgba(224, 144, 26, .55)";
  pen.fillRect(0, height - 5, width, 5);
  pen.setLineDash([5, 5]);
  pen.strokeStyle = "rgba(226, 232, 240, .22)";
  pen.beginPath();
  pen.moveTo(0, padTop - 2);
  pen.lineTo(width, padTop - 2);
  pen.stroke();
  pen.setLineDash([]);
  pen.fillStyle = "rgba(226, 232, 240, .5)";
  pen.font = "10px ui-monospace, monospace";
  pen.fillText(t("stage.limit", { max: formatLimit(max) }), 8, padTop + 10);
}

function renderStage() {
  const stage = $("stage");
  const clientRun = state.kind === "client" && shownRun === state.run && state.run > 0;
  const live = clientRun && active();
  stage.dataset.live = String(live);
  const showSteps = clientRun && steps.length > 0;
  // While the installer or an update runs, its output matters more than an empty live view.
  stage.hidden = (state.kind === "install" || state.kind === "update") && active();
  $("stage-empty").hidden = showSteps;
  $("stage-live").hidden = !showSteps;

  const sash = state.sash && typeof state.sash === "object" ? state.sash : {};
  const sashThoughts = Array.isArray(sash.thoughts) ? sash.thoughts : [];
  const sashFrames = Array.isArray(sash.frames) ? sash.frames : [];
  const healthInfo = health && typeof health === "object" ? health : {};
  const thoughtItems = sashThoughts.length ? sashThoughts
    : steps.filter((record) => record.thought).slice(-SASH_THOUGHTS)
      .map((record) => ({ step: record.step, text: record.thought, frame: null }));
  const latestThought = thoughtItems.length ? thoughtItems[thoughtItems.length - 1].step : -1;
  const maxThoughts = Number.isFinite(healthInfo.reasoning_history_rounds)
    ? healthInfo.reasoning_history_rounds : SASH_THOUGHTS;
  const thoughtCount = Number.isFinite(healthInfo.reasoning_rounds)
    ? healthInfo.reasoning_rounds : (thoughtTotal || thoughtItems.length);
  const maxFrames = Number.isFinite(healthInfo.action_window_frames) && healthInfo.action_window_frames > 0
    ? healthInfo.action_window_frames : 120;
  const fallbackFrames = Math.max(0, sashFrames.filter((item) => item.step > latestThought).length)
    || Math.min(steps.length, maxFrames);
  const frameCount = Number.isFinite(healthInfo.action_frames)
    ? healthInfo.action_frames : fallbackFrames;

  setText($("stage-tag-text"), clientRun && state.label ? gameTitle(state.label)
    : installRunning() ? t("stage.tag.install") : t("stage.tag.idle"));
  setText($("ss-context"), Number.isFinite(healthInfo.kv_seq)
    ? `${formatTokens(healthInfo.kv_seq)} / ${formatLimit(healthInfo.max_len)}` : "–");
  setText($("ss-thoughts"), `${clientRun ? thoughtCount : 0} / ${maxThoughts}`);
  setText($("ss-frames"), clientRun && frameCount > 0
    ? `${pad2(frameCount)} / ${Math.round(maxFrames / 5)}s` : "–");
  setText($("ss-step"), String(clientRun ? state.steps || 0 : 0));
  setText($("ss-errors"), String(clientRun ? errorTotal : 0));
  $("ss-errors").classList.toggle("tone-zero", !errorTotal || !clientRun);
  drawSashChart(healthInfo);

  if (!showSteps) {
    let title = t("stage.empty.title"), text = t("stage.empty.text");
    if (installRunning()) {
      title = t("stage.install.title"); text = t("stage.install.text");
    } else if (clientRun && live) {
      title = t("stage.waiting.title"); text = t("stage.waiting.text", { seconds: delaySeconds() });
    } else if (clientRun) {
      title = t("stage.nosteps.title"); text = t("stage.nosteps.text");
    }
    setText($("stage-empty-title"), title);
    setText($("stage-empty-text"), text);
    return;
  }
  if (drawnVersion === stageVersion) return;
  const previousLast = drawnLastStep;
  drawnVersion = stageVersion;
  drawnLastStep = lastStep;

  // The current action as keycaps.
  const last = steps[steps.length - 1];
  const keys = $("keys"), parts = keyParts(last.action || "");
  const caps = [];
  if (!last.action) caps.push(node("span", "keys-none", t("stage.no_keys")));
  else if (!parts) caps.push(node("span", "keys-plain", last.action));
  else for (const part of parts) caps.push(node("kbd", last.step > previousLast ? "keycap fresh" : "keycap", part));
  keys.replaceChildren(...caps);
  keys.setAttribute("aria-label", t("stage.keys_aria", { step: last.step, keys: last.action || t("stage.no_keys") }));
  const kind = $("now-kind");
  kind.dataset.kind = last.error ? "error" : last.reasoning ? "think" : "action";
  setText(kind, t(last.error ? "stage.kind.error" : last.reasoning ? "stage.kind.think" : "stage.kind.action"));
  $("now-error").hidden = !last.error;
  setText($("now-error"), last.error ? t("stage.error", { message: last.error }) : "");

  // Past thoughts, newest last and highlighted.
  const thoughtCards = thoughtItems.slice(-SASH_THOUGHTS).map((item, index, shown) => {
    const newest = index === shown.length - 1;
    const wide = index >= Math.max(0, shown.length - THOUGHT_CARDS);
    const card = node("article", "sash-thought" + (wide ? " wide" : " slim") + (newest ? " newest" : ""));
    card.title = item.text || "";
    card.append(frameNode(item.frame, item.step));
    if (wide) card.append(node("p", "sash-thought-text", item.text || ""));
    return card;
  });
  const thoughtStrip = $("thoughts");
  thoughtFollow = !thoughtStrip.childElementCount
    || thoughtStrip.scrollLeft + thoughtStrip.clientWidth >= thoughtStrip.scrollWidth - 24;
  thoughtStrip.replaceChildren(...thoughtCards);
  thoughtStrip.hidden = !thoughtCards.length;
  $("thoughts-empty").hidden = thoughtCards.length > 0;
  if (thoughtFollow) requestAnimationFrame(() => { thoughtStrip.scrollLeft = thoughtStrip.scrollWidth; });
  setText($("thoughts-sub"), thoughtCards.length
    ? t("stage.thoughts_sub", { shown: thoughtCards.length, total: thoughtTotal || thoughtCards.length })
    : "");

  // Recent frames: the lower sash after the newest thought.
  const frameItems = sashFrames.length
    ? sashFrames
    : steps.slice(-SASH_THOUGHTS).map((record) => ({ step: record.step, action: record.action, frame: null }));
  const recentFrames = frameItems.filter((item) => item.step > latestThought);
  const limit = frameCount > 0 ? Math.min(SASH_VISIBLE_FRAMES, frameCount) : SASH_VISIBLE_FRAMES;
  const visibleFrames = (recentFrames.length ? recentFrames : frameItems).slice(-limit);
  const frameCards = visibleFrames.map((item, index) => {
    const figure = node("figure", "sash-frame" + (index === visibleFrames.length - 1 ? " newest" : ""));
    figure.append(frameNode(item.frame, item.step));
    figure.append(node("figcaption", "", item.action || t("stage.no_keys")));
    return figure;
  });
  const frameStrip = $("frames");
  frameFollow = !frameStrip.childElementCount
    || frameStrip.scrollLeft + frameStrip.clientWidth >= frameStrip.scrollWidth - 24;
  frameStrip.replaceChildren(...frameCards);
  frameStrip.hidden = !frameCards.length;
  $("frames-empty").hidden = frameCards.length > 0;
  if (frameFollow) requestAnimationFrame(() => { frameStrip.scrollLeft = frameStrip.scrollWidth; });
}

// --- Client output -------------------------------------------------------------------------

function appendLines(fresh) {
  if (!fresh.length) return;
  const log = $("log"), fragment = document.createDocumentFragment();
  for (const text of fresh) fragment.append(node("div", STEP_LINE.test(text) ? "line step-line" : "line", text));
  log.append(fragment);
  lines.push(...fresh);
  if (lines.length > LOG_LIMIT) lines.splice(0, lines.length - LOG_LIMIT);
  while (log.childElementCount > LOG_LIMIT) log.firstElementChild.remove();
  if (follow) scrollLogToEnd();
  renderLogMeta();
}

function scrollLogToEnd() {
  const log = $("log");
  log.scrollTop = log.scrollHeight;
}

function renderLogMeta() {
  setText($("log-count"), !lines.length ? t("log.none")
    : lines.length === 1 ? t("log.count_one") : t("log.count", { count: lines.length }));
  $("log").classList.toggle("hide-steps", !$("show-steps").checked);
  $("log-copy").disabled = !lines.length;
}

async function copyLog() {
  const text = lines.join("\n");
  if (!text) return;
  if (await writeClipboard(text)) {
    flash("log-copy-text", "log.copied", "log.copy");
  } else {
    selectContents($("log"));
    flash("log-copy-text", "log.copy_manual", "log.copy");
  }
}

// --- Closing ---------------------------------------------------------------------------------

async function quit() {
  if (closed) return;
  if (state.status === "running" && !confirm(t("quit.confirm"))) return;
  try { await api("/api/quit", {}); } catch (error) { /* it is going away either way */ }
  closed = true;
  clearTimeout(pollTimer);
  clearAlert();
  $("main").hidden = true;
  $("closed-screen").hidden = false;
  $("quit").hidden = true;
  render();
}

// --- Start -------------------------------------------------------------------------------------

function wire() {
  // Reloading needs the token in the address, which was taken out of it.
  document.addEventListener("keydown", (event) => {
    if (event.key === "F5" || ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "r" && !event.altKey)) {
      event.preventDefault();
      location.replace(`/?token=${encodeURIComponent(TOKEN)}`);
    }
  });
  $("settings").addEventListener("submit", (event) => event.preventDefault());
  $("settings").addEventListener("change", () => remember());
  $("more-fields").addEventListener("change", () => remember());
  for (const id of Object.values(FIELD_INPUTS)) {
    const input = $(id);
    if (input && input.matches("input, select, textarea")) input.addEventListener("input", () => clearFieldError(id));
  }

  $("language").addEventListener("change", () => {
    lang = $("language").value;
    remember();
    applyLanguage();
  });
  for (const radio of document.querySelectorAll('input[name="theme"]')) {
    radio.addEventListener("change", () => {
      saved.theme = radio.value;
      applyTheme();
      remember();
    });
  }
  if (darkQuery) darkQuery.addEventListener("change", applyTheme);
  $("quit").addEventListener("click", quit);
  $("alert-close").addEventListener("click", clearAlert);

  $("client-change").addEventListener("click", () => {
    editingClient = true;
    renderClient();
    $("client-path-input").value = options.client.path || "";
    $("client-path-input").focus();
  });
  $("client-cancel").addEventListener("click", () => {
    editingClient = false;
    clearFieldError("client-path-input");
    renderClient();
  });
  $("client-use").addEventListener("click", () => useClientFolder());
  $("client-path-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      useClientFolder();
    }
  });
  $("client-browse").addEventListener("click", browseFolder);
  $("client-install-button").addEventListener("click", install);
  $("client-recheck").addEventListener("click", reloadOptions);

  $("server").addEventListener("input", scheduleServerCheck);
  $("server").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      checkServer();
    }
  });
  $("server-check").addEventListener("click", checkServer);
  $("server-default").addEventListener("click", () => {
    $("server").value = options.defaults.server_url;
    clearFieldError("server");
    remember();
    checkServer();
  });

  $("game").addEventListener("change", () => {
    showGame();
    remember();
    renderAll();
  });
  $("instruction").addEventListener("input", () => {
    renderGame();
    render();
  });
  $("instruction-reset").addEventListener("click", () => {
    $("instruction").value = gameEntry().instruction || "";
    clearFieldError("instruction");
    remember();
    renderGame();
    render();
  });

  for (const radio of document.querySelectorAll('input[name="target"]')) {
    radio.addEventListener("change", () => {
      clearFieldError("target");
      renderTarget();
      render();
      scheduleDisplayCheck(0);
    });
  }
  $("window-list").addEventListener("change", (event) => {
    if (event.target.name !== "window-pick") return;
    selectedWindow = Number(event.target.value);
    windowPicked = true;
    clearFieldError("window-list");
    renderTarget();
    render();
    scheduleDisplayCheck(0);
  });
  $("window-refresh").addEventListener("click", loadWindows);
  $("process").addEventListener("input", () => {
    renderTarget();
    render();
    scheduleDisplayCheck(800);
  });
  $("delay").addEventListener("input", () => {
    renderTarget();
    render();
  });

  $("display-recheck").addEventListener("click", () => {
    displayFixText = "";
    checkDisplay();
  });
  $("display-list").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-fix]");
    if (button) fixDisplay(button.dataset.fix);
  });
  $("update-list").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-part]");
    if (button) startUpdate(button.dataset.part);
  });
  $("updates-check").addEventListener("click", () => {
    updateResult = null;
    loadUpdates({ fetch: true, force: true });
  });
  $("updates-restart-button").addEventListener("click", restartPanel);
  $("updates-badge").addEventListener("click", () => {
    $("updates").open = true;
    $("updates").scrollIntoView({ block: "start", behavior: "smooth" });
  });

  $("copy-command").addEventListener("click", copyCommand);
  $("run-button").addEventListener("click", runOrStop);
  $("pause-button").addEventListener("click", togglePause);
  $("hint-send").addEventListener("click", sendHint);
  $("hint-clear").addEventListener("click", () => sendControl({ action: "hint", text: "" }));
  $("hint-input").addEventListener("input", renderLive);
  $("hint-input").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      sendHint();
    }
  });

  const log = $("log");
  log.addEventListener("scroll", () => {
    follow = log.scrollTop + log.clientHeight >= log.scrollHeight - 24;
    $("log-follow").hidden = follow;
  });
  $("log-follow").addEventListener("click", () => {
    follow = true;
    $("log-follow").hidden = true;
    scrollLogToEnd();
  });
  $("log-panel").addEventListener("toggle", () => {
    if ($("log-panel").open && follow) scrollLogToEnd();
  });
  $("show-steps").addEventListener("change", () => {
    remember();
    renderLogMeta();
    if (follow) scrollLogToEnd();
  });
  $("log-copy").addEventListener("click", copyLog);

  // Windows open and close while the panel is in the background.
  const refreshWindows = () => {
    if (!loaded || closed || active() || Date.now() - windowsAt < 2000) return;
    loadWindows();
  };
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      refreshWindows();
      poll();
    }
  });
  window.addEventListener("focus", refreshWindows);
  setInterval(renderClock, 1000);
}

function fillSavedFields() {
  const values = [["delay", saved.delay || DEFAULTS.delay], ["steps", saved.steps || DEFAULTS.steps],
    ["monitor", saved.monitor || DEFAULTS.monitor], ["log-name", saved.logName],
    ["model-name", saved.modelName], ["timeout", saved.timeout], ["tokens", saved.tokens],
    ["frame-size", saved.frameSize], ["mouse-pause", saved.mousePause]];
  for (const [id, value] of values) $(id).value = value;
  $("crop-window").checked = saved.crop;
  $("show-steps").checked = saved.showSteps;
  document.querySelector(`input[name="target"][value="${saved.target}"]`).checked = true;
  $("server").value = saved.server;
}

async function init() {
  restore();
  applyTheme();
  wire();
  fillSavedFields();
  let fresh;
  try {
    fresh = await api("/api/options");
  } catch (error) {
    document.documentElement.classList.remove("booting");
    $("status-title").textContent = error.message;
    showAlert("", error.message);
    return;
  }
  strings = fresh.strings || {};
  lang = pickLanguage();
  applyOptions(fresh);
  showGame();
  loaded = true;
  applyLanguage();
  document.documentElement.classList.remove("booting");
  remember();
  checkServer();
  poll();
  loadWindows();
  loadUpdates({ fetch: true });
}

document.addEventListener("DOMContentLoaded", init);
