/* RTSP Split — UI logic (vanilla JS, no external resources). */
"use strict";

const COLORS = ["#38bdf8", "#a78bfa", "#f472b6", "#f59e0b", "#34d399", "#fb7185", "#60a5fa", "#c084fc"];
const $ = (id) => document.getElementById(id);

const state = {
  config: null,
  runtime: { running: false, outputs: {} },
  selected: -1,
  image: null,
  logSeq: 0,
  busy: false,
  saveTimer: 0,
};

/* ------------------------------------------------------------------ utils */

const intOr = (v, d = 0) => {
  const n = parseInt(v, 10);
  return Number.isFinite(n) ? n : d;
};
const even = (v) => Math.max(0, intOr(v) - (intOr(v) % 2));
const clampEven = (v, min, max) => {
  const lo = even(min), hi = even(max);
  const n = Math.min(Math.max(intOr(v), lo), hi);
  return n - (n % 2);
};
const escAttr = (s) =>
  String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");

function hexA(hex, alpha) {
  const h = hex.replace("#", "");
  const r = parseInt(h.slice(0, 2), 16), g = parseInt(h.slice(2, 4), 16), b = parseInt(h.slice(4, 6), 16);
  return `rgba(${r},${g},${b},${alpha})`;
}

async function api(path, body) {
  const options = body === undefined
    ? { method: "GET" }
    : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, options);
  let data = {};
  try { data = await res.json(); } catch (_) { /* ignore */ }
  if (!res.ok || data.ok === false) {
    const err = new Error(data.error || `خطای سرور (${res.status})`);
    err.log = data.log;
    throw err;
  }
  return data;
}

function toast(message, type = "info") {
  const box = $("toast");
  const item = document.createElement("div");
  item.className = `item ${type}`;
  item.textContent = message;
  box.appendChild(item);
  setTimeout(() => {
    item.style.transition = "opacity .25s, transform .25s";
    item.style.opacity = "0";
    item.style.transform = "translateY(6px)";
    setTimeout(() => item.remove(), 300);
  }, type === "error" ? 8000 : 4200);
}

function fmtUptime(seconds) {
  const s = Math.max(0, intOr(seconds));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`
           : `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
}

/* -------------------------------------------------------------- data model */

function normalizeOutput(o, i) {
  const name = String(o.name || `out${i + 1}`).replace(/[^A-Za-z0-9_-]/g, "") || `out${i + 1}`;
  return {
    name,
    x: even(o.x), y: even(o.y),
    w: even(o.w), h: even(o.h),
    width: even(o.width) || even(o.w),
    height: even(o.height) || even(o.h),
    bitrate: Math.min(Math.max(intOr(o.bitrate, 2500), 100), 50000),
    fps: Math.min(Math.max(intOr(o.fps, 0), 0), 60),
    enabled: o.enabled !== false,
  };
}

function normalizeConfig(raw) {
  const cfg = {
    input: { url: "", username: "", password: "", transport: "tcp" },
    source: { width: 0, height: 0, fps: 25 },
    server: { port: 8554 },
    encoder: "libx264",
    encoderPreset: "veryfast",
    scaleQuality: "bicubic",
    audio: false,
    autoRestart: true,
    outputs: [],
  };
  raw = raw || {};
  Object.assign(cfg.input, raw.input || {});
  Object.assign(cfg.source, raw.source || {});
  Object.assign(cfg.server, raw.server || {});
  cfg.encoder = raw.encoder || "libx264";
  cfg.encoderPreset = ["ultrafast", "veryfast", "faster"].includes(raw.encoderPreset)
    ? raw.encoderPreset : "veryfast";
  cfg.scaleQuality = ["bilinear", "bicubic", "lanczos"].includes(raw.scaleQuality)
    ? raw.scaleQuality : "bicubic";
  cfg.audio = !!raw.audio;
  cfg.autoRestart = raw.autoRestart !== false;
  cfg.source.width = even(cfg.source.width);
  cfg.source.height = even(cfg.source.height);
  cfg.outputs = (raw.outputs || []).filter((o) => o && typeof o === "object").slice(0, 16)
    .map((o, i) => normalizeOutput(o, i));
  cfg.outputs.forEach((o, i) => { if (cfg.outputs.findIndex((x) => x.name === o.name) !== i) o.name = `out${i + 1}`; });
  return cfg;
}

