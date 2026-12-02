/* CarCare+ Live OBD dashboard — browser side.
 * Talks to server.py over a websocket. For BLE scanners, this page also holds the
 * Bluetooth link and relays each ELM327 command/reply between the scanner and the server. */
"use strict";

const $ = (s) => document.querySelector(s);
const WINDOW_S = 120;                        // sparkline history (seconds)
let META = {};                               // key -> reading definition
let ws, state = "disconnected", supported = [];
const series = {};                           // key -> [[t, v], ...]
const cards = {};                            // key -> {el, value, badge, canvas}
let lastDtcs = null, dirty = new Set(), geoWatch = null;

// ------------------------------------------------------------------ websocket
function connectWs() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (e) => handle(JSON.parse(e.data));
  ws.onclose = () => {
    setPill("disconnected", "Server not running");
    setTimeout(connectWs, 1500);
  };
}
const send = (m) => ws && ws.readyState === 1 && ws.send(JSON.stringify(m));

function handle(m) {
  switch (m.type) {
    case "status": return onStatus(m);
    case "readings": return onReadings(m);
    case "dtcs": return renderDtcs(m);
    case "mil": return renderMilBadge(m.mil_on, m.count);
    case "log": return addLog(m.text, m.level);
    case "engine": $("#engineBanner").hidden = m.answering; return;
    case "relay_cmd": return Ble.relay(m);
  }
}

function onStatus(m) {
  state = m.state;
  const labels = { connected: "Connected", connecting: "Connecting…", disconnected: "Not connected" };
  let text = labels[state];
  if (state === "connected" && m.info) text += ` · ${m.info.source || ""}`;
  setPill(state, text);
  const live = state === "connected";
  $("#connectPanel").hidden = live;
  $("#live").hidden = !live;
  $("#btnDisconnect").hidden = state === "disconnected";
  document.querySelectorAll(".option .btn").forEach((b) => (b.disabled = state === "connecting" || (b.id === "btnBle" && !navigator.bluetooth)));
  const err = $("#connectError");
  err.hidden = !(state === "disconnected" && m.detail && !/by you|Switching/.test(m.detail));
  err.textContent = m.detail || "";
  if (live && m.info) buildCards(m.info.supported);
  if (state === "disconnected") { Ble.drop(); loadTrips(); }
}

function setPill(s, text) { $("#pill").dataset.state = s; $("#pillText").textContent = text; }

function addLog(text, level = "info") {
  const li = document.createElement("li");
  li.className = level;
  li.textContent = `${new Date().toLocaleTimeString()}  ${text}`;
  $("#log").prepend(li);
}

// ------------------------------------------------------------------ cards
const HERO = ["speed", "rpm"];
function buildCards(keys) {
  supported = keys;
  $("#grid").innerHTML = "";
  for (const k of Object.keys(cards)) delete cards[k];
  document.querySelectorAll(".hero-card").forEach((el) => (el.innerHTML = "", el.hidden = !keys.includes(el.dataset.key)));
  for (const key of keys) {
    const r = META[key];
    if (!r) continue;
    const el = HERO.includes(key) ? document.querySelector(`.hero-card[data-key=${key}]`) : document.createElement("div");
    if (!HERO.includes(key)) { el.className = "card"; $("#grid").append(el); }
    el.innerHTML = `
      <div class="card-head"><span class="card-name">${r.name}</span><span class="badge" hidden></span></div>
      <div class="value na">—<small>${r.unit}</small></div>
      <canvas class="spark" aria-label="${r.name}, last 2 minutes"></canvas>
      <p class="normal">${r.normal}</p>`;
    const c = { el, value: el.querySelector(".value"), badge: el.querySelector(".badge"), canvas: el.querySelector("canvas") };
    cards[key] = c;
    series[key] = series[key] || [];
    attachHover(key, c.canvas);
  }
}

function fmt(key, v) {
  const r = META[key];
  if (v == null) return "—";
  if (key === "rpm") return Math.round(v / 10) * 10 + "";
  if (key === "run_time") { const m = Math.floor(v / 60); return `${m}:${String(Math.round(v % 60)).padStart(2, "0")}`; }
  return Number(v).toFixed(r.digits);
}

