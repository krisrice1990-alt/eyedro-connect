/*
 * Eyedro dashboard card.
 *
 * One card, three designs the user picks in the card editor:
 *   highlights - like the MyEyedro Highlights page: live power,
 *                hourly bars for today, today's total + projection,
 *                max/min demand, cost/rate when a rate is set.
 *   simple     - a clean list of every reading.
 *   big        - large number tiles.
 *
 * Vanilla JS custom element, no build step, no external requests.
 * Entities are auto-detected from this integration's naming; explicit
 * overrides in the card config cover multi-device homes.
 */
"use strict";

/* ------------------------------------------------------------------ */
/* Pure helpers (unit-tested in tests/card.test.js)                    */
/* ------------------------------------------------------------------ */

const AGGREGATE_KEYS = [
  "total_power",
  "total_current",
  "average_voltage",
  "average_power_factor",
  "energy_imported",
  "energy_exported",
  "total_energy",
];

function num(value) {
  if (value === null || value === undefined) return null;
  const n = typeof value === "number" ? value : parseFloat(value);
  return Number.isFinite(n) ? n : null;
}

function fmt(value, digits) {
  const n = num(value);
  if (n === null) return "Unavailable";
  return n.toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

/* Normalise one history series from history/history_during_period.
 * Points arrive either compact ({s, lu}) or full ({state,
 * last_changed/last_updated}); unavailable/unknown rows are dropped. */
function parseHistoryPoints(series) {
  if (!Array.isArray(series)) return [];
  const points = [];
  for (const row of series) {
    if (!row || typeof row !== "object") continue;
    const value = num(row.s !== undefined ? row.s : row.state);
    if (value === null) continue;
    let t = null;
    if (typeof row.lu === "number") t = row.lu * 1000;
    else if (typeof row.lc === "number") t = row.lc * 1000;
    else {
      const raw = row.last_changed || row.last_updated;
      const parsed = raw ? Date.parse(raw) : NaN;
      if (Number.isFinite(parsed)) t = parsed;
    }
    if (t === null || !Number.isFinite(t)) continue;
    points.push({ t, v: value });
  }
  points.sort((a, b) => a.t - b.t);
  return points;
}

/* Delta of a cumulative (total_increasing) series between two values,
 * tolerating a reset: if the counter went backwards it restarted,
 * so the current value itself is what accumulated since the reset. */
function counterDelta(previous, current) {
  if (previous === null || current === null) return null;
  return current >= previous ? current - previous : current;
}

/* Energy used in each hour of today, from cumulative-kWh points.
 * Returns 24 numbers (kWh per local hour). The value at an hour
 * boundary is the last point at or before it; hours with no data
 * yet stay 0 and are flagged by the caller via points length. */
function hourlyEnergy(points, dayStartMs) {
  const hours = new Array(24).fill(0);
  if (!points.length) return hours;
  const valueAt = (t) => {
    let result = null;
    for (const p of points) {
      if (p.t <= t) result = p.v;
      else break;
    }
    return result;
  };
  for (let h = 0; h < 24; h++) {
    const start = valueAt(dayStartMs + h * 3600000);
    const end = valueAt(dayStartMs + (h + 1) * 3600000);
    const delta = counterDelta(start, end);
    hours[h] = delta === null ? 0 : Math.max(0, delta);
  }
  return hours;
}

/* Today's total from cumulative points: first value at/before
 * midnight (or first point today) to the latest value. */
function todayDelta(points, dayStartMs) {
  if (!points.length) return null;
  let baseline = null;
  for (const p of points) {
    if (p.t <= dayStartMs) baseline = p.v;
    else break;
  }
  if (baseline === null) baseline = points[0].v;
  const latest = points[points.length - 1].v;
  const delta = counterDelta(baseline, latest);
  return delta === null ? null : Math.max(0, delta);
}

/* Plain projection: today so far scaled by the fraction of the day
 * elapsed. Early-morning projections are wild, so under one hour
 * elapsed we decline to project. */
function projectToday(todayKwh, nowMs, dayStartMs) {
  if (todayKwh === null || todayKwh === undefined) return null;
  const elapsed = nowMs - dayStartMs;
  if (elapsed < 3600000) return null;
  const fraction = Math.min(1, elapsed / 86400000);
  if (fraction <= 0) return null;
  return todayKwh / fraction;
}

function minMax(points) {
  if (!points.length) return { min: null, max: null };
  let min = Infinity;
  let max = -Infinity;
  for (const p of points) {
    if (p.v < min) min = p.v;
    if (p.v > max) max = p.v;
  }
  return { min, max };
}

/* Long-term/short-term statistics rows from
 * recorder/statistics_during_period: {start, end, change, min, max}.
 * start/end may be ms timestamps or ISO strings. This is what the
 * Energy dashboard and utility-meter cards use: one small row per
 * period instead of every recorded state (our 10 s poll would be
 * ~8,600 raw points a day). */
function parseStatistics(rows) {
  if (!Array.isArray(rows)) return [];
  const out = [];
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    let t = null;
    if (typeof row.start === "number") t = row.start;
    else if (row.start) {
      const parsed = Date.parse(row.start);
      if (Number.isFinite(parsed)) t = parsed;
    }
    if (t === null) continue;
    out.push({
      t,
      change: num(row.change),
      min: num(row.min),
      max: num(row.max),
      mean: num(row.mean),
      state: num(row.state),
    });
  }
  out.sort((a, b) => a.t - b.t);
  return out;
}

