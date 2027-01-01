// Exercite uma única sessão nativa. Só a preparação do cenário e o painel gravam.
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { basename, dirname, join } from "node:path";

const require = createRequire(new URL("../../../dashboard/backend/package.json", import.meta.url));
const { Long, MongoNetworkError } = require("mongodb");
const a = "9007199254741024";
const b = "9007199254741025";

// mongoLab não expõe stop(). Desligue pelo próprio cliente do laboratório,
// com a identidade local conferida, sem enviar sinais a um PID do sistema.
export async function stopDisposable(lab, port) {
  const uri = new URL(lab.options.mongoUri);
  assert.equal(uri.protocol, "mongodb:");
  assert.equal(uri.host, `127.0.0.1:${port}`);
  assert.equal(uri.username + uri.password, "");
  assert.equal(uri.searchParams.get("directConnection"), "true");
  assert.equal(lab.db.databaseName, "lab");
  assert.equal(lab.coll.collectionName, "settings");
  const admin = lab.db.admin();
  const { argv } = await admin.command({ getCmdLineOpts: 1 });
  const arg = key => {
    const index = argv.indexOf(key);
    assert(index > 0, key);
    return argv[index + 1];
  };
  assert.equal(arg("--bind_ip"), "127.0.0.1");
  assert.equal(arg("--port"), port);
  const path = arg("--dbpath");
  assert.equal(dirname(path), tmpdir());
  assert.match(basename(path), /^osaka-03d-[a-zA-Z0-9]{6}$/);
  assert.equal(arg("--logpath"), join(path, "mongo.log"));
  const status = await admin.command({ serverStatus: 1 });
  assert.equal(status.process, "mongod");
  assert(Number.isSafeInteger(status.pid) && status.pid > 1);
  try {
    await admin.command({ shutdown: 1, force: true, timeoutSecs: 1 });
  } catch (error) {
    // A conexão pode cair antes da resposta ou durante o encerramento.
    if (!(error instanceof MongoNetworkError) && ![91, 11600].includes(error.code)) throw error;
  }
  return status.pid;
}

export async function recovery(lab, send, port) {
  const counts = { steps: 0, reads: 0, unavailable: 0, suspendedFrames: 0, staleFrames: 0, duplicates: 0 };
  const step = async (guild_id, op, fields = {}, error) => {
    const reply = await send({ guild_id, op, ...fields });
    const label = JSON.stringify({ op, reply });
    assert.equal(reply.guild_id, guild_id, label);
    assert.equal(reply.ok, !error, label);
    assert.equal(reply.error, error, label);
    counts.steps++;
    if (["observe", "refresh", "reconfirm"].includes(op)) counts.reads++;
    if (error === "unavailable") counts.unavailable++;
    if (error === "suspended" && op === "first_frame") counts.suspendedFrames++;
    if (error === "stale_token" && op === "first_frame") counts.staleFrames++;
    if (error === "duplicate") counts.duplicates++;
    return reply;
  };
  const command = async (guild, event_id, content, error) => {
    const { result } = await step(guild, "command", { command: {
      bot_id: "10", actor_id: "11", channel_id: "12", event_id,
      utility: true, now_ms: 3, deadline_ms: 10, input: { kind: "message", content },
    } }, error);
    if (!error) assert.equal(result.route, "ping");
  };
  const held = ({ state }) => {
    assert.equal(state.revision, 7);
    assert.equal(state.voice_ready, false);
    assert.equal(state.reserved, 1);
    assert.equal(state.playing, null);
    assert.deepEqual(state.discarded, []);
  };

  // Estes Long vizinhos se confundiriam se convertidos em Number.
  await lab.coll.insertMany([a, b].map(id => ({
    guild_id: Long.fromString(id), type: "guild", bot_prefix: "!", dashboard_revision: 7,
    dashboard_section_revisions: { tts: 7 }, tts_enabled: true, tts_last_disabled_revision: 0,
  })));
  const rows = () => lab.coll.find({}).sort({ _id: 1 }).toArray();
  let expected = await rows();
  const unchanged = async () => assert.deepEqual(await rows(), expected);
  const fixture = async changes => {
    await unchanged();
    const result = await lab.coll.updateOne({ guild_id: Long.fromString(a), type: "guild" }, changes);
    assert.equal(result.modifiedCount, 1);
    expected = await rows();
  };
  for (const guild of [a, b]) {
    assert.equal((await step(guild, "observe")).state.voice_ready, true);
    await command(guild, "41", "!ping");
    const entries = (guild === a ? [1, 2, 3] : [1]).map(token =>
      ({ token, group: String(token), signature: String(token) }));
    await step(guild, "admit", { entries });
    await step(guild, "reserve");
    assert.equal((await step(guild, "prepared", { token: 1 })).state.reserved, 1);
  }

  // Contradição na própria 7. A reserva não pode iniciar nem se perder.
  await fixture({ $set: { tts_enabled: false, tts_last_disabled_revision: 7 } });
  held(await step(a, "observe", {}, "invalid_revision"));
  held(await step(a, "first_frame", { token: 1 }, "suspended"));
  await unchanged();
  const pid = await stopDisposable(lab, port);
  held(await step(a, "reconfirm", {}, "unavailable"));
  held(await step(a, "first_frame", { token: 1 }, "suspended"));
  await lab.restart();
  assert.notEqual((await lab.db.admin().command({ serverStatus: 1 })).pid, pid);
  await unchanged();
  held(await step(a, "reconfirm", {}, "invalid_revision"));
  assert.equal((await step(b, "first_frame", { token: 1 })).state.playing, 1);

  // A fonte incompleta, a observação comum e o refresh não resolvem o conflito.
  await fixture({ $set: { tts_enabled: true }, $unset: { tts_last_disabled_revision: "" } });
  held(await step(a, "reconfirm", {}, "invalid_revision"));
  await fixture({ $set: { tts_last_disabled_revision: 0 } });
  held(await step(a, "observe", {}, "suspended"));
  held(await step(a, "refresh"));
  held(await step(a, "first_frame", { token: 1 }, "suspended"));
  const resumed = await step(a, "reconfirm");
  assert.equal(resumed.state.voice_ready, true);
  assert.equal(resumed.result.new_receipts, 0);
  assert.equal((await step(a, "first_frame", { token: 1 })).state.playing, 1);

  // O reinício do banco e a troca de prefixo não apagam o recibo da mensagem.
  await fixture({ $set: { bot_prefix: "?" } });
  assert.equal((await step(a, "refresh")).state.revision, 7);
  await command(a, "41", "!ping", "duplicate");
  await command(a, "42", "!ping", "unsupported");
  await command(a, "43", "?ping");
  await command(a, "43", "?ping", "duplicate");
  await command(b, "42", "!ping");

  await step(a, "reserve");
  assert.equal((await step(a, "prepared", { token: 2 })).state.reserved, 2);
  await unchanged();
  const update = await lab.service.updateSettings(a, { "tts.enabled": false }, async () => {});
  assert.equal(update.revision, 8);
  expected = await rows();
  const { state } = await step(a, "observe");
  assert.equal(state.revision, 8);
  assert.equal(state.voice_ready, false);
  assert.equal(state.playing, 1);
  assert.equal(state.reserved, null);
  assert.deepEqual(state.discarded, [2, 3]);
  await step(a, "first_frame", { token: 2 }, "stale_token");
  const other = (await step(b, "status")).state;
  assert.equal(other.revision, 7);
  assert.equal(other.playing, 1);
  assert.deepEqual(other.discarded, []);
  await unchanged();
  return { ...counts, discarded: state.discarded, restarted: true, unchanged: true };
}