const STATUS_LABEL = { warning: "▲ Watch", critical: "⬣ Alert", good: "✓ Normal" };
function onReadings(m) {
  const t = m.t;
  for (const [key, v] of Object.entries(m.values)) {
    const c = cards[key];
    if (!c) continue;
    const r = META[key];
    c.value.innerHTML = `${fmt(key, v)}<small>${key === "run_time" ? "min:s" : r.unit}</small>`;
    c.value.classList.toggle("na", v == null);
    if (v != null) {
      const s = series[key];
      if (!s.length || s[s.length - 1][0] !== t) s.push([t, v]);
      while (s.length && s[0][0] < t - WINDOW_S) s.shift();
      dirty.add(key);
    }
    if (key in m.status) {
      const st = m.status[key] || "good";
      c.badge.hidden = false;
      c.badge.className = `badge ${st}`;
      c.badge.textContent = STATUS_LABEL[st];
      c.el.dataset.status = st;
    }
  }
  renderTrip(m.trip);
  if (!rafPending) { rafPending = true; requestAnimationFrame(drawDirty); }
}

// ------------------------------------------------------------------ sparklines
let rafPending = false;
function drawDirty() {
  rafPending = false;
  for (const key of dirty) draw(key);
  dirty.clear();
}

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

function domain(key) {
  const r = META[key], s = series[key];
  let lo = Math.min(...s.map((p) => p[1])), hi = Math.max(...s.map((p) => p[1]));
  const minSpan = (r.hi - r.lo) * 0.08;
  if (hi - lo < minSpan) { const mid = (hi + lo) / 2; lo = mid - minSpan / 2; hi = mid + minSpan / 2; }
  if (key === "speed" || key === "rpm" || r.lo === 0) lo = Math.max(0, lo);
  return [lo, hi];
}

function draw(key, hoverIdx = null) {
  const c = cards[key], s = series[key];
  if (!c || !s || !s.length) return;
  const cv = c.canvas, dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth, h = cv.clientHeight;
  if (cv.width !== w * dpr || cv.height !== h * dpr) { cv.width = w * dpr; cv.height = h * dpr; }
  const g = cv.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  const [lo, hi] = domain(key);
  const tEnd = s[s.length - 1][0], tStart = tEnd - WINDOW_S;
  const pad = 4;
  const x = (t) => ((t - tStart) / WINDOW_S) * w;
  const y = (v) => h - pad - ((v - lo) / (hi - lo)) * (h - pad * 2);
  // recessive baseline grid: top & bottom of the current range
  g.strokeStyle = css("--line"); g.lineWidth = 1;
  g.beginPath(); g.moveTo(0, pad + .5); g.lineTo(w, pad + .5); g.moveTo(0, h - pad - .5); g.lineTo(w, h - pad - .5); g.stroke();
  // the series: 2px line
  g.strokeStyle = css("--series"); g.lineWidth = 2; g.lineJoin = "round"; g.lineCap = "round";
  g.beginPath();
  s.forEach(([t, v], i) => (i ? g.lineTo(x(t), y(v)) : g.moveTo(x(t), y(v))));
  g.stroke();
  // end marker
  const [lt, lv] = s[s.length - 1];
  dot(g, x(lt), y(lv), 3.5);
  if (hoverIdx != null && s[hoverIdx]) {
    const [ht, hv] = s[hoverIdx];
    g.strokeStyle = css("--ink-3"); g.lineWidth = 1;
    g.beginPath(); g.moveTo(Math.round(x(ht)) + .5, 0); g.lineTo(Math.round(x(ht)) + .5, h); g.stroke();
    dot(g, x(ht), y(hv), 4.5);
  }
}

function dot(g, px, py, r) {
  g.fillStyle = css("--surface"); g.beginPath(); g.arc(px, py, r + 2, 0, 7); g.fill();   // 2px surface ring
  g.fillStyle = css("--series"); g.beginPath(); g.arc(px, py, r, 0, 7); g.fill();
}

function attachHover(key, cv) {
  const tip = $("#tooltip");
  cv.addEventListener("mousemove", (e) => {
    const s = series[key];
    if (!s || !s.length) return;
    const rect = cv.getBoundingClientRect();
    const tEnd = s[s.length - 1][0];
    const t = tEnd - WINDOW_S + ((e.clientX - rect.left) / rect.width) * WINDOW_S;
    let best = 0;
    s.forEach((p, i) => { if (Math.abs(p[0] - t) < Math.abs(s[best][0] - t)) best = i; });
    draw(key, best);
    const [pt, pv] = s[best];
    const ago = Math.round(tEnd - pt);
    tip.textContent = `${fmt(key, pv)} ${META[key].unit} · ${ago ? ago + " s ago" : "now"}`;
    tip.hidden = false;
    tip.style.left = Math.min(e.clientX + 12, innerWidth - tip.offsetWidth - 8) + "px";
    tip.style.top = e.clientY - 34 + "px";
  });
  cv.addEventListener("mouseleave", () => { tip.hidden = true; draw(key); });
}

