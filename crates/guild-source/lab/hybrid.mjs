// Em dashboard/backend, execute com node --import tsx e o diretório dos binários.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFile } from "node:fs/promises";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { createInterface } from "node:readline";
import test from "node:test";
import { mongoLab } from "../../../dashboard/backend/tests/integration/mongoLab.ts";
import { stopDisposable } from "./recovery.mjs";

const require = createRequire(new URL("../../../dashboard/backend/package.json", import.meta.url));
const { Long } = require("mongodb");
const exe = resolve(process.argv[2], "hybrid-gateway");
const fixture = await readFile(new URL("hybrid.ndjson", import.meta.url), "utf8");
const [hello, ready, access, ping, click, slash] = fixture.trimEnd().split("\n").map(JSON.parse);
const expected = {
  v: 1, op: "feedback.resolve_prompt", event_id: "101", guild_id: "1",
  channel_id: "11", message_id: "50", actor_id: "12", protocol: "42",
  can_manage: true, remaining_ms: 1500,
};

async function run(port, scripted, scenario) {
  const args = ["--port", port];
  if (scripted) args.push("--scripted");
  const child = spawn(exe, args, { env: {} });
  const closed = new Promise(done => child.once("close", done));
  let diagnostic = "";
  child.stderr.setEncoding("utf8").on("data", chunk => { diagnostic += chunk; });
  child.stdin.on("error", e => { diagnostic += e.message; });
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity })[Symbol.asyncIterator]();
  async function next() {
    let timeout;
    try {
      return await Promise.race([lines.next(), new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("Sem saída do receptor")), 15000);
      })]);
    } finally {
      clearTimeout(timeout);
    }
  }
  try {
    await once(child, "spawn");
    const pid = child.pid;
    function write(row) {
      assert(child.exitCode === null && child.pid === pid, diagnostic);
      child.stdin.write(JSON.stringify(row) + "\n");
    }
    async function read() {
      const line = await next();
      assert(!line.done, diagnostic);
      return JSON.parse(line.value);
    }
    const send = row => { write(row); return read(); };
    const report = await scenario({ pid, send, write, read });
    child.stdin.end();
    assert((await next()).done, "resposta extra");
    await closed;
    assert.equal(child.exitCode, 0, diagnostic);
    return { pid, ...report };
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    await closed;
  }
}

function assertPing(reply, ephemeral = false, revision = 7) {
  assert.equal(reply.ok, true, JSON.stringify(reply));
  assert.equal(reply.result.route, "ping");
  assert.equal(reply.result.ephemeral, ephemeral);
  assert.equal(reply.result.revision, revision);
  assert.equal(reply.request, undefined);
  const actions = reply.result.actions;
  assert.deepEqual(actions.map(a => a.kind), ephemeral ? ["defer", "edit_original"] : ["send", "edit"]);
  assert(actions.every(a => a.ok));
  assert.equal(actions[1].flags, 32768);
  assert.equal(actions[1].components[0].type, 17);
  assert.equal(reply.state.playing, null);
  assert.equal(reply.state.next, null);
}

const answer = (event_id, protocol = "42", action = "resolve_confirmation") => ({
  reply_for: event_id, line: JSON.stringify({ v: 1, event_id, status: "ok", action, ephemeral: true, protocol }) + "\n",
});

