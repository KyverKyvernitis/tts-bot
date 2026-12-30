import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { roleSelectPlaceholder } from "../src/components/roleMenu";
import { DashboardFieldControl } from "../src/components/DashboardFieldControl";
import { ColorRolesPanelPreview } from "../src/components/message-editor/ColorRolesPanelPreview";
import { normalizeInputValue } from "../src/app/dashboardValues";
import { moduleAreasFor } from "../src/components/module-settings/moduleAreas";
import type { DashboardFieldDefinition } from "../src/types/dashboard";

const field: DashboardFieldDefinition = {
  id: "self_roles.panels", type: "role_panels", label: "Mensagens", group: "Registro",
  scope: "guild", path: "self_roles.panels",
};

test("o editor de registro mostra o canal, os vínculos e o tipo de seleção", () => {
  const panels = [{
    id: "games", emoji: "🎮", title: "Jogos", message: "Quais jogos você joga?", channel_id: "123456789012345678", multiple: true,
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
  assert.match(markup, /Mensagem acima do menu/);
  assert.match(markup, /🎮 Quais jogos você joga\?/);
  assert.match(markup, /❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘫𝘰𝘨𝘰𝘴/);
  assert.match(markup, /registro/);
  assert.match(markup, /@Minecraft/);
  assert.match(markup, /Seleção múltipla/);
  assert.match(markup, /Adicionar opção/);
});

test("a prévia de cores mantém a paleta e pede a escolha da cor", () => {
  const html = renderToStaticMarkup(createElement(ColorRolesPanelPreview, { fields: [], draft: {} }));
  assert.match(html, /Imagem de opções do Painel 1/);
  assert.match(html, /❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘤𝘰𝘳/);
});

test("Registro aparece separado da configuração de cores", () => {
  const areas = moduleAreasFor({
    id: "color_roles", label: "Cargos e cores", emoji: "🎨", description: "",
    fields: [field, { ...field, id: "color_roles.slots", type: "color_slots", group: "Painel" }],
  });
  assert.deepEqual(areas.map(area => area.groups), [["Painel"], ["Registro"]]);
});

test("a prévia usa o texto da categoria nos modelos novos e em títulos estilizados", () => {
  assert.equal(roleSelectPlaceholder("Pronomes"), "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘱𝘳𝘰𝘯𝘰𝘮𝘦𝘴");
  assert.equal(roleSelectPlaceholder(" 𝖯𝗂𝗇𝗀𝗌 "), "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘦𝘶𝘴 𝘱𝘪𝘯𝘨𝘴");
  assert.equal(roleSelectPlaceholder("Idade"), "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘴𝘶𝘢 𝘪𝘥𝘢𝘥𝘦");
  assert.equal(roleSelectPlaceholder("Personalizado"), "❀﹒﹒𝘚𝘦𝘭𝘦𝘤𝘪𝘰𝘯𝘦 𝘶𝘮𝘢 𝘰𝘱𝘤̧𝘢̃𝘰");
});
