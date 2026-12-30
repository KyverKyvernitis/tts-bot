import placeholders from "../../../../shared/role_placeholders.json";

export const COLOR_SELECT_PLACEHOLDER = placeholders.cores;

const texts = new Map(Object.entries(placeholders));

export function roleSelectPlaceholder(title: string): string {
  const key = title.normalize("NFKC").trim().toLowerCase();
  return texts.get(key) ?? placeholders[""];
}