function autoSize(w, h) {
  const scale = Math.min(1, 1280 / Math.max(w || 1, h || 1));
  return { width: Math.max(32, even(Math.round(w * scale))), height: Math.max(32, even(Math.round(h * scale))) };
}

function makeOutput(n, x, y, w, h) {
  const size = autoSize(w, h);
  return {
    name: `out${n}`, x, y, w, h,
    width: size.width, height: size.height,
    bitrate: 2500, fps: 0, enabled: true,
  };
}

function nextName() {
  let n = 1;
  while (state.config.outputs.some((o) => o.name === `out${n}`)) n += 1;
  return `out${n}`;
}

/* ------------------------------------------------------------------- views */

function syncInputs() {
  const cfg = state.config;
  $("inUrl").value = cfg.input.url || "";
  $("inUser").value = cfg.input.username || "";
  $("inPass").value = cfg.input.password || "";
  $("inTransport").value = cfg.input.transport === "udp" ? "udp" : "tcp";
  $("srcW").value = cfg.source.width || "";
  $("srcH").value = cfg.source.height || "";
  $("srvPort").value = cfg.server.port || 8554;
  $("encoder").value = cfg.encoder || "libx264";
  $("encoderPreset").value = cfg.encoderPreset || "veryfast";
  $("scaleQuality").value = cfg.scaleQuality || "bicubic";
  $("audio").checked = !!cfg.audio;
  $("autoRestart").checked = cfg.autoRestart !== false;
}

function urlFor(name) {
  const host = (state.runtime && state.runtime.host) || "127.0.0.1";
  const port = (state.config && state.config.server && state.config.server.port) || 8554;
  return `rtsp://${host}:${port}/${name}`;
}

function updateUrls() {
  const host = (state.runtime && state.runtime.host) || "127.0.0.1";
  const port = state.config.server.port || 8554;
  $("baseUrl").textContent = `rtsp://${host}:${port}/`;
  document.querySelectorAll(".outcard").forEach((card) => {
    const i = +card.dataset.i;
    const out = state.config.outputs[i];
    const el = card.querySelector(".url");
    if (out && el) el.textContent = urlFor(out.name);
  });
}

function numField(key, label, value, min) {
  return `<label><span>${label}</span><input class="ltr" type="number" data-k="${key}" value="${intOr(value)}" min="${min}" step="2"></label>`;
}

function outputCard(out, i) {
  const card = document.createElement("div");
  card.className = "outcard" + (state.selected === i ? " sel" : "") + (out.enabled === false ? " off" : "");
  card.dataset.i = String(i);
  card.dataset.name = out.name;
  card.innerHTML = `
    <div class="outhead">
      <span class="chip" style="background:${COLORS[i % COLORS.length]}"></span>
      <input class="name ltr" data-k="name" value="${escAttr(out.name)}" spellcheck="false" maxlength="32">
      <span class="spacer"></span>
      <label class="switch"><input type="checkbox" data-k="enabled" ${out.enabled === false ? "" : "checked"}><span>فعال</span></label>
      <button class="btn tiny ghost" data-act="fit" title="ابعاد خروجی را متناسب با کادر برش تنظیم کن">هم‌نسبت</button>
      <button class="btn tiny ghost" data-act="del">حذف</button>
    </div>
    <div class="fields">
      ${numField("x", "X برش", out.x, 0)}
      ${numField("y", "Y برش", out.y, 0)}
      ${numField("w", "عرض برش", out.w, 32)}
      ${numField("h", "ارتفاع برش", out.h, 32)}
      ${numField("width", "عرض خروجی", out.width, 32)}
      ${numField("height", "ارتفاع خروجی", out.height, 32)}
      ${numField("bitrate", "بیت‌ریت (kbps)", out.bitrate, 100)}
      ${numField("fps", "فریم بر ثانیه (۰=منبع)", out.fps, 0)}
    </div>
    <div class="outfoot">
      <code class="url ltr">${escAttr(urlFor(out.name))}</code>
      <span class="badge" data-role="state">آماده شروع</span>
      <span class="spacer"></span>
      <button class="btn tiny" data-act="copy">کپی لینک</button>
    </div>`;
  return card;
}

