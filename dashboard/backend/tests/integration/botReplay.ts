import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { statSync } from "node:fs";
import { isAbsolute } from "node:path";
import type { Readable } from "node:stream";
import { Int32, Long, type Document } from "mongodb";

const binary = process.env.OSAKA_TEST_BOT;
assert(!binary || isAbsolute(binary), "OSAKA_TEST_BOT deve ser um caminho absoluto");
export const replaySkip: string | false = binary && statSync(binary, { throwIfNoEntry: false })?.isFile()
  ? false : "Pendente até definir OSAKA_TEST_BOT com o caminho absoluto do bot compilado";

type State = {
  revision: number | null;
  tts_revision: number | null;
  tts_enabled: boolean | null;
  voice_ready: boolean;
  generation: number | null;
  playing: number | null;
  reserved: number | null;
  next: number | null;
  discarded: number[];
};
export type Reply = { guild_id: string; state: State } & (
  | { ok: true; result: Record<string, unknown>; error?: never }
  | { ok: false; error: string; result?: never }
);
export type Send = (event: { guild_id: string; op: string; [key: string]: unknown }) => Promise<Reply>;
export type SendLine = (line: string) => Promise<Reply>;

// Apenas IDs do Discord viram texto. Um número no prefixo ou no UUID de
// sessão precisa continuar inválido, e toda revisão continua numérica.
function encode(data: object) {
  const sections = new WeakSet<object>();
  const idLists = new WeakSet<object>();
  return JSON.stringify(data, function (key, value) {
    // O replacer recebe o resultado de toJSON. Conferir o tipo BSON original
    // antes de aceitar, por exemplo, Date como sessão ou Double como revisão.
    const raw = this[key];
    if (typeof raw?.toJSON === "function" && !(raw instanceof Int32)) {
      throw new TypeError(`Conversão BSON inesperada em ${key}`);
    }
    if (key === "dashboard_section_revisions" && value && typeof value === "object") sections.add(value);
    const id = !sections.has(this) && key !== "tts_voice_session_id" && (/_ids?$/.test(key) || idLists.has(this));
    if (id && Array.isArray(value)) idLists.add(value);
    if (Long.isLong(value) || typeof value === "bigint") {
      if (id) return value.toString();
      value = Number(value.toString());
    }
    if (typeof value === "number") {
      assert(Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value)),
        `Número sem representação exata em ${key}`);
    }
    return value;
  });
}

export function recordsForBot(docs: Document[]): Record<string, unknown>[] {
  return JSON.parse(encode(docs));
}

function decode(line: string, guild: string): Reply {
  const reply = JSON.parse(line);
  assert.equal(reply.guild_id, guild);
  assert.equal(typeof reply.ok, "boolean");
  if (reply.ok) {
    assert(reply.result && typeof reply.result === "object" && !Array.isArray(reply.result));
    assert(!("error" in reply));
  } else {
    assert(typeof reply.error === "string" && reply.error.length > 0);
    assert(!("result" in reply));
  }
  const s = reply.state;
  assert(s && typeof s.voice_ready === "boolean");
  assert(s.tts_enabled === null || typeof s.tts_enabled === "boolean");
  const uint = (n: number) => Number.isSafeInteger(n) && n >= 0;
  for (const k of ["revision", "tts_revision", "generation", "playing", "reserved", "next"]) {
    assert(s[k] === null || uint(s[k]), `Estado inválido em ${k}`);
  }
  assert(Array.isArray(s.discarded) && s.discarded.every(uint));
  return reply;
}

// Um EOF sem delimitador não conclui uma resposta, mesmo com JSON válido.
async function* readLines(output: Readable) {
  const utf8 = new TextDecoder("utf-8", { fatal: true });
  let tail = "";
  for await (const chunk of output) {
    const lines = (tail + utf8.decode(chunk, { stream: true })).split("\n");
    tail = lines.pop()!;
    yield* lines;
  }
  assert(!tail && !utf8.decode(), "Resposta NDJSON sem quebra de linha final");
}

/** Uma sessão por cenário. Só o NDJSON entra no processo, inclusive nas recusas. */
export async function withReplay<T>(run: (send: Send, sendLine: SendLine) => Promise<T>): Promise<T> {
  assert(binary && !replaySkip, replaySkip || "Falta OSAKA_TEST_BOT");
  const bot = spawn(binary, ["--replay"], { env: {}, timeout: 60_000, killSignal: "SIGKILL" });
  const closed = new Promise<void>(resolve => bot.once("close", () => resolve()));
  const lines = readLines(bot.stdout);
  let stderr = "";
  const diagnostic = () => stderr || `bot --replay encerrou com ${bot.signalCode ?? bot.exitCode}`;
  let inputError: Error | undefined;
  bot.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
  bot.stdin.on("error", error => { inputError = error; });
  let pending = false;
  async function exchange(event: { guild_id: string; op: string }, data: string) {
    assert(!pending, "Aguarde a resposta anterior antes de enviar outro evento");
    pending = true;
    bot.stdin.write(data);
    const line = await lines.next();
    if (line.done) {
      await closed;
      throw new Error(`Fim inesperado em ${event.op}. ${diagnostic()}`);
    }
    pending = false;
    return decode(line.value, event.guild_id);
  }
  const send: Send = async event => exchange(event, encode(event) + "\n");
  const sendLine: SendLine = async line => {
    assert(/^[^\r\n]+\n$/.test(line), "Esperada uma única linha NDJSON terminada em LF");
    // Ler apenas o envelope. Reescrever os números emitidos por guild-source
    // com JSON.stringify poderia arredondar inteiros maiores que 2^53.
    const event = JSON.parse(line);
    assert(typeof event?.guild_id === "string" && /^[1-9]\d*$/.test(event.guild_id), "guild_id inválido");
    assert(typeof event.op === "string" && event.op, "Operação ausente");
    return exchange(event, line);
  };
  try {
    await once(bot, "spawn");
    const result = await run(send, sendLine);
    assert(!pending, "Resposta pendente no fim do cenário");
    bot.stdin.end();
    assert((await lines.next()).done, "Resposta NDJSON excedente");
    await closed;
    assert.ifError(inputError);
    assert.equal(bot.exitCode, 0, diagnostic());
    return result;
  } finally {
    if (bot.exitCode === null && bot.signalCode === null) bot.kill("SIGKILL");
    await closed;
  }
}
