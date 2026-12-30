import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { DashboardFieldControl } from "../src/components/DashboardFieldControl";
import { normalizeInputValue } from "../src/app/dashboardValues";
import { moduleAreasFor } from "../src/components/module-settings/moduleAreas";
import type { DashboardFieldDefinition } from "../src/types/dashboard";

const field: DashboardFieldDefinition = {
  id: "self_roles.panels", type: "role_panels", label: "Mensagens", group: "Registro",
  scope: "guild", path: "self_roles.panels",
};

test("o editor de registro mostra o canal, os vínculos e o tipo de seleção", () => {
  const panels = [{
    id: "games", emoji: "🎮", title: "Jogos", channel_id: "123456789012345678", multiple: true,
    options: [{ label: "Minecraft", role_id: "123456789012345679" }],
  }];
  const markup = renderToStaticMarkup(createElement(DashboardFieldControl, {
    field, value: normalizeInputValue(field, panels), onChange() {},
    guildOptions: {
      ok: true, roles: [{ name: "Minecraft", id: "123456789012345679" }],
      channels: [{ id: "123456789012345678", name: "registro", type: 0 }],
    },
  }));
  assert.match(markup, /🎮 Jogos/);
  assert.match(markup, /registro/);
  assert.match(markup, /@Minecraft/);
  assert.match(markup, /Seleção múltipla/);
  assert.match(markup, /Adicionar opção/);
});

test("Registro aparece separado da configuração de cores", () => {
  const areas = moduleAreasFor({
    id: "color_roles", label: "Cargos e cores", emoji: "🎨", description: "",
    fields: [field, { ...field, id: "color_roles.slots", type: "color_slots", group: "Painel" }],
  });
  assert.deepEqual(areas.map(area => area.groups), [["Painel"], ["Registro"]]);
});