function renderOutputs() {
  const box = $("outputs");
  box.innerHTML = "";
  if (!state.config.outputs.length) {
    box.innerHTML = `<div class="empty">هنوز خروجی‌ای تعریف نشده است.<br>
      تعداد ردیف/ستون را انتخاب و «اعمال شبکه» را بزنید، یا با «+ خروجی» یک کادر اضافه کنید.</div>`;
    return;
  }
  state.config.outputs.forEach((out, i) => box.appendChild(outputCard(out, i)));
}

function refreshCard(i) {
  const card = document.querySelector(`.outcard[data-i="${i}"]`);
  const out = state.config.outputs[i];
  if (!card || !out) return;
  card.dataset.name = out.name;
  card.classList.toggle("off", out.enabled === false);
  card.querySelectorAll("[data-k]").forEach((input) => {
    const key = input.dataset.k;
    if (key === "enabled") { input.checked = out.enabled !== false; return; }
    if (document.activeElement === input) return;
    input.value = key === "name" ? out.name : out[key];
  });
}

function renderAll() {
  syncInputs();
  renderOutputs();
  drawCanvas();
  updateUrls();
  updateBitrateTotal();
}

function updateBitrateTotal() {
  const el = $("bitrateTotal");
  if (!el) return;
  const active = state.config.outputs.filter((out) => out.enabled !== false);
  const total = active.reduce((sum, out) => sum + intOr(out.bitrate), 0);
  el.textContent = active.length
    ? `${active.length} خروجی فعال · مجموع ${total.toLocaleString("fa-IR")} kbps`
    : "";
}

/** Copy the values the server actually applied (clamped/even) back into the UI. */
function adoptApplied(applied) {
  if (!applied) return;
  if (applied.source) {
    if (applied.source.width) state.config.source.width = even(applied.source.width);
    if (applied.source.height) state.config.source.height = even(applied.source.height);
    if (applied.source.fps) state.config.source.fps = applied.source.fps;
  }
  (applied.outputs || []).forEach((item) => {
    const target = state.config.outputs.find((out) => out.name === item.name);
    if (!target) return;
    ["x", "y", "w", "h", "width", "height", "bitrate", "fps"].forEach((key) => {
      target[key] = intOr(item[key], target[key]);
    });
  });
}

/* ------------------------------------------------------------------ canvas */

