// Executar somente na cópia de integração, com o adaptador da #59.
import assert from "node:assert/strict";
import { execFile, spawn } from "node:child_process";
import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";
import { setTimeout as delay } from "node:timers/promises";
import { promisify } from "node:util";
import { mongoLab } from "../../../dashboard/backend/tests/integration/mongoLab.ts";

const require = createRequire(new URL("../../../dashboard/backend/package.json", import.meta.url));
const { Long } = require("mongodb");
const executable = resolve(process.argv[2], "examples", "gateway_pair");
const python = process.env.OSAKA_TEST_PYTHON || "python3";
const fixtures = process.argv[3] === "--fixtures";

for (const replica of [false, true]) {
  test("Gateway e cog · " + (fixtures ? "memória" : "socket") + " · " + (replica ? "replica set" : "standalone"), async t => {
    const lab = await mongoLab(replica);
    try {
      await lab.coll.insertMany(["1", "2"].map(id => ({
        guild_id: Long.fromString(id), type: "guild", bot_prefix: "_", dashboard_revision: 7,
        dashboard_section_revisions: { tts: 7 }, tts_enabled: true, tts_last_disabled_revision: 0,
      })));
      const rows = () => lab.coll.find().sort({ guild_id: 1 }).toArray();
      const before = await rows();
      const port = new URL(lab.options.mongoUri).port;
      if (fixtures) {
        const { stdout } = await promisify(execFile)(python, ["-I", "-B",
          resolve("../../crates/guild-source/lab/paired.py"), executable, port], { timeout: 25000 });
        const trace = JSON.parse(stdout);
        assert.equal(trace.calls, 8);
        assert.equal(trace.bridge, null);
        assert.deepEqual(await rows(), before);
        t.diagnostic(JSON.stringify({ replica, ...trace }));
        return;
      }
      const dir = await mkdtemp(join(tmpdir(), "u1-"));
      const socket = join(dir, "feedback.sock"), stats = join(dir, "stats.json");
      const helper = spawn(python, ["-I", "-B", "-u", resolve("../../hybrid/python/feedback.py"),
        "--socket", socket, "--stats", stats], { stdio: ["ignore", "ignore", "pipe"] });
      let diagnostic = "";
      helper.stderr.setEncoding("utf8").on("data", chunk => { diagnostic += chunk; });
      helper.on("error", err => { diagnostic += err.message; });
      const closed = new Promise(done => helper.once("close", done));
      try {
        const deadline = performance.now() + 15000;
        while (!await stat(stats).catch(() => false)) {
          assert(helper.pid && helper.exitCode === null && performance.now() < deadline, diagnostic);
          await delay(25);
        }
        const info = async () => JSON.parse(await readFile(stats, "utf8"));
        assert.equal((await info()).calls, 0);
        assert((await stat(socket)).isSocket());
        const { stdout } = await promisify(execFile)(executable, [port, socket], { timeout: 25000, env: {} });
        const trace = JSON.parse(stdout);
        const report = await info();
        assert.equal(helper.pid, report.pid);
        assert.equal(helper.exitCode, null);
        assert.equal(report.restored, 3);
        assert.equal(report.calls, 8);
        assert.equal(trace.bridge.attempts, 8);
        assert.equal(trace.actions.length, 8);
        assert.equal(trace.pings, 2);
        assert.equal(trace.duplicates, 8);
        assert.equal(trace.heartbeats, 8);
        assert.deepEqual(await rows(), before);
        t.diagnostic(JSON.stringify({ replica, python: report.pid, calls: report.calls,
          restored: report.restored, ...trace }));
      } finally {
        if (helper.pid && helper.exitCode === null) helper.kill("SIGTERM");
        await closed;
        await rm(dir, { recursive: true, force: true });
      }
    } finally {
      await lab.close();
    }
  });
}
