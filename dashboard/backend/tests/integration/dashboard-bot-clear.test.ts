import assert from "node:assert/strict";
import test from "node:test";
import { integrationSkip, withDashboard } from "./dashboardBotLab.js";

// Só aceitar este cruzamento quando os documentos vierem do leitor Rust.
const skip = integrationSkip || (!process.env.OSAKA_TEST_GUILD_SOURCE
  ? "Defina OSAKA_TEST_GUILD_SOURCE para testar a leitura nativa" : false);

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(`${mode} · corte do painel e _clear competem pela mesma reserva`, { skip }, async () => {
    await withDashboard(replica, async ({ seed, records, patch, replay }) => replay(async send => {
      // Mesmos IDs de fala e comando nas duas guildas, ordem de chegada oposta.
      const ids = ["123456789012345678", "123456789012345679"];
      for (const guild_id of ids) {
        const panelFirst = guild_id === ids[0];
        await seed(guild_id, { bot_prefix: "_" });
        const step = async (op: string, fields: Record<string, unknown> = {}) => {
          const reply = await send({ guild_id, op, ...fields });
          assert(reply.ok, JSON.stringify({ op, reply }));
          return reply;
        };
        const refuse = async (op: string, fields: Record<string, unknown>, error: string) => {
          const reply = await send({ guild_id, op, ...fields });
          assert(!reply.ok, op);
          assert.equal(reply.error, error);
          assert.equal(reply.state.playing, 1);
        };
        const entries = (...tokens: number[]) => tokens.map(token => ({
          token, group: String(token), signature: String(token),
        }));
        const play = {
          tts_request_id: "f1", command_id: "c1",
          session: { bot_id: "10", worker_id: "w1", generation: 7 },
        };
        const command = {
          bot_id: "10", channel_id: "11", actor_id: "12", event_id: "13",
          utility: true, can_clear: true, now_ms: 12000, deadline_ms: 15000,
          input: { kind: "message", content: "_clear" },
        };
        const command_id = "discord:10:13";
        const target = { guild_id, token: 1, play };
        const clear = async (changed: boolean, confirmed: boolean) => {
          const reply = await step("command", { command });
          assert.equal(reply.result.route, "clear");
          assert.equal(reply.result.revision, panelFirst ? 9 : 7);
          assert.deepEqual(reply.result.cancellation, {
            command_id, target, changed, confirmed, acknowledged: confirmed,
            outcome: confirmed ? "cancelled" : null, generation: 1,
            discarded: panelFirst ? [] : [2, 3],
          });
          assert.deepEqual(reply.state.discarded, [2, 3]);
          assert.equal(reply.state.generation, 1);
          return reply.state;
        };

        await step("observe", { records: await records(guild_id) });
        await step("admit", { entries: entries(1, 2, 3) });
        await step("reserve");
        await step("prepared", { token: 1 });
        await step("first_frame", { token: 1, play });
        await step("reserve");
        await step("prepared", { token: 2 });
        await refuse("command", { command: { ...command, can_clear: false, event_id: "14" } }, "denied");
        assert.equal((await step("status")).state.reserved, 2);

        // Ligar de novo antes da leitura faz a guilda saltar a revisão 8.
        for (const enabled of [false, true]) {
          const published = await patch(guild_id, { "tts.enabled": enabled });
          assert.deepEqual(published.writes, ["guild"]);
          assert.equal(published.data.revision, enabled ? 9 : 8);
        }
        const nine = await records(guild_id);
        assert.equal(nine[0].tts_last_disabled_revision, 8);
        if (panelFirst) await step("observe", { records: nine });
        assert.equal((await clear(true, false)).playing, 1);
        if (!panelFirst) await step("observe", { records: nine });
        // A primeira resposta se perdeu. Repetir o pedido recupera o mesmo recibo.
        assert.equal((await clear(false, false)).voice_ready, false);
        const ack = await step("ack_cancel", { command_id, target });
        assert.equal(ack.result.acknowledged, true);
        assert.equal(ack.result.confirmed, false);
        await refuse("finish", { token: 1 }, "invalid_transition");
        await refuse("confirm_cancel", {
          command_id, target: { ...target, guild_id: panelFirst ? ids[1] : ids[0] }, outcome: "cancelled",
        }, "target_mismatch");
        const terminal = { command_id, target, outcome: "cancelled" };
        const done = await step("confirm_cancel", terminal);
        assert.equal(done.result.changed, true);
        assert.equal(done.state.playing, null);
        assert.equal(done.state.voice_ready, true);

        await step("admit", { entries: entries(4) });
        await step("reserve");
        await step("prepared", { token: 4 });
        await step("first_frame", { token: 4 });
        assert.equal((await step("confirm_cancel", terminal)).result.changed, false);
        for (let retry = 0; retry < 2; retry++) {
          const receipt = await step("deliver", { revision: 9 });
          assert.equal(receipt.result.discarded_count, panelFirst ? 2 : 0);
          await step("confirm", { revision: 9 });
          assert.equal((await clear(false, true)).playing, 4);
        }
        assert.deepEqual(await records(guild_id), nine);
      }
      for (const guild_id of ids) {
        const { state } = await send({ guild_id, op: "status" });
        assert.equal(state.playing, 4);
        assert.deepEqual(state.discarded, [2, 3]);
      }
    }));
  });
}
