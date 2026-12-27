// OSAKA_TEST_MONGOD=/caminho/mongod node --import tsx --test tests/integration/dashboard-publication-mongo.test.ts
import assert from "node:assert/strict";
import test from "node:test";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { writeFile } from "node:fs/promises";
import { Long, ClientSession, MongoServerError } from "mongodb";
import { mongoLab } from "./mongoLab.js";

const id = "123456789012345678";
const guild_id = Long.fromString(id);
const other = { guild_id: Long.fromString("123456789012345679"), type: "guild", dashboard_revision: 23, tts_enabled: true };
const guild = { type: "guild", guild_id };
const birthday = { type: "birthday_config", guild_id };
const allow = async () => {};
const off = { "tts.enabled": false };
const mixed = { ...off, "general.timezone": "UTC", "birthday.announce_hour": 9 };
const initial = { ...guild, dashboard_revision: 7, tts_enabled: true, timezone: "America/Sao_Paulo", bot_prefix: "!" };
const noId = { projection: { _id: 0 } };
type Lab = Awaited<ReturnType<typeof mongoLab>>;

async function seed(lab: Lab) {
  await lab.coll.insertMany([{ ...initial }, { ...birthday, announce_hour: 8 }, { ...other }]);
  await lab.coll.createIndex({ guild_id: 1, type: 1 }, { unique: true, partialFilterExpression: { type: "guild" } });
  await lab.coll.createIndex({ guild_id: 1, user_id: 1, type: 1 }, { unique: true });
}

async function unchanged(lab: Lab) {
  assert.deepEqual(await lab.coll.findOne(guild, noId), initial);
  assert.deepEqual(await lab.coll.findOne(birthday, noId), { ...birthday, announce_hour: 8 });
  assert.deepEqual(await lab.coll.findOne({ guild_id: other.guild_id }, noId), other);
}

test("standalone recusa lote multidocumento, revalida conflitos e preserva o corte", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  await seed(lab);
  await assert.rejects(lab.service.updateSettings(id, mixed, allow), /transaction_unavailable/);
  await unchanged(lab);

  let checks = 0;
  const result = await lab.service.updateSettings(id, { "tts.enabled": true }, async () => {
    if (++checks === 1) {
      const saved = await lab.service.updateSettings(id, off, allow);
      assert.equal(saved.revision, 8);
      assert.equal(saved.values["tts.enabled"], false);
    }
  });
  assert.equal(checks, 2);
  assert.equal(result.revision, 9);
  assert.equal(result.values["tts.enabled"], true);
  assert.equal((await lab.coll.findOne(guild))?.tts_last_disabled_revision, 8);

  checks = 0;
  await assert.rejects(lab.service.updateSettings(id, off, async () => {
    if (++checks === 1) await lab.service.updateSettings(id, { "tts.rate": "+5%" }, allow);
    else throw new Error("revogada");
  }), /revogada/);
  assert.equal(checks, 2);
  await lab.restart();
  const current = await lab.coll.findOne(guild);
  assert.equal(current?.dashboard_revision, 10);
  assert.equal(current?.tts_last_disabled_revision, 8);
  assert.equal(current?.tts_enabled, true);
  assert.equal(current?.tts_defaults.rate, "+5%");
  assert.equal(current?.bot_prefix, "!");
  assert.deepEqual(await lab.coll.findOne({ guild_id: other.guild_id }, noId), other);

  const newId = "123456789012345699";
  const created = await Promise.all([false, true].map(value =>
    lab.service.updateSettings(newId, { "tts.enabled": value }, allow)));
  assert.deepEqual(created.map(c => c.revision).sort(), [1, 2]);
  assert.equal(await lab.coll.countDocuments({ guild_id: Long.fromString(newId) }), 1);

  const legacyId = "123456789012345612";
  const key = Long.fromString(legacyId);
  await lab.coll.insertMany([
    { guild_id: key, tts_enabled: false },
    { type: "guild", guild_id: key, dashboard_revision: 7 },
    { guild_id: key, user_id: Long.ONE, tts_enabled: true },
  ]);
  const saved = await lab.service.updateSettings(legacyId, { "tts.rate": "+5%" }, allow);
  assert.equal(saved.values["tts.enabled"], false);
  const raw = await lab.coll.findOne({ type: "guild", guild_id: key });
  assert.equal(raw?.tts_enabled, false);
  assert.equal(raw?.tts_last_disabled_revision, 0);
  assert.equal(raw?.dashboard_section_revisions.tts, 8);
});

