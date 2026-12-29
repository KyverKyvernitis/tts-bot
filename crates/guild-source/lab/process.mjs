// Um único subprocesso para a sessão inteira. Cada recusa também tem resposta.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createInterface } from "node:readline";
import { resolve } from "node:path";

export async function withNative(bin, port, run) {
  const child = spawn(resolve(bin, "bot-mongo"), ["--port", port], { env: {} });
  const closed = new Promise(done => child.once("close", done));
  const lines = createInterface({ input: child.stdout, crlfDelay: Infinity })[Symbol.asyncIterator]();
  let diagnostic = "";
  child.stderr.setEncoding("utf8").on("data", chunk => { diagnostic += chunk; });
  child.stdin.on("error", e => { diagnostic += e.message; });
  let pending = false;

  async function next() {
    let timer;
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error("Sem resposta de bot-mongo")), 20000);
    });
    try {
      return await Promise.race([lines.next(), timeout]);
    } finally {
      clearTimeout(timer);
    }
  }

  try {
    await once(child, "spawn");
    const pid = child.pid;
    const send = async event => {
      assert(!pending && child.pid === pid && child.exitCode === null, diagnostic);
      pending = true;
      child.stdin.write(JSON.stringify(event) + "\n");
      const line = await next();
      assert(!line.done, diagnostic || "Fim inesperado do processo");
      const reply = JSON.parse(line.value);
      assert.equal(reply.guild_id, String(event.guild_id));
      assert.equal(typeof reply.ok, "boolean");
      assert.equal(typeof reply.state.voice_ready, "boolean");
      assert.equal(reply.ok, "result" in reply);
      assert.notEqual(reply.ok, "error" in reply);
      pending = false;
      return reply;
    };
    const result = await run(send, pid);
    assert(!pending);
    child.stdin.end();
    assert((await next()).done, "Linha excedente do processo");
    await closed;
    assert.equal(child.exitCode, 0, diagnostic);
    return { pid, ...result };
  } finally {
    if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    await closed;
  }
}
