import type { DashboardFieldDefinition, DashboardOptionsPayload } from "../../types/dashboard";
import { DashboardFieldControl } from "../DashboardFieldControl";
import { sectionEditorFieldVisible, sectionEditorValuesEqual } from "../sectionEditorModel";

export function FieldsPanel({
  sectionId, fields, values, draft, guildOptions, onChange,
}: {
  sectionId: string;
  fields: DashboardFieldDefinition[];
  values: Record<string, unknown>;
  draft: Record<string, unknown>;
  guildOptions: DashboardOptionsPayload | null;
  onChange(field: DashboardFieldDefinition, raw: unknown): void;
}) {
  const ignoredEnabledField = fields.find((field) => field.id === "tts.ignored_tts_role_enabled");
  const visibleFields = fields.filter((field) => sectionEditorFieldVisible(sectionId, field, draft));

  if (visibleFields.length === 0) return <div className="osk-inline-note">Nenhuma opção adicional é necessária para a configuração atual.</div>;

  return <div className="osk-compact-fields">
    {visibleFields.map((field) => {
      const isIgnoredRole = field.id === "tts.ignored_tts_role_id" && Boolean(ignoredEnabledField);
      const changed = !sectionEditorValuesEqual(draft[field.id], values[field.id])
        || (isIgnoredRole && !sectionEditorValuesEqual(draft[ignoredEnabledField!.id], values[ignoredEnabledField!.id]));
      const isComplex = ["textarea", "role_multi", "string_list", "form_fields", "role_panels", "color_slots"].includes(field.type);
      const displayField = isIgnoredRole
        ? { ...field, label: "Ignorar mensagens deste cargo", description: "Selecione Nenhum para desativar esta regra." }
        : field;
      const controlValue = isIgnoredRole && !Boolean(draft[ignoredEnabledField!.id]) ? "" : draft[field.id];
      const handleChange = (changedField: DashboardFieldDefinition, raw: unknown) => {
        onChange(changedField, raw);
        if (changedField.id === "tts.ignored_tts_role_id" && ignoredEnabledField) onChange(ignoredEnabledField, Boolean(String(raw || "").trim()));
      };

      return <div key={field.id} className="osk-compact-field" data-type={field.type} data-changed={changed || undefined} data-complex={isComplex || undefined}>
        <div className="osk-compact-field-copy">
          <strong>{displayField.label}</strong>
          {displayField.description && <small>{displayField.description}</small>}
        </div>
        <div className="osk-compact-field-control"><DashboardFieldControl field={displayField} value={controlValue} guildOptions={guildOptions} onChange={handleChange} /></div>
      </div>;
    })}
  </div>;
}