test("replica set aborta erros, repete apenas o conflito e publica a imagem inteira", async t => {
  const lab = await mongoLab(true);
  t.after(lab.close);
  await seed(lab);
  for (const rejected of ["guild", "birthday_config"]) {
    await lab.db.command({ collMod: "settings", validator: { type: { $ne: rejected } } });
    await assert.rejects(lab.service.updateSettings(id, mixed, allow), { code: 121 });
    await unchanged(lab);
  }
  await lab.db.command({ collMod: "settings", validator: {} });
  await lab.restart();
  await unchanged(lab);
  let checks = 0;
  await assert.rejects(lab.service.updateSettings(id, mixed, async () => {
    if (++checks === 1) await lab.service.updateSettings(id, { "tts.rate": "+5%" }, allow);
    else throw new Error("revogada");
  }), /revogada/);
  assert.equal(checks, 2);
  assert.equal((await lab.coll.findOne(guild))?.dashboard_revision, 8);
  assert.equal((await lab.coll.findOne(guild))?.tts_enabled, true);
  assert.equal((await lab.coll.findOne(birthday))?.announce_hour, 8);

  // Perda da primeira resposta ao commit. Deve repetir só o commit.
  const commit = ClientSession.prototype.commitTransaction;
  let commits = 0;
  t.mock.method(ClientSession.prototype, "commitTransaction", async function(this: ClientSession) {
    await commit.call(this);
    if (++commits === 1) throw new MongoServerError({
      message: "ack perdido", errorLabels: ["UnknownTransactionCommitResult"],
    });
  });
  checks = 0;
  const saved = await lab.service.updateSettings(id, mixed, async () => { checks++; });
  assert.equal(saved.revision, 9);
  assert.equal(checks, 1);
  assert.equal(commits, 2);
  await lab.restart();
  const raw = await lab.coll.findOne(guild);
  assert.equal(raw?.dashboard_revision, 9);
  assert.deepEqual(raw?.dashboard_section_revisions, { tts: 9, general: 9, birthday: 9 });
  assert.equal(raw?.tts_enabled, false);
  assert.equal(raw?.tts_last_disabled_revision, 9);
  assert.equal(raw?.timezone, "UTC");
  assert.equal((await lab.coll.findOne(birthday))?.announce_hour, 9);
  assert.deepEqual(await lab.coll.findOne({ guild_id: other.guild_id }, noId), other);
});

test("matar o escritor entre documentos mantém a imagem anterior no reinício", async t => {
  const lab = await mongoLab(true);
  t.after(lab.close);
  await seed(lab);
  const writer = spawn(process.execPath, ["--import", "tsx", "tests/integration/holdPublication.ts"], {
    stdio: ["ignore", "ignore", "inherit", "ipc"],
  });
  const exited = once(writer, "exit");
  try {
    writer.send({ options: lab.options, id, updates: mixed });
    const [msg] = await Promise.race([once(writer, "message", { signal: AbortSignal.timeout(15000) }), exited]);
    assert.equal(msg, "guild-staged");
    await unchanged(lab);
    const values = (await lab.service.getSettings(id)).values;
    assert.equal(values["tts.enabled"], true);
    assert.equal(values["birthday.announce_hour"], 8);
  } finally {
    if (writer.exitCode === null && writer.signalCode === null) writer.kill("SIGKILL");
    await exited;
  }
  assert.equal(writer.signalCode, "SIGKILL");
  await lab.restart();
  await unchanged(lab);
  const saved = await lab.service.updateSettings(id, mixed, allow);
  assert.equal(saved.revision, 8);
  assert.equal((await lab.coll.findOne(guild))?.tts_last_disabled_revision, 8);
  assert.equal((await lab.coll.findOne(birthday))?.announce_hour, 9);
});

