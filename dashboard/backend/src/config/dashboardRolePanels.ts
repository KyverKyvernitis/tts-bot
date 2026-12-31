import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { isPlainObject } from "./dashboardObjectUtils.js";
import { DashboardConfigValueError } from "./dashboardTypes.js";

function invalid(reason: string): never {
  throw new DashboardConfigValueError("self_roles.panels", reason);
}

function identifier(value: unknown): string {
  if (value == null || value === "") return "";
  if (typeof value !== "string" || !/^[1-9][0-9]{14,19}$/.test(value)) invalid("Canal ou cargo inválido.");
  return value;
}

function name(value: unknown, max: number, optional = false): string {
  const text = typeof value === "string" ? value.trim() : "";
  if ((!optional && !text) || text.length > max || /[\r\n]/.test(text)) invalid("Revise os nomes e emojis do registro.");
  return text;
}

// Os IDs das publicações e a lista de cargos já aprovados pertencem apenas ao bot.
export function normalizeRolePanels(raw: unknown) {
  if (!Array.isArray(raw) || !raw.length || raw.length > 25) invalid("Use de 1 a 25 mensagens.");
  const keys = new Set<string>();
  const roles = new Set<string>();
  return raw.map((panel: unknown) => {
    if (!isPlainObject(panel)) invalid("Mensagem inválida.");
    const id = name(panel.id, 40);
    if (!/^[a-zA-Z0-9_-]+$/.test(id) || keys.has(id)) invalid("Identificador inválido ou repetido.");
    keys.add(id);
    if (!Array.isArray(panel.options) || !panel.options.length || panel.options.length > 25) {
      invalid("Use de 1 a 25 opções por mensagem.");
    }
    const labels = new Set<string>();
    const options = panel.options.map((item: unknown) => {
      const option = typeof item === "string" ? { label: item, role_id: "" } : item;
      if (!isPlainObject(option)) invalid("Opção inválida.");
      const label = name(option.label, 100);
      const role_id = identifier(option.role_id);
      if (labels.has(label.toLowerCase()) || (role_id && roles.has(role_id))) invalid("Opção ou cargo repetido.");
      labels.add(label.toLowerCase());
      if (role_id) roles.add(role_id);
      return { label, role_id };
    });
    return {
      id, title: name(panel.title, 75), emoji: name(panel.emoji, 24, true), message: name(panel.message, 180, true),
      channel_id: identifier(panel.channel_id), multiple: panel.multiple === true, options,
    };
  });
}

let presets: ReturnType<typeof normalizeRolePanels> | undefined;

export function defaultRolePanels() {
  if (!presets) {
    const path = ["../data/self_roles.json", "../../../../shared/self_roles.json"]
      .map(file => fileURLToPath(new URL(file, import.meta.url))).find(file => existsSync(file));
    if (!path) throw new Error("self_roles_missing");
    presets = normalizeRolePanels(JSON.parse(readFileSync(path, "utf8")));
  }
  return structuredClone(presets);
}

// Só preencha a pergunta nos modelos antigos. Uma mensagem vazia é uma escolha do editor.
export function withRoleMessages(raw: unknown) {
  if (!Array.isArray(raw)) return raw;
  return raw.map(panel => {
    if (!isPlainObject(panel) || "message" in panel) return panel;
    const preset = defaultRolePanels().find(p => p.id === panel.id && p.title === panel.title);
    return { ...panel, message: preset?.message ?? "" };
  });
}

function roleKey(value: unknown): string {
  return String(value ?? "").trim().replace(/^˗ˏˋ.+?´ˎ˗\s*/, "").normalize("NFKD")
    .replace(/\p{M}/gu, "").toLowerCase().replace(/−/g, "-").replace(/\s+/g, " ").replace(/\s*\/\s*/g, "/");
}

function updatePronouns(panel: unknown) {
  if (!isPlainObject(panel) || panel.id !== "pronouns" || !Array.isArray(panel.options)) return panel;
  const defaults = defaultRolePanels().find(p => p.id === "pronouns")?.options ?? [];
  const options = panel.options.flatMap((item: unknown) => {
    const option = isPlainObject(item) ? item : { label: item, role_id: "" };
    const key = roleKey(option.label);
    if (key === "qualquer pronome") return [];
    const preset = defaults.find(o => roleKey(o.label) === key);
    return [preset && !option.role_id ? preset : item];
  });
  return options.length ? { ...panel, options } : panel;
}

// A mesma atualização do bot para quem abrir um registro antigo pelo site primeiro.
export function registrationDrafts(panels: unknown, stored: unknown) {
  if (!Array.isArray(panels)) return panels;
  const drafts = panels.map(updatePronouns);
  if (!isPlainObject(stored) || Number(stored.preset_version) >= 2) return drafts;
  const original = ["pronouns", "games", "relationship", "gender", "community"];
  const ids = new Set(drafts.filter(isPlainObject).map(p => p.id));
  if (!original.every(id => ids.has(id))) return drafts;
  const posts = isPlainObject(stored.posts) ? Object.values(stored.posts).filter(isPlainObject) : [];
  const existing = [...drafts, ...posts.map(post => post.panel)].filter(isPlainObject);
  const labels = new Set(existing.flatMap(p => Array.isArray(p.options) ? p.options.map(
    (o: unknown) => roleKey(isPlainObject(o) ? o.label : o),
  ) : []));
  for (const preset of defaultRolePanels()) {
    if (drafts.length >= 25) break;
    if (preset.id !== "age" && preset.id !== "pings") continue;
    if (existing.some(p => p.id === preset.id || roleKey(p.title) === roleKey(preset.title))) continue;
    if (preset.options.some(o => labels.has(roleKey(o.label)))) continue;
    drafts.push(preset);
  }
  return drafts;
}
