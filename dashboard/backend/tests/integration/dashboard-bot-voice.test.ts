import assert from "node:assert/strict";
import test from "node:test";
import { Long, type Document } from "mongodb";
import type { Reply, Send } from "./botReplay.js";
import { integrationSkip, withDashboard, type Dashboard } from "./dashboardBotLab.js";

// IDs adjacentes que não devem se confundir na conversão de BSON para JSON.
const direct = "123456789012345678";
const jump = "123456789012345679";
const control = "123456789012345680";
type State = Reply["state"];
const idle: State = {
  revision: 7, tts_revision: 7, tts_enabled: true, voice_ready: true,
  generation: null, playing: null, reserved: null, next: null, discarded: [],
};
const playing = { ...idle, generation: 0, playing: 1, next: 2 };
const prepared = { ...playing, reserved: 2 };
const admitted = { dropped_count: 0, evicted: [] };
const entries = (...tokens: number[]) => tokens.map(token => ({
  token, group: String(token), signature: String(token),
}));

// Conferir também a fila e a revisão em toda recusa, antes da próxima entrada.
function guild(send: Send, guild_id: string) {
  return async (op: string, state: State, fields: Document = {}, result: Document | string = {}) => {
    const reply = await send({ guild_id, op, ...fields });
    const outcome = typeof result === "string" ? { ok: false, error: result } : { ok: true, result };
    assert.deepEqual(reply, { guild_id, state, ...outcome }, `${guild_id} ${op}`);
    return reply.state;
  };
}
type Step = ReturnType<typeof guild>;

function published(result: Awaited<ReturnType<Dashboard["patch"]>>, revision: number, writes = ["guild"]) {
  assert.equal(result.checks, 2);
  assert.equal(result.attempts, writes.length);
  assert.deepEqual(result.writes, writes);
  assert.equal(result.data.revision, revision);
}

async function prepareABC(step: Step, records: Document[]) {
  await step("observe", idle, { records }, { new_receipts: 0 });
  const queued = { ...idle, generation: 0, next: 1 };
  await step("admit", queued, { entries: entries(1, 2, 3) }, admitted);
  await step("reserve", { ...queued, reserved: 1 }, {}, { token: 1 });
  await step("prepared", { ...queued, reserved: 1 }, { token: 1 }, { token: 1 });
  await step("first_frame", playing, { token: 1 }, { token: 1 });
  await step("reserve", prepared, {}, { token: 2 });
  await step("prepared", prepared, { token: 2 }, { token: 2 });
}

