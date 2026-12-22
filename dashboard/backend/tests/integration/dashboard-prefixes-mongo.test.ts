import assert from "node:assert/strict";
import test from "node:test";
import { Long } from "mongodb";
import { mongoLab } from "./mongoLab.js";

const id = "123456789012345678";
const guild = { type: "guild", guild_id: Long.fromString(id) };
const initial = { ...guild, dashboard_revision: 7, tts_enabled: true };
const allow = async () => {};

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";

  test(`${mode} recusa colisões com o bot mesmo sem avanço da revisão`, async t => {
    const lab = await mongoLab(replica);
    t.after(lab.close);
    const cases = [
      ["bot_prefix", "tts.atts_prefix", "general.bot_prefix"],
      ["atts_prefix", "general.bot_prefix", "tts.atts_prefix"],
      ["teto_prefix", "general.bot_prefix", "tts.teto_prefix"],
      ["edge_prefix", "general.bot_prefix", "tts.edge_prefix"],
      ["gtts_prefix", "general.bot_prefix", "tts.gtts_prefix"],
      ["tts_prefix", "general.bot_prefix", "tts.gtts_prefix"],
    ] as const;
    const records = [];
    for (const [index, [key, field, changed]] of cases.entries()) {
      const guild_id = guild.guild_id.add(index);
      const identity = { type: "guild", guild_id };
      const row = { ...initial, guild_id, bot_prefix: "!", atts_prefix: "%" };
      await lab.coll.insertOne({ ...row });
      let checks = 0;
      const updates = { [field]: "?", "tts.enabled": false };
      await assert.rejects(lab.service.updateSettings(guild_id.toString(), updates, async () => {
        assert.equal(++checks, 1);
        await lab.coll.updateOne(identity, { $set: { [key]: "?" } });
      }), { code: "invalid_setting", fieldId: field });
      assert.equal(checks, 1);
      records.push({ identity, expected: { ...row, [key]: "?" }, changed });
    }
    await lab.restart();
    for (const { identity, expected, changed } of records) {
      const raw = await lab.coll.findOne(identity, { projection: { _id: 0 } });
      assert.deepEqual(raw, expected);
      const view = await lab.service.getSettings(identity.guild_id.toString());
      assert.equal(view.values[changed], "?");
    }
  });

  test(`${mode} refaz a autorização e devolve os prefixos e a voz da publicação`, async t => {
    const lab = await mongoLab(replica);
    t.after(lab.close);
    await lab.coll.insertOne({ ...initial, tts_prefix: "!", gtts_prefix: null, tts_defaults: { voice: "antiga" } });
    // Nulo usa o padrão. Removido passa a herdar tts_prefix.
    assert.equal((await lab.service.getSettings(id)).values["tts.gtts_prefix"], ".");
    let checks = 0;
    const saved = await lab.service.updateSettings(id, { "general.bot_prefix": "?" }, async () => {
      if (++checks === 1) await lab.coll.updateOne(guild, { $unset: { gtts_prefix: "" } });
    });
    assert.equal(checks, 2);
    assert.equal(saved.revision, 8);
    assert.equal(saved.values["tts.gtts_prefix"], "!");
    assert.equal(saved.values["general.bot_prefix"], "?");
    checks = 0;
    const off = await lab.service.updateSettings(id, { "tts.enabled": false }, async () => {
      if (++checks === 1) await lab.coll.updateOne(guild, { $set: { "tts_defaults.voice": "nova" } });
    });
    assert.equal(checks, 2);
    assert.equal(off.revision, 9);
    assert.equal(off.values["tts.voice"], "nova");
    assert.equal((await lab.coll.findOne(guild))?.tts_last_disabled_revision, 9);
    assert.deepEqual(off.values, (await lab.service.getSettings(id)).values);
  });
}

test("prefixos herdados, revogação e limite de três disputas preservam o estado do bot", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  await lab.coll.insertOne({ guild_id: guild.guild_id, tts_prefix: "!" });
  await lab.coll.insertOne({ ...initial });
  const settings = { "general.bot_prefix": "?" };
  await assert.rejects(lab.service.updateSettings(id, { "general.bot_prefix": "!" }, allow),
    { code: "invalid_setting", fieldId: "general.bot_prefix" });
  let checks = 0;
  await assert.rejects(lab.service.updateSettings(id, settings, async () => {
    if (++checks === 2) throw new Error("revogado");
    await lab.coll.updateOne(guild, { $set: { edge_prefix: "+" } });
  }), /revogado/);
  assert.equal(checks, 2);
  checks = 0;
  await assert.rejects(lab.service.updateSettings(id, settings, async () => {
    await lab.coll.updateOne(guild, { $set: { atts_prefix: String(++checks) } });
  }), { code: "revision_conflict" });
  assert.equal(checks, 3);
  assert.deepEqual(await lab.coll.findOne(guild, { projection: { _id: 0 } }),
    { ...initial, edge_prefix: "+", atts_prefix: "3" });
});

test("a colisão após a leitura da transação também impede a alteração de aniversário", async t => {
  const lab = await mongoLab(true);
  t.after(lab.close);
  await lab.coll.insertOne({ ...initial });
  const updates = { "tts.atts_prefix": "?", "birthday.announce_hour": 9 };
  let checks = 0;
  await assert.rejects(lab.service.updateSettings(id, updates, async () => {
    if (++checks === 1) await lab.coll.updateOne(guild, { $set: { bot_prefix: "?" } });
  }), { code: "invalid_setting", fieldId: "tts.atts_prefix" });
  assert.equal(await lab.coll.countDocuments({ type: "birthday_config" }), 0);
  assert.deepEqual(await lab.coll.findOne(guild, { projection: { _id: 0 } }),
    { ...initial, bot_prefix: "?" });
});
