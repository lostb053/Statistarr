"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
const HIGH_FAILURE_RATE = 20;
const state = {
  range: localStorage.getItem("statistarr.range") || "all",
  app: localStorage.getItem("statistarr.app") || "",
  redact: localStorage.getItem("statistarr.redact") === "1",
  sort: { key: "total", dir: "descending" },
  stats: null,
  status: null,
};

const $ = (id) => document.getElementById(id);
const fmt = new Intl.NumberFormat();

function el(tag, attrs = {}, text) {
  const node = tag.startsWith("svg:")
    ? document.createElementNS(SVG_NS, tag.slice(4))
    : document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function timeAgo(iso) {
  if (!iso) return "never";
  const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return "just now";
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} d ago`;
}

// --- tooltip -------------------------------------------------------------
const tooltip = $("tooltip");

function showTooltip(event, title, rows) {
  tooltip.replaceChildren(el("strong", {}, title));
  for (const [label, value] of rows) {
    const row = el("div", { class: "row" });
    row.append(el("span", {}, label), el("span", {}, value));
    tooltip.append(row);
  }
  tooltip.hidden = false;
  const pad = 14;
  const { innerWidth, innerHeight } = window;
  const rect = tooltip.getBoundingClientRect();
  let x = event.clientX + pad;
  let y = event.clientY + pad;
  if (x + rect.width > innerWidth) x = event.clientX - rect.width - pad;
  if (y + rect.height > innerHeight) y = event.clientY - rect.height - pad;
  tooltip.style.left = `${x}px`;
  tooltip.style.top = `${y}px`;
}

function hideTooltip() {
  tooltip.hidden = true;
}

function countRows(item) {
  return [
    ["Successful", fmt.format(item.success)],
    ["Failed", fmt.format(item.fail)],
    ["Failure rate", pct(item.failure_rate ?? rate(item))],
  ];
}

function rate(item) {
  const total = item.success + item.fail;
  return total ? Math.round((item.fail / total) * 1000) / 10 : 0;
}

function emptyChart(container, message) {
  const svg = el("svg:svg", { viewBox: "0 0 600 80", role: "img" });
  svg.append(el("svg:text", { x: 300, y: 45, "text-anchor": "middle", class: "empty" }, message));
  container.replaceChildren(svg);
}

// --- indexer chart (horizontal stacked bars) -------------------------------
function renderIndexerChart(indexers) {
  const container = $("indexer-chart");
  if (!indexers.length) return emptyChart(container, "No grabs in this range yet");
  const width = Math.max(container.clientWidth, 480);
  const rowHeight = 30;
  const barHeight = 16;
  const labelWidth = Math.min(200, width * 0.3);
  const valueWidth = 110;
  const plotWidth = width - labelWidth - valueWidth;
  const max = Math.max(...indexers.map((i) => i.total), 1);
  const height = indexers.length * rowHeight + 8;
  const svg = el("svg:svg", {
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": "Successful and failed grabs per indexer",
  });

  indexers.forEach((item, index) => {
    const y = index * rowHeight + 4;
    const barY = y + (rowHeight - barHeight) / 2;
    const successW = (item.success / max) * plotWidth;
    const failW = (item.fail / max) * plotWidth;
    const gap = successW > 0 && failW > 0 ? 2 : 0;
    const name = item.name.length > 28 ? `${item.name.slice(0, 27)}…` : item.name;
    svg.append(
      el("svg:text", { x: labelWidth - 10, y: y + rowHeight / 2 + 4, "text-anchor": "end", class: "label" }, name),
    );
    if (successW > 0) {
      svg.append(el("svg:rect", {
        x: labelWidth, y: barY, width: successW, height: barHeight, rx: 3, class: "bar-success",
      }));
    }
    if (failW > 0) {
      svg.append(el("svg:rect", {
        x: labelWidth + successW + gap, y: barY, width: Math.max(failW - gap, 1), height: barHeight, rx: 3, class: "bar-fail",
      }));
    }
    const rateText = `${pct(item.failure_rate)} failed`;
    const label = el("svg:text", {
      x: labelWidth + successW + failW + 8, y: y + rowHeight / 2 + 4,
      class: item.failure_rate > HIGH_FAILURE_RATE ? "label rate-high" : "",
    }, item.failure_rate > HIGH_FAILURE_RATE ? `⚠ ${rateText}` : rateText);
    if (item.failure_rate > HIGH_FAILURE_RATE) label.style.fill = "var(--critical)";
    svg.append(label);
    const hit = el("svg:rect", { x: 0, y, width, height: rowHeight, class: "hit" });
    hit.addEventListener("mousemove", (event) => {
      const rows = countRows(item);
      const apps = Object.entries(item.apps);
      if (apps.length > 1) {
        for (const [app, counts] of apps) {
          rows.push([app, `${fmt.format(counts.success)} / ${fmt.format(counts.fail)}`]);
        }
      }
      showTooltip(event, item.name, rows);
    });
    hit.addEventListener("mouseleave", hideTooltip);
    svg.append(hit);
  });
  container.replaceChildren(svg);
}

// --- daily chart (stacked columns) ----------------------------------------
function niceMax(value) {
  if (value <= 4) return 4;
  const magnitude = 10 ** Math.floor(Math.log10(value));
  for (const step of [1, 2, 2.5, 5, 10]) {
    if (step * magnitude >= value) return step * magnitude;
  }
  return 10 * magnitude;
}

function renderDailyChart(daily) {
  const container = $("daily-chart");
  $("daily-title").textContent = `Grabs per day (last ${daily.length} days)`;
  if (!daily.some((d) => d.success + d.fail > 0)) {
    return emptyChart(container, "No dated grabs in this range yet");
  }
  const width = Math.max(container.clientWidth, 480);
  const height = 220;
  const margin = { top: 10, right: 8, bottom: 26, left: 40 };
  const plotW = width - margin.left - margin.right;
  const plotH = height - margin.top - margin.bottom;
  const max = niceMax(Math.max(...daily.map((d) => d.success + d.fail)));
  const slot = plotW / daily.length;
  const barW = Math.max(Math.min(slot - 2, 18), 1);
  const yScale = (v) => (v / max) * plotH;
  const svg = el("svg:svg", {
    viewBox: `0 0 ${width} ${height}`,
    role: "img",
    "aria-label": "Successful and failed grabs per day",
  });

  for (let i = 0; i <= 4; i += 1) {
    const value = (max / 4) * i;
    const y = margin.top + plotH - yScale(value);
    svg.append(el("svg:line", { x1: margin.left, x2: width - margin.right, y1: y, y2: y, class: "grid" }));
    svg.append(el("svg:text", { x: margin.left - 6, y: y + 4, "text-anchor": "end" }, fmt.format(value)));
  }

  const labelEvery = Math.ceil(daily.length / Math.max(Math.floor(plotW / 70), 1));
  daily.forEach((day, index) => {
    const x = margin.left + index * slot + (slot - barW) / 2;
    const base = margin.top + plotH;
    const successH = yScale(day.success);
    const failH = yScale(day.fail);
    const gap = successH > 0 && failH > 0 ? 2 : 0;
    if (successH > 0) {
      svg.append(el("svg:rect", { x, y: base - successH, width: barW, height: successH, rx: 2, class: "bar-success" }));
    }
    if (failH > 0) {
      svg.append(el("svg:rect", {
        x, y: base - successH - failH, width: barW, height: Math.max(failH - gap, 1), rx: 2, class: "bar-fail",
      }));
    }
    if (index % labelEvery === 0) {
      const label = new Date(`${day.day}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
      svg.append(el("svg:text", { x: x + barW / 2, y: height - 8, "text-anchor": "middle" }, label));
    }
    const hit = el("svg:rect", { x: margin.left + index * slot, y: margin.top, width: slot, height: plotH, class: "hit" });
    hit.addEventListener("mousemove", (event) => {
      const title = new Date(`${day.day}T00:00:00`).toLocaleDateString(undefined, { dateStyle: "medium" });
      showTooltip(event, title, countRows(day));
    });
    hit.addEventListener("mouseleave", hideTooltip);
    svg.append(hit);
  });
  container.replaceChildren(svg);
}