test("leitor Rust pode comparar as imagens reais após reiniciar o banco", async t => {
  const lab = await mongoLab(true);
  t.after(lab.close);
  const on = { "tts.enabled": true };
  const calendar = { "birthday.announce_hour": 9 };
  const histories = [
    ["same", [on, on]],
    ["skip-8", [off, on]],
    ["birthday-after-cut", [off, calendar]],
    ["repeat-off", [off, off]],
    ["birthday", [calendar]],
    ["mixed", [mixed]],
    ["mixed-on", [mixed, on]],
    ["timezone", [{ "general.timezone": "UTC" }]],
    ["welcome", [{ "welcome.enabled": false, "birthday.announce_hour": 9 }]],
  ] as const;
  await seed(lab);
  for (const [i, [, actions]] of histories.entries()) {
    const key = guild_id.add(i + 10);
    await lab.coll.insertMany([{ ...initial, guild_id: key }, { ...birthday, guild_id: key, announce_hour: 8 }]);
    for (const action of actions) await lab.service.updateSettings(key.toString(), action, allow);
  }
  await lab.restart();
  await unchanged(lab);
  const rows = [];
  for (const [i, [name, actions]] of histories.entries()) {
    const key = guild_id.add(i + 10);
    const doc = await lab.coll.findOne({ ...guild, guild_id: key }, noId);
    const day = await lab.coll.findOne({ ...birthday, guild_id: key }, noId);
    assert(doc && day);
    assert.equal(doc.dashboard_revision, 7 + actions.length);
    assert.equal(day.announce_hour, ["birthday-after-cut", "birthday", "mixed", "mixed-on", "welcome"].includes(name) ? 9 : 8);
    if (name === "welcome") assert.equal((await lab.coll.findOne({ guild_id: key, type: "welcome_config" }))?.enabled, false);
    rows.push({ name, guild: { ...doc, guild_id: doc.guild_id.toString() }, hour: day.announce_hour });
  }
  if (process.env.OSAKA_TEST_EXPORT) {
    await writeFile(process.env.OSAKA_TEST_EXPORT, JSON.stringify(rows) + "\n", { flag: "wx", mode: 0o600 });
  }
});

test("o servidor, a sessão do bot e a revisão sobrevivem a dados concorrentes e inválidos", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  await seed(lab);
  let checks = 0;
  const change = (updates: Record<string,unknown>) => lab.service.updateSettings(id, updates, async () => { checks++; });
  assert.equal((await change({ desconhecido: true })).revision, undefined);
  assert.equal(checks, 0);
  await unchanged(lab);
  await lab.coll.updateOne(guild, { $set: { dashboard_section_revisions: { tts: 7 }, tts_last_disabled_revision: 0 } });
  await assert.rejects(lab.service.updateSettings(id, off, async () => {
    // Uma leitura danificada na mesma revisão não deve perder a evidência do conflito.
    await lab.coll.updateOne(guild, { $set: { tts_last_disabled_revision: 10 } });
  }), /invalid_revision/);
  const broken = await lab.coll.findOne(guild);
  assert.equal(broken?.dashboard_revision, 7);
  assert.equal(broken?.tts_enabled, true);
  assert.equal(broken?.tts_last_disabled_revision, 10);

  await lab.coll.updateOne(guild, { $set: { tts_last_disabled_revision: 0 } });
  await lab.service.updateSettings(id, off, async () => {
    await lab.coll.updateOne(guild, { $set: { bot_prefix: "?", tts_voice_channel_id: Long.fromNumber(422), session: "Y" } });
  });
  const after = await lab.coll.findOne(guild);
  assert.equal(after?.dashboard_revision, 8);
  assert.equal(after?.tts_last_disabled_revision, 8);
  assert.deepEqual([after?.bot_prefix, after?.tts_voice_channel_id, after?.session], ["?", 422, "Y"]);

  const first = Long.fromString("123456789012345663");
  const second = Long.fromString("123456789012345664");
  await lab.coll.insertOne({ type: "guild", guild_id: [first, second], tts_enabled: true });
  await assert.rejects(lab.service.updateSettings(first.toString(), off, allow), /invalid_revision/);
  assert.equal((await lab.coll.findOne({ guild_id: second }))?.tts_enabled, true);
  await assert.rejects(lab.service.updateSettings("18446744073709551617", off, allow), /invalid_guild_id/);
  assert.equal(await lab.coll.countDocuments({ guild_id: Long.ONE }), 0);
  assert.deepEqual(await lab.coll.findOne({ guild_id: other.guild_id }, noId), other);
});

test("dois lotes mistos sobrepostos replanejam a versão perdedora antes de responder", async t => {
  const lab = await mongoLab(true);
  t.after(lab.close);
  await seed(lab);
  let checks = 0;
  const last = await lab.service.updateSettings(id, {
    "tts.enabled": true, "birthday.announce_minute": 15,
  }, async () => {
    if (++checks !== 1) return;
    const first = await lab.service.updateSettings(id, mixed, allow);
    assert.equal(first.revision, 8);
    assert.equal(first.values["tts.enabled"], false);
    assert.equal(first.values["birthday.announce_hour"], 9);
  });
  assert.equal(checks, 2);
  assert.equal(last.revision, 9);
  assert.equal(last.values["tts.enabled"], true);
  assert.equal(last.values["birthday.announce_hour"], 9);
  assert.equal(last.values["birthday.announce_minute"], 15);
  await lab.restart();
  const raw = await lab.coll.findOne(guild);
  const day = await lab.coll.findOne(birthday);
  assert.equal(raw?.dashboard_revision, last.revision);
  assert.deepEqual(raw?.dashboard_section_revisions, { tts: 9, general: 8, birthday: 9 });
  assert.equal(raw?.tts_last_disabled_revision, 8);
  assert.equal(raw?.tts_enabled, true);
  assert.equal(raw?.timezone, "UTC");
  assert.deepEqual([day?.announce_hour, day?.announce_minute], [9, 15]);
  assert.deepEqual(await lab.coll.findOne({ guild_id: other.guild_id }, noId), other);
});