async function replayReceipts(step: Step, state: State, skipped: boolean) {
  // O corte pertence à primeira publicação de TTS que o bot viu após a 7.
  // Nem o aniversário na 10 nem as reentregas podem cortar a fala 4.
  for (const revision of [10, 8, 9, 8, 9]) {
    const unknown = revision === 10 || (skipped && revision === 8);
    const discarded_count = revision === (skipped ? 9 : 8) ? 2 : 0;
    await step("deliver", state, { revision }, unknown ? "unknown_receipt" : { discarded_count });
    await step("confirm", state, { revision }, unknown ? "unknown_receipt" : {});
  }
}

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";

  test(`${mode} · 7 → 8 → 9 e 7 → 9 cortam B e C uma vez e preservam A e outra guilda`,
    { skip: integrationSkip }, async () => {
      await withDashboard(replica, async ({ seed, records, patch, read, replay }) => replay(async send => {
        await seed(control);
        const other = guild(send, control);
        const untouched = await records(control);
        await prepareABC(other, untouched);
        const atNine = [];
        for (const id of [direct, jump]) {
          const skipped = id === jump;
          await seed(id);
          const step = guild(send, id);
          await prepareABC(step, await records(id));
          const off = await patch(id, { "tts.enabled": false });
          published(off, 8);
          const eight = await records(id);
          assert.equal(eight[0].tts_last_disabled_revision, 8);
          assert.equal(eight[0].tts_enabled, false);
          const cut = { ...playing, next: null, discarded: [2, 3] };
          if (!skipped) {
            const muted = { ...cut, revision: 8, tts_revision: 8, voice_ready: false, tts_enabled: false };
            await step("observe", muted, { records: eight }, { new_receipts: 1 });
            await step("admit", muted, { entries: entries(4) }, "not_admitted");
            await step("first_frame", muted, { token: 2 }, "stale_token");
          }
          const on = await patch(id, { "tts.enabled": true });
          published(on, 9);
          const nine = await records(id);
          assert.equal(nine[0].tts_last_disabled_revision, 8);
          const active = { ...cut, revision: 9, tts_revision: 9 };
          atNine.push(await step("observe", active, { records: nine }, { new_receipts: 1 }));
          await step("observe", active, { records: nine }, { new_receipts: 0 });
          await step("first_frame", active, { token: 2 }, "stale_token");
          await step("reserve", active, {}, "no_reservation");
          await step("admit", { ...active, next: 4 }, { entries: entries(4) }, admitted);

          // A publicação de aniversário exige dois documentos. Em standalone
          // o fuso da guilda atualiza também o carimbo do aniversário.
          const change = await patch(id, replica ? { "birthday.announce_hour": 9 } : { "general.timezone": "UTC" });
          published(change, 10, replica ? ["guild", "birthday_config"] : ["guild"]);
          assert.equal((await read(id)).values["birthday.announce_hour"], replica ? 9 : 8);
          const ten = await records(id);
          assert.deepEqual(ten[0].dashboard_section_revisions, replica
            ? { tts: 9, birthday: 10 } : { tts: 9, general: 10, birthday: 10 });
          const pending = { ...active, revision: 10, next: 4 };
          await step("observe", pending, { records: ten }, { new_receipts: replica ? 1 : 2 });
          await replayReceipts(step, pending, skipped);
          // Uma leitura atrasada não pode revogar uma nova fala nem criar um recibo.
          await step("observe", pending, { records: eight }, { new_receipts: 0 });
          const ready = { ...pending, playing: null };
          await step("finish", ready, { token: 1 }, { token: 1 });
          await step("reserve", { ...ready, reserved: 4 }, {}, { token: 4 });
          await step("prepared", { ...ready, reserved: 4 }, { token: 4 }, { token: 4 });
          await step("first_frame", { ...ready, playing: 4, next: null }, { token: 4 }, { token: 4 });
          await step("finish", { ...ready, next: null }, { token: 4 }, { token: 4 });
          assert.deepEqual(await records(id), ten);
          await other("status", prepared);
        }
        assert.deepEqual(atNine[0], atNine[1]);
        await other("deliver", prepared, { revision: 9 }, "unknown_receipt");
        await other("confirm", prepared, { revision: 9 }, "unknown_receipt");
        await other("finish", { ...prepared, playing: null }, { token: 1 }, { token: 1 });
        await other("first_frame", { ...playing, playing: 2, next: 3 }, { token: 2 }, { token: 2 });
        assert.deepEqual(await records(control), untouched);
      }));
    });

  test(`${mode} · sessão ou prefixo BSON Long inválido não muda o comando ativo`,
    { skip: integrationSkip }, async () => {
      await withDashboard(replica, async ({ lab, seed, records, replay }) => replay(async send => {
        await seed(direct, { tts_voice_channel_id: Long.fromString(control), tts_voice_session_id: "válida" });
        const step = guild(send, direct);
        await step("observe", idle, { records: await records(direct) }, { new_receipts: 0 });
        // Injetar erros de tipo do lado do bot sem publicar nova revisão do painel.
        const key = { type: "guild", guild_id: Long.fromString(direct) };
        for (const [i, fields] of [
          { bot_prefix: "?", tts_voice_session_id: Long.fromNumber(5) },
          { bot_prefix: Long.fromNumber(44), tts_voice_session_id: "válida" },
        ].entries()) {
          const update = await lab.coll.updateOne(key, { $set: fields });
          assert.equal(update.modifiedCount, 1);
          const raw = await records(direct, "refresh");
          assert.equal(raw[0].tts_voice_channel_id, control);
          assert.equal(typeof raw[0][i ? "bot_prefix" : "tts_voice_session_id"], "number");
          await step("refresh", idle, { records: raw }, "invalid_document");
          await command(step, idle, i * 2 + 1, "!ping", "ping");
          await command(step, idle, i * 2 + 2, fields.bot_prefix + "ping", "unsupported");
        }
        await lab.coll.updateOne(key, { $set: { bot_prefix: "?", tts_voice_session_id: "seguinte" } });
        await step("refresh", idle, { records: await records(direct, "refresh") });
        await command(step, idle, 5, "?help", "help");
      }));
    });

  test(`${mode} · prefixo concorrente, comandos reentregues e perfil estranho`,
    { skip: integrationSkip }, async () => {
      await withDashboard(replica, async ({ lab, seed, records, patch, read, replay }) => replay(async (send, inject) => {
        await seed(direct, { atts_prefix: "%" });
        await seed(control);
        const initial = await records(direct);
        const step = guild(send, direct);
        const other = guild(send, control);
        await prepareABC(step, initial);
        await other("observe", idle, { records: await records(control) }, { new_receipts: 0 });
        await command(step, prepared, 1, "!ping", "ping");
        await command(step, prepared, 1, "!ping", "duplicate");
        await command(step, prepared, 1, "!help", "conflict");
        await command(other, idle, 1, "!ping", "ping");
        await command(step, prepared, 2, "!ping", "denied", false);
        await command(step, prepared, 2, "!ping", "duplicate");

        // Só o escritor simulado do bot troca ! por ?, sem avançar a revisão.
        // O painel não pode publicar a colisão nem a desativação do mesmo lote.
        const rejected = await patch(direct, { "tts.atts_prefix": "?", "tts.enabled": false }, {
          status: 400,
          async authorize(check) {
            if (check === 1) return true;
            assert.equal(check, 2);
            const changed = await lab.coll.findOneAndUpdate({
              type: "guild", guild_id: Long.fromString(direct), dashboard_revision: 7, bot_prefix: "!",
            }, { $set: { bot_prefix: "?" } }, { returnDocument: "after" });
            assert.equal(changed?.bot_prefix, "?");
            return true;
          },
        });
        assert.equal(rejected.data.error, "invalid_setting");
        assert.equal(rejected.data.field, "tts.atts_prefix");
        assert.equal(rejected.checks, 2);
        assert.equal(rejected.attempts, 1);
        assert.deepEqual(rejected.writes, []);
        const concurrent = await records(direct, "refresh");
        assert.deepEqual(concurrent, [{ ...initial[0], bot_prefix: "?" }]);
        assert.equal((await read(direct)).values["general.bot_prefix"], "?");
        await command(step, prepared, 3, "!ping", "ping");
        await command(step, prepared, 4, "!help privado", "help");
        await command(step, prepared, 5, "?ping", "unsupported");
        await command(step, prepared, 6, "?help", "unsupported");
        await step("refresh", prepared, { records: concurrent });
        await command(step, prepared, 5, "?ping", "duplicate");
        await command(step, prepared, 7, "?ping", "ping");
        await command(step, prepared, 8, "?help privado", "help");
        await command(step, prepared, 9, "!ping", "unsupported");
        await command(step, prepared, 10, "!help", "unsupported");
        await command(other, idle, 7, "!ping", "ping");

        const saved = await patch(direct, { "general.bot_prefix": "+" });
        published(saved, 8);
        const updated = { ...prepared, revision: 8 };
        const current = await records(direct);
        await step("observe", updated, { records: current }, { new_receipts: 1 });
        await command(step, updated, 11, "+ping", "ping");
        await command(step, updated, 12, "+help", "help");
        await command(step, updated, 13, "?ping", "unsupported");

        // Perfil com preferência e corte falsos. O lote misto suspende a voz,
        // mas o perfil não substitui a guilda nem apaga a reserva.
        await lab.coll.insertOne({
          guild_id: Long.fromString(direct), type: "user", user_id: Long.fromString(jump),
          bot_prefix: "~", dashboard_revision: 99, dashboard_changed_sections: ["tts"],
          dashboard_section_revisions: { tts: 99 }, tts_enabled: false, tts_last_disabled_revision: 99,
        });
        const mixed = await records(direct, "mixed");
        const profile = mixed.filter(doc => doc.type === "user");
        assert.equal(profile[0].user_id, jump);
        // A consulta normal exclui o perfil. Simular aqui um lote contaminado.
        const bad = guild(inject, direct);
        await guild(inject, control)("observe", idle, { records: profile }, "not_guild");
        await bad("refresh", updated, { records: profile }, "not_guild");
        const blocked = { ...updated, voice_ready: false };
        await bad("observe", blocked, { records: mixed }, "not_guild");
        await bad("refresh", blocked, { records: [...mixed].reverse() }, "not_guild");
        await step("first_frame", blocked, { token: 2 }, "suspended");
        await command(step, blocked, 14, "~ping", "unsupported");
        await command(step, blocked, 15, "+help", "help");
        const clean = await records(direct, "refresh");
        assert.deepEqual(clean, current);
        await step("refresh", blocked, { records: clean });
        await step("first_frame", blocked, { token: 2 }, "suspended");
        await step("observe", updated, { records: await records(direct) }, { new_receipts: 0 });
        await step("finish", { ...updated, playing: null }, { token: 1 }, { token: 1 });
        await step("first_frame", { ...playing, revision: 8, playing: 2, next: 3 }, { token: 2 }, { token: 2 });
        assert.deepEqual(await records(direct, "mixed"), mixed);
      }));
    });
}

async function command(step: Step, state: State, event: number, content: string, route: string, utility = true) {
  const command = {
    bot_id: "123456789012345601", channel_id: "123456789012345602", actor_id: "123456789012345603",
    event_id: (123456789012345700n + BigInt(event)).toString(), utility,
    now_ms: 3, deadline_ms: 10, input: { kind: "message", content },
  };
  await step("command", state, { command }, route === "ping" || route === "help"
    ? { route, ephemeral: false, revision: state.revision } : route);
}
