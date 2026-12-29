// De dashboard/backend, execute com --import tsx e o diretório dos binários.
import assert from "node:assert/strict";
import { resolve } from "node:path";
import test from "node:test";
import { withNative } from "./process.mjs";
import { recovery } from "./recovery.mjs";
import { measure } from "./measure.mjs";
import { mongoLab } from "../../../dashboard/backend/tests/integration/mongoLab.ts";

const bin = resolve(process.argv[2]);
process.env.OSAKA_TEST_BOT = resolve(bin, "bot");
process.env.OSAKA_TEST_GUILD_SOURCE = resolve(bin, "guild-source");
const { withDashboard, integrationSkip } =
  await import("../../../dashboard/backend/tests/integration/dashboardBotLab.ts");
assert.equal(integrationSkip, false, "São necessários o bot, o leitor e o mongod locais");

const ids = ["123456789012345678", "123456789012345679"];
const play = {
  tts_request_id: "f1", command_id: "c1",
  session: { bot_id: "10", worker_id: "w1", generation: 7 },
};
const entries = (...tokens) => tokens.map(token =>
  ({ token, group: String(token), signature: String(token) }));
const clear = {
  bot_id: "10", channel_id: "11", actor_id: "12", event_id: "13",
  utility: true, can_clear: true, now_ms: 12000, deadline_ms: 15000,
  input: { kind: "message", content: "_clear" },
};

// Repete as duas ordens de dashboard-bot-clear. O leitor de referência consulta
// a imagem pelo canal antigo. A nova sessão recebe somente a ação e a guilda.
async function compare(dashboard, native) {
  let decisions = 0, reads = 0;
  await dashboard.replay(async legacy => {
    for (const guild_id of ids) {
      await dashboard.seed(guild_id, { bot_prefix: "_" });
      const panelFirst = guild_id === ids[0];
      const command_id = "discord:10:13";
      const target = { guild_id, token: 1, play };
      const step = async (op, fields = {}, error) => {
        const request = { guild_id, op, ...fields };
        const result = await native(request);
        if (op === "observe" || op === "refresh") {
          request.records = await dashboard.records(guild_id, op);
          ++reads;
        }
        assert.deepEqual(result, await legacy(request), JSON.stringify({ guild_id, op, decisions }));
        assert.equal(result.ok, !error, JSON.stringify(result));
        assert.equal(result.error, error);
        ++decisions;
        return result;
      };
      const cancel = async (changed, confirmed) => {
        const { result, state } = await step("command", { command: clear });
        assert.equal(result.route, "clear");
        assert.equal(result.revision, panelFirst ? 9 : 7);
        assert.deepEqual(result.cancellation, {
          command_id, target, changed, confirmed, acknowledged: confirmed,
          outcome: confirmed ? "cancelled" : null, generation: 1,
          discarded: panelFirst ? [] : [2, 3],
        });
        assert.deepEqual(state.discarded, [2, 3]);
        return state;
      };
      await step("observe");
      await step("refresh");
      await step("admit", { entries: entries(1, 2, 3) });
      await step("reserve");
      await step("prepared", { token: 1 });
      await step("first_frame", { token: 1, play });
      await step("reserve");
      await step("prepared", { token: 2 });
      await step("command", { command: { ...clear, event_id: "14", can_clear: false } }, "denied");
      assert.equal((await step("status")).state.reserved, 2);
      for (const enabled of [false, true]) {
        const saved = await dashboard.patch(guild_id, { "tts.enabled": enabled });
        assert.deepEqual(saved.writes, ["guild"]);
        assert.equal(saved.data.revision, enabled ? 9 : 8);
      }
      if (panelFirst) await step("observe");
      assert.equal((await cancel(true, false)).playing, 1);
      if (!panelFirst) await step("observe");
      assert.equal((await cancel(false, false)).voice_ready, false);
      assert.equal((await step("ack_cancel", { command_id, target })).result.confirmed, false);
      await step("finish", { token: 1 }, "invalid_transition");
      const terminal = { command_id, target, outcome: "cancelled" };
      await step("confirm_cancel", {
        ...terminal, target: { ...target, guild_id: panelFirst ? ids[1] : ids[0] },
      }, "target_mismatch");
      const stopped = await step("confirm_cancel", terminal);
      assert.equal(stopped.state.playing, null);
      assert.equal(stopped.result.changed, true);
      await step("admit", { entries: entries(4) });
      await step("reserve");
      await step("prepared", { token: 4 });
      await step("first_frame", { token: 4 });
      assert.equal((await step("confirm_cancel", terminal)).result.changed, false);
      for (let i = 0; i < 2; ++i) {
        const receipt = await step("deliver", { revision: 9 });
        assert.equal(receipt.result.discarded_count, panelFirst ? 2 : 0);
        await step("confirm", { revision: 9 });
        assert.equal((await cancel(false, true)).playing, 4);
      }
    }
    for (const guild_id of ids) {
      const event = { guild_id, op: "status" };
      const reply = await native(event);
      assert.deepEqual(reply, await legacy(event));
      assert.equal(reply.state.playing, 4);
      assert.deepEqual(reply.state.discarded, [2, 3]);
      ++decisions;
    }
  });
  return { decisions, reads };
}

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(mode + " · painel, voz, _clear e comparação por resposta", async t => {
    await withDashboard(replica, async dashboard => {
      const port = new URL(dashboard.lab.options.mongoUri).port;
      const run = await withNative(bin, port, async (send, pid) => {
        const history = await compare(dashboard, send);
        const metrics = await measure(dashboard.lab, bin, port, send, pid);
        return { history, metrics };
      });
      t.diagnostic(JSON.stringify({ mode, ...run }));
    });
  });

  test(mode + " · perda de conexão e reconfirmação com a reserva original", async t => {
    const lab = await mongoLab(replica);
    try {
      const port = new URL(lab.options.mongoUri).port;
      const result = await withNative(bin, port, send => recovery(lab, send, port));
      t.diagnostic(JSON.stringify({ mode, ...result }));
    } finally {
      await lab.close();
    }
  });
}
