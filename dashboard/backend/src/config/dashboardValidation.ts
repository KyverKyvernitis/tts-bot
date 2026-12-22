import { DashboardConfigValueError } from "./dashboardTypes.js";

const prefixes = [
  { id: "general.bot_prefix", key: "bot_prefix", label: "bot" },
  { id: "tts.atts_prefix", key: "atts_prefix", label: "ATTS" },
  { id: "tts.teto_prefix", key: "teto_prefix", label: "TextToVocaloid" },
  { id: "tts.gtts_prefix", key: "gtts_prefix", label: "gTTS" },
  { id: "tts.edge_prefix", key: "edge_prefix", label: "Edge" },
];
export const DASHBOARD_PREFIX_FIELD_IDS = new Set(prefixes.map(p => p.id));
export const DASHBOARD_PREFIX_KEYS = prefixes.map(p => p.key);

export function normalizeDashboardPrefix(raw: unknown, maxLength = 8): string {
  return String(raw ?? "").trim().slice(0, maxLength);
}

export function isDashboardTimeZone(value: unknown): value is string {
  const timeZone = String(value ?? "").trim();
  if (!timeZone || timeZone.length > 64) return false;
  try {
    new Intl.DateTimeFormat("en-US", { timeZone }).format(0);
    return true;
  } catch {
    return false;
  }
}

export function normalizeDashboardTimeZone(raw: unknown): string {
  const timeZone = String(raw ?? "").trim();
  if (!isDashboardTimeZone(timeZone)) {
    throw new DashboardConfigValueError("general.timezone", "Escolha um fuso horário válido.");
  }
  return timeZone;
}

export function validateDashboardPrefixes(guild: Record<string, unknown>, changed: readonly string[] = []): void {
  const seen = new Map<string, { id: string; label: string }>();
  for (const { id, key, label } of prefixes) {
    const value = normalizeDashboardPrefix(guild[key]);
    if (!value) throw new DashboardConfigValueError(id, `O prefixo de ${label} não pode ficar vazio.`);
    if (/\s/u.test(value) || Array.from(value).some((character) => character.codePointAt(0)! < 33)) {
      throw new DashboardConfigValueError(id, `O prefixo de ${label} não pode conter espaços ou caracteres invisíveis.`);
    }
    const other = seen.get(value);
    if (other) {
      const field = changed.includes(other.id) && !changed.includes(id) ? other.id : id;
      throw new DashboardConfigValueError(field, `Os prefixos de ${other.label} e ${label} não podem ser iguais (${value}).`);
    }
    seen.set(value, { id, label });
  }
}