async function trace(lab, port, { send, write, read }) {
  assert.deepEqual((await send(hello)).gateway, { op: 2, d: { client: "osaka-lab" } });
  assert((await send(ready)).ready);
  assert.equal((await send({ cache: [] })).error, "invalid_control");
  assert.equal((await send({ cache: { ...access.cache, card: ["50", "42"] } })).error, "invalid_cache");
  assert((await send(access)).cached);
  assertPing(await send(ping));
  const request = (await send(click)).request;
  assert.deepEqual(request, expected);
  // A resposta do auxiliar ainda não chegou. O slash da mesma guilda prossegue.
  assertPing(await send(slash), true);
  const reply = await send(answer("101"));
  assert.equal(reply.result.action, "resolve_confirmation");
  assert.equal(reply.result.ephemeral, true);
  assert.equal((await send(answer("101"))).error, "not_pending");
  await send({ frame: { op: 7 } });
  assert.deepEqual((await send(hello)).gateway, { op: 6, d: { seq: 4, session_id: "lab-u1" } });
  let seq = 4;
  function event(template, id, patch = {}) {
    const item = structuredClone(template);
    item.frame.s = ++seq;
    Object.assign(item.frame.d, { id: String(id) }, patch);
    return item;
  }
  assert.equal((await send(event(click, 101))).error, "duplicate");
  assert.equal((await send(event(ping, 100))).error, "duplicate");
  assert.equal((await send(event(ping, 100, { content: "!ping" }))).error, "conflict");
  assert((await send({ frame: { op: 0, t: "RESUMED", s: ++seq, d: {} } })).ready);

  const guild_id = Long.fromString("1");
  const set = async fields => {
    const result = await lab.coll.updateOne({ guild_id }, { $set: fields });
    assert.equal(result.modifiedCount, 1);
  };
  await set({ bot_prefix: "ΟΣ" });
  assert.equal((await send(event(ping, 103))).error, "unsupported");
  assertPing(await send(event(ping, 104, { content: "ΟΣping\u001c" })));
  assert.equal((await send(event(ping, 105, { content: "οςping" }))).error, "unsupported");
  assert.equal((await send({ ...event(slash, 106), ttl_ms: 0 })).error, "expired");

  const card = { message_id: "50", protocol: "FDB-000042" };
  assert((await send({ cache: { ...access.cache, card } })).cached);
  const native = event(click, 107);
  native.frame.d.data.custom_id = "feedback:resolve:FDB-000042";
  assert.equal((await send(native)).request.protocol, card.protocol);
  assert.equal((await send(answer("107", "42"))).error, "wrong_card");
  assert((await send({ cache: { ...access.cache, manage_threads: false } })).cached);
  assert.equal((await send(event(click, 108, { can_manage: true }))).request.can_manage, false);
  assert.equal((await send(answer("108", "42", "denied"))).result.action, "denied");

  // O painel publicou duas imagens incompatíveis na mesma revisão.
  await set({ tts_enabled: false, tts_last_disabled_revision: 7 });
  assert.equal((await send(event(slash, 109))).error, "invalid_revision");
  const before = await lab.coll.findOne({ guild_id });
  const old = await stopDisposable(lab, port);
  write({ reconfirm: "1" });
  write({ advance_ms: 1000 });
  const replies = [];
  // O driver pode perceber a queda imediatamente ou esperar a seleção.
  while (!replies.some(x => x.gateway)) replies.push(await read());
  assert.equal(replies.find(x => x.gateway).gateway.op, 1);
  write({ frame: { op: 11 } });
  while (replies.length < 4) replies.push(await read());
  assert(replies.some(r => r.ready));
  const failure = replies.find(r => r.reconfirmed).reconfirmed;
  assert.equal(failure.error, "unavailable");
  assert.equal(failure.state.voice_ready, false);
  await lab.restart();
  assert.notEqual((await lab.db.admin().command({ serverStatus: 1 })).pid, old);
  assert.deepEqual(await lab.coll.findOne({ guild_id }), before);
  assert.equal((await send({ reconfirm: "1" })).reconfirmed.ok, false);
  await set({ tts_enabled: true, tts_last_disabled_revision: 0 });
  assert.equal((await send({ reconfirm: "1" })).reconfirmed.state.voice_ready, true);
  assertPing(await send(event(slash, 110)), true);
  await lab.service.updateSettings("1", { "tts.enabled": false }, async () => {});
  const stopped = await send(event(slash, 111));
  assertPing(stopped, true, 8);
  assert.equal(stopped.state.voice_ready, false);
  assert.equal((await send(event(click, 101))).error, "duplicate");
  // Invalidação sem retomada exige autorização nova e preserva os recibos.
  const invalid = await send({ frame: { op: 9, d: false } });
  assert.deepEqual(invalid, { ready: false, sequence: null });
  assert.equal((await send(hello)).gateway.op, 2);
  assert((await send(ready)).ready);
  seq = 1;
  assert.equal((await send(event(slash, 112))).error, "unknown_member");
  assert((await send(access)).cached);
  assert.equal((await send(event(click, 101))).error, "duplicate");
  assertPing(await send(event(slash, 113)), true, 8);
  return { request, resumed: true, invalidated: true, restarted: true, metrics: await send({ metrics: true }) };
}

