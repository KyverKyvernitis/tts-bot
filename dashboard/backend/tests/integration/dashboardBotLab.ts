// Laboratório 04D. Só a sessão e o Discord são simulados. Os handlers,
// as duas verificações de acesso, o repositório e o MongoDB são os do painel.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { once } from "node:events";
import { statSync } from "node:fs";
import { isAbsolute } from "node:path";
import express from "express";
import { Collection, Long, type Document } from "mongodb";
import { registerDashboardApiMutationRoutes } from "../../src/routes/dashboardApiMutationRoutes.js";
import { registerDashboardApiReadRoutes } from "../../src/routes/dashboardApiReadRoutes.js";
import type { DashboardSessionService } from "../../src/services/dashboardSessionService.js";
import { recordsForBot, replaySkip, withReplay, type Send } from "./botReplay.js";
import { mongoLab } from "./mongoLab.js";

const mongod = process.env.OSAKA_TEST_MONGOD;
// No cruzamento com 04A, o leitor nativo é obrigatório se configurado.
const source = process.env.OSAKA_TEST_GUILD_SOURCE;
assert(!source || isAbsolute(source), "OSAKA_TEST_GUILD_SOURCE deve ser um caminho absoluto");
export const integrationSkip = replaySkip || (
  mongod && statSync(mongod, { throwIfNoEntry: false })?.isFile()
    ? false : "Pendente: defina OSAKA_TEST_MONGOD com o executável do MongoDB local"
) || (source !== undefined && !statSync(source, { throwIfNoEntry: false })?.isFile()
  ? "Pendente: OSAKA_TEST_GUILD_SOURCE não aponta para o leitor compilado" : false);

type Lab = Awaited<ReturnType<typeof mongoLab>>;
type Options = { status?: number; authorize?: (check: number) => Promise<boolean> };
const origin = "https://osaka.example.test";
const user = "123456789012345691";