function drawCanvas() {
  const canvas = $("canvas");
  const src = state.config ? state.config.source : { width: 0, height: 0 };
  const W = src.width || 960, H = src.height || 540;
  if (canvas.width !== W || canvas.height !== H) { canvas.width = W; canvas.height = H; }
  $("canvasEmpty").classList.toggle("hidden", !!src.width);
  const g = canvas.getContext("2d");
  g.clearRect(0, 0, W, H);
  g.fillStyle = "#060a12";
  g.fillRect(0, 0, W, H);

  if (state.image && state.image.complete && state.image.naturalWidth) {
    g.drawImage(state.image, 0, 0, W, H);
  } else {
    g.strokeStyle = "rgba(148,163,184,.12)";
    g.lineWidth = Math.max(1, W / 1400);
    for (let i = 1; i < 16; i += 1) {
      const x = (W / 16) * i;
      g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H); g.stroke();
    }
    for (let i = 1; i < 9; i += 1) {
      const y = (H / 9) * i;
      g.beginPath(); g.moveTo(0, y); g.lineTo(W, y); g.stroke();
    }
  }

  const lw = Math.max(2, Math.round(W / 340));
  state.config.outputs.forEach((out, i) => {
    const color = COLORS[i % COLORS.length];
    const selected = state.selected === i;
    const disabled = out.enabled === false;
    g.save();
    g.lineWidth = selected ? lw * 2 : lw;
    g.strokeStyle = disabled ? "rgba(148,163,184,.5)" : color;
    if (disabled) g.setLineDash([lw * 4, lw * 3]);
    if (selected) {
      g.fillStyle = hexA(color, 0.13);
      g.fillRect(out.x, out.y, out.w, out.h);
    }
    g.strokeRect(out.x, out.y, out.w, out.h);
    g.setLineDash([]);

    const fs = Math.max(13, Math.round(W / 52));
    g.font = `600 ${fs}px "Segoe UI", Tahoma, sans-serif`;
    g.textBaseline = "middle";
    const label = String(i + 1);
    const padX = fs * 0.45, boxH = fs * 1.6;
    const boxW = g.measureText(label).width + padX * 2;
    const bx = out.x + lw * 1.5, by = out.y + lw * 1.5;
    g.fillStyle = color;
    g.fillRect(bx, by, boxW, boxH);
    g.fillStyle = "#04121f";
    g.fillText(label, bx + padX, by + boxH / 2);

    if (selected) {
      const hs = Math.max(9, W / 90);
      g.fillStyle = "#ffffff";
      g.strokeStyle = color;
      g.lineWidth = lw;
      g.beginPath();
      g.rect(out.x + out.w - hs, out.y + out.h - hs, hs, hs);
      g.fill(); g.stroke();
    }
    g.restore();
  });
}

function canvasPoint(ev) {
  const canvas = $("canvas");
  const rect = canvas.getBoundingClientRect();
  return {
    x: (ev.clientX - rect.left) * (canvas.width / rect.width),
    y: (ev.clientY - rect.top) * (canvas.height / rect.height),
  };
}

let drag = null;

function onPointerDown(ev) {
  if (!state.config.source.width) return;
  const p = canvasPoint(ev);
  const outs = state.config.outputs;
  const tol = Math.max(18, state.config.source.width / 45);
  for (let i = outs.length - 1; i >= 0; i -= 1) {
    const o = outs[i];
    const corner = Math.abs(p.x - (o.x + o.w)) <= tol && Math.abs(p.y - (o.y + o.h)) <= tol;
    const inside = p.x >= o.x && p.x <= o.x + o.w && p.y >= o.y && p.y <= o.y + o.h;
    if (corner || inside) {
      state.selected = i;
      drag = { i, mode: corner ? "resize" : "move", sx: p.x, sy: p.y, o: { ...o } };
      renderOutputs();
      drawCanvas();
      $("canvas").setPointerCapture(ev.pointerId);
      ev.preventDefault();
      return;
    }
  }
  state.selected = -1;
  renderOutputs();
  drawCanvas();
}

function onPointerMove(ev) {
  if (!drag) return;
  const p = canvasPoint(ev);
  const W = state.config.source.width, H = state.config.source.height;
  const out = state.config.outputs[drag.i];
  if (!out || drag.i >= state.config.outputs.length) return;
  const dx = p.x - drag.sx, dy = p.y - drag.sy;
  if (drag.mode === "move") {
    out.x = clampEven(drag.o.x + dx, 0, W - out.w);
    out.y = clampEven(drag.o.y + dy, 0, H - out.h);
  } else {
    out.w = clampEven(drag.o.w + dx, 32, W - out.x);
    out.h = clampEven(drag.o.h + dy, 32, H - out.y);
  }
  refreshCard(drag.i);
  drawCanvas();
  scheduleSave();
  ev.preventDefault();
}

function onPointerUp() {
  if (!drag) return;
  drag = null;
  scheduleSave();
}

/* ------------------------------------------------------------- grid/presets */

function bounds(total, parts) {
  const list = [0];
  for (let i = 1; i < parts; i += 1) list.push(even(Math.round((i * total) / parts)));
  list.push(even(total));
  return list;
}