const baseRow = id => ({
  guild_id: Long.fromString(id), type: "guild", bot_prefix: "_", dashboard_revision: 7,
  dashboard_section_revisions: { tts: 7 }, tts_enabled: true, tts_last_disabled_revision: 0,
});
for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(mode + " · Gateway → MongoDB → ping e pedido de feedback", async t => {
    const lab = await mongoLab(replica);
    try {
      await lab.coll.insertOne(baseRow("1"));
      const port = new URL(lab.options.mongoUri).port;
      const result = await run(port, true, io => trace(lab, port, io));
      t.diagnostic(JSON.stringify({ mode, ...result }));
    } finally {
      await lab.close();
    }
  });
}

// Rajadas com relógio real. Partimos de um cliente aquecido em quatro guildas.
// Cada pedido tem exatamente uma resposta. A ordem só é exigida por guilda.
const ids = ["1", "2", "9007199254740993", "9007199254740995"];
async function burst(lab, { pid, send, read, write }) {
  assert.equal((await send({ frame: { op: 10, d: { heartbeat_interval: 60000 } } })).gateway.op, 2);
  assert((await send(ready)).ready);
  let seq = 1;
  function message(guild_id) {
    const id = String(++seq + 1000);
    return { frame: { ...ping.frame, s: seq, d: { ...ping.frame.d, id, guild_id } } };
  }
  for (const guild_id of ids) {
    assert((await send({ cache: { ...access.cache, guild_id } })).cached);
    assertPing(await send(message(guild_id)));
  }
  const snapshot = () => lab.coll.find({}).sort({ guild_id: 1 }).toArray();
  const before = await snapshot();
  const timing = [];
  const sample = async () => {
    const status = await readFile("/proc/" + pid + "/status", "utf8");
    const rssKiB = Number(/^VmRSS:\s+(\d+) kB$/m.exec(status)?.[1]);
    const stat = await readFile("/proc/" + pid + "/stat", "utf8");
    const fields = stat.slice(stat.lastIndexOf(")") + 2).split(" ");
    const cpuTicks = Number(fields[11]) + Number(fields[12]);
    assert(rssKiB > 0 && Number.isFinite(cpuTicks));
    return { rssKiB, cpuTicks };
  };
  const filter = { ns: "lab.settings" };
  const initial = await sample();
  await lab.db.command({ profile: 2, filter });
  try {
    for (let wave = 0; wave < 6; wave++) {
      const waiting = new Map();
      const queues = new Map(ids.map(id => [id, []]));
      for (let j = 0; j < 40; j++) {
        const guild = ids[j % ids.length];
        const packet = message(guild);
        const id = packet.frame.d.id;
        waiting.set(id, { guild, at: performance.now() });
        queues.get(guild).push(id);
        write(packet);
      }
      for (let j = 0; j < 40; j++) {
        const reply = await read();
        const item = waiting.get(reply.event_id);
        assert(item, JSON.stringify(reply));
        timing.push(performance.now() - item.at);
        assertPing(reply);
        assert.equal(reply.guild_id, item.guild);
        assert.equal(queues.get(item.guild).shift(), reply.event_id);
        waiting.delete(reply.event_id);
      }
      assert.equal(waiting.size, 0);
    }
  } finally {
    await lab.db.command({ profile: 0 });
  }
  const final = await sample();
  const ops = await lab.db.collection("system.profile").find(filter).toArray();
  assert.equal(ops.length, timing.length);
  assert(ops.every(r => r.op === "query" && r.command.find === "settings"));
  assert.deepEqual(await snapshot(), before);
  const metrics = await send({ metrics: true });
  assert.equal(metrics.completed, timing.length + ids.length);
  assert.equal(metrics.failed + metrics.rejected + metrics.abandoned, 0);
  assert(metrics.peak_running <= 4 && metrics.peak_outstanding <= 64);
  timing.sort((a, b) => a - b);
  const at = q => Number(timing[Math.ceil(timing.length * q) - 1].toFixed(3));
  return { finds: ops.length, p50ms: at(0.50), p95ms: at(0.95), metrics,
    rssKiB: [initial.rssKiB, final.rssKiB], cpuTicks: final.cpuTicks - initial.cpuTicks };
}

for (const replica of [false, true]) {
  const mode = replica ? "replica set" : "standalone";
  test(mode + " · seis rajadas de 40 pings, quatro guildas, sem escritas", async t => {
    const lab = await mongoLab(replica);
    try {
      await lab.coll.insertMany(ids.map(baseRow));
      const port = new URL(lab.options.mongoUri).port;
      const result = await run(port, false, io => burst(lab, io));
      t.diagnostic(JSON.stringify({ mode, ...result }));
    } finally {
      await lab.close();
    }
  });
}
