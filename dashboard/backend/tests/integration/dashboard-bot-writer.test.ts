// Na raiz: cargo build --locked -p bot
// Só na cópia com #45, compile também -p guild-source e exporte
// OSAKA_TEST_GUILD_SOURCE=/caminho/guild-source para comparar os leitores.
// Em dashboard/backend: npm ci
// OSAKA_TEST_MONGOD=/caminho/mongod OSAKA_TEST_BOT=/caminho/bot \
//   node --import tsx --test tests/integration/dashboard-bot-*.test.ts
import assert from "node:assert/strict";
import test from "node:test";
import { Long } from "mongodb";
import { integrationSkip, withDashboard } from "./dashboardBotLab.js";

const id = "123456789012345678";
const before = 0x7fff_ffff;
const after = before + 1;

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(`${mode} · MongoDB registra uma só escrita do painel mesmo com reentrega ao bot`,
    { skip: integrationSkip }, async () => {
      await withDashboard(replica, async ({ lab, seed, patch, records, read, replay }) => {
        await seed(id, { dashboard_revision: before, dashboard_section_revisions: { tts: before } });
        // Medir no servidor descartável, independentemente do contador do driver.
        // A carga inicial fica fora da janela. A consulta final inclui a saída do bot.
        const ns = lab.coll.namespace;
        await lab.db.command({ profile: 1, filter: { ns } });
        try {
          await replay(async send => {
            const state = {
              revision: before, tts_revision: before, tts_enabled: true, voice_ready: true,
              generation: null, playing: null, reserved: null, next: null, discarded: [],
            };
            const observe = async () => send({ guild_id: id, op: "observe", records: await records(id) });
            assert.deepEqual(await observe(), { guild_id: id, ok: true, result: { new_receipts: 0 }, state });

            const saved = await patch(id, { "tts.enabled": false, "general.bot_prefix": "#" });
            assert.equal(saved.data.revision, after);
            assert.equal(saved.checks, 2);
            assert.equal(saved.attempts, 1);
            assert.deepEqual(saved.writes, ["guild"]);

            // A revisão ultrapassou Int32. O painel grava Long e o consumidor
            // precisa receber o inteiro exato, mantendo o ID da guilda como texto.
            const raw = await lab.coll.findOne({ type: "guild" }, { promoteLongs: false });
            assert(raw && Long.isLong(raw.dashboard_revision) && raw.dashboard_revision.equals(after));
            const blocked = { ...state, revision: after, tts_revision: after, tts_enabled: false, voice_ready: false };
            for (const new_receipts of [2, 0, 0]) {
              assert.deepEqual(await observe(), { guild_id: id, ok: true, result: { new_receipts }, state: blocked });
            }
            assert.deepEqual(await send({ guild_id: id, op: "refresh", records: await records(id, "refresh") }),
              { guild_id: id, ok: true, result: {}, state: blocked });
            const current = await read(id);
            assert.equal(current.values["general.bot_prefix"], "#");
            assert.equal(current.values["tts.enabled"], false);
          });
        } finally {
          await lab.db.command({ profile: 0, filter: "unset" });
        }

        // Fora de find/getMore só se admite o update autorizado.
        const operations = await lab.db.collection("system.profile").find({
          ns, op: { $nin: ["query", "getmore"] },
        }).toArray();
        assert.equal(operations.length, 1);
        const [change] = operations;
        assert.equal(change.op, "update");
        assert.equal(change.nModified, 1);
        assert.equal(String(change.command.q.guild_id), id);
        assert.equal(change.command.q.dashboard_revision.$eq, before);
        assert.equal(change.command.u.$set.dashboard_revision, after);
        assert.equal(change.command.u.$set.tts_last_disabled_revision, after);
        assert.equal(change.command.u.$set.bot_prefix, "#");
      });
    });
}
