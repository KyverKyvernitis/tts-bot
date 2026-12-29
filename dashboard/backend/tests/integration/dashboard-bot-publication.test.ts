import assert from "node:assert/strict";
import test from "node:test";
import { ClientSession, Long, MongoServerError, type Document } from "mongodb";
import type { Reply } from "./botReplay.js";
import { integrationSkip, withDashboard } from "./dashboardBotLab.js";

const id = "123456789012345678";
const channel = "123456789012345677";
const off = { "tts.enabled": false };
const birthday = { "birthday.announce_hour": 9 };

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(`${mode} · publicação, reentrega, autorização, conflito e recuperação no bot`, {
    skip: integrationSkip,
  }, async t => {
    await withDashboard(replica, async ({ lab, seed, patch, read, records, replay }) => {
      await seed(id, {
        tts_voice_channel_id: Long.fromString(channel), tts_voice_session_id: "local",
        tts_defaults: { voice: "original" }, timezone: "America/Sao_Paulo",
      });
      await seed("123456789012345679");
      const snapshot = () => lab.coll.find({}).sort({ guild_id: 1, type: 1 }).toArray();
      // Incluir os _ids, o aniversário e o servidor de controle na comparação.
      const expected = await snapshot();
      const guild = expected.find(d => d.type === "guild" && String(d.guild_id) === id)!;
      const day = expected.find(d => d.type === "birthday_config" && String(d.guild_id) === id)!;
      assert.equal(guild.dashboard_revision, 7);
      assert.equal(day.announce_hour, 8);
      await replay(async send => {
        const state: Reply["state"] = {
          revision: 7, tts_revision: 7, tts_enabled: true, voice_ready: true,
          generation: null, playing: null, reserved: null, next: null, discarded: [],
        };

        async function observe(new_receipts = 0) {
          assert.deepEqual(await snapshot(), expected);
          const raw = await records(id);
          const { _id, ...fields } = guild;
          assert.deepEqual(raw, [{ ...fields, guild_id: id, tts_voice_channel_id: channel }]);
          const reply = await send({ guild_id: id, op: "observe", records: raw });
          assert.deepEqual(reply, { guild_id: id, ok: true, result: { new_receipts }, state });
          assert.deepEqual(await snapshot(), expected);
        }

        async function publication(fields: Document, sections = ["tts"]) {
          const revision = ++guild.dashboard_revision;
          const saved = await lab.coll.findOne({ _id: guild._id });
          assert(saved && Number.isSafeInteger(saved.dashboard_updated_at) && saved.dashboard_updated_at > 0);
          Object.assign(guild, fields, {
            dashboard_updated_at: saved.dashboard_updated_at, dashboard_changed_sections: sections,
          });
          for (const section of sections) guild.dashboard_section_revisions[section] = revision;
          Object.assign(state, {
            revision, tts_revision: guild.dashboard_section_revisions.tts,
            tts_enabled: guild.tts_enabled, voice_ready: guild.tts_enabled,
          });
          await observe(sections.length);
        }

        let attempts = 0, matched = 0, rolledBack = 0;
        function writes(result: Awaited<ReturnType<typeof patch>>, checks: number, calls: number, types: string[]) {
          assert.equal(result.checks, checks);
          assert.equal(result.attempts, calls);
          assert.deepEqual(result.writes, types);
          attempts += result.attempts;
          matched += result.writes.length;
          return result.data;
        }

        await observe();
        const admit = (token: number) => send({
          guild_id: id, op: "admit", entries: [{ token, group: `grupo-${token}`, signature: String(token) }],
        });
        Object.assign(state, { generation: 0, next: 41 });
        assert.deepEqual(await admit(41), {
          guild_id: id, ok: true, result: { dropped_count: 0, evicted: [] }, state,
        });

        // A entrada foi autorizada. A permissão deixa de valer antes do update.
        const denied = await patch(id, off, { status: 403, authorize: async check => check === 1 });
        assert.equal(writes(denied, 2, 0, []).error, "missing_manage_guild");
        await observe();

        // Na réplica o update da guild acontece dentro da transação, mas o
        // segundo documento falha. Nenhum deles pode aparecer no leitor ou no bot.
        if (replica) await lab.db.command({ collMod: "settings", validator: { type: { $ne: "birthday_config" } } });
        try {
          const failed = await patch(id, { ...off, ...birthday }, { status: replica ? 500 : 503 });
          if (replica) assert.match(writes(failed, 2, 2, ["guild"]).error, /document failed validation/i);
          else assert.equal(writes(failed, 1, 0, []).error, "transaction_unavailable");
          await observe();
          rolledBack = failed.writes.length;
        } finally {
          if (replica) await lab.db.command({ collMod: "settings", validator: {} });
        }
        await lab.restart();
        await observe();
        const old = await read(id);
        assert.equal(old.values["tts.enabled"], true);
        assert.equal(old.values["birthday.announce_hour"], 8);

        const accepted = writes(await patch(id, off), 2, 1, ["guild"]);
        assert.equal(accepted.revision, 8);
        assert.deepEqual(accepted.changed_sections, ["tts"]);
        assert.deepEqual(accepted.saved, ["tts.enabled"]);
        assert.equal(accepted.values["tts.enabled"], false);
        Object.assign(state, { next: null, discarded: [41] });
        await publication({ tts_enabled: false, tts_last_disabled_revision: 8 });
        assert.deepEqual(await admit(42), { guild_id: id, ok: false, error: "not_admitted", state });
        // Perder a confirmação do consumo e repetir a entrega da mesma imagem.
        for (let delivery = 0; delivery < 2; delivery++) {
          await observe();
          const receipt = await send({ guild_id: id, op: "deliver", revision: 8 });
          assert.deepEqual(receipt, { guild_id: id, ok: true, result: { discarded_count: 1 }, state });
        }

        // Um novo PATCH com o mesmo valor cria outra revisão. Perder a resposta
        // do serviço depois de persistir exige reler o banco antes de prosseguir.
        const save = lab.service.updateSettings;
        const lost = t.mock.method(lab.service, "updateSettings", async (...args: Parameters<typeof save>) => {
          await save(...args);
          throw new Error("resposta perdida após gravação");
        });
        try {
          const uncertain = await patch(id, off, { status: 500 });
          assert.equal(writes(uncertain, 2, 1, ["guild"]).error, "resposta perdida após gravação");
        } finally {
          lost.mock.restore();
        }
        await publication({});
        await observe();
        assert.equal((await read(id)).values["tts.enabled"], false);

        if (replica) {
          // A confirmação incerta deve repetir só o commit, sem reexecutar os updates.
          const commit = ClientSession.prototype.commitTransaction;
          let commits = 0;
          const fault = t.mock.method(ClientSession.prototype, "commitTransaction", async function(this: ClientSession) {
            await commit.call(this);
            if (++commits === 1) throw new MongoServerError({
              message: "confirmação perdida", errorLabels: ["UnknownTransactionCommitResult"],
            });
          });
          try {
            const saved = writes(await patch(id, birthday), 2, 2, ["guild", "birthday_config"]);
            assert.equal(commits, 2);
            assert.equal(saved.revision, 10);
            assert.equal(saved.values["birthday.announce_hour"], 9);
          } finally {
            fault.mock.restore();
          }
          day.announce_hour = 9;
          await publication({}, ["birthday"]);
        } else {
          const failed = await patch(id, birthday, { status: 503 });
          assert.equal(writes(failed, 1, 0, []).error, "transaction_unavailable");
          await observe();
          // O fuso afeta aniversário, mas só exige gravar o documento da guild.
          const saved = writes(await patch(id, { "general.timezone": "UTC" }), 2, 1, ["guild"]);
          assert.equal(saved.revision, 10);
          await publication({ timezone: "UTC" }, ["general", "birthday"]);
        }

        // Cada disputa usa o próprio escritor do painel. Conferir a revisão
        // vencedora no processo antes de liberar a tentativa com a leitura antiga.
        let conflicts = 0;
        for (const status of [403, 409, 200]) {
          const result = await patch(id, { "tts.enabled": true }, {
            status,
            authorize: async check => {
              if (check === 1) return true;
              if (check > 2 && status !== 409) return status === 200;
              const rate = `+${++conflicts}%`;
              const winner = await lab.service.updateSettings(id, { "tts.rate": rate }, async () => {});
              assert.equal(winner.revision, guild.dashboard_revision + 1);
              assert.equal(winner.values["tts.rate"], rate);
              await publication({ tts_defaults: { voice: "original", rate } });
              return true;
            },
          });
          if (status === 403) {
            assert.equal(writes(result, 3, 2, ["guild"]).error, "missing_manage_guild");
          } else if (status === 409) {
            assert.equal(writes(result, 4, 6, ["guild", "guild", "guild"]).error, "revision_conflict");
          } else {
            const saved = writes(result, 3, 3, ["guild", "guild"]);
            assert.equal(saved.revision, 16);
            assert.equal(saved.values["tts.rate"], "+5%");
            assert.equal(saved.values["tts.enabled"], true);
            await publication({ tts_enabled: true });
          }
          await observe();
        }
        await lab.restart();
        await observe();
        state.next = 42;
        assert.deepEqual(await admit(42), {
          guild_id: id, ok: true, result: { dropped_count: 0, evicted: [] }, state,
        });
        await observe();
        const final = await read(id);
        assert.equal(final.values["tts.enabled"], true);
        assert.equal(final.values["tts.rate"], "+5%");
        assert.equal(final.values["birthday.announce_hour"], replica ? 9 : 8);
        assert.deepEqual(await snapshot(), expected);
        const revisions = guild.dashboard_revision - 7;
        assert.equal(revisions, 9);
        assert.equal(conflicts, 5);
        const committed = matched - rolledBack;
        assert.equal(committed, revisions + Number(replica));
        t.diagnostic(JSON.stringify({
          mode, attempts, rolledBack, committed, revisions, conflicts, discarded: state.discarded,
        }));
      });
    });
  });
}
