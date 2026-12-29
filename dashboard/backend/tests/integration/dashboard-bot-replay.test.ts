// OSAKA_TEST_BOT=/caminho/bot node --import tsx --test tests/integration/dashboard-bot-replay.test.ts
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import test from "node:test";
import { Binary, Double, Int32, Long, ObjectId } from "mongodb";
import { recordsForBot, replaySkip, withReplay } from "./botReplay.js";

const guild_id = "123456789012345678";
const other = "123456789012345679";
const empty = {
  revision: null, tts_revision: null, tts_enabled: null, voice_ready: false,
  generation: null, playing: null, reserved: null, next: null, discarded: [],
};
const status = { guild_id, op: "status" };
const initial = { guild_id, ok: true, result: {}, state: empty };

test("o transporte mantém IDs exatos, inclusive aninhados, e revisões numéricas", () => {
  assert.equal(Number(guild_id), Number(other)); // Os dois IDs colidem como Number.
  const doc = {
    guild_id: Long.fromString(guild_id), users: [{ user_id: BigInt(other) }],
    channel_ids: [Long.fromString(other), BigInt(guild_id)],
    tts_voice_channel_id: Long.fromString(other), tts_voice_session_id: Long.fromNumber(42),
    bot_prefix: Long.fromNumber(44),
    dashboard_revision: Long.fromNumber(9), dashboard_section_revisions: { tts: 9n, channel_id: 8n },
    tts_last_disabled_revision: Long.fromNumber(8),
  };
  assert.deepEqual(recordsForBot([doc]), [{
    guild_id, users: [{ user_id: other }], channel_ids: [other, guild_id],
    tts_voice_channel_id: other, tts_voice_session_id: 42, bot_prefix: 44,
    dashboard_revision: 9, dashboard_section_revisions: { tts: 9, channel_id: 8 }, tts_last_disabled_revision: 8,
  }]);
  assert(Long.isLong(doc.guild_id));
  assert.deepEqual(recordsForBot([{ dashboard_revision: new Int32(7) }]), [{ dashboard_revision: 7 }]);
  assert.throws(() => recordsForBot([{ dashboard_revision: new Double(7) }]), /dashboard_revision/);
  for (const value of [new Date(0), new ObjectId(), new Binary(Buffer.from("texto"))]) {
    assert.throws(() => recordsForBot([{ bot_prefix: value }]), /bot_prefix/);
    assert.throws(() => recordsForBot([{ tts_voice_session_id: value }]), /tts_voice_session_id/);
  }
  assert.throws(() => recordsForBot([{ guild_id: Number(guild_id) }]), /guild_id/);
  assert.throws(() => recordsForBot([{ dashboard_revision: BigInt(other) }]), /dashboard_revision/);
  assert.throws(() => recordsForBot([{ tts_voice_session_id: Long.fromString(other) }]), /tts_voice_session_id/);
});

test("bot --replay preserva o estado após recusa e separa IDs vizinhos", { skip: replaySkip }, async () => {
  await withReplay(async (send, sendLine) => {
    const line = JSON.stringify(status);
    await assert.rejects(sendLine(line), /NDJSON/);
    await assert.rejects(sendLine(line + "\n" + line + "\n"), /NDJSON/);
    assert.deepEqual(await sendLine(line + "\n"), initial);
    const records = recordsForBot([{
      type: "guild", guild_id: Long.fromString(guild_id), tts_enabled: true,
      dashboard_revision: 7, dashboard_changed_sections: ["tts"],
      dashboard_section_revisions: { tts: 7 }, tts_last_disabled_revision: 0,
    }]);
    const state = { ...empty, revision: 7, tts_revision: 7, tts_enabled: true, voice_ready: true };
    assert.deepEqual(await send({ guild_id, op: "observe", records }),
      { guild_id, ok: true, result: { new_receipts: 0 }, state });
    assert.deepEqual(await send({ guild_id, op: "reserve" }),
      { guild_id, ok: false, error: "no_reservation", state });
    assert.deepEqual(await send({ ...status, guild_id: other }), { ...initial, guild_id: other });
    assert.deepEqual(await send(status), { ...initial, state });
  });
});

test("bot --replay encerra no JSON truncado sem executar a linha seguinte", { skip: replaySkip }, () => {
  const line = JSON.stringify(status) + "\n";
  const child = spawnSync(process.env.OSAKA_TEST_BOT!, ["--replay"], {
    env: {}, encoding: "utf8", timeout: 5_000, killSignal: "SIGKILL", input: line + "{\n" + line,
  });
  assert.ifError(child.error);
  assert.equal(child.status, 1);
  assert.match(child.stderr, /NDJSON/);
  const lines = child.stdout.split("\n");
  assert.equal(lines.length, 2);
  assert.equal(lines[1], "");
  assert.deepEqual(JSON.parse(lines[0]), initial);
});
