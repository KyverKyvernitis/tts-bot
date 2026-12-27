import assert from "node:assert/strict";
import test from "node:test";
import { Long } from "mongodb";
import { mongoLab } from "./mongoLab.js";

const base = Long.fromString("123456789012345678");
const allow = async () => {};
const noId = { projection: { _id: 0 } };
const formats = [{}, { type: null }, { type: "" }];
const preferences = { voice: "herdada", pitch: "+7Hz", language: "pt-BR", rate: "+0%" };

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(`${mode} lê o legado do bot e preserva a voz ao editar somente a velocidade`, async t => {
    const lab = await mongoLab(replica);
    t.after(lab.close);
    const cases = [];
    for (const format of formats) {
      for (const owner of [{}, { user_id: null }]) {
        const guild_id = base.add(cases.length);
        const id = guild_id.toString();
        const typed = {
          type: "guild", guild_id, bot_prefix: "!", dashboard_revision: 7,
          dashboard_section_revisions: { tts: 7 }, tts_last_disabled_revision: 3,
          tts_enabled: true, tts_voice_channel_id: 422, tts_voice_session_id: "original",
        };
        const legacy = {
          ...format, ...owner, guild_id, bot_prefix: "$", atts_prefix: "?", tts_prefix: "+",
          tts_defaults: preferences,
        };
        const rows = [{ ...typed }, { ...legacy }];
        await lab.coll.insertMany(cases.length % 2 ? rows.reverse() : rows);
        const ctx = await lab.service.getCommandContext(id);
        assert.equal(ctx.prefixes.bot_prefix, "!");
        assert.equal(ctx.prefixes.atts_prefix, "?");
        assert.equal(ctx.prefixes.gtts_prefix, "+");
        for (const value of ["?", "+"]) {
          await assert.rejects(lab.service.updateSettings(id, { "general.bot_prefix": value }, allow),
            { code: "invalid_setting", fieldId: "general.bot_prefix" });
        }
        assert.deepEqual(await lab.coll.findOne({ guild_id, type: "guild" }, noId), typed);
        const result = await lab.service.updateSettings(id, { "tts.rate": "+7%" }, allow);
        assert.equal(result.revision, 8);
        assert.equal(result.values["tts.voice"], preferences.voice);
        assert.equal(result.values["tts.atts_prefix"], "?");
        cases.push({ id, guild_id, legacy });
      }
    }
    await lab.restart();
    for (const { id, guild_id, legacy } of cases) {
      const row = await lab.coll.findOne({ guild_id, type: "guild" });
      assert.deepEqual(row?.tts_defaults, { ...preferences, rate: "+7%" });
      assert.deepEqual(row?.dashboard_section_revisions, { tts: 8 });
      assert.equal(row?.tts_last_disabled_revision, 3);
      assert.equal(row?.tts_voice_channel_id, 422);
      assert.equal(row?.tts_voice_session_id, "original");
      assert.deepEqual(await lab.coll.findOne({ guild_id, type: { $ne: "guild" } }, noId), legacy);
      const view = await lab.service.getSettings(id);
      assert.equal(view.values["tts.voice"], preferences.voice);
      assert.equal(view.values["tts.gtts_prefix"], "+");
    }
  });
}

test("replaneja com o legado se o bot remover a preferência tipada antes da publicação", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  const typed = { guild_id: base, type: "guild" };
  await lab.coll.insertMany([
    { ...typed, atts_prefix: "%", gtts_prefix: null, dashboard_revision: 7 },
    { guild_id: base, type: "", atts_prefix: "?", tts_prefix: "+" },
  ]);
  const id = base.toString();
  assert.equal((await lab.service.getCommandContext(id)).prefixes.gtts_prefix, ".");
  let checks = 0;
  await assert.rejects(lab.service.updateSettings(id, { "general.bot_prefix": "?" }, async () => {
    if (++checks === 1) await lab.coll.updateOne(typed, { $unset: { atts_prefix: "" } });
  }), { code: "invalid_setting" });
  assert.equal(checks, 1);
  assert.deepEqual(await lab.coll.findOne(typed, noId), { ...typed, gtts_prefix: null, dashboard_revision: 7 });
});

test("exclui perfis e recusa origens ambíguas ou tipos em array sem gravar", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  const id = base.toString();
  const rows = () => lab.coll.find({ guild_id: base }).sort({ _id: 1 }).toArray();
  await lab.coll.insertMany(formats.map(f => ({ ...f, guild_id: base, user_id: 12, atts_prefix: "?" })));
  const result = await lab.service.updateSettings(id, { "general.bot_prefix": "?" }, allow);
  assert.equal(result.revision, 1);
  for (const types of [[null, ""], [[null]], [[""]]]) {
    await lab.coll.insertMany(types.map(type => ({ guild_id: base, type, atts_prefix: "+" })));
    const before = await rows();
    await assert.rejects(lab.service.updateSettings(id, { "tts.rate": "+7%" }, allow), /invalid_revision/);
    assert.deepEqual(await rows(), before);
    await lab.coll.deleteMany({ type: { $ne: "guild" }, user_id: null });
  }
});

test("prefixos configuráveis do bot só substituem valores ausentes, vazios ou nulos", async t => {
  const lab = await mongoLab(false);
  t.after(lab.close);
  const keys = ["TTS_ATTS_PREFIX", "TTS_PIPER_EXPERIMENT_PREFIX", "TTS_TETO_PREFIX"];
  const original = keys.map(key => process.env[key]);
  t.after(() => keys.forEach((key, i) => {
    if (original[i] === undefined) delete process.env[key];
    else process.env[key] = original[i];
  }));
  process.env.TTS_ATTS_PREFIX = " ? ";
  process.env.TTS_PIPER_EXPERIMENT_PREFIX = "$";
  process.env.TTS_TETO_PREFIX = "+";
  for (const [i, attrs] of [{}, { atts_prefix: null, teto_prefix: "" }].entries()) {
    const guild_id = base.add(i);
    await lab.coll.insertOne({ guild_id, type: "guild", ...attrs });
    for (const value of ["?", "+"]) {
      await assert.rejects(lab.service.updateSettings(guild_id.toString(), { "general.bot_prefix": value }, allow),
        { code: "invalid_setting" });
    }
  }
  delete process.env.TTS_ATTS_PREFIX;
  assert.equal((await lab.service.getCommandContext(base.toString())).prefixes.atts_prefix, "$");
  await lab.coll.updateOne({ guild_id: base }, { $set: { atts_prefix: "%", teto_prefix: "'" } });
  const saved = await lab.service.updateSettings(base.toString(), { "general.bot_prefix": "$" }, allow);
  assert.equal(saved.values["tts.atts_prefix"], "%");
  assert.equal(saved.values["tts.teto_prefix"], "'");
});
