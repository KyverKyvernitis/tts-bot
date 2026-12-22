import assert from "node:assert/strict";
import test from "node:test";
import { Long } from "mongodb";
import { effectiveGuild, guildFields, publication } from "../src/services/dashboardPublication.js";
import { defaultBirthdayDoc, defaultGuildDoc, defaultWelcomeDoc } from "../src/config/dashboardDocumentDefaults.js";
import { planDashboardUpdates } from "../src/services/dashboardConfigModel.js";

const id = "123456789012345678";

test("materializa só os caminhos ausentes sem mutar o legado nem converter BSON em JSON", () => {
  const channel = Long.fromString(id);
  const legacy = { tickets: { panel: { channel, label: "original" } } };
  const fields = { "tickets.panel.label": "novo", "tickets.panel.visible": true, "tts_defaults.rate": "+5%" };
  const { values, guards } = guildFields(fields, { tts_defaults: {} }, legacy);
  assert.deepEqual(guards, { tickets: { $exists: false }, tts_defaults: { $exists: true, $eq: {} } });
  assert.deepEqual(values, { tickets: { panel: { channel, label: "novo", visible: true } }, "tts_defaults.rate": "+5%" });
  assert.equal(values.tickets.panel.channel, channel);
  assert.deepEqual(legacy.tickets.panel, { channel, label: "original" });
  assert.deepEqual(guildFields(fields, undefined, legacy).values.tts_defaults, { rate: "+5%" });
  assert.deepEqual(guildFields(fields, { tickets: null }, {}).guards.tickets, { $exists: true, $eq: null });
});

function write(guild: Record<string, unknown>, updates: Record<string, unknown>) {
  const docs = { guild: { ...defaultGuildDoc(id), ...guild }, birthday: defaultBirthdayDoc(id), welcome: defaultWelcomeDoc(id) };
  const plan = planDashboardUpdates(docs, updates);
  return { ...guild, ...publication(guild, plan).fields };
}

test("o mapa cumulativo distingue desligar e religar de duas gravações ligadas", () => {
  const start = { dashboard_revision: 7, tts_enabled: true };
  const off = write(start, { "tts.enabled": false });
  const again = write(off, { "tts.enabled": false });
  const on = write(again, { "tts.enabled": true });
  assert.deepEqual([off, again, on].map(row => row.tts_last_disabled_revision), [8, 8, 8]);
  const never = write(write(start, { "tts.enabled": true }), { "tts.enabled": true });
  assert.equal(never.tts_last_disabled_revision, 0);
  const calendar = write(on, { "general.timezone": "UTC" });
  assert.deepEqual({ ...calendar.dashboard_section_revisions }, { tts: 10, general: 11, birthday: 11 });
  assert.deepEqual(calendar.dashboard_changed_sections, ["general", "birthday"]);
  assert.equal(calendar.tts_last_disabled_revision, 8);
  const first = write(start, { "birthday.announce_hour": 9 });
  assert.deepEqual({ ...first.dashboard_section_revisions }, { birthday: 8 });
  assert.equal(first.tts_last_disabled_revision, undefined);
});

test("configuração legada só completa o estado antes do primeiro carimbo TTS", () => {
  const fromLegacy = effectiveGuild({ dashboard_revision: 7 }, { tts_enabled: false });
  const off = write(fromLegacy, { "tts.rate": "+5%" });
  assert.equal(off.tts_enabled, false);
  assert.equal(off.tts_last_disabled_revision, 0);
  assert.equal(effectiveGuild({ tts_enabled: true }, { tts_enabled: false }).tts_enabled, true);
  assert.equal(effectiveGuild({ tts_enabled: true }, off).tts_enabled, false);
  assert.throws(() => effectiveGuild({ ...off, tts_enabled: undefined }, { tts_enabled: false }), /invalid_revision/);
});

test("uma marca inválida ou revisão inexata não pode ser substituída silenciosamente", () => {
  const off = write({ dashboard_revision: 7 }, { "tts.enabled": false });
  for (const bad of [
    { dashboard_revision: -1 }, { dashboard_revision: 8.5 }, { dashboard_revision: null },
    { dashboard_revision: Number.MAX_SAFE_INTEGER }, { dashboard_section_revisions: null },
    { dashboard_section_revisions: { tts: 7 } }, { dashboard_section_revisions: { tts: 9 } },
    { dashboard_changed_sections: ["general"] }, { tts_last_disabled_revision: 9 },
    { tts_last_disabled_revision: undefined }, { tts_enabled: "false" }, { tts_enabled: true },
  ]) assert.throws(() => write({ ...off, ...bad }, { "tts.enabled": true }), /invalid_revision/);
  const large = write({ dashboard_revision: 2147483647 }, { "tts.enabled": false });
  for (const n of [large.dashboard_revision, large.dashboard_section_revisions.tts, large.tts_last_disabled_revision]) {
    assert.equal(n.toBigInt(), 2147483648n);
  }
});

test("512 históricos de gravação preservam todos os 5120 intervalos de observação do corte", () => {
  const actions = [
    { "tts.enabled": true }, { "tts.enabled": false }, { "birthday.announce_hour": 9 },
    { "tts.enabled": false, "general.timezone": "UTC", "birthday.announce_hour": 10 },
  ];
  let intervals = 0;
  for (const enabled of [true, false]) {
    for (let code = 0; code < 256; code++) {
      let state: Record<string, unknown> = { dashboard_revision: 7, tts_enabled: enabled };
      const states = [enabled];
      for (let step = 0; step < 4; step++) {
        const action = actions[(code >> (2 * step)) & 3];
        state = write(state, action);
        states.push(action["tts.enabled"] ?? states[step]);
        assert.equal(state.tts_enabled, states[step + 1]);
        assert.equal(state.dashboard_revision, step + 8);
        for (let from = 0; from <= step; from++) {
          const cut = states.slice(from + 1).some((v, i) => !v && states[from + i]);
          assert.equal(Number(state.tts_last_disabled_revision ?? 0) > 7 + from, cut);
          intervals++;
        }
      }
    }
  }
  assert.equal(intervals, 5120);
});