async function openDashboard(lab: Lab) {
  const app = express();
  app.use(express.json());
  const unexpected = () => assert.fail("Operação de sessão fora do ensaio");
  const sessionService: DashboardSessionService = {
    sessionCookieName: "lab", oauthCookieName: "lab-oauth",
    issueOAuthState: unexpected, validateOAuthState: unexpected, clearOAuthCookie: unexpected,
    createSession: unexpected, destroySession: unexpected, clearSessionCookie: unexpected,
    getSession: async () => ({
      id: "lab", accessToken: "simulado", refreshToken: null,
      accessExpiresAt: null, expiresAt: Date.now() + 60_000,
    }),
  };
  const options = {
    app, sessionService, publicOrigin: origin, allowedOrigins: new Set([origin]),
    // O mongoLab troca de serviço a cada reinício.
    configService: {
      ...lab.service,
      getSettings: (id: string) => lab.service.getSettings(id),
      getSummary: (id: string) => lab.service.getSummary(id),
      updateSettings: (...args: Parameters<Lab["service"]["updateSettings"]>) => lab.service.updateSettings(...args),
    },
  };
  registerDashboardApiMutationRoutes(options);
  registerDashboardApiReadRoutes(options);
  const server = app.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address === "object");
  const api = `http://127.0.0.1:${address.port}/api/dashboard/guild`;

  async function request(id: string, updates?: Document, { status = 200, authorize }: Options = {}) {
    assert.match(id, /^\d{15,19}$/);
    const localFetch = globalThis.fetch;
    const update = Collection.prototype.updateOne;
    let checks = 0, attempts = 0;
    const writes: string[] = [];
    let mockError: unknown;
    globalThis.fetch = async input => {
      const url = String(input);
      const guild = "https://discord.com/api/v10/guilds/" + id;
      try {
        if (url === "https://discord.com/api/v10/users/@me") return Response.json({ id: user });
        if (url === guild) return Response.json({ owner_id: "123456789012345690" });
        if (url === guild + "/members/" + user) return Response.json({ roles: [] });
        assert.equal(url, guild + "/roles");
        checks++;
        const allowed = !authorize || await authorize(checks);
        return Response.json([{ id, permissions: allowed ? "32" : "0" }]);
      } catch (error) {
        // O cliente do Discord normalmente converte uma exceção em recusa.
        // Preservar a causa para que um erro do teste não passe por revogação.
        mockError = error;
        throw error;
      }
    };
    // O serviço abre seu próprio cliente. Contar inclusive tentativas sem
    // correspondência e escritas preparadas, conferindo o commit por outra conexão.
    Collection.prototype.updateOne = async function (filter, changes, opts) {
      attempts++;
      const result = await update.call(this, filter, changes, opts);
      if (result.matchedCount || result.upsertedCount) writes.push(String(filter.type));
      return result;
    };
    try {
      const response = await localFetch(`${api}/${id}/settings`, {
        signal: AbortSignal.timeout(20_000),
        redirect: "error",
        ...(updates && {
          method: "PATCH", headers: { origin, "content-type": "application/json" },
          body: JSON.stringify({ updates }),
        }),
      });
      const data: Document = await response.json();
      if (mockError) throw mockError;
      assert.equal(response.status, status, JSON.stringify(data));
      assert.match(response.headers.get("cache-control") ?? "", /no-store/);
      assert.equal(data.ok, status === 200);
      if (!updates) assert.equal(attempts, 0, "GET não pode gravar");
      if (updates && data.ok) assert(checks >= 2, "faltou revalidar a permissão de escrita");
      return { data, checks, attempts, writes };
    } finally {
      Collection.prototype.updateOne = update;
      globalThis.fetch = localFetch;
    }
  }

  // Vincular cada lote à linha exata recebida na hora da consulta. A revisão
  // 8, por exemplo, pode só ser entregue quando o painel já publicou a 10.
  const lines = new WeakMap<object, string>();
  async function records(id: string, op: "observe" | "refresh" | "mixed" = "observe") {
    const raw = await lab.coll.find({
      guild_id: Long.fromString(id),
      ...(op === "mixed" ? { type: { $in: ["guild", "user"] } }
        : { user_id: null, type: { $in: ["guild", null, ""] } }),
    }, { projection: { _id: 0 }, promoteValues: false }).toArray();
    const docs = recordsForBot(raw);
    if (source && op !== "mixed") {
      // execFileSync exige saída zero. Nunca passar URI, credenciais ou dados
      // do painel ao executável. O leitor consulta a porta do laboratório.
      const port = new URL(lab.options.mongoUri).port;
      const line = execFileSync(source, ["--port", port, op, id], {
        encoding: "utf8", env: {}, timeout: 15_000, killSignal: "SIGKILL",
      });
      assert.deepEqual(JSON.parse(line), { guild_id: id, op, records: docs });
      lines.set(docs, line);
    }
    return docs;
  }

  async function replay(run: (send: Send, inject: Send) => Promise<void>) {
    await withReplay((send, sendLine) => run(async event => {
      if (!source || (event.op !== "observe" && event.op !== "refresh")) return send(event);
      assert(Array.isArray(event.records));
      const line = lines.get(event.records);
      assert(line, "Faltou a imagem persistida do leitor 04A");
      assert.deepEqual(JSON.parse(line), event);
      return sendLine(line);
    }, send)); // A injeção de perfis malformados é explícita no cenário adversarial.
  }

  return {
    lab, records, replay,
    async seed(id: string, extra: Document = {}) {
      const guild_id = Long.fromString(id);
      assert.equal(guild_id.toString(), id);
      await lab.coll.insertMany([
        { type: "guild", guild_id, bot_prefix: "!", tts_enabled: true, dashboard_revision: 7,
          dashboard_changed_sections: ["tts"], dashboard_section_revisions: { tts: 7 },
          tts_last_disabled_revision: 0, ...extra },
        { type: "birthday_config", guild_id, announce_hour: 8 },
      ]);
    },
    patch: (id: string, updates: Document, opts?: Options) => request(id, updates, opts),
    read: async (id: string) => (await request(id)).data,
    async close() {
      const closed = once(server, "close");
      server.close();
      await closed;
    },
  };
}

export type Dashboard = Omit<Awaited<ReturnType<typeof openDashboard>>, "close">;

export async function withDashboard(replica: boolean, run: (dashboard: Dashboard) => Promise<void>) {
  const lab = await mongoLab(replica);
  const env = { DISCORD_BOT_TOKEN: process.env.DISCORD_BOT_TOKEN,
    DASHBOARD_ADMIN_USER_IDS: process.env.DASHBOARD_ADMIN_USER_IDS };
  process.env.DISCORD_BOT_TOKEN = "simulado";
  process.env.DASHBOARD_ADMIN_USER_IDS = "123456789012345699";
  try {
    await lab.coll.createIndex({ guild_id: 1, type: 1 }, { unique: true, partialFilterExpression: { type: "guild" } });
    await lab.coll.createIndex({ guild_id: 1, user_id: 1, type: 1 }, { unique: true });
    const dashboard = await openDashboard(lab);
    try {
      await run(dashboard);
    } finally {
      await dashboard.close();
    }
  } finally {
    for (const [name, value] of Object.entries(env)) {
      if (value === undefined) delete process.env[name];
      else process.env[name] = value;
    }
    await lab.close();
  }
}