function hourlyFromStatistics(rows, dayStartMs) {
  const hours = new Array(24).fill(0);
  for (const row of rows) {
    if (row.change === null) continue;
    const h = Math.floor((row.t - dayStartMs) / 3600000);
    if (h >= 0 && h < 24) hours[h] += Math.max(0, row.change);
  }
  return hours;
}

function todayFromStatistics(rows) {
  let total = null;
  for (const row of rows) {
    if (row.change === null) continue;
    total = (total === null ? 0 : total) + Math.max(0, row.change);
  }
  return total;
}

function demandFromStatistics(rows) {
  let min = null;
  let max = null;
  for (const row of rows) {
    if (row.min !== null) min = min === null ? row.min : Math.min(min, row.min);
    if (row.max !== null) max = max === null ? row.max : Math.max(max, row.max);
  }
  return { min, max };
}

/* Find this integration's entities in hass.states.
 * Strategy: locate total_power candidates by entity_id suffix, pick
 * the group (common prefix) — first group unless entity_prefix or
 * overrides say otherwise — then take every sibling in that group.
 * Friendly-name matching is a fallback for renamed entities. */
function discoverEntities(states, config) {
  const cfg = config || {};
  const overrides = { ...(cfg.entities || {}) };
  if (cfg.total_power_entity) overrides.total_power = cfg.total_power_entity;
  if (cfg.energy_imported_entity)
    overrides.energy_imported = cfg.energy_imported_entity;
  const ids = Object.keys(states || {}).filter((id) =>
    id.startsWith("sensor.")
  );
  const bySuffix = (suffix) =>
    ids.filter((id) => id.endsWith("_" + suffix) || id === "sensor." + suffix);

  let prefix = cfg.entity_prefix || null;
  if (!prefix && overrides.total_power) {
    const id = overrides.total_power;
    if (id.endsWith("_total_power")) prefix = id.slice(0, -"total_power".length);
  }
  if (!prefix) {
    const candidates = bySuffix("total_power").sort();
    if (candidates.length) {
      const id = candidates[0];
      prefix = id.slice(0, id.length - "total_power".length);
    }
  }

  const found = {};
  for (const key of AGGREGATE_KEYS) {
    if (overrides[key]) found[key] = overrides[key];
    else if (prefix && states[prefix + key]) found[key] = prefix + key;
    else {
      const matches = bySuffix(key).sort();
      if (matches.length) found[key] = matches[0];
    }
  }

  // Per-channel entities in the same group: <prefix>channel_<n>_<key>
  const channels = {};
  if (prefix) {
    for (const id of ids) {
      if (!id.startsWith(prefix + "channel_")) continue;
      const m = id
        .slice(prefix.length)
        .match(/^channel_(\d+)_(power|voltage|current|power_factor)$/);
      if (!m) continue;
      const n = parseInt(m[1], 10);
      channels[n] = channels[n] || {};
      channels[n][m[2]] = id;
    }
  }
  found.channels = Object.keys(channels)
    .map((n) => parseInt(n, 10))
    .sort((a, b) => a - b)
    .map((n) => ({ n, ...channels[n] }));
  found.prefix = prefix;
  return found;
}