// --- tables ----------------------------------------------------------------
const pct = (value) => `${Number(value).toFixed(1)}%`;

function rateCell(value) {
  const td = el("td", { class: "num" }, pct(value));
  if (value > HIGH_FAILURE_RATE) {
    td.classList.add("rate-high");
    td.textContent = `⚠ ${pct(value)}`;
    td.title = `Failure rate above ${HIGH_FAILURE_RATE}%`;
  }
  return td;
}

function renderIndexerTable(indexers) {
  const { key, dir } = state.sort;
  const sorted = [...indexers].sort((a, b) => {
    const result = key === "name"
      ? a.name.localeCompare(b.name, undefined, { sensitivity: "base" })
      : a[key] - b[key];
    return dir === "ascending" ? result : -result;
  });
  for (const th of document.querySelectorAll("#indexer-table th[data-sort]")) {
    th.setAttribute("aria-sort", th.dataset.sort === key ? dir : "none");
  }
  const body = document.querySelector("#indexer-table tbody");
  body.replaceChildren(...sorted.map((item) => {
    const tr = el("tr");
    tr.append(
      el("td", {}, item.name),
      el("td", { class: "num" }, fmt.format(item.success)),
      el("td", { class: "num" }, fmt.format(item.fail)),
      el("td", { class: "num" }, fmt.format(item.total)),
      rateCell(item.failure_rate),
    );
    return tr;
  }));
  if (!sorted.length) {
    const tr = el("tr");
    tr.append(el("td", { colspan: 5, class: "muted" }, "No grabs in this range yet"));
    body.replaceChildren(tr);
  }
}

