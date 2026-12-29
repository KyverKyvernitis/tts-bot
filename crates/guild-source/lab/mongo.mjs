// Execute de dashboard/backend com node --import tsx. Veja o README do pacote.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import test from "node:test";
import { mongoLab } from "../../../dashboard/backend/tests/integration/mongoLab.ts";

const require = createRequire(new URL("../../../dashboard/backend/package.json", import.meta.url));
const { Long } = require("mongodb");
const bin = resolve(process.argv[2]);
const central = process.argv[3] === "--central";
const id = "9007199254740993";
const other = "9007199254740992";
const bad = "9007199254740994";
const long = value => Long.fromString(value);
const allow = async () => {};
const options = { encoding: "utf8", timeout: 15000 };
const typed = key => ({
  guild_id: long(key), type: "guild", bot_prefix: "!", dashboard_revision: 7,
  dashboard_section_revisions: { tts: 7 }, tts_enabled: true, tts_last_disabled_revision: 0,
  tts_voice_channel_id: long("9007199254740995"), tts_voice_session_id: "nova",
});

// Inspecione a cópia parseada, mas envie a linha original para não converter
// um Double em inteiro nem arredondar um Long na passagem pelo JavaScript.
const sourceLines = new WeakMap();

function event(port, key, op = "observe") {
  const out = execFileSync(resolve(bin, "guild-source"), ["--port", port, op, key], options);
  assert.equal(out.split("\n").length, 2);
  const row = JSON.parse(out);
  sourceLines.set(row, out);
  assert.equal(row.op, op);
  assert.equal(row.guild_id, key);
  assert(row.records.every(r => r.guild_id === key && !("_id" in r)));
  return row;
}

function command(content, event_id) {
  return { op: "command", guild_id: id, command: {
    bot_id: "10", actor_id: "11", channel_id: "12", event_id, utility: true,
    now_ms: 3, deadline_ms: 10, input: { kind: "message", content },
  } };
}

// Um processo por histórico. Cada linha inclui a expectativa de domínio,
// além do estado a verificar antes que a operação seguinte possa ocultá-lo.
function compare({ initial, control, invalid, refresh, off, on, final, restored }, skip) {
  const steps = [];
  const add = (input, state = {}, result = {}, error) => steps.push({ input, state, result, error });
  const action = (op, token, key = id) => ({ guild_id: key, op, token });
  const admit = (key, tokens) => ({ guild_id: key, op: "admit",
    entries: tokens.map(token => ({ token, group: String(token), signature: String(token) })) });
  add(initial, { revision: 7, voice_ready: true });
  add(command("!ping", "41"), {}, { route: "ping" });
  add(invalid, { revision: 7 }, {}, "invalid_document");
  add(command("!ping", "44"), {}, { route: "ping" });
  add(refresh, { revision: 7, tts_revision: 7 });
  add(command("!ping", "42"), {}, {}, "unsupported");
  add(command("?help", "43"), {}, { route: "help" });
  add(control, { revision: 7, voice_ready: true });
  add(admit(other, [2]));
  add(action("reserve", undefined, other));
  add(action("prepared", 2, other), { reserved: 2 });
  add(admit(id, [1, 2, 3]));
  add(action("reserve"), {}, { token: 1 });
  add(action("prepared", 1));
  add(action("first_frame", 1), { playing: 1 });
  add(action("reserve"), {}, { token: 2 });
  // next inclui a reserva. O descarte abaixo precisa contabilizar também C na fila.
  add(action("prepared", 2), { playing: 1, reserved: 2, next: 2 });
  const cut = { playing: 1, reserved: null, next: null, discarded: [2, 3] };
  if (!skip) add(off, { ...cut, revision: 8, voice_ready: false }, { new_receipts: 1 });
  add(on, { ...cut, revision: 9, voice_ready: true }, { new_receipts: 1 });
  add(final, { ...cut, revision: final.records.find(r => r.type === "guild").dashboard_revision,
    tts_revision: 9, voice_ready: true });
  add(restored, { ...cut, tts_revision: 9 }, { new_receipts: 0 });
  add(action("first_frame", 2), cut, {}, "stale_token");
  add(admit(id, [4]), { next: 4 });
  // O primeiro aviso observado pode ser o da 9, mesmo se o corte for o da 8.
  for (const op of ["deliver", "confirm", "deliver", "confirm"]) {
    add({ guild_id: id, op, revision: skip ? 9 : 8 },
      { ...cut, next: 4 }, op === "deliver" ? { discarded_count: 2 } : {});
  }
  add(action("first_frame", 2, other), { playing: 2, discarded: [], revision: 7 });
  const input = steps.map(s => sourceLines.get(s.input) ?? JSON.stringify(s.input) + "\n").join("");
  const out = execFileSync(resolve(bin, "bot"), ["--replay"], { ...options, input });
  const replies = out.trimEnd().split("\n").map(line => JSON.parse(line));
  assert.equal(replies.length, steps.length);
  steps.forEach(({ input, state, result, error }, i) => {
    const r = replies[i];
    const label = JSON.stringify({ skip, i, input, r });
    assert.equal(r.guild_id, input.guild_id, label);
    assert.equal(r.ok, error === undefined, label);
    assert.equal(r.error, error, label);
    for (const [k, v] of Object.entries(state)) assert.deepEqual(r.state[k], v, label);
    for (const [k, v] of Object.entries(result)) assert.deepEqual(r.result[k], v, label);
  });
  return steps.length;
}

