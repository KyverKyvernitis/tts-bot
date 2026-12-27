import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { MongoClient } from "mongodb";
import { createDashboardConfigService } from "../../src/services/dashboardConfigService.js";

// Aceita só o executável. Nunca usa uma URI ou um diretório de dados configurado.
export async function mongoLab(replica: boolean) {
  const socket = createServer();
  socket.listen(0, "127.0.0.1");
  await once(socket, "listening");
  const address = socket.address();
  socket.close();
  await once(socket, "close");
  assert(address && typeof address !== "string");
  const port = String(address.port);
  const host = "127.0.0.1:" + port;
  const path = await mkdtemp(join(tmpdir(), "osaka-03d-"));
  const options = {
    mongoUri: "mongodb://" + host + "/?directConnection=true&serverSelectionTimeoutMS=5000",
    mongoDbName: "lab", mongoCollectionName: "settings",
  };
  let child: ChildProcess;
  let client: MongoClient;
  let service: ReturnType<typeof createDashboardConfigService>;

  async function start(first: boolean) {
    child = spawn(process.env.OSAKA_TEST_MONGOD || "mongod", [
      "--dbpath", path, "--port", port, "--bind_ip", "127.0.0.1", "--nounixsocket",
      "--logpath", join(path, "mongo.log"), "--logappend", "--wiredTigerCacheSizeGB", "0.25",
      ...(replica ? ["--replSet", "lab", "--oplogSize", "50"] : []),
    ], { stdio: "ignore" });
    await once(child, "spawn");
    client = await new MongoClient(options.mongoUri).connect();
    const admin = client.db("admin");
    assert.equal((await admin.command({ serverStatus: 1 })).pid, child.pid);
    if (replica && first) {
      await admin.command({ replSetInitiate: { _id: "lab", members: [{ _id: 0, host }] } });
    }
    const limit = Date.now() + 15000;
    while (!(await admin.command({ hello: 1 })).isWritablePrimary) {
      assert(Date.now() < limit, "primário indisponível");
      await delay(100);
    }
    service = createDashboardConfigService(options);
  }

  async function stop() {
    await service?.close();
    await client?.close();
    if (child?.pid && child.exitCode === null && child.signalCode === null) {
      const exit = once(child, "exit");
      child.kill("SIGTERM");
      await exit;
    }
  }

  async function close() {
    await stop();
    await rm(path, { recursive: true, force: true });
  }

  try {
    await start(true);
  } catch (error) {
    await close();
    throw error;
  }
  return {
    options, close,
    get db() { return client.db(options.mongoDbName); },
    get coll() { return client.db(options.mongoDbName).collection(options.mongoCollectionName); },
    get service() { return service; },
    async restart() { await stop(); await start(false); },
  };
}