function renderAppTable(stats, status) {
  const counts = Object.fromEntries(stats.apps.map((a) => [a.name, a]));
  const body = document.querySelector("#app-table tbody");
  const names = new Set([...status.apps.map((a) => a.name), ...stats.apps.map((a) => a.name)]);
  const statusByName = Object.fromEntries(status.apps.map((a) => [a.name, a]));
  body.replaceChildren(...[...names].map((name) => {
    const c = counts[name] || { success: 0, fail: 0, failure_rate: 0 };
    const s = statusByName[name] || {};
    const tr = el("tr");
    const last = el("td", {}, s.error ? `Failed ${timeAgo(s.last_run)}` : timeAgo(s.last_success));
    if (s.error) {
      last.classList.add("status-error");
      last.title = s.error;
    }
    tr.append(
      el("td", {}, name),
      el("td", {}, s.kind ? s.kind[0].toUpperCase() + s.kind.slice(1) : "–"),
      el("td", { class: "num" }, fmt.format(c.success)),
      el("td", { class: "num" }, fmt.format(c.fail)),
      rateCell(c.failure_rate),
      last,
    );
    return tr;
  }));
}

function renderNotes(stats) {
  const notes = [];
  if (stats.includes_legacy) {
    notes.push("All-time totals include stats imported from Statistarr v2, which have no dates.");
  }
  if (stats.untracked) {
    notes.push(`${fmt.format(stats.untracked)} failed downloads could not be matched to an indexer because their grab is gone from the app's history.`);
  }
  $("notes").textContent = notes.join(" ");
}

function renderStatus(status) {
  const text = status.running ? "Syncing…" : `Last sync ${timeAgo(status.last_run)}`;
  $("sync-status").textContent = text;
  $("sync-btn").disabled = status.running;
  $("redact-wrap").hidden = !status.has_redactions;
  const errors = status.apps.filter((a) => a.error);
  const box = $("app-errors");
  box.hidden = !errors.length;
  box.replaceChildren(...errors.map((a) => el("p", {}, `${a.name}: ${a.error}`)));

  const select = $("app-filter");
  const known = new Set([...select.options].map((o) => o.value));
  for (const app of status.apps) {
    if (!known.has(app.name)) select.append(el("option", { value: app.name }, app.name));
  }
  select.value = state.app;
}