function applyGrid(rows, cols) {
  const W = state.config.source.width, H = state.config.source.height;
  if (!W || !H) { toast("ابتدا رزولوشن منبع را دریافت کنید.", "warn"); return false; }
  rows = Math.max(1, Math.min(8, intOr(rows, 1)));
  cols = Math.max(1, Math.min(8, intOr(cols, 1)));
  if (rows * cols > 16) { toast("حداکثر ۱۶ خروجی قابل تعریف است.", "warn"); return false; }
  const bx = bounds(W, cols), by = bounds(H, rows);
  const outputs = [];
  let n = 1;
  for (let r = 0; r < rows; r += 1) {
    for (let c = 0; c < cols; c += 1) {
      outputs.push(makeOutput(n, bx[c], by[r], bx[c + 1] - bx[c], by[r + 1] - by[r]));
      n += 1;
    }
  }
  state.config.outputs = outputs;
  state.selected = -1;
  renderAll();
  scheduleSave();
  return true;
}

/* ------------------------------------------------------------------ server */

async function probe(quiet) {
  const url = $("inUrl").value.trim();
  state.config.input.url = url;
  if (!url) {
    if (!quiet) toast("آدرس جریان ورودی را وارد کنید.", "warn");
    return false;
  }
  const info = $("probeInfo");
  info.textContent = "در حال اتصال به دوربین…";
  info.className = "hint";
  $("btnProbe").disabled = true;
  try {
    const data = await api("/api/probe", { input: state.config.input });
    const s = data.stream;
    state.config.source = { width: s.width, height: s.height, fps: s.fps || 25 };
    info.textContent = `متصل شد — ${s.width}×${s.height}${s.fps ? ` · ${Math.round(s.fps)} fps` : ""}${s.codec ? ` · ${s.codec}` : ""}`;
    info.className = "hint ok";
    syncInputs();
    if (!state.config.outputs.length) {
      applyGrid(1, 2);
    } else {
      clampOutputs();
      renderAll();
    }
    scheduleSave();
    return true;
  } catch (err) {
    info.textContent = err.message;
    info.className = "hint err";
    if (!quiet) toast(err.message, "error");
    return false;
  } finally {
    $("btnProbe").disabled = false;
  }
}

function clampOutputs() {
  const W = state.config.source.width, H = state.config.source.height;
  if (!W || !H) return;
  state.config.outputs.forEach((o) => {
    o.w = clampEven(o.w || W, 32, W);
    o.h = clampEven(o.h || H, 32, H);
    o.x = clampEven(o.x, 0, W - o.w);
    o.y = clampEven(o.y, 0, H - o.h);
    o.width = clampEven(o.width || o.w, 32, 4096);
    o.height = clampEven(o.height || o.h, 32, 4096);
  });
}

function loadImage(src) {
  const img = new Image();
  img.onload = () => { state.image = img; drawCanvas(); };
  img.onerror = () => toast("تصویر دریافت نشد.", "warn");
  img.src = src;
}

async function takeSnapshot() {
  if (!state.config.input.url) { toast("آدرس جریان ورودی را وارد کنید.", "warn"); return; }
  $("btnSnap").disabled = true;
  $("probeInfo").textContent = "در حال گرفتن تصویر از دوربین…";
  $("probeInfo").className = "hint";
  try {
    await probe(true);
    const data = await api("/api/snapshot", { input: state.config.input });
    loadImage(data.url);
    toast("تصویر از دوربین گرفته شد.", "ok");
  } catch (err) {
    toast(err.message, "error");
    $("probeInfo").textContent = err.message;
    $("probeInfo").className = "hint err";
  } finally {
    $("btnSnap").disabled = false;
  }
}

function reportStreamError(err) {
  toast(err.message, "error");
  if (Array.isArray(err.log) && err.log.length) {
    appendLogs(err.log.map((text, i) => ({
      seq: Date.now() + i, t: Date.now() / 1000, src: "error", text,
    })));
  }
}

