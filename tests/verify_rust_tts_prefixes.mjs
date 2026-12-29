// Executado por verify_rust_tts_prefixes.py na cópia do backend de Atlas.
// Como no modal.mjs de Órion, pausar o painel na primeira autorização.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createRequire } from "node:module";
import { resolve } from "node:path";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const { mongoLab } = await import(pathToFileURL(resolve("tests/integration/mongoLab.ts")));
const lab = await mongoLab(process.argv[2] === "replica");
const input = createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const send = value => console.log(JSON.stringify(value));
const prefixes = ({ values }) => [
  values["general.bot_prefix"], values["tts.atts_prefix"], values["tts.teto_prefix"],
  values["tts.edge_prefix"], values["tts.gtts_prefix"],
];

// Rodada 8. Abrir o Express apenas para os casos que pedem o PATCH.
// Só o cliente HTTP local usa a rede. Sessão e Discord são sintéticos.
let server;
async function localDashboard() {
  const express = createRequire(resolve("package.json"))("express");
  const routes = name => import(pathToFileURL(resolve(`src/routes/${name}.ts`)));
  const { registerDashboardApiMutationRoutes } = await routes("dashboardApiMutationRoutes");
  const { registerDashboardApiReadRoutes } = await routes("dashboardApiReadRoutes");
  const app = express();
  app.use(express.json());
  const origin = "https://osaka.example.test";
  const options = {
    app, publicOrigin: origin, allowedOrigins: new Set([origin]),
    sessionService: { getSession: async () => ({ accessToken: "simulado" }) },
    // O mongoLab cria um serviço novo no reinício.
    configService: {
      getSettings: id => lab.service.getSettings(id),
      getSummary: id => lab.service.getSummary(id),
      updateSettings: (...args) => lab.service.updateSettings(...args),
    },
  };
  registerDashboardApiMutationRoutes(options);
  registerDashboardApiReadRoutes(options);
  const localFetch = globalThis.fetch;
  const user = "123456789012345691";
  process.env.DISCORD_BOT_TOKEN = "simulado";
  process.env.DASHBOARD_ADMIN_USER_IDS = "123456789012345699";
  let checks = 0;
  globalThis.fetch = async url => {
    if (url.endsWith("/users/@me")) return Response.json({ id: user });
    if (/\/guilds\/\d{18}$/.test(url)) return Response.json({ owner_id: "123456789012345690" });
    if (url.endsWith("/members/" + user)) return Response.json({ roles: [] });
    const roles = url.match(/\/guilds\/(\d{18})\/roles$/);
    if (roles) {
      checks++;
      return Response.json([{ id: roles[1], permissions: "32" }]);
    }
    throw Error("Recurso não previsto do Discord simulado");
  };
  server = app.listen(0, "127.0.0.1");
  await once(server, "listening");
  return async (id, updates) => {
    assert.match(id, /^\d{18}$/);
    checks = 0;
    const url = `http://127.0.0.1:${server.address().port}/api/dashboard/guild/${id}/settings`;
    const response = await localFetch(url, updates === undefined ? {} : {
      method: "PATCH", headers: { origin, "Content-Type": "application/json" },
      body: JSON.stringify({ updates }),
    });
    assert.equal(response.status, 200);
    assert.match(response.headers.get("cache-control"), /no-store/);
    const data = await response.json();
    assert.equal(data.ok, true);
    if (updates !== undefined) assert.equal(checks, 2);
    return updates === undefined ? prefixes(data) : { revision: data.revision, prefixes: prefixes(data) };
  };
}

try {
  let request;
  send(lab.options.mongoUri);
  for await (const line of input) {
    const { action, id, field, choice, botFirst, updates } = JSON.parse(line);
    if (action === "restart" || action === "uri") {
      if (action === "restart") await lab.restart();
      send(lab.options.mongoUri);
    } else if (action === "patch") {
      request ??= await localDashboard();
      if (updates === undefined) {
        send(await request(id, { "tts.gtts_prefix": choice }));
        continue;
      }
      // Contar só as escritas do serviço Node durante o PATCH da reentrega.
      const collection = Object.getPrototypeOf(lab.coll);
      const original = collection.updateOne;
      let writes = 0;
      collection.updateOne = async function (...args) {
        const result = await original.apply(this, args);
        if (result.matchedCount || result.upsertedCount) writes++;
        return result;
      };
      try {
        const result = await request(id, updates);
        send({ ...result, writes });
      } finally {
        collection.updateOne = original;
      }
    } else if (action === "read") {
      send(request ? await request(id) : prefixes(await lab.service.getSettings(id)));
    } else {
      assert.equal(action, "write");
      let checks = 0;
      try {
        const result = await lab.service.updateSettings(id, { [field]: choice }, async () => {
          if (++checks === 1 && botFirst) {
            send("ready");
            assert.equal(JSON.parse((await input.next()).value).action, "resume");
          }
        });
        assert.equal(result.ok, true);
        send({ checks, revision: result.revision, prefixes: prefixes(result) });
      } catch (error) {
        if (error.code !== "invalid_setting") throw error;
        send({ checks, error: error.code, field: error.fieldId });
      }
    }
  }
} finally {
  server?.close();
  await lab.close();
}