// ------------------------------------------------------------------ trip bar
const dur = (s) => (s == null ? "—" : s < 60 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`);
function renderTrip(t) {
  if (!t) return;
  $("#tripTime").textContent = dur(t.duration_s);
  $("#tripDist").textContent = `${t.distance_km.toFixed(2)} km`;
  $("#tripIdle").textContent = dur(t.idle_s);
  $("#tripMax").textContent = `${Math.round(t.max_speed || 0)} km/h`;
  $("#tripAvg").textContent = `${Math.round(t.avg_moving_speed || 0)} km/h`;
  $("#tripHarsh").textContent = `${t.harsh_accels} / ${t.harsh_brakes}`;
}

async function loadTrips() {
  try {
    const trips = await (await fetch("/api/trips")).json();
    $("#tripsTable tbody").innerHTML = trips.map((t) => `<tr>
      <td class="num">${t.id}</td><td>${new Date(t.started_at * 1000).toLocaleString()}</td>
      <td class="num">${dur(t.duration_s)}</td><td class="num">${(t.distance_km || 0).toFixed(2)} km</td>
      <td class="num">${dur(t.idle_s)}</td><td class="num">${Math.round(t.max_speed || 0)} km/h</td>
      <td class="num">${t.max_coolant == null ? "—" : Math.round(t.max_coolant) + " °C"}</td>
      <td>${t.source || ""}</td></tr>`).join("") || `<tr><td colspan="8" class="muted">No trips yet.</td></tr>`;
  } catch { /* server restarting */ }
}

// ------------------------------------------------------------------ fault codes
function renderMilBadge(on, count) {
  const b = $("#milBadge");
  if (on == null) { b.className = "badge"; b.textContent = "Unknown"; return; }
  b.className = `badge ${on ? "critical" : "good"}`;
  b.textContent = on ? `⬣ Light ON · ${count} code${count === 1 ? "" : "s"}` : "✓ Light off";
}

const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
function renderDtcs(m) {
  lastDtcs = m;
  renderMilBadge(m.mil_on, m.count);
  const names = { stored: "Stored", pending: "Pending", permanent: "Permanent" };
  $("#dtcLists").innerHTML = Object.keys(names).map((k) => {
    const list = m[k];
    const body = list == null ? `<p class="none">This scanner can't read ${k} codes.</p>`
      : !list.length ? `<p class="none">✓ None</p>`
      : list.map((d) => `<div class="dtc"><code>${esc(d.code)}</code><b>${esc(d.title)}</b><p>${esc(d.advice)}</p></div>`).join("");
    return `<div class="dtc-group"><h4>${names[k]} <span>— ${esc(m.kinds[k].split("—")[1] || "")}</span></h4>${body}</div>`;
  }).join("");
  const clearable = [...(m.stored || []), ...(m.pending || [])];
  $("#btnClearDtc").disabled = !clearable.length;
}

$("#btnReadDtc").onclick = () => { $("#dtcLists").innerHTML = `<p class="muted">Reading fault codes…</p>`; send({ type: "read_dtcs" }); };
$("#btnClearDtc").onclick = () => {
  const codes = [...(lastDtcs?.stored || []), ...(lastDtcs?.pending || [])];
  $("#clearList").innerHTML = codes.map((d) => `<li>${esc(d.code)} — ${esc(d.title)}</li>`).join("");
  $("#clearDialog").showModal();
};
$("#clearDialog").addEventListener("close", () => {
  if ($("#clearDialog").returnValue === "clear") send({ type: "clear_dtcs", confirm: "CLEAR" });
});

