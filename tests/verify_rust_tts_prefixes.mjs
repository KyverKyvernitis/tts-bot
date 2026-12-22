// Executado por verify_rust_tts_prefixes.py na cópia do backend de Atlas.
// Como no modal.mjs de Órion, pausar o painel na primeira autorização.
import assert from "node:assert/strict";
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

try {
  send(lab.options.mongoUri);
  for await (const line of input) {
    const { action, id, field, choice, botFirst } = JSON.parse(line);
    if (action === "restart") {
      await lab.restart();
      send(lab.options.mongoUri);
    } else if (action === "read") {
      send(prefixes(await lab.service.getSettings(id)));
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
  await lab.close();
}
