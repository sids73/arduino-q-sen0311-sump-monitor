// Polls the Python app for the sump state and redraws the dashboard.
const POLL_MS = 2000;
const SVG_NS = "http://www.w3.org/2000/svg";
const $ = (id) => document.getElementById(id);

let latest = null;

function fmtDuration(seconds) {
  if (seconds == null) return "–";
  const s = Math.round(seconds);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
  if (h) return `${h} h ${m} min`;
  if (m) return `${m} min ${r} s`;
  return `${r} s`;
}

function fmtTime(unix) {
  return new Date(unix * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function fmtDateTime(unix) {
  return new Date(unix * 1000).toLocaleString([], {
    month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
}

async function poll() {
  try {
    const res = await fetch("/api/state", { cache: "no-store" });
    if (!res.ok) throw new Error(res.status);
    latest = await res.json();
    $("link").textContent = "Live";
    $("link").className = "link live";
    render(latest);
  } catch (err) {
    $("link").textContent = "Board not reachable – retrying";
    $("link").className = "link down";
  }
  setTimeout(poll, POLL_MS);
}

function render(s) {
  // Tiles
  if (s.distance_mm == null) {
    $("level").textContent = "No data";
    $("level-sub").textContent = "check the sensor wiring";
  } else {
    $("level").textContent = `${s.distance_mm} mm`;
    $("level-sub").textContent = `raw ${s.raw_mm} mm · median of ${s.smoothing_window}`;
  }

  // Pump failure alarm
  $("alarm").hidden = !s.alarm;
  document.title = s.alarm ? "⚠ PUMP ALARM – Sump Pit Monitor" : "Sump Pit Monitor";
  if (s.alarm) {
    const now = s.distance_mm != null ? `Water is at ${s.distance_mm} mm` : "Sensor has no data";
    $("alarm-text").textContent =
      `${now} (peak ${s.alarm_peak_mm} mm) – above the ${s.alarm_mm} mm alarm line since ` +
      `${fmtTime(s.alarm_since)}. The pump normally starts around ${s.usual_high_mm} mm. ` +
      "Check the pump, its float switch and its power.";
  }

  const pump = $("pump");
  if (s.alarm) {
    pump.textContent = "Check pump";
    pump.className = "tile-value status alarm-state";
  } else if (s.distance_mm == null) {
    pump.textContent = "Unknown";
    pump.className = "tile-value status nodata";
  } else {
    pump.textContent = s.pumping ? "Running" : "Idle";
    pump.className = `tile-value status ${s.pumping ? "running" : "idle"}`;
  }
  const last = s.cycles[s.cycles.length - 1];
  $("pump-sub").textContent = last ? `last run ${fmtTime(last.started_at)}` : "no run seen yet";

  $("count").textContent = s.cycle_count;
  $("count-sub").textContent = `since ${fmtDateTime(s.started_at)}`;

  $("last-pump").textContent = last ? fmtDuration(last.pump_s) : "–";
  $("last-pump-sub").textContent = last ? `${last.high_mm} → ${last.low_mm} mm (${last.drop_mm} mm drop)` : " ";
  $("last-refill").textContent = last ? fmtDuration(last.refill_s) : "–";

  $("step").textContent = fmtDuration(s.history_step_s);
  renderTable(s.cycles);
  if (!$("view-dashboard").hidden) renderChart(s);
}

function renderTable(cycles) {
  const body = $("cycles");
  if (!cycles.length) {
    body.innerHTML = '<tr><td colspan="7" class="empty">No pump cycles yet.</td></tr>';
    return;
  }
  body.innerHTML = cycles
    .slice()
    .reverse()
    .map((c) => `<tr>
      <td>${c.number}</td>
      <td>${fmtDateTime(c.started_at)}</td>
      <td class="num">${c.high_mm} mm</td>
      <td class="num">${c.low_mm} mm</td>
      <td class="num">${c.drop_mm} mm</td>
      <td class="num">${fmtDuration(c.pump_s)}</td>
      <td class="num">${fmtDuration(c.refill_s)}</td>
    </tr>`)
    .join("");
}

function el(name, attrs, parent) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  parent.appendChild(node);
  return node;
}

// Chart geometry, kept for the hover layer
let geo = null;

function renderChart(s) {
  const svg = $("chart");
  const W = svg.clientWidth || 800, H = svg.clientHeight || 280;
  const M = { top: 12, right: 16, bottom: 26, left: 52 };
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.replaceChildren();

  const pts = s.history;
  if (pts.length < 2) {
    el("text", { x: W / 2, y: H / 2, "text-anchor": "middle", class: "empty" }, svg).textContent =
      "Collecting readings…";
    geo = null;
    return;
  }

  const t1 = s.now, t0 = t1 - s.history_span_s;
  // Always keep the alarm line and both zones in view
  let lo = Math.min(s.alarm_mm, ...pts.map((p) => p[1]));
  let hi = Math.max(s.settle_zone_mm[1], ...pts.map((p) => p[1]));
  const pad = Math.max(10, (hi - lo) * 0.1);
  lo = Math.max(0, Math.floor((lo - pad) / 10) * 10);
  hi = Math.ceil((hi + pad) / 10) * 10;

  const x = (t) => M.left + ((t - t0) / (t1 - t0)) * (W - M.left - M.right);
  // Reversed: smaller distance (fuller pit) is drawn higher
  const y = (mm) => M.top + ((mm - lo) / (hi - lo)) * (H - M.top - M.bottom);

  // Expected water levels: where the pump switches on, and where it leaves the water
  for (const [[a, b], cls, label] of [
    [s.trigger_zone_mm, "zone-trigger", "pump switches on"],
    [s.settle_zone_mm, "zone-settle", "pump-down ends"],
  ]) {
    el("rect", { x: M.left, y: y(a), width: W - M.left - M.right, height: y(b) - y(a), class: `zone ${cls}` }, svg);
    el("text", { x: M.left + 6, y: (y(a) + y(b)) / 2 + 4, class: `zone-label ${cls}` }, svg).textContent =
      `${label} (${a}–${b} mm)`;
  }

  // Pump-run bands: from pump start through the 30 s settling check, labelled with the cycle number
  for (const c of s.cycles) {
    const end = c.confirmed_at ?? c.started_at + c.pump_s + 30;
    const a = Math.max(c.started_at, t0);
    if (end < t0) continue;
    const w = Math.max(6, x(end) - x(a));
    el("rect", { x: x(a), y: M.top, width: w, height: H - M.top - M.bottom, class: "band" }, svg);
    el("text", { x: x(a) + w / 2, y: M.top + 12, "text-anchor": "middle", class: "band-label" }, svg).textContent =
      `#${c.number}`;
  }

  // Y gridlines
  const step = niceStep((hi - lo) / 5);
  for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
    el("line", { x1: M.left, x2: W - M.right, y1: y(v), y2: y(v), class: "grid" }, svg);
    el("text", { x: M.left - 8, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = `${v} mm`;
  }
  // X ticks: about 6 across the span, on round minutes/hours
  el("line", { x1: M.left, x2: W - M.right, y1: H - M.bottom, y2: H - M.bottom, class: "base" }, svg);
  const tick = [60, 300, 600, 900, 1800, 3600, 7200, 10800, 21600].find((t) => (t1 - t0) / t <= 8) ?? 43200;
  for (let t = Math.ceil(t0 / tick) * tick; t <= t1; t += tick) {
    el("text", { x: x(t), y: H - 8, "text-anchor": "middle" }, svg).textContent = fmtTime(t);
  }

  // Line (one point per chart step), broken where readings are missing for more than 2.5 steps
  let d = "";
  pts.forEach((p, i) => {
    const gap = i === 0 || p[0] - pts[i - 1][0] > s.history_step_s * 2.5;
    d += `${gap ? "M" : "L"}${x(p[0]).toFixed(1)},${y(p[1]).toFixed(1)}`;
  });
  el("path", { d, class: "line" }, svg);

  // Alarm line, and the same path redrawn in red, clipped to the area above it
  const ay = y(s.alarm_mm);
  el("line", { x1: M.left, x2: W - M.right, y1: ay, y2: ay, class: "alarm-line" }, svg);
  el("text", { x: W - M.right, y: ay - 5, "text-anchor": "end", class: "alarm-label" }, svg).textContent =
    `⚠ pump failure alarm ${s.alarm_mm} mm`;
  const clip = el("clipPath", { id: "over-alarm" }, el("defs", {}, svg));
  el("rect", { x: 0, y: 0, width: W, height: ay }, clip);
  el("path", { d, class: "line over", "clip-path": "url(#over-alarm)" }, svg);

  geo = { pts, x, y, M, W, H, alarmMm: s.alarm_mm };
}

function niceStep(raw) {
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  for (const m of [1, 2, 5, 10]) if (m * pow >= raw) return m * pow;
  return 10 * pow;
}

// Hover: crosshair + tooltip on the nearest reading
const wrap = $("chart-wrap");
wrap.addEventListener("pointermove", (e) => {
  if (!geo) return;
  const svg = $("chart");
  const rect = svg.getBoundingClientRect();
  const px = ((e.clientX - rect.left) / rect.width) * geo.W;
  let best = geo.pts[0], bestDx = Infinity;
  for (const p of geo.pts) {
    const dx = Math.abs(geo.x(p[0]) - px);
    if (dx < bestDx) { bestDx = dx; best = p; }
  }
  svg.querySelectorAll(".hover").forEach((n) => n.remove());
  const cx = geo.x(best[0]), cy = geo.y(best[1]);
  el("line", { x1: cx, x2: cx, y1: geo.M.top, y2: geo.H - geo.M.bottom, class: "cross hover" }, svg);
  el("circle", { cx, cy, r: 4, class: `dot hover${best[1] <= geo.alarmMm ? " over" : ""}` }, svg);

  const tip = $("tooltip");
  tip.innerHTML = `<div class="t">${new Date(best[0] * 1000).toLocaleTimeString()}</div><strong>${best[1]} mm</strong> to water`;
  tip.hidden = false;
  const left = (cx / geo.W) * rect.width;
  const flip = left > rect.width - 160;
  tip.style.left = `${flip ? left - tip.offsetWidth - 12 : left + 12}px`;
  tip.style.top = `${(cy / geo.H) * rect.height - 20}px`;
});
wrap.addEventListener("pointerleave", () => {
  $("tooltip").hidden = true;
  $("chart").querySelectorAll(".hover").forEach((n) => n.remove());
});
window.addEventListener("resize", () => latest && !$("view-dashboard").hidden && renderChart(latest));

// Tabs: #dashboard and #config
function showView() {
  const cfg = location.hash === "#config";
  $("view-dashboard").hidden = cfg;
  $("view-config").hidden = !cfg;
  for (const [tab, on] of [["tab-dashboard", !cfg], ["tab-config", cfg]]) {
    $(tab).classList.toggle("active", on);
    $(tab).setAttribute("aria-selected", on);
  }
  if (cfg) loadConfig();
  else if (latest) renderChart(latest);
}
window.addEventListener("hashchange", showView);

// Configuration tab
let config = null; // settings as last saved on the board
let dirty = false; // the form has edits not saved yet

function setStatus(text, kind = "") {
  $("config-status").textContent = text;
  $("config-status").className = `config-status ${kind}`;
}

async function loadConfig() {
  if (dirty) return; // don't throw away the user's edits
  try {
    const res = await fetch("/api/config", { cache: "no-store" });
    if (!res.ok) throw new Error(res.status);
    config = (await res.json()).settings;
    renderConfig();
    setStatus("");
  } catch (err) {
    setStatus("Board not reachable – can't load settings", "error");
  }
}

function renderConfig() {
  const groups = new Map();
  for (const s of config) {
    if (!groups.has(s.group)) groups.set(s.group, []);
    groups.get(s.group).push(s);
  }
  $("config-groups").innerHTML = [...groups]
    .map(([group, items]) => `<fieldset class="config-group">
      <legend>${group}</legend>
      ${items.map((s) => `<div class="field" data-name="${s.name}">
        <label for="cfg-${s.name}">${s.label}</label>
        <div class="field-input">
          <input id="cfg-${s.name}" name="${s.name}" type="number" value="${s.value}"
            min="${s.min}" max="${s.max}" step="${s.type === "int" ? 1 : "any"}" required />
          <span class="unit">${s.unit}</span>
        </div>
        <div class="field-help">${s.help} <span class="default">Default ${s.default} ${s.unit}.</span></div>
        <div class="field-error"></div>
      </div>`).join("")}
    </fieldset>`)
    .join("");
  dirty = false;
  markChanges();
}

function formValue(input) {
  return input.value.trim() === "" ? null : Number(input.value);
}

// Highlight fields edited since the last save, and fields not at their default
function markChanges() {
  dirty = false;
  for (const s of config) {
    const field = document.querySelector(`.field[data-name="${s.name}"]`);
    const v = formValue(field.querySelector("input"));
    const edited = v !== s.value;
    dirty ||= edited;
    field.classList.toggle("edited", edited);
    field.classList.toggle("custom", v !== s.default);
  }
  $("config-save").disabled = !dirty;
  $("config-revert").disabled = !dirty;
  if (dirty) setStatus("Unsaved changes");
  else if ($("config-status").textContent === "Unsaved changes") setStatus("");
}

function showErrors(errors) {
  document.querySelectorAll(".field").forEach((f) => {
    const msg = errors[f.dataset.name];
    f.classList.toggle("invalid", !!msg);
    f.querySelector(".field-error").textContent = msg ? `${f.querySelector("label").textContent} ${msg}.` : "";
  });
}

async function saveConfig(payload) {
  setStatus("Saving…");
  try {
    const res = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!res.ok) throw new Error(res.status);
    const out = await res.json();
    if (!out.ok) {
      showErrors(out.errors);
      setStatus("Not saved – fix the highlighted settings", "error");
      return;
    }
    config = out.settings;
    renderConfig();
    showErrors({});
    setStatus(out.warning ?? "Saved – the app is using the new settings", out.warning ? "error" : "ok");
  } catch (err) {
    setStatus("Board not reachable – not saved", "error");
  }
}

$("config-form").addEventListener("input", markChanges);
$("config-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const values = {};
  for (const s of config) {
    const v = formValue($(`cfg-${s.name}`));
    if (v !== s.value) values[s.name] = v;
  }
  saveConfig({ values });
});
$("config-revert").addEventListener("click", () => {
  renderConfig();
  showErrors({});
  setStatus("");
});
$("config-reset").addEventListener("click", () => {
  if (confirm("Reset every setting to its default value?")) saveConfig({ reset: true });
});

showView();
poll();
