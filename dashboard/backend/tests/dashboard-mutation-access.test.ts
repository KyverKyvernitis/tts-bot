import assert from "node:assert/strict";
import test from "node:test";
import type { Request, Response } from "express";
import { registerDashboardApiMutationRoutes } from "../src/routes/dashboardApiMutationRoutes.js";
import type { RegisterDashboardApiRoutesOptions } from "../src/routes/dashboardApiRouteTypes.js";
import { verifyDashboardAccess } from "../src/services/discordGuildAccess.js";

const guildId = "123456789012345678";
const user = { id: "123456789012345681" };
const origin = "https://dashboard.example.test";

test("o PATCH consulta os cargos atuais mesmo com a leitura em cache", async (t) => {
  const oldToken = process.env.DISCORD_BOT_TOKEN;
  const oldOwners = process.env.DASHBOARD_ADMIN_USER_IDS;
  process.env.DISCORD_BOT_TOKEN = "synthetic";
  process.env.DASHBOARD_ADMIN_USER_IDS = "123456789012345690";
  t.after(() => {
    if (oldToken === undefined) delete process.env.DISCORD_BOT_TOKEN;
    else process.env.DISCORD_BOT_TOKEN = oldToken;
    if (oldOwners === undefined) delete process.env.DASHBOARD_ADMIN_USER_IDS;
    else process.env.DASHBOARD_ADMIN_USER_IDS = oldOwners;
  });
  let now = 1_800_000_000_000;
  t.mock.method(Date, "now", () => now);
  let permissions = "32";
  let roleReads = 0;
  let saves = 0;
  t.mock.method(globalThis, "fetch", async (url: string) => {
    if (url.endsWith("/users/@me")) return Response.json(user);
    if (url.endsWith("/guilds/" + guildId)) return Response.json({ owner_id: "123456789012345689" });
    if (url.endsWith("/members/" + user.id)) return Response.json({ roles: [] });
    if (url.endsWith("/roles")) {
      roleReads++;
      if (permissions === "offline") throw new Error("indisponível");
      return Response.json([{ id: guildId, permissions }]);
    }
    throw new Error("recurso inesperado");
  });
  type Handler = (req: Request, res: Response) => Promise<void>;
  let patch!: Handler;
  registerDashboardApiMutationRoutes({
    app: { patch: (_: string, handler: Handler) => { patch = handler; } },
    configService: {
      updateSettings: async () => { saves++; return { ok: true, revision: 8 }; },
      getSummary: async () => { throw new Error("resumo indisponível"); },
    },
    sessionService: { getSession: async () => ({ accessToken: "synthetic" }) },
    publicOrigin: origin,
    allowedOrigins: new Set([origin]),
  } as unknown as RegisterDashboardApiRoutesOptions);
  async function save() {
    let status = 0;
    let body: Record<string, unknown> = {};
    const req = { ip: "local", headers: { origin }, params: { guildId }, query: {}, body: { updates: { "tts.enabled": false } } };
    const res = {
      setHeader: (_: string, value: string) => assert.match(value, /no-store/),
      type() {},
      status(code: number) { status = code; return this; },
      json(value: Record<string, unknown>) { body = value; },
    };
    await patch(req as unknown as Request, res as unknown as Response);
    return { status, body };
  }
  // Duas leituras consecutivas reutilizam os mesmos cargos.
  for (let i = 0; i < 2; i++) assert.ok((await verifyDashboardAccess("synthetic", guildId, user)).ok);
  assert.equal(roleReads, 1);
  now += 1000;
  permissions = "2";
  assert.equal((await save()).status, 403);
  assert.equal(saves, 0);
  assert.equal(roleReads, 2);
  assert.equal((await verifyDashboardAccess("synthetic", guildId, user)).ok, false);
  permissions = "8";
  const result = await save();
  assert.equal(result.status, 200);
  assert.equal(result.body.summary_error, "summary_refresh_failed");
  assert.equal(saves, 1);
  permissions = "offline";
  assert.equal((await save()).status, 403);
  assert.equal(saves, 1);
  assert.equal(roleReads, 4);
});
