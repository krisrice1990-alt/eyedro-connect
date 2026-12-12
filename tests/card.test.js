"use strict";
/* Run with: node --test tests/card.test.js */
const test = require("node:test");
const assert = require("node:assert/strict");
const helpers = require("../custom_components/eyedro/www/eyedro-card.js");

const HOUR = 3600000;
const DAY_START = new Date(2026, 11, 12, 0, 0, 0).getTime();

test("parseHistoryPoints handles compact and full rows, drops junk", () => {
  const points = helpers.parseHistoryPoints([
    { s: "10.5", lu: DAY_START / 1000 },
    { state: "11", last_changed: new Date(DAY_START + HOUR).toISOString() },
    { s: "unavailable", lu: DAY_START / 1000 + 60 },
    { s: "12" },
    null,
  ]);
  assert.equal(points.length, 2);
  assert.equal(points[0].v, 10.5);
  assert.equal(points[1].v, 11);
});

test("hourlyEnergy buckets cumulative kWh by hour", () => {
  const points = [
    { t: DAY_START - HOUR, v: 100 },
    { t: DAY_START + HOUR, v: 101 },
    { t: DAY_START + 2 * HOUR, v: 103 },
    { t: DAY_START + 3 * HOUR, v: 103 },
  ];
  const hours = helpers.hourlyEnergy(points, DAY_START);
  assert.equal(hours.length, 24);
  assert.equal(hours[0], 1);
  assert.equal(hours[1], 2);
  assert.equal(hours[2], 0);
});

test("hourlyEnergy tolerates a counter reset", () => {
  const points = [
    { t: DAY_START - HOUR, v: 500 },
    { t: DAY_START + HOUR, v: 2 }, // reset during hour 0
  ];
  const hours = helpers.hourlyEnergy(points, DAY_START);
  assert.equal(hours[0], 2);
});

test("todayDelta uses midnight baseline and latest value", () => {
  const points = [
    { t: DAY_START - 2 * HOUR, v: 40 },
    { t: DAY_START + HOUR, v: 41.5 },
    { t: DAY_START + 5 * HOUR, v: 44 },
  ];
  assert.equal(helpers.todayDelta(points, DAY_START), 4);
  assert.equal(helpers.todayDelta([], DAY_START), null);
});

test("todayDelta handles reset and missing midnight point", () => {
  assert.equal(
    helpers.todayDelta(
      [
        { t: DAY_START + HOUR, v: 10 },
        { t: DAY_START + 2 * HOUR, v: 12 },
      ],
      DAY_START
    ),
    2
  );
});

test("projectToday scales by elapsed day, declines early", () => {
  assert.equal(
    helpers.projectToday(6, DAY_START + 12 * HOUR, DAY_START),
    12
  );
  assert.equal(
    helpers.projectToday(0.1, DAY_START + 10 * 60000, DAY_START),
    null
  );
  assert.equal(helpers.projectToday(null, DAY_START + 12 * HOUR, DAY_START), null);
});

test("minMax over power points", () => {
  assert.deepEqual(
    helpers.minMax([{ v: 560 }, { v: 2497 }, { v: 900 }]),
    { min: 560, max: 2497 }
  );
  assert.deepEqual(helpers.minMax([]), { min: null, max: null });
});

test("discoverEntities finds one device group and channels", () => {
  const states = {};
  for (const suffix of [
    "total_power",
    "total_current",
    "average_voltage",
    "average_power_factor",
    "energy_imported",
    "energy_exported",
    "total_energy",
    "channel_1_power",
    "channel_1_voltage",
    "channel_2_power",
  ]) {
    states[`sensor.eyedro_${suffix}`] = { state: "1", attributes: {} };
  }
  const found = helpers.discoverEntities(states, {});
  assert.equal(found.total_power, "sensor.eyedro_total_power");
  assert.equal(found.energy_imported, "sensor.eyedro_energy_imported");
  assert.equal(found.channels.length, 2);
  assert.equal(found.channels[0].power, "sensor.eyedro_channel_1_power");
});

test("discoverEntities honours prefix and overrides for two devices", () => {
  const states = {};
  for (const prefix of ["sensor.grid_", "sensor.solar_"]) {
    for (const suffix of ["total_power", "energy_imported"]) {
      states[prefix + suffix] = { state: "1", attributes: {} };
    }
  }
  const byPrefix = helpers.discoverEntities(states, {
    entity_prefix: "sensor.solar_",
  });
  assert.equal(byPrefix.total_power, "sensor.solar_total_power");

  const byOverride = helpers.discoverEntities(states, {
    entities: { total_power: "sensor.solar_total_power" },
  });
  assert.equal(byOverride.total_power, "sensor.solar_total_power");
  assert.equal(byOverride.energy_imported, "sensor.solar_energy_imported");
});

test("fmt shows Unavailable, never a fake zero", () => {
  assert.equal(helpers.fmt(null, 2), "Unavailable");
  assert.equal(helpers.fmt("unavailable", 2), "Unavailable");
  assert.equal(helpers.fmt(0, 2), "0.00");
});

test("statistics: hourly bars, today total, demand from 5-min rows", () => {
  const rows = helpers.parseStatistics([
    { start: DAY_START, change: 0.5, min: 100, max: 900 },
    { start: DAY_START + 30 * 60000, change: 0.25, min: 200, max: 1200 },
    { start: DAY_START + HOUR, change: 1.0, min: 300, max: 2497 },
    { start: new Date(DAY_START + 2 * HOUR).toISOString(), change: null },
    { bogus: true },
  ]);
  assert.equal(rows.length, 4);
  const hours = helpers.hourlyFromStatistics(rows, DAY_START);
  assert.equal(hours[0], 0.75);
  assert.equal(hours[1], 1.0);
  assert.equal(helpers.todayFromStatistics(rows), 1.75);
  assert.deepEqual(helpers.demandFromStatistics(rows), { min: 100, max: 2497 });
  assert.equal(helpers.todayFromStatistics([]), null);
});
