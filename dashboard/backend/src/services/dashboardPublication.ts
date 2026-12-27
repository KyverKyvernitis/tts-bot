import { Long, type Document } from "mongodb";
import { isPlainObject } from "../config/dashboardObjectUtils.js";
import type { DashboardUpdatePlan } from "./dashboardConfigModel.js";

export class DashboardPublicationError extends Error {
  constructor(readonly code: "invalid_revision" | "revision_conflict" | "legacy_revision_conflict" | "transaction_unavailable") {
    super(code);
  }
}

function invalid(): never {
  throw new DashboardPublicationError("invalid_revision");
}

function stamp(value: unknown): number {
  if (typeof value !== "number" || !Number.isSafeInteger(value) || value < 0) invalid();
  return value;
}

// O driver serializa números maiores que int32 como double. O leitor Rust
// exige inteiros e o dashboard só pode devolver revisões exatas em JSON.
function bson(value: number): number | Long {
  return value > 0x7fffffff ? Long.fromNumber(value) : value;
}

// A origem da revisão fornece o mapa e o corte juntos. Somente uma
// preferência sem carimbo TTS pode vir do outro registro do servidor.
export function effectiveGuild(typed: Document, legacy: Document): Document {
  const guild = { ...legacy, ...typed };
  const source = typed.dashboard_revision !== undefined ? typed : legacy;
  if (source.dashboard_revision !== undefined) {
    for (const field of ["dashboard_changed_sections", "dashboard_section_revisions", "tts_last_disabled_revision"]) {
      if (source[field] === undefined) delete guild[field];
      else guild[field] = source[field];
    }
    if (source.dashboard_section_revisions?.tts > 0) {
      if (typeof source.tts_enabled !== "boolean") invalid();
      guild.tts_enabled = source.tts_enabled;
    }
  }
  return guild;
}

// Na primeira escrita da seção, o objeto tipado passa a ocultar o objeto
// legado inteiro para o bot. Materializar o objeto com todos os seus irmãos.
export function guildFields(fields: Document, typed: Document | undefined, raw: Document) {
  const values: Document = {};
  const guards: Document = {};
  for (const [path, value] of Object.entries(fields)) {
    const [root, ...parts] = path.split(".");
    if (parts.length && typed) {
      // O bot pode alterar a voz sem avançar a revisão. A resposta precisa
      // refletir a seção usada na gravação, inclusive se ela acabou de surgir.
      guards[root] = typed[root] === undefined ? { $exists: false } : { $exists: true, $eq: typed[root] };
    }
    if (!parts.length || typed?.[root] != null) {
      // Uma seção já presente recebe somente as folhas alteradas via $set.
      values[path] = value;
      continue;
    }
    // Copiar apenas os pais do caminho, preservando os tipos BSON dos irmãos.
    if (!Object.prototype.hasOwnProperty.call(values, root)) values[root] = isPlainObject(raw[root]) ? { ...raw[root] } : {};
    let node = values[root];
    for (const key of parts.slice(0, -1)) {
      node[key] = isPlainObject(node[key]) ? { ...node[key] } : {};
      node = node[key];
    }
    node[parts[parts.length - 1]] = value;
  }
  return { values, guards };
}

export function publication(raw: Document, plan: DashboardUpdatePlan) {
  const current = stamp(raw.dashboard_revision === undefined ? 0 : raw.dashboard_revision);
  const revision = stamp(current + 1);
  const previous = raw.dashboard_section_revisions === undefined ? {} : raw.dashboard_section_revisions;
  if (!isPlainObject(previous)) invalid();
  const sections: Record<string, number | Long> = Object.create(null);
  let hasCurrent = false;
  for (const [name, value] of Object.entries(previous)) {
    const n = stamp(value);
    if (!name.trim() || n > current) invalid();
    if (n === current) hasCurrent = true;
    sections[name] = bson(n);
  }
  const last = raw.dashboard_changed_sections;
  if (last !== undefined && (!Array.isArray(last) || last.some(s => typeof s !== "string"))) invalid();
  if (Object.keys(sections).length &&
      (!hasCurrent || last?.some((s: string) => previous[s] !== current))) invalid();

  const tts = stamp(previous.tts === undefined ? 0 : previous.tts);
  const enabled = raw.tts_enabled === undefined ? true : raw.tts_enabled;
  if (typeof enabled !== "boolean") invalid();
  if (tts > 0 && (raw.tts_enabled === undefined || raw.tts_last_disabled_revision === undefined)) invalid();
  const cut = stamp(raw.tts_last_disabled_revision === undefined ? 0 : raw.tts_last_disabled_revision);
  if (cut > tts || (cut > 0 && cut === tts && enabled)) invalid();

  for (const section of plan.changedSections) sections[section] = bson(revision);
  const fields: Document = {
    ...plan.patches.get("guild"),
    dashboard_updated_at: Math.floor(Date.now() / 1000),
    dashboard_revision: bson(revision),
    dashboard_changed_sections: plan.changedSections,
    dashboard_section_revisions: sections,
  };
  if (plan.changedSections.includes("tts") || tts > 0) {
    const after = fields.tts_enabled === undefined ? enabled : fields.tts_enabled;
    if (typeof after !== "boolean") invalid();
    fields.tts_enabled = after;
    fields.tts_last_disabled_revision = bson(enabled && !after ? revision : cut);
  }
  return { revision, fields };
}
