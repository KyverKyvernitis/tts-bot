import assert from "node:assert/strict";
import test from "node:test";
import type { Request, Response } from "express";
import { Long, MongoClient, MongoServerError } from "mongodb";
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
  let concurrentPrefix = "!";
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
    find() {
      return {
        limit() { return this; },
        async toArray() {
          planned = true;
          if (scenario === "legacy") return [{ guild_id: Long.fromString(guildId), _id: "old", dashboard_revision: 7 }];
          const guild = { type: "guild", guild_id: Long.fromString(guildId), _id: "one", dashboard_revision: 7 };
          return [scenario === "prefix-race" ? { ...guild, bot_prefix: concurrentPrefix } : guild];
        },
      };
    },
    async updateOne(where: Record<string, unknown>, change: { $set: Record<string, unknown> }) {
      writes++;
      if (where.type === "guild") {
        assert.deepEqual(where.dashboard_revision, { $eq: 7 });
        assert.equal(change.$set.dashboard_revision, 8);
        if (scenario === "prefix-race") {
          assert.deepEqual(where.bot_prefix, { $eq: "!" });
          assert.deepEqual(where.atts_prefix, { $exists: false });
          concurrentPrefix = "?";
          return { acknowledged: true, matchedCount: 0 };
        }
        assert.equal(change.$set.tts_last_disabled_revision, 8);
        if (scenario === "conflict") return { acknowledged: true, matchedCount: 0 };
        revisions++;
      }
      return { acknowledged: true, matchedCount: 1 };
    },
  };
  t.mock.method(MongoClient.prototype, "withSession", async (run: Function) => {
    if (scenario === "standalone") throw new MongoServerError({ code: 20, message: "transactions unavailable" });
    return run({ withTransaction: (fn: Function) => fn() });
  });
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
      json(body: { field?: string; error?: string }) {
        if (mode === "invalid-prefix" || mode === "prefix-race") {
          assert.equal(body.error, "invalid_setting");
          assert.equal(body.field, "tts.atts_prefix");
        }
        responses.push(status);
      },
    };
    const updates = mode === "invalid-prefix" || mode === "prefix-race"
      ? { "tts.atts_prefix": mode === "prefix-race" ? "?" : "_" }
      : { "tts.enabled": false, "birthday.enabled": false };
    const req = { ip: "test", headers: { origin }, params: { guildId }, query: {}, body: { updates } };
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
  assert.deepEqual(await save("standalone"), [503]);
  assert.deepEqual(await save("legacy"), [409]);
  assert.deepEqual(await save("invalid-prefix"), [400]);
  assert.equal(writes, 0);
  assert.deepEqual(await save("allowed"), [200]);
  assert.equal(writes, 2);
  assert.equal(revisions, 1);
  const before = accessReads;
  assert.deepEqual(await save("conflict"), [409]);
  assert.equal(writes, 5); // Se falhar a revisão, não tocar no aniversário.
  assert.equal(revisions, 1);
  assert.equal(accessReads - before, 4); // Entrada e três revalidações.
  assert.deepEqual(await save("prefix-race"), [400]);
  assert.equal(writes, 6); // A releitura rejeitou a colisão antes de uma segunda gravação.
  assert.equal(revisions, 1);
  await configService.close();
});
