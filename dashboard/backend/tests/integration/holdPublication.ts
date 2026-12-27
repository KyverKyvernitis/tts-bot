// Processo filho exclusivo do ensaio de interrupção. Pausa depois do ACK do
// MongoDB, dentro da transação que ainda não enviou a mudança de aniversário.
import assert from "node:assert/strict";
import { once } from "node:events";
import { Collection } from "mongodb";
import { createDashboardConfigService } from "../../src/services/dashboardConfigService.js";

assert(process.send);
const [{ options, id, updates }] = await once(process, "message");
assert(options.mongoUri.startsWith("mongodb://127.0.0.1:"));
const original = Collection.prototype.updateOne;
Collection.prototype.updateOne = async function (filter, update, opts) {
  const result = await original.call(this, filter, update, opts);
  assert.equal(filter.type, "guild");
  assert.equal(result.matchedCount, 1);
  assert.equal(opts?.session?.inTransaction(), true);
  process.send!("guild-staged");
  await once(process, "disconnect");
  throw new Error("fim do ensaio");
};
await createDashboardConfigService(options).updateSettings(id, updates, async () => {});
