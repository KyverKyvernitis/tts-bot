import assert from "node:assert/strict";
import test from "node:test";
import type { Request, Response } from "express";
import { MongoClient } from "mongodb";
import { registerDashboardApiMutationRoutes } from "../src/routes/dashboardApiMutationRoutes.js";
import type { RegisterDashboardApiRoutesOptions } from "../src/routes/dashboardApiRouteTypes.js";
import { createDashboardConfigService } from "../src/services/dashboardConfigService.js";

const origin = "https://dashboard.example.test";
const guildId = "123456789012345678";

test("o PATCH confirma a sessão e o acesso após o planejamento, antes da primeira escrita", async (t) => {
  const originalToken = process.env.DISCORD_BOT_TOKEN;
  const originalOwners = process.env.DASHBOARD_ADMIN_USER_IDS;
  process.env.DISCORD_BOT_TOKEN = "synthetic";
  process.env.DASHBOARD_ADMIN_USER_IDS = "123456789012345699";
  t.after(() => {
    if (originalToken === undefined) delete process.env.DISCORD_BOT_TOKEN;
    else process.env.DISCORD_BOT_TOKEN = originalToken;
    if (originalOwners === undefined) delete process.env.DASHBOARD_ADMIN_USER_IDS;
    else process.env.DASHBOARD_ADMIN_USER_IDS = originalOwners;
  });

  let planned = false;
  let scenario = "";
  let writes = 0;
  let revisions = 0;
  let accessReads = 0;
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.endsWith("/users/@me")) {
      const changed = planned && scenario === "changed";
      return Response.json({ id: changed ? "123456789012345682" : "123456789012345681" });
    }
    if (url.endsWith("/guilds/" + guildId)) return Response.json({ owner_id: "123456789012345690" });
    if (url.includes("/members/")) return Response.json({ roles: [] });
    if (url.endsWith("/roles")) {
      accessReads++;
      const permissions = planned && scenario === "revoked" ? "2" : "32";
      return Response.json([{ id: guildId, permissions }]);
    }
    throw new Error("recurso inesperado");
  });

  // A primeira consulta ao banco acontece depois da autorização de entrada.
  const collection = {
    async findOne() { planned = true; return null; },
    async updateOne() { writes++; },
    async findOneAndUpdate() { revisions++; return { dashboard_revision: 8 }; },
  };
  t.mock.method(MongoClient.prototype, "connect", async function (this: MongoClient) { return this; });
  t.mock.method(MongoClient.prototype, "db", () => ({ collection: () => collection }));
  const configService = createDashboardConfigService({
    mongoUri: "mongodb://127.0.0.1:1", mongoDbName: "isolated", mongoCollectionName: "config",
  });
  type Handler = (req: Request, res: Response) => Promise<void>;
  let patch!: Handler;
  registerDashboardApiMutationRoutes({
    app: { patch: (_: string, handler: Handler) => { patch = handler; } },
    configService,
    sessionService: { getSession: async () => {
      if (planned && scenario === "expired") return null;
      return { accessToken: planned && scenario === "changed" ? "secondary" : "primary" };
    } },
    publicOrigin: origin,
    allowedOrigins: new Set([origin]),
  } as unknown as RegisterDashboardApiRoutesOptions);

  async function save(mode: string) {
    planned = false;
    scenario = mode;
    const responses: number[] = [];
    let status = 0;
    const res = {
      setHeader() {}, type() {},
      status(code: number) { status = code; return this; },
      json() { responses.push(status); },
    };
    const req = { ip: "test", headers: { origin }, params: { guildId }, query: {},
      body: { updates: { "tts.enabled": false, "birthday.enabled": false } } };
    await patch(req as unknown as Request, res as unknown as Response);
    assert.ok(planned);
    return responses;
  }
  assert.deepEqual(await save("revoked"), [403]);
  assert.equal(accessReads, 2);
  assert.deepEqual(await save("expired"), [401]);
  assert.deepEqual(await save("changed"), [403]);
  assert.equal(writes, 0);
  assert.equal(revisions, 0);
  assert.deepEqual(await save("allowed"), [200]);
  assert.equal(writes, 2);
  assert.equal(revisions, 1);
});
