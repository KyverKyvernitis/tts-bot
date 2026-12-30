// Em dashboard/backend, com as variáveis de integração do bot e do leitor,
// execute node --import tsx ../../crates/bot/tests/ping/dashboard.mjs
import assert from "node:assert/strict";
import test from "node:test";
import { integrationSkip, withDashboard } from "../../../../dashboard/backend/tests/integration/dashboardBotLab.ts";

assert.equal(integrationSkip, false);
assert(process.env.OSAKA_TEST_GUILD_SOURCE, "Defina OSAKA_TEST_GUILD_SOURCE para a leitura nativa");

const guild = "123456789012345678";
const other = "123456789012345679";
const ping = {
  ack_elapsed_us: 444000,
  metrics: {
    mongo_ok: true, guild_count: 2, voice_clients: ["connected", "error"],
    started_at_ms: 0, event_loop_ms: 1, websocket_ms: 80,
  },
};

function command(event_id, content, options = { ping }) {
  const input = content === null ? { kind: "slash", name: "ping" } : { kind: "message", content };
  return { command: {
    bot_id: "10", actor_id: "11", channel_id: "12", event_id, utility: true,
    now_ms: 60000, deadline_ms: 63000, input, ...options,
  } };
}

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(`${mode} · ping acompanha o painel durante a reserva e o cancelamento`, async () => {
    await withDashboard(replica, async ({ seed, patch, records, replay }) => replay(async send => {
      async function step(op, fields = {}, guild_id = guild, error) {
        const reply = await send({ guild_id, op, ...fields });
        assert.equal(reply.ok, error === undefined, JSON.stringify(reply));
        assert.equal(reply.error, error);
        if (reply.result?.actions) {
          assert.doesNotMatch(JSON.stringify(reply.result), /PRIVADO|worker_id|command_id|tts_voice|signature/);
        }
        return reply;
      }

      for (const id of [guild, other]) {
        await seed(id, { bot_prefix: "!", tts_voice_session_id: "PRIVADO", atts_prefix: "%" });
        const initial = await step("observe", { records: await records(id) }, id);
        assert.equal(initial.state.revision, 7);
        assert.equal(initial.state.voice_ready, true);
      }
      const entries = (...tokens) => tokens.map(token => ({
        token, group: String(token), signature: "PRIVADO" + token,
      }));
      await step("admit", { entries: entries(1, 2, 3) });
      await step("reserve");
      await step("prepared", { token: 1 });
      const play = {
        tts_request_id: "PRIVADO", command_id: "play1",
        session: { bot_id: "10", worker_id: "PRIVADO", generation: 7 },
      };
      await step("first_frame", { token: 1, play });
      await step("reserve");
      const before = (await step("prepared", { token: 2 })).state;
      assert.equal(before.playing, 1);
      assert.equal(before.reserved, 2);
      const first = await step("command", command(1, "!ping"));
      assert.deepEqual(first.state, before);
      assert.deepEqual(first.result.actions.map(a => a.kind), ["send", "edit"]);
      const panel = first.result.actions[1].components;
      assert.match(JSON.stringify(panel), /Pong!/);

      // O painel altera o prefixo em uma guilda. A reserva não muda.
      const saved = await patch(guild, { "general.bot_prefix": "+" });
      assert.deepEqual(saved.writes, ["guild"]);
      assert.equal(saved.data.revision, 8);
      const snapshot = await records(guild);
      const current = (await step("observe", { records: snapshot })).state;
      assert.deepEqual(current, { ...before, revision: 8 });
      const old = await step("command", command(2, "!ping"), guild, "unsupported");
      assert.deepEqual(old.state, current);
      const updated = await step("command", command(3, "+ping"));
      assert.deepEqual(updated.state, current);
      assert.deepEqual(updated.result, { ...first.result, revision: 8 });
      assert.deepEqual((await step("command", command(3, "!ping"), other)).result, first.result);

      // Falha na edição durante o cancelamento. A recuperação é efêmera.
      const clear = command(4, "+clear", { can_clear: true });
      const cut = await step("command", clear);
      assert.equal(cut.result.cancellation.changed, true);
      assert.deepEqual(cut.state.discarded, [2, 3]);
      assert.equal(cut.state.playing, 1);
      const slash = command(5, null, { ping: { ...ping, failure: "edit" } });
      const fault = await step("command", slash);
      assert.deepEqual(fault.state, cut.state);
      assert.deepEqual(fault.result.actions.map(a => [a.kind, a.ok]), [
        ["defer", true], ["edit_original", false], ["followup", true],
      ]);
      assert.equal(fault.result.actions[2].ephemeral, true);
      assert.deepEqual(fault.result.actions[2].components, panel);
      assert.deepEqual((await step("command", slash, guild, "duplicate")).state, cut.state);

      // O mesmo recibo deve sobreviver à confirmação e à próxima fala.
      const retry = async confirmed => {
        const reply = await step("command", clear);
        const receipt = reply.result.cancellation;
        assert.equal(receipt.changed, false);
        assert.equal(receipt.confirmed, confirmed);
        assert.deepEqual(receipt.target, cut.result.cancellation.target);
        assert.deepEqual(reply.state.discarded, [2, 3]);
        return reply.state;
      };
      assert.deepEqual(await retry(false), cut.state);
      const { command_id, target } = cut.result.cancellation;
      await step("ack_cancel", { command_id, target });
      await step("confirm_cancel", { command_id, target, outcome: "cancelled" });
      await step("admit", { entries: entries(4) });
      await step("reserve");
      await step("prepared", { token: 4 });
      await step("first_frame", { token: 4 });
      assert.equal((await retry(true)).playing, 4);
      assert.deepEqual(await records(guild), snapshot);
      assert.equal((await step("status", {}, other)).state.generation, null);
    }));
  });
}