for (const replica of [false, true]) {
  test(replica ? "replica set" : "standalone", async t => {
    const lab = await mongoLab(replica);
    const port = new URL(lab.options.mongoUri).port;
    const rows = () => lab.coll.find({}).sort({ _id: 1 }).toArray();
    try {
      // Apenas fixtures e a simulação de campos de propriedade do bot
      // usam a coleção diretamente. Configurações são editadas pelo painel.
      const guild_id = long(id);
      const key = { guild_id, type: "guild" };
      await lab.coll.insertMany([
        { guild_id, tts_defaults: { voice: "herdada" } }, typed(id), typed(other),
        { guild_id, type: "user", user_id: Long.ONE, tts_enabled: false },
        { guild_id, user_id: Long.ONE, bot_prefix: "ignorar" },
        { guild_id, type: "birthday_config", announce_hour: 8 },
        // $in também casa com elementos de array. A linha inválida e o
        // indício posterior precisam chegar juntos ao consumidor.
        { guild_id: long(bad), type: ["guild"] },
        { ...typed(bad), dashboard_revision: null, tts_enabled: false,
          dashboard_section_revisions: { tts: 8 }, tts_last_disabled_revision: 8 },
      ]);
      const before = await rows();
      const initial = event(port, id);
      const control = event(port, other);
      const malformed = event(port, bad);
      assert.equal(malformed.records.length, 2);
      assert(malformed.records.some(r => Array.isArray(r.type)));
      assert(malformed.records.some(r => r.dashboard_revision === null && r.tts_last_disabled_revision === 8));
      assert.equal(control.records.length, 1);
      assert.equal(initial.records.length, 2);
      const legacy = initial.records.find(r => !("type" in r));
      assert.equal(legacy.tts_defaults.voice, "herdada");
      assert(!("tts_last_disabled_revision" in legacy));
      assert.equal(initial.records.find(r => r.type === "guild").tts_last_disabled_revision, 0);
      for (const name of central ? ["probe", "central"] : ["probe"]) {
        const out = execFileSync(resolve(bin, "examples", name), [port, id, bad], options);
        assert.equal(out, "ok\n");
      }
      assert.deepEqual(await rows(), before);

      // O UUID deve ser textual. Um Long inválido não pode virar texto válido,
      // nem permitir a alteração parcial do prefixo.
      await lab.coll.updateOne(key, { $set: { bot_prefix: "#", tts_voice_session_id: long("5") } });
      const invalid = event(port, id, "refresh");
      assert.equal(invalid.records.find(r => r.type === "guild").tts_voice_session_id, 5);
      // O bot gravou e não recebeu a resposta. Reler a sessão na mesma revisão.
      await lab.coll.updateOne(key, { $set: { bot_prefix: "?", tts_voice_session_id: "seguinte" } });
      const refresh = event(port, id, "refresh");
      const changed = refresh.records.find(r => r.type === "guild");
      assert.equal(changed.dashboard_revision, 7);
      assert.equal(changed.tts_voice_session_id, "seguinte");
      assert.equal(changed.tts_voice_channel_id, "9007199254740995");
      const update = (field, val) => lab.service.updateSettings(id, { [field]: val }, allow);
      assert.equal((await update("tts.enabled", false)).revision, 8);
      const off = event(port, id);
      assert.equal((await update("tts.enabled", true)).revision, 9);
      const on = event(port, id);
      const persisted = on.records.find(r => r.type === "guild");
      assert.equal(persisted.tts_last_disabled_revision, 8);
      assert.equal(persisted.tts_enabled, true);
      if (replica) {
        assert.equal((await update("birthday.announce_hour", 9)).revision, 10);
      } else {
        const snapshot = await rows();
        await assert.rejects(update("birthday.announce_hour", 9), { code: "transaction_unavailable" });
        assert.deepEqual(await rows(), snapshot);
      }
      const final = event(port, id);
      const doc = final.records.find(r => r.type === "guild");
      assert.equal(doc.dashboard_revision, replica ? 10 : 9);
      assert.equal(doc.dashboard_section_revisions.tts, 9);
      if (replica) assert.equal(doc.dashboard_section_revisions.birthday, 10);
      const saved = await rows();
      await lab.restart();
      const restored = event(port, id);
      assert.deepEqual(restored, final);
      assert.deepEqual(event(port, other), control);
      assert.deepEqual(await rows(), saved);
      const history = { initial, control, invalid, refresh, off, on, final, restored };
      const counts = [false, true].map(skip => compare(history, skip));
      t.diagnostic(JSON.stringify({ central, steps: counts, revision: doc.dashboard_revision,
        discarded: [2, 3], reissued: 2, restart: true }));
    } finally {
      await lab.close();
    }
    const lost = spawnSync(resolve(bin, "guild-source"), ["--port", port, "observe", id], options);
    assert.ifError(lost.error);
    assert.equal(lost.status, 1);
    assert.equal(lost.stdout, "");
    assert.match(lost.stderr, /Unavailable/);
  });
}