test("a primeira gravação cria campos aninhados e a releitura preserva os irmãos herdados", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  const change = { "tts.rate": "+5%" };
  const first = await lab.service.updateSettings(id, change, allow);
  const inserted = await lab.coll.findOne(guild);
  assert.equal(inserted?.tts_defaults?.rate, "+5%");
  assert.equal(Object.prototype.hasOwnProperty.call(inserted, "tts_defaults.rate"), false);
  assert.equal((await lab.service.getSettings(id)).values["tts.rate"], first.values["tts.rate"]);

  const legacyId = "123456789012345699";
  const key = Long.fromString(legacyId);
  const legacy = { guild_id: key, tts_defaults: { voice: "local", rate: "+1%", language: "pt-BR", extra: guild_id } };
  await lab.coll.insertMany([{ ...legacy }, { type: "guild", guild_id: key, dashboard_revision: 7 }]);
  const saved = await lab.service.updateSettings(legacyId, change, allow);
  await lab.restart();
  const read = await lab.service.getSettings(legacyId);
  assert.equal(saved.values["tts.voice"], "local");
  assert.equal(read.values["tts.voice"], saved.values["tts.voice"]);
  assert.equal(read.values["tts.rate"], "+5%");
  assert.deepEqual((await lab.coll.findOne({ type: "guild", guild_id: key }))?.tts_defaults,
    { ...legacy.tts_defaults, rate: "+5%" });
  assert.deepEqual(await lab.coll.findOne({ guild_id: key, type: { $exists: false } }, noId), legacy);
});

test("se o bot criar a guild ou alterar a voz após a leitura, recalcula sem duplicar a guild", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  // Sem índice composto, a primeira gravação do bot já terá um _id próprio.
  for (const [index, state] of [undefined, {}, { tts_defaults: null }, { tts_defaults: { voice: "antiga" } }].entries()) {
    const key = guild_id.add(Long.fromNumber(index));
    const identity = { type: "guild", guild_id: key };
    await lab.coll.insertOne({ guild_id: key, tts_defaults: { voice: "legada" } });
    if (state) await lab.coll.insertOne({ ...initial, ...identity, ...state });
    let checks = 0;
    const result = await lab.service.updateSettings(key.toString(), { "tts.rate": "+5%" }, async () => {
      if (++checks === 1) {
        await lab.coll.updateOne(identity, { $set: { tts_defaults: { voice: "nova" } } }, { upsert: true });
      }
    });
    assert.equal(checks, 2);
    assert.equal(await lab.coll.countDocuments(identity), 1);
    assert.equal(result.revision, state ? 8 : 1);
    assert.equal(result.values["tts.voice"], "nova");
    assert.deepEqual((await lab.coll.findOne(identity))?.tts_defaults, { voice: "nova", rate: "+5%" });
  }
});

test("revisão exclusiva do legado permite leitura, mas impede a escrita em outro documento", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  const legacy = { guild_id, dashboard_revision: 8, tts_enabled: false,
    tts_last_disabled_revision: 8, dashboard_section_revisions: { tts: 8 } };
  await lab.coll.insertOne({ ...legacy });
  for (const typed of [false, true]) {
    if (typed) await lab.coll.insertOne({ ...guild });
    assert.equal((await lab.service.getSettings(id)).values["tts.enabled"], false);
    await assert.rejects(lab.service.updateSettings(id, { "tts.enabled": true }, allow),
      { code: "legacy_revision_conflict" });
    assert.deepEqual(await lab.coll.findOne(guild, noId), typed ? guild : null);
    assert.deepEqual(await lab.coll.findOne({ guild_id, type: { $exists: false } }, noId), legacy);
  }
  await lab.coll.updateOne(guild, { $set: { dashboard_revision: 9, dashboard_section_revisions: { tts: 9 },
    tts_enabled: true, tts_last_disabled_revision: 8 } });
  const next = await lab.service.updateSettings(id, off, allow);
  assert.equal(next.revision, 10);
  assert.equal((await lab.coll.findOne(guild))?.tts_last_disabled_revision, 10);
});