const EyedroCardHelpers = {
  num,
  fmt,
  parseHistoryPoints,
  counterDelta,
  hourlyEnergy,
  todayDelta,
  projectToday,
  minMax,
  parseStatistics,
  hourlyFromStatistics,
  todayFromStatistics,
  demandFromStatistics,
  discoverEntities,
};
if (typeof module !== "undefined" && module.exports) {
  module.exports = EyedroCardHelpers;
}

/* ------------------------------------------------------------------ */
/* Card element                                                        */
/* ------------------------------------------------------------------ */

const DESIGNS = ["highlights", "simple", "big"];

function esc(text) {
  return String(text === null || text === undefined ? "" : text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const BaseElement =
  typeof HTMLElement !== "undefined" ? HTMLElement : class {};

class EyedroCard extends BaseElement {
  constructor() {
    super();
    if (this.attachShadow) this.attachShadow({ mode: "open" });
    this._config = { design: "highlights" };
    this._hass = null;
    this._history = null; // {key, at, power: points, imported: points}
    this._historyLoading = false;
  }

  static getConfigForm() {
    return {
      schema: [
        {
          name: "design",
          selector: {
            select: {
              mode: "dropdown",
              options: [
                { value: "highlights", label: "Highlights — graph, today, demand" },
                { value: "simple", label: "Simple — list of readings" },
                { value: "big", label: "Big numbers — large tiles" },
              ],
            },
          },
        },
        { name: "title", selector: { text: {} } },
        {
          type: "grid",
          name: "",
          schema: [
            {
              name: "rate",
              selector: { number: { min: 0, step: 0.0001, mode: "box" } },
            },
            { name: "currency", selector: { text: {} } },
          ],
        },
        { name: "entity_prefix", selector: { text: {} } },
        {
          name: "total_power_entity",
          selector: { entity: { domain: "sensor", device_class: "power" } },
        },
        {
          name: "energy_imported_entity",
          selector: { entity: { domain: "sensor", device_class: "energy" } },
        },
      ],
      computeLabel: (schema) =>
        ({
          design: "Design",
          title: "Title (optional)",
          rate: "Electricity rate per kWh (optional)",
          currency: "Currency symbol",
          entity_prefix: "Which Eyedro — entity prefix (optional)",
          total_power_entity: "Total power entity (optional override)",
          energy_imported_entity: "Energy imported entity (optional override)",
        })[schema.name],
      computeHelper: (schema) =>
        ({
          rate: "Leave empty to hide the cost tiles. The card never invents a price.",
          entity_prefix:
            "Only needed with more than one Eyedro. Example: sensor.solar_",
        })[schema.name],
    };
  }

  static getStubConfig(hass, entities) {
    const stub = { design: "highlights" };
    const mine = (entities || []).find((id) =>
      id.endsWith("_total_power")
    );
    if (mine) stub.total_power_entity = mine;
    return stub;
  }

  setConfig(config) {
    const cfg = { ...(config || {}) };
    if (!DESIGNS.includes(cfg.design)) cfg.design = "highlights";
    this._config = cfg;
    this._history = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
    this._maybeFetchHistory();
  }

  getCardSize() {
    return this._config.design === "simple" ? 6 : 8;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: 8, min_rows: 4 };
  }

  /* -- state helpers ------------------------------------------------ */

  _entities() {
    if (!this._hass) return { channels: [] };
    return discoverEntities(this._hass.states, this._config);
  }

  _value(entityId) {
    if (!entityId || !this._hass) return null;
    const state = this._hass.states[entityId];
    if (!state) return null;
    return num(state.state);
  }

  _unit(entityId, fallback) {
    const state = entityId && this._hass && this._hass.states[entityId];
    const unit =
      state && state.attributes && state.attributes.unit_of_measurement;
    return unit || fallback;
  }

  /* Power in watts, whatever unit the entity currently reports. */
  _powerW(entityId) {
    const value = this._value(entityId);
    if (value === null) return null;
    return this._unit(entityId, "W") === "kW" ? value * 1000 : value;
  }

  /* -- history (Highlights only, throttled) ------------------------- */

  _maybeFetchHistory() {
    if (!this._hass || this._config.design !== "highlights") return;
    if (this._historyLoading) return;
    const entities = this._entities();
    const wanted = [entities.total_power, entities.energy_imported].filter(
      Boolean
    );
    if (!wanted.length) return;
    const now = new Date();
    const dayStart = new Date(now);
    dayStart.setHours(0, 0, 0, 0);
    const key = wanted.join(",") + "|" + dayStart.toDateString();
    const fresh =
      this._history &&
      this._history.key === key &&
      Date.now() - this._history.at < 5 * 60 * 1000;
    if (fresh) return;

    this._historyLoading = true;
    const scale =
      this._unit(entities.total_power, "W") === "kW" ? 1000 : 1;
    const finish = (data) => {
      this._history = { key, at: Date.now(), dayStartMs: dayStart.getTime(), ...data };
      this._historyLoading = false;
      this._render();
    };

    // First choice: recorder statistics, like the Energy dashboard
    // and utility-meter cards. 5-minute rows (change for energy,
    // min/max for power) are a few hundred small rows a day, versus
    // thousands of raw states from a 10-second poll.
    this._hass
      .callWS({
        type: "recorder/statistics_during_period",
        start_time: dayStart.toISOString(),
        end_time: now.toISOString(),
        statistic_ids: wanted,
        period: "5minute",
        types: ["change", "min", "max"],
      })
      .then((result) => {
        const importedStats = parseStatistics(
          (result && result[entities.energy_imported]) || []
        );
        const powerStats = parseStatistics(
          (result && result[entities.total_power]) || []
        ).map((row) => ({
          ...row,
          min: row.min === null ? null : row.min * scale,
          max: row.max === null ? null : row.max * scale,
        }));
        if (importedStats.length || powerStats.length) {
          finish({ importedStats, powerStats, power: [], imported: [] });
          return null;
        }
        // No statistics yet (brand-new install): fall back to raw
        // history for today.
        return this._hass.callWS({
          type: "history/history_during_period",
          start_time: dayStart.toISOString(),
          end_time: now.toISOString(),
          entity_ids: wanted,
          include_start_time_state: true,
          significant_changes_only: false,
          minimal_response: true,
          no_attributes: true,
        });
      })
      .then((result) => {
        if (!result) return; // statistics path already finished
        const series = (id) => parseHistoryPoints((result && result[id]) || []);
        finish({
          importedStats: [],
          powerStats: [],
          power: series(entities.total_power).map((pt) => ({
            t: pt.t,
            v: pt.v * scale,
          })),
          imported: series(entities.energy_imported),
        });
      })
      .catch(() => {
        // No recorder/history: Highlights shows live values and a
        // plain empty state for the graph. Cache the failure briefly
        // so we do not hammer the websocket on every state change.
        finish({
          importedStats: [],
          powerStats: [],
          power: [],
          imported: [],
          failed: true,
        });
      });
  }

  /* -- rendering ---------------------------------------------------- */

  _render() {
    if (!this.shadowRoot) return;
    const design = this._config.design;
    const body =
      design === "simple"
        ? this._renderSimple()
        : design === "big"
          ? this._renderBig()
          : this._renderHighlights();
    this.shadowRoot.innerHTML = `
      <style>${EyedroCard._styles()}</style>
      <ha-card>
        <div class="wrap">
          <div class="title">${esc(this._config.title || "Eyedro")}</div>
          ${body}
        </div>
      </ha-card>`;
  }

  static _styles() {
    return `
      :host { display: block; }
      ha-card { height: 100%; }
      .wrap { padding: 16px; color: var(--primary-text-color);
        font-family: var(--paper-font-body1_-_font-family, inherit); }
      .title { font-size: 20px; font-weight: 500; margin-bottom: 12px; }
      .muted { color: var(--secondary-text-color); }
      .row { display: flex; justify-content: space-between; gap: 12px;
        padding: 7px 0; border-bottom: 1px solid var(--divider-color); }
      .row:last-child { border-bottom: none; }
      .section { margin: 14px 0 4px; font-size: 12px; font-weight: 600;
        letter-spacing: .05em; text-transform: uppercase;
        color: var(--secondary-text-color); }
      .tiles { display: grid; grid-template-columns: repeat(auto-fit,
        minmax(130px, 1fr)); gap: 10px; }
      .tile { background: var(--secondary-background-color);
        border-radius: 12px; padding: 12px; min-width: 0; }
      .tile .label { font-size: 12px; color: var(--secondary-text-color); }
      .tile .value { font-size: 24px; font-weight: 600; margin-top: 2px;
        overflow-wrap: anywhere; }
      .tile .sub { font-size: 12px; color: var(--secondary-text-color); }
      .live { display: flex; align-items: baseline; gap: 10px;
        flex-wrap: wrap; margin-bottom: 12px; }
      .live .value { font-size: 40px; font-weight: 700; line-height: 1; }
      .bar-track { height: 10px; border-radius: 5px; overflow: hidden;
        background: var(--secondary-background-color); margin: 6px 0 14px; }
      .bar-fill { height: 100%; background: var(--primary-color);
        transition: width .4s ease; }
      .graph { display: flex; align-items: flex-end; gap: 2px;
        height: 110px; margin-top: 8px; }
      .graph .col { flex: 1 1 0; min-width: 0; display: flex;
        flex-direction: column; justify-content: flex-end; height: 100%; }
      .graph .bar { background: var(--primary-color); border-radius: 2px 2px 0 0;
        min-height: 1px; }
      .axis { display: flex; justify-content: space-between;
        font-size: 11px; color: var(--secondary-text-color); margin-top: 4px; }
      .empty { padding: 18px 0; color: var(--secondary-text-color); }
    `;
  }

  _row(label, valueText) {
    return `<div class="row"><span>${esc(label)}</span><b>${esc(valueText)}</b></div>`;
  }

  _tile(label, valueText, sub) {
    return `<div class="tile"><div class="label">${esc(label)}</div>
      <div class="value">${esc(valueText)}</div>
      ${sub ? `<div class="sub">${esc(sub)}</div>` : ""}</div>`;
  }

  _renderSimple() {
    const e = this._entities();
    if (!e.total_power && !e.channels.length) return this._noEntities();
    let html = "";
    html += this._row("Total power", `${fmt(this._powerW(e.total_power), 0)} W`);
    html += this._row("Total current", `${fmt(this._value(e.total_current), 2)} A`);
    html += this._row(
      "Average voltage",
      `${fmt(this._value(e.average_voltage), 1)} V`
    );
    html += this._row(
      "Average power factor",
      `${fmt(this._value(e.average_power_factor), 2)} %`
    );
    html += this._row(
      "Energy imported",
      `${fmt(this._value(e.energy_imported), 3)} kWh`
    );
    html += this._row(
      "Energy exported",
      `${fmt(this._value(e.energy_exported), 3)} kWh`
    );
    html += this._row("Total energy", `${fmt(this._value(e.total_energy), 2)} kWh`);
    for (const ch of e.channels) {
      html += `<div class="section">Sensor ${ch.n}</div>`;
      html += this._row("Power", `${fmt(this._powerW(ch.power), 0)} W`);
      html += this._row("Voltage", `${fmt(this._value(ch.voltage), 1)} V`);
      html += this._row("Current", `${fmt(this._value(ch.current), 2)} A`);
      html += this._row("Power factor", `${fmt(this._value(ch.power_factor), 1)} %`);
    }
    return html;
  }

  _renderBig() {
    const e = this._entities();
    if (!e.total_power && !e.channels.length) return this._noEntities();
    const powerW = this._powerW(e.total_power);
    const tiles = [
      this._tile(
        "Total power",
        powerW === null ? "Unavailable" : `${fmt(powerW / 1000, 3)} kW`,
        powerW === null ? "" : `${fmt(powerW, 0)} W`
      ),
      this._tile("Energy imported", `${fmt(this._value(e.energy_imported), 2)} kWh`),
      this._tile("Energy exported", `${fmt(this._value(e.energy_exported), 2)} kWh`),
      this._tile("Total energy", `${fmt(this._value(e.total_energy), 2)} kWh`),
      this._tile("Average voltage", `${fmt(this._value(e.average_voltage), 1)} V`),
      this._tile("Total current", `${fmt(this._value(e.total_current), 2)} A`),
    ];
    return `<div class="tiles">${tiles.join("")}</div>`;
  }

  _renderHighlights() {
    const e = this._entities();
    if (!e.total_power && !e.channels.length) return this._noEntities();
    const powerW = this._powerW(e.total_power);
    const history = this._history;
    const dayStartMs = history
      ? history.dayStartMs
      : new Date().setHours(0, 0, 0, 0);
    const importedPoints = history ? history.imported : [];
    const powerPoints = history ? history.power : [];

    const importedStats = history ? history.importedStats || [] : [];
    const powerStats = history ? history.powerStats || [] : [];
    const statsToday = todayFromStatistics(importedStats);
    const todayKwh =
      statsToday !== null ? statsToday : todayDelta(importedPoints, dayStartMs);
    const projected = projectToday(todayKwh, Date.now(), dayStartMs);
    const statsDemand = demandFromStatistics(powerStats);
    const demand =
      statsDemand.max !== null ? statsDemand : minMax(powerPoints);
    const rate = num(this._config.rate);
    const currency = this._config.currency || "$";

    // Live bar scaled to today's peak (at least 1 kW full scale).
    const scaleW = Math.max(1000, demand.max || 0, Math.abs(powerW || 0));
    const fill =
      powerW === null
        ? 0
        : Math.min(100, Math.max(0, (Math.abs(powerW) / scaleW) * 100));

    let html = `
      <div class="live">
        <span class="value">${
          powerW === null ? "Unavailable" : `${fmt(powerW / 1000, 3)} kW`
        }</span>
        <span class="muted">now${
          powerW === null ? "" : ` · ${fmt(powerW, 0)} W`
        }</span>
      </div>
      <div class="bar-track"><div class="bar-fill" style="width:${fill}%"></div></div>`;

    // Hourly bars for today.
    const hours = importedStats.length
      ? hourlyFromStatistics(importedStats, dayStartMs)
      : hourlyEnergy(importedPoints, dayStartMs);
    const peakHour = Math.max(...hours, 0);
    if ((importedStats.length || importedPoints.length) && peakHour > 0) {
      const cols = hours
        .map((kwh, h) => {
          const height = Math.max(1, (kwh / peakHour) * 100);
          return `<div class="col" title="${h}:00 — ${fmt(kwh, 3)} kWh">
            <div class="bar" style="height:${height}%"></div></div>`;
        })
        .join("");
      html += `<div class="section">Today by hour (kWh)</div>
        <div class="graph">${cols}</div>
        <div class="axis"><span>12am</span><span>6am</span>
        <span>12pm</span><span>6pm</span><span>12am</span></div>`;
    } else {
      html += `<div class="empty">${
        history && history.failed
          ? "Today's graph needs Home Assistant history, which is not available right now. Live readings above still work."
          : "Collecting today's graph — it fills in as the day goes on."
      }</div>`;
    }

    const tiles = [
      this._tile(
        "Today's total",
        todayKwh === null ? "Unavailable" : `${fmt(todayKwh, 3)} kWh`,
        projected === null
          ? ""
          : `Projected today ${fmt(projected, 3)} kWh`
      ),
      this._tile(
        "Maximum demand",
        demand.max === null ? "Unavailable" : `${fmt(demand.max / 1000, 3)} kW`,
        "today"
      ),
      this._tile(
        "Minimum demand",
        demand.min === null ? "Unavailable" : `${fmt(demand.min / 1000, 3)} kW`,
        "today"
      ),
    ];
    if (rate !== null && rate > 0) {
      tiles.push(
        this._tile(
          "Cost today",
          todayKwh === null
            ? "Unavailable"
            : `${currency}${fmt(todayKwh * rate, 2)}`,
          projected === null
            ? ""
            : `Projected ${currency}${fmt(projected * rate, 2)}`
        ),
        this._tile("Current rate", `${currency}${fmt(rate, 4)}/kWh`)
      );
    }
    html += `<div class="section">Highlights</div>
      <div class="tiles">${tiles.join("")}</div>`;
    return html;
  }

  _noEntities() {
    return `<div class="empty">No Eyedro readings found yet. Add the
      Eyedro integration first, or pick the entities in this card's
      editor if your Eyedro has a different name.</div>`;
  }
}

/* ------------------------------------------------------------------ */
/* Registration (browser only; guarded for node tests)                 */
/* ------------------------------------------------------------------ */

if (typeof window !== "undefined" && window.customElements) {
  try {
    if (!customElements.get("eyedro-card")) {
      customElements.define("eyedro-card", EyedroCard);
    }
  } catch (err) {
    // Another copy already defined it (scoped registry swap); the
    // existing definition is the same card.
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((card) => card.type === "eyedro-card")) {
    window.customCards.push({
      type: "eyedro-card",
      name: "Eyedro",
      description:
        "Eyedro energy monitor with a choice of designs: Highlights, Simple, or Big numbers.",
      preview: true,
      getEntitySuggestion: (hass, entityId) => {
        if (!entityId.endsWith("_total_power")) return null;
        return {
          config: {
            type: "custom:eyedro-card",
            design: "highlights",
            total_power_entity: entityId,
          },
        };
      },
    });
  }
}