// ------------------------------------------------------------------ BLE relay
const Ble = {
  // Service UUIDs used by common BLE OBD scanners (Vgate, Veepeak, generic "OBDII" BLE…)
  SERVICES: [0xfff0, 0xffe0, 0x18f0, 0xae00, "e7810a71-73ae-499d-8c15-faa9aef0c3f2"],
  device: null, rx: null, tx: null, buf: "", waiter: null, queue: Promise.resolve(),

  async connect() {
    if (!navigator.bluetooth) throw new Error("Web Bluetooth isn't available. Use Google Chrome.");
    this.device = await navigator.bluetooth.requestDevice({ acceptAllDevices: true, optionalServices: this.SERVICES });
    addLog(`Connecting to ${this.device.name || "scanner"} over Bluetooth…`);
    this.device.addEventListener("gattserverdisconnected", () => { addLog("Bluetooth link lost", "warning"); send({ type: "ble_lost" }); });
    const server = await this.device.gatt.connect();
    let services = [];
    try { services = await server.getPrimaryServices(); } catch { /* none of the known services */ }
    for (const svc of services) {
      let rx = null, tx = null;
      for (const ch of await svc.getCharacteristics()) {
        if (!rx && (ch.properties.notify || ch.properties.indicate)) rx = ch;
        if (!tx && (ch.properties.write || ch.properties.writeWithoutResponse)) tx = ch;
      }
      if (rx && tx) { this.rx = rx; this.tx = tx; break; }
    }
    if (!this.rx) {
      this.drop();
      throw new Error("Connected, but this device doesn't look like a BLE OBD scanner. If it's a classic-Bluetooth scanner, pair it in System Settings and use “Connect scanner” instead.");
    }
    await this.rx.startNotifications();
    this.rx.addEventListener("characteristicvaluechanged", (e) => {
      this.buf += new TextDecoder().decode(e.target.value);
      if (this.buf.includes(">") && this.waiter) {
        const text = this.buf.split(">")[0];
        this.buf = "";
        this.waiter(text);
      }
    });
    addLog(`Bluetooth link up (service ${this.rx.service.uuid.slice(4, 8)}). Handing over to the server…`);
  },

  async write(cmd) {
    const bytes = new TextEncoder().encode(cmd + "\r");
    for (let i = 0; i < bytes.length; i += 20) {
      const chunk = bytes.slice(i, i + 20);
      if (this.tx.properties.writeWithoutResponse) await this.tx.writeValueWithoutResponse(chunk);
      else await this.tx.writeValueWithResponse(chunk);
    }
  },

  relay(m) {           // server -> scanner -> server, one command at a time
    this.queue = this.queue.then(async () => {
      if (!this.tx) return send({ type: "relay_resp", id: m.id, error: "Bluetooth not connected" });
      try {
        this.buf = "";
        const reply = new Promise((res, rej) => {
          this.waiter = res;
          setTimeout(() => rej(new Error(`timeout on ${m.cmd}`)), (m.timeout || 5) * 1000);
        });
        await this.write(m.cmd);
        send({ type: "relay_resp", id: m.id, text: await reply });
      } catch (e) {
        send({ type: "relay_resp", id: m.id, error: String(e.message || e) });
      } finally { this.waiter = null; }
    });
  },

  drop() {
    if (this.device?.gatt?.connected) this.device.gatt.disconnect();
    this.rx = this.tx = null;
  },
};

// ------------------------------------------------------------------ connect buttons
async function loadPorts() {
  const sel = $("#portSelect");
  try {
    const ports = await (await fetch("/api/ports")).json();
    sel.innerHTML = ports.length
      ? ports.map((p) => `<option value="${esc(p.device)}">${p.likely ? "★ " : ""}${esc(p.device)}</option>`).join("")
      : `<option value="">No ports — pair the scanner first</option>`;
  } catch { sel.innerHTML = `<option value="">Server not reachable</option>`; }
}

$("#btnRefreshPorts").onclick = loadPorts;
$("#btnSerial").onclick = () => send({ type: "connect", mode: "serial", port: $("#portSelect").value || null });
$("#btnSim").onclick = () => send({ type: "connect", mode: "sim" });
$("#btnDisconnect").onclick = () => send({ type: "disconnect" });
$("#btnBle").onclick = async () => {
  try {
    await Ble.connect();
    send({ type: "connect", mode: "ble" });
  } catch (e) {
    if (e.name === "NotFoundError") return addLog("No device chosen.");
    addLog(e.message || String(e), "error");
    const err = $("#connectError"); err.hidden = false; err.textContent = e.message || String(e);
  }
};
if (!navigator.bluetooth) { $("#bleUnsupported").hidden = false; $("#btnBle").disabled = true; }

$("#geoToggle").onchange = (e) => {
  if (e.target.checked && navigator.geolocation) {
    geoWatch = navigator.geolocation.watchPosition(
      (p) => send({ type: "geo", lat: p.coords.latitude, lon: p.coords.longitude }),
      (err) => { addLog(`Location: ${err.message}`, "warning"); e.target.checked = false; },
      { enableHighAccuracy: true, maximumAge: 5000 });
  } else if (geoWatch != null) { navigator.geolocation.clearWatch(geoWatch); geoWatch = null; }
};

addEventListener("resize", () => Object.keys(cards).forEach((k) => draw(k)));

(async function init() {
  META = Object.fromEntries((await (await fetch("/api/meta")).json()).map((r) => [r.key, r]));
  loadPorts();
  loadTrips();
  connectWs();
})();