async function startStream() {
  if (!state.config.input.url.trim()) { toast("آدرس جریان ورودی (RTSP) را وارد کنید.", "warn"); return; }
  if (!state.config.source.width) {
    const ok = await probe(true);
    if (!ok) { toast("ابتدا اتصال به دوربین و دریافت رزولوشن را انجام دهید.", "warn"); return; }
  }
  if (!state.config.outputs.length) { toast("حداقل یک خروجی تعریف کنید.", "warn"); return; }
  setBusy(true);
  try {
    const data = await api("/api/start", { config: state.config });
    state.runtime = data.runtime || state.runtime;
    adoptApplied(state.runtime.applied);
    renderAll();
    applyStatus();
    toast("پخش آغاز شد؛ لینک‌های خروجی آماده‌اند.", "ok");
  } catch (err) {
    reportStreamError(err);
  } finally {
    setBusy(false);
  }
}

async function restartStream() {
  if (!state.runtime.running) return;
  setBusy(true);
  try {
    await api("/api/stop", {});
    state.runtime = { running: false, outputs: {} };
    applyStatus();
    const data = await api("/api/start", { config: state.config });
    state.runtime = data.runtime || state.runtime;
    adoptApplied(state.runtime.applied);
    renderAll();
    applyStatus();
    toast("تنظیمات جدید اعمال شد.", "ok");
  } catch (err) {
    reportStreamError(err);
    pollStatus();
  } finally {
    setBusy(false);
  }
}

async function stopStream() {
  setBusy(true);
  try {
    const data = await api("/api/stop", {});
    state.runtime = data.runtime || state.runtime;
    applyStatus();
    toast("پخش متوقف شد.", "ok");
  } catch (err) {
    toast(err.message, "error");
  } finally {
    setBusy(false);
  }
}

function setBusy(busy) {
  state.busy = busy;
  $("btnStart").disabled = busy || !!state.runtime.running;
  $("btnRestart").disabled = busy || !state.runtime.running;
  $("btnStop").disabled = busy || !state.runtime.running;
}

function applyStatus() {
  const rt = state.runtime || {};
  const running = !!rt.running;
  const dot = $("statusDot");
  dot.className = "dot " + (running ? (rt.ffmpegAlive ? "live" : "warn") : "idle");
  $("statusText").textContent = running ? "در حال پخش" : "متوقف";
  $("statusMeta").textContent = running
    ? `${Object.keys(rt.outputs || {}).length} خروجی · ${fmtUptime(rt.uptime)}${rt.restarts ? ` · ${rt.restarts} اتصال مجدد` : ""}`
    : "";
  $("runHint").classList.toggle("hidden", !running);
  updateBitrateTotal();
  setBusy(state.busy);

  state.config.outputs.forEach((out, i) => {
    const card = document.querySelector(`.outcard[data-i="${i}"]`);
    if (!card) return;
    const badge = card.querySelector('[data-role="state"]');
    if (!badge) return;
    const info = (rt.outputs || {})[out.name];
    if (out.enabled === false) {
      badge.className = "badge";
      badge.textContent = "غیرفعال";
    } else if (!running || !info) {
      badge.className = "badge";
      badge.textContent = "آماده شروع";
    } else if (info.ready) {
      badge.className = "badge live";
      badge.textContent = info.readers ? `پخش می‌شود · ${info.readers} بیننده` : "پخش می‌شود";
    } else {
      badge.className = "badge wait";
      const age = intOr(info.lastProgressAge, 0);
      badge.textContent = age > 2 ? `در انتظار جریان · ${age} ثانیه` : "در انتظار جریان";
    }
  });
}

async function pollStatus() {
  try {
    const data = await api("/api/status");
    state.runtime = data.runtime || state.runtime;
    applyStatus();
    updateUrls();
  } catch (_) { /* server restarting; ignore */ }
}

function appendLogs(lines) {
  const pre = $("log");
  if (!lines || !lines.length) return;
  const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 40;
  let text = "";
  lines.forEach((line) => {
    if (typeof line === "string") { text += line + "\n"; return; }
    const time = line.t ? new Date(line.t * 1000).toLocaleTimeString("fa-IR", { hour12: false }) : "";
    text += `${time} [${line.src || "app"}] ${line.text}\n`;
  });
  pre.textContent += text;
  if (pre.textContent.length > 240000) pre.textContent = pre.textContent.slice(-180000);
  $("logStat").textContent = `${state.logSeq}`;
  if (atBottom) pre.scrollTop = pre.scrollHeight;
}