function hideIndexerNames() {
  state.stats = null;
  hideTooltip();
  tooltip.replaceChildren();
  $("indexer-chart").replaceChildren();
  $("indexer-table").tBodies[0]?.replaceChildren();
}

function render() {
  const { stats, status } = state;
  if (!stats || !status) return;
  $("t-total").textContent = fmt.format(stats.totals.total);
  $("t-success").textContent = fmt.format(stats.totals.success);
  $("t-fail").textContent = fmt.format(stats.totals.fail);
  $("t-rate").textContent = pct(stats.totals.failure_rate);
  renderIndexerChart(stats.indexers);
  renderDailyChart(stats.daily);
  renderIndexerTable(stats.indexers);
  renderAppTable(stats, status);
  renderNotes(stats);
}

// --- data ------------------------------------------------------------------
async function getJson(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) throw new Error(`${url} returned HTTP ${res.status}`);
  return res.json();
}

function showLoadError(error) {
  console.error(error);
  $("sync-status").textContent = "Can't reach Statistarr";
  $("sync-btn").disabled = false;
}

async function loadStatus() {
  state.status = await getJson("/api/status");
  renderStatus(state.status);
  return state.status;
}

let statsRequest = 0;

async function loadStats() {
  const request = ++statsRequest;
  const params = new URLSearchParams({ range: state.range, redact: state.redact ? "true" : "false" });
  if (state.app) params.set("app", state.app);
  const stats = await getJson(`/api/stats?${params}`);
  // A newer filter change has started its own request; drop this stale answer
  if (request !== statsRequest) return;
  state.stats = stats;
  render();
}

async function refresh() {
  await loadStatus();
  await loadStats();
}

let pollTimer = null;

function pollWhileSyncing() {
  clearTimeout(pollTimer);
  pollTimer = setTimeout(async () => {
    try {
      const status = await loadStatus();
      if (status.running) pollWhileSyncing();
      else await loadStats();
    } catch (error) {
      showLoadError(error);
    }
  }, 1500);
}

function syncRangeButtons() {
  for (const button of document.querySelectorAll("#range button")) {
    button.setAttribute("aria-pressed", String(button.dataset.range === state.range));
  }
}

function init() {
  syncRangeButtons();
  $("redact").checked = state.redact;

  $("range").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-range]");
    if (!button) return;
    state.range = button.dataset.range;
    localStorage.setItem("statistarr.range", state.range);
    syncRangeButtons();
    loadStats().catch(showLoadError);
  });
  $("app-filter").addEventListener("change", (event) => {
    state.app = event.target.value;
    localStorage.setItem("statistarr.app", state.app);
    loadStats().catch(showLoadError);
  });
  $("redact").addEventListener("change", (event) => {
    state.redact = event.target.checked;
    localStorage.setItem("statistarr.redact", state.redact ? "1" : "0");
    // Don't leave real names on screen while (or if) the redacted data loads
    if (state.redact) hideIndexerNames();
    loadStats().catch(showLoadError);
  });
  $("sync-btn").addEventListener("click", async () => {
    $("sync-btn").disabled = true;
    $("sync-status").textContent = "Syncing…";
    try {
      await getJson("/api/sync", { method: "POST", headers: { "X-Statistarr": "sync" } });
      pollWhileSyncing();
    } catch (error) {
      showLoadError(error);
    }
  });
  for (const th of document.querySelectorAll("#indexer-table th[data-sort]")) {
    th.querySelector("button").addEventListener("click", () => {
      const key = th.dataset.sort;
      const dir = state.sort.key === key && state.sort.dir === "descending" ? "ascending" : "descending";
      state.sort = { key, dir: key === "name" && state.sort.key !== key ? "ascending" : dir };
      if (state.stats) renderIndexerTable(state.stats.indexers);
    });
  }
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(render, 150);
  });

  refresh()
    .then(() => {
      if (state.status.running) pollWhileSyncing();
    })
    .catch(showLoadError);
  setInterval(() => refresh().catch(showLoadError), 5 * 60 * 1000);
}

init();
