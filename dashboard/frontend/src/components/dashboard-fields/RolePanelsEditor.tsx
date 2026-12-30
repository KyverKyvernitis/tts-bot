import { useState } from "react";
import { ArrowDown, ArrowUp, Plus, Trash2 } from "lucide-react";
import type { DashboardFieldDefinition, DashboardOptionsPayload } from "../../types/dashboard";
import { channelOptionsWithCurrentValue, roleOptionsWithCurrentValue } from "../../app/dashboardFieldValues";
import { SmartSelect } from "../SmartSelect";
import { ROLE_SELECT_PLACEHOLDER } from "../color-roles/colorRolesModel";

interface Option { label: string; role_id: string }
interface Panel { id: string; title: string; emoji: string; message: string; channel_id: string; multiple: boolean; options: Option[] }
interface Props {
  field: DashboardFieldDefinition;
  value: unknown;
  guild: DashboardOptionsPayload;
  onChange(field: DashboardFieldDefinition, value: Panel[]): void;
}

function moved<T>(items: T[], index: number, direction: number) {
  const next = [...items];
  next.splice(index + direction, 0, ...next.splice(index, 1));
  return next;
}

function Order({ label, index, total, move, remove }: {
  label: string; index: number; total: number; move(direction: number): void; remove(): void;
}) {
  return <div className="osk-roles-order">
    <button type="button" disabled={!index} aria-label={`Subir ${label}`} onClick={() => move(-1)}><ArrowUp size={16} /></button>
    <button type="button" disabled={index === total - 1} aria-label={`Descer ${label}`} onClick={() => move(1)}><ArrowDown size={16} /></button>
    <button type="button" disabled={total <= 1} aria-label={`Excluir ${label}`} onClick={remove}><Trash2 size={16} /></button>
  </div>;
}

export function RolePanelsEditor({ field, value, guild, onChange }: Props) {
  const panels = (Array.isArray(value) ? value : []) as Panel[];
  const [selected, setSelected] = useState("");
  const panel = panels.find(p => p.id === selected) ?? panels[0];
  const save = (items: Panel[]) => onChange(field, items);
  const add = () => {
    const id = crypto.randomUUID();
    save([...panels, { id, title: "Nova categoria", emoji: "", message: "", channel_id: "", multiple: true, options: [{ label: "", role_id: "" }] }]);
    setSelected(id);
  };
  if (!panel) return <button type="button" onClick={add}>Nova categoria</button>;
  const index = panels.indexOf(panel);
  const update = (patch: Partial<Panel>) => save(panels.map(p => p.id === panel.id ? { ...p, ...patch } : p));
  const editOption = (at: number, patch: Partial<Option>) => update({
    options: panel.options.map((option, i) => i === at ? { ...option, ...patch } : option),
  });
  const channels = channelOptionsWithCurrentValue(field, panel.channel_id, guild.channels.filter(c => [0, 5].includes(c.type)));
  const used = new Set(panels.flatMap(p => p.options.map(o => o.role_id)).filter(Boolean));
  return <div className="osk-role-panels">
    <div className="osk-roles-line">
      <SmartSelect ariaLabel="Categoria" value={panel.id} options={panels.map(p => ({ value: p.id, label: `${p.emoji} ${p.title}`.trim() || "Sem título" }))} onChange={setSelected} />
      <Order label="categoria" index={index} total={panels.length} move={d => { setSelected(panel.id); save(moved(panels, index, d)); }}
        remove={() => { if (window.confirm("Remover esta categoria do rascunho?")) save(panels.filter(p => p !== panel)); }} />
      <button type="button" onClick={add} disabled={panels.length >= 25}><Plus size={16} />Categoria</button>
    </div>
    <div className="osk-roles-name">
      <label>Emoji<input type="text" maxLength={24} value={panel.emoji} onChange={e => update({ emoji: e.target.value })} /></label>
      <label>Nome da categoria<input type="text" maxLength={75} value={panel.title} onChange={e => update({ title: e.target.value })} /></label>
      <label className="osk-roles-message">Mensagem acima do menu<input type="text" maxLength={180}
        placeholder={panel.title} value={panel.message ?? ""} onChange={e => update({ message: e.target.value })} /></label>
    </div>
    <div className="osk-roles-preview" role="group" aria-label="Prévia no Discord">
      <strong>{[panel.emoji, panel.message?.trim() || panel.title].filter(Boolean).join(" ")}</strong>
      <SmartSelect ariaLabel="Prévia do menu de cargos" placeholder={ROLE_SELECT_PLACEHOLDER} value=""
        options={panel.options.map((option, i) => ({ value: String(i), label: option.label, disabled: true }))}
        onChange={() => undefined} />
    </div>
    <div className="osk-roles-line">
      <SmartSelect ariaLabel="Canal da mensagem" value={panel.channel_id} options={[{ value: "", label: "Canal do comando" }, ...channels]} onChange={channel_id => update({ channel_id })} />
      <SmartSelect ariaLabel="Tipo de escolha" value={panel.multiple ? "many" : "one"} options={[{ value: "one", label: "Seleção única" }, { value: "many", label: "Seleção múltipla" }]} onChange={choice => update({ multiple: choice === "many" })} />
    </div>
    <div className="osk-roles-options">
      {panel.options.map((option, i) => {
        const roles = roleOptionsWithCurrentValue(field, option.role_id, option.role_id, guild.roles)
          .filter(role => !used.has(role.value) || role.value === option.role_id);
        return <div className="osk-roles-line" key={i}>
          <input type="text" maxLength={100} aria-label={`Opção ${i + 1}`} value={option.label} placeholder="Nome da opção" onChange={e => editOption(i, { label: e.target.value })} />
          <SmartSelect ariaLabel={`Cargo da opção ${i + 1}`} value={option.role_id} options={[{ value: "", label: "Usar nome da opção" }, ...roles]}
            onChange={role_id => editOption(i, { role_id, label: option.label || guild.roles.find(role => role.id === role_id)?.name || "" })} />
          <Order label={`opção ${i + 1}`} index={i} total={panel.options.length}
            move={d => update({ options: moved(panel.options, i, d) })}
            remove={() => update({ options: panel.options.filter((_, at) => at !== i) })} />
        </div>;
      })}
    </div>
    <button type="button" disabled={panel.options.length >= 25} onClick={() => update({ options: [...panel.options, { label: "", role_id: "" }] })}><Plus size={16} />Adicionar opção</button>
    <small>Depois de salvar, revise os cargos e publique com o comando de cargos da Osaka no Discord</small>
  </div>;
}