async function pollLog() {
  try {
    const data = await api(`/api/log?since=${state.logSeq}`);
    if (data.lines && data.lines.length) appendLogs(data.lines);
    state.logSeq = data.seq || state.logSeq;
    $("logStat").textContent = `${state.logSeq} خط`;
  } catch (_) { /* ignore */ }
}

function scheduleSave() {
  clearTimeout(state.saveTimer);
  state.saveTimer = setTimeout(() => {
    api("/api/config", { config: state.config }).catch(() => {});
  }, 700);
}

async function copyText(text, button) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (_) {
    const area = document.createElement("textarea");
    area.value = text;
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    try { document.execCommand("copy"); } catch (e) { /* ignore */ }
    area.remove();
  }
  if (button) {
    const old = button.textContent;
    button.textContent = "کپی شد ✓";
    setTimeout(() => { button.textContent = old; }, 1200);
  }
}

/* -------------------------------------------------------------------- wire */

function bindEvents() {
  const input = (id, apply) => $(id).addEventListener("input", (ev) => { apply(ev.target.value); scheduleSave(); });
  const change = (id, apply) => $(id).addEventListener("change", (ev) => { apply(ev.target); scheduleSave(); });

  input("inUrl", (v) => { state.config.input.url = v.trim(); });
  input("inUser", (v) => { state.config.input.username = v; });
  input("inPass", (v) => { state.config.input.password = v; });
  change("inTransport", (el) => { state.config.input.transport = el.value; });
  change("srcW", (el) => { state.config.source.width = even(el.value); clampOutputs(); renderAll(); });
  change("srcH", (el) => { state.config.source.height = even(el.value); clampOutputs(); renderAll(); });
  change("srvPort", (el) => {
    state.config.server.port = Math.min(65535, Math.max(1, intOr(el.value, 8554)));
    el.value = state.config.server.port;
    updateUrls();
  });
  change("encoder", (el) => { state.config.encoder = el.value; });
  change("encoderPreset", (el) => { state.config.encoderPreset = el.value; });
  change("scaleQuality", (el) => { state.config.scaleQuality = el.value; });
  change("audio", (el) => { state.config.audio = el.checked; });
  change("autoRestart", (el) => { state.config.autoRestart = el.checked; });

  $("inUrl").addEventListener("keydown", (ev) => { if (ev.key === "Enter") probe(); });

  $("btnProbe").addEventListener("click", () => probe());
  $("btnSnap").addEventListener("click", takeSnapshot);
  $("btnStart").addEventListener("click", startStream);
  $("btnRestart").addEventListener("click", restartStream);
  $("btnStop").addEventListener("click", stopStream);

  $("btnGrid").addEventListener("click", () => applyGrid($("rows").value, $("cols").value));
  $("btnSplitV").addEventListener("click", () => { $("rows").value = 1; $("cols").value = 2; applyGrid(1, 2); });
  $("btnSplitH").addEventListener("click", () => { $("rows").value = 2; $("cols").value = 1; applyGrid(2, 1); });
  $("btnQuad").addEventListener("click", () => { $("rows").value = 2; $("cols").value = 2; applyGrid(2, 2); });
  $("btnAdd").addEventListener("click", () => {
    const W = state.config.source.width || 1280, H = state.config.source.height || 720;
    const base = { ...makeOutput(1, 0, 0, W, H) };
    base.name = nextName();
    state.config.outputs.push(base);
    state.selected = state.config.outputs.length - 1;
    renderAll();
    scheduleSave();
  });
  $("btnClear").addEventListener("click", () => {
    if (!state.config.outputs.length) return;
    if (!window.confirm("همه خروجی‌ها حذف شوند؟")) return;
    state.config.outputs = [];
    state.selected = -1;
    renderAll();
    scheduleSave();
  });
  $("btnClearLog").addEventListener("click", () => { $("log").textContent = ""; });

  const canvas = $("canvas");
  canvas.addEventListener("pointerdown", onPointerDown);
  canvas.addEventListener("pointermove", onPointerMove);
  canvas.addEventListener("pointerup", onPointerUp);
  canvas.addEventListener("pointercancel", onPointerUp);

  const box = $("outputs");
  box.addEventListener("input", (ev) => {
    const card = ev.target.closest(".outcard");
    if (!card) return;
    const i = +card.dataset.i;
    const out = state.config.outputs[i];
    if (!out) return;
    const key = ev.target.dataset.k;
    if (!key) return;
    if (key === "name") {
      out.name = ev.target.value.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 32);
      if (ev.target.value !== out.name) ev.target.value = out.name;
      card.dataset.name = out.name;
      const urlEl = card.querySelector(".url");
      if (urlEl) urlEl.textContent = urlFor(out.name);
    } else if (key === "enabled") {
      out.enabled = ev.target.checked;
      card.classList.toggle("off", out.enabled === false);
    } else {
      out[key] = Math.max(0, intOr(ev.target.value, 0));
    }
    state.selected = i;
    drawCanvas();
    updateBitrateTotal();
    applyStatus();
    scheduleSave();
  });

  box.addEventListener("change", (ev) => {
    const card = ev.target.closest(".outcard");
    if (!card) return;
    const i = +card.dataset.i;
    const out = state.config.outputs[i];
    if (!out) return;
    const key = ev.target.dataset.k;
    if (key && key !== "name" && key !== "enabled") {
      if (key === "w" || key === "h") {
        out[key] = Math.max(32, intOr(ev.target.value, 32));
        clampOutputs();
      } else if (key === "x" || key === "y") {
        clampOutputs();
      } else if (key === "width" || key === "height") {
        out[key] = Math.min(4096, Math.max(32, intOr(ev.target.value, 32)));
      }
      const fresh = state.config.outputs[i];
      card.querySelectorAll("[data-k]").forEach((inp) => {
        const k = inp.dataset.k;
        if (k && k !== "name" && k !== "enabled" && document.activeElement !== inp) inp.value = fresh[k];
      });
      drawCanvas();
      scheduleSave();
    }
  });

  box.addEventListener("click", (ev) => {
    const card = ev.target.closest(".outcard");
    if (!card) return;
    const i = +card.dataset.i;
    const out = state.config.outputs[i];
    if (!out) return;
    const action = ev.target.dataset.act;
    if (action === "del") {
      state.config.outputs.splice(i, 1);
      state.selected = -1;
      renderAll();
      scheduleSave();
    } else if (action === "copy") {
      copyText(urlFor(out.name), ev.target);
    } else if (action === "fit") {
      const size = autoSize(out.w, out.h);
      out.width = size.width;
      out.height = size.height;
      refreshCard(i);
      drawCanvas();
      scheduleSave();
    }
  });
}

/* -------------------------------------------------------------------- init */

async function init() {
  state.config = normalizeConfig(null);
  bindEvents();
  drawCanvas();

  try {
    const data = await api("/api/state");
    state.config = normalizeConfig(data.config);
    state.runtime = data.runtime || { running: false, outputs: {} };
    state.logSeq = 0;
    if (data.binaries && data.binaries.ok === false) {
      const banner = $("banner");
      banner.classList.remove("hidden");
      banner.textContent = "برنامه‌های ffmpeg / mediamtx در پوشه bin پیدا نشدند: "
        + (data.binaries.missing || []).join(", ")
        + " — پوشه bin را کنار برنامه قرار دهید تا پخش فعال شود.";
    }
    renderAll();
    applyStatus();
    const img = new Image();
    img.onload = () => { state.image = img; drawCanvas(); };
    img.src = `/api/snapshot.jpg?t=${Date.now()}`;
  } catch (err) {
    toast("اتصال به سرور محلی برنامه برقرار نشد: " + err.message, "error");
  }

  pollStatus();
  pollLog();
  setInterval(pollStatus, 1500);
  setInterval(pollLog, 1500);
}

document.addEventListener("DOMContentLoaded", init);
