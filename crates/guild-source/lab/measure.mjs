import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { performance } from "node:perf_hooks";
import { promisify } from "node:util";

const require = createRequire(new URL("../../../dashboard/backend/package.json", import.meta.url));
const { Long } = require("mongodb");
const execute = promisify(execFile);
const guild_id = "9007199254740993";

async function rss(pid) {
  const status = await readFile(`/proc/${pid}/status`, "utf8");
  const kb = Number(/^VmRSS:\s+(\d+) kB$/m.exec(status)?.[1]);
  assert(kb > 0);
  return kb;
}

async function sample(send, operations) {
  const times = [];
  const replies = [];
  for (const op of operations) {
    const start = performance.now();
    const reply = await send({ guild_id, op });
    times.push(performance.now() - start);
    assert.equal(reply.ok, true, JSON.stringify(reply));
    assert.equal(reply.state.revision, 7);
    replies.push(reply);
  }
  times.sort((a, b) => a - b);
  const percentile = q => Number(times[Math.ceil(times.length * q) - 1].toFixed(3));
  return { replies, ms: { median: percentile(0.5), p95: percentile(0.95) } };
}

// O profiler pertence apenas ao banco descartável. Não contam aqui as
// consultas que o painel e o teste executam fora da janela de medição.
async function audit(lab, run) {
  const profile = lab.db.collection("system.profile");
  const filter = { ns: "lab.settings" };
  const first = await profile.countDocuments(filter);
  const created = async () => (await lab.db.admin().command({ serverStatus: 1 })).connections.totalCreated;
  const initial = await created();
  await lab.db.command({ profile: 2, filter });
  let result;
  try {
    result = await run();
  } finally {
    await lab.db.command({ profile: 0 });
  }
  const newConnections = (await created()) - initial;
  const ops = await profile.find(filter).skip(first).toArray();
  assert(ops.every(r => r.op === "query" && r.command.find === "settings"),
    "O leitor fez uma operação diferente de find");
  return { ...result, finds: ops.length, newConnections };
}

export async function measure(lab, bin, port, native, pid) {
  const { withReplay } = await import("../../../dashboard/backend/tests/integration/botReplay.ts");
  await lab.coll.insertOne({
    guild_id: Long.fromString(guild_id), type: "guild", dashboard_revision: 7,
    dashboard_section_revisions: { tts: 7 }, tts_enabled: true, tts_last_disabled_revision: 0,
  });
  const snapshot = () => lab.coll.find({}).sort({ _id: 1 }).toArray();
  const before = await snapshot();
  const ops = Array.from({ length: 40 }, (_, i) => i % 2 ? "refresh" : "observe");
  const warm = ops.slice(0, 6);
  const report = await withReplay(async (_, sendLine) => {
    const legacy = async ({ op }) => {
      const { stdout } = await execute(resolve(bin, "guild-source"), ["--port", port, op, guild_id],
        { env: {}, encoding: "utf8", timeout: 15000 });
      return sendLine(stdout);
    };
    assert.deepEqual((await sample(native, warm)).replies, (await sample(legacy, warm)).replies);
    const rssBeforeKiB = await rss(pid);
    const current = await audit(lab, async () => {
      const result = await sample(native, ops);
      // A consulta de confirmação não existe no protocolo do replay antigo.
      await sample(native, ["reconfirm"]);
      assert.equal((await native({ guild_id, op: "status" })).ok, true);
      return result;
    });
    const rssAfterKiB = await rss(pid);
    const old = await audit(lab, () => sample(legacy, ops));
    assert.equal(current.finds, ops.length + 1);
    assert.equal(old.finds, ops.length);
    assert.deepEqual(current.replies, old.replies);
    const summary = ({ ms, finds, newConnections }) => ({ ms, finds, newConnections });
    return { warmup: warm.length, compared: ops.length, rssBeforeKiB, rssAfterKiB,
      native: summary(current), legacy: summary(old) };
  });
  assert.deepEqual(await snapshot(), before);
  return report;
}
