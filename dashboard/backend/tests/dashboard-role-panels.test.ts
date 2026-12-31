import assert from "node:assert/strict";
import test from "node:test";
import { defaultBirthdayDoc, defaultGuildDoc, defaultWelcomeDoc } from "../src/config/dashboardDocumentDefaults.js";
import { dashboardValuesFromDocs, planDashboardUpdates } from "../src/services/dashboardConfigModel.js";
import { defaultRolePanels, normalizeRolePanels } from "../src/config/dashboardRolePanels.js";
import { DashboardConfigValueError } from "../src/config/dashboardTypes.js";

const server = "112233445566778899";

test("sete menus independentes usam os mesmos modelos do bot", () => {
  const presets = defaultRolePanels();
  assert.deepEqual(presets.map(p => p.options.length), [2, 12, 2, 5, 2, 2, 5]);
  assert.deepEqual(presets[0].options.map(o => o.label), ["˗ˏˋ🌹´ˎ˗ 𝖤𝗅𝖾/𝖽𝖾𝗅𝖾", "˗ˏˋ🌷´ˎ˗ 𝖤𝗅𝖺/𝖽𝖾𝗅𝖺"]);
  assert.ok(presets.every(p => p.message.endsWith("?")));
  assert.equal(presets[1].options[2].label, "⊱  ۫ ׅ ✧ Valorant");
  assert.ok(presets[1].options.every(o => o.label.startsWith("⊱  ۫ ׅ ✧ ")));
  assert.equal(presets.find(p => p.id === "relationship")?.multiple, false);
  assert.deepEqual(presets.slice(-2).map(p => [p.id, p.multiple]), [["age", false], ["pings", true]]);
  assert.deepEqual(presets[5].options.map(o => o.label), ["˗ˏˋ🍼´ˎ˗ -18", "˗ˏˋ🥃´ˎ˗ +18"]);
  assert.equal(presets[6].options[0].label, "˗ˏˋ👋´ˎ˗ 𝖱𝖾𝖼𝖾𝗉𝖼𝗂𝗈𝗇𝗂𝗌𝗍𝖺");
  presets[0].title = "Alterado";
  assert.equal(defaultRolePanels()[0].title, "Pronomes");
});

test("o registro antigo perde só a opção Qualquer pronome e mantém vínculos e opções personalizadas", () => {
  const [pronouns] = defaultRolePanels();
  const linked = { label: "˗ˏˋ💬´ˎ˗ 𝖤𝗅𝖺/𝖽𝖾𝗅𝖺", role_id: "1546919899999999999" };
  const custom = { label: "Elu/delu", role_id: "" };
  const options = [linked, { label: "˗ˏˋ💬´ˎ˗ 𝖰𝗎𝖺𝗅𝗊𝗎𝖾𝗋 𝗉𝗋𝗈𝗇𝗈𝗆𝖾", role_id: "" },
    { label: "Ele/dele", role_id: "" }, custom];
  const panels = [{ ...pronouns, options }];
  const guild = { ...defaultGuildDoc(server), self_roles: { panels, preset_version: 2 } };
  const values = dashboardValuesFromDocs({ guild, welcome: defaultWelcomeDoc(server), birthday: defaultBirthdayDoc(server) });
  assert.deepEqual(values["self_roles.panels"], [{ ...pronouns, options: [linked, pronouns.options[0], custom] }]);
  assert.equal(options.length, 4);
});

test("o site salva os rascunhos e preserva IDs longos, publicações e paletas", () => {
  const docs = { guild: defaultGuildDoc(server), welcome: defaultWelcomeDoc(server), birthday: defaultBirthdayDoc(server) };
  const before = dashboardValuesFromDocs(docs);
  const panel = defaultRolePanels()[0];
  const channel_id = "1546919899999999991";
  const role_id = "1546919899999999999";
  const update = { ...panel, channel_id, message: "  Seus pronomes  ", options: [{ label: "A", role_id }], message_id: "proibido" };
  const plan = planDashboardUpdates(docs, {
    "self_roles.panels": [update], "self_roles.posts": { pronouns: { message_id: "proibido" } },
  });
  assert.deepEqual(plan.saved, ["self_roles.panels"]);
  assert.deepEqual(plan.changedSections, ["self_roles"]);
  assert.deepEqual(Object.keys(plan.patches.get("guild")!), ["self_roles.panels", "self_roles.preset_version"]);
  assert.equal(plan.patches.get("guild")!["self_roles.preset_version"], 2);
  assert.deepEqual(plan.values["self_roles.panels"], [{ ...panel, channel_id, message: "Seus pronomes", options: [{ label: "A", role_id }] }]);
  assert.deepEqual(plan.values["color_roles.slots"], before["color_roles.slots"]);
});

test("preenche perguntas de versões antigas sem trocar títulos personalizados ou mensagens vazias", () => {
  const [first, games, rel] = defaultRolePanels();
  const { message: _first, ...legacy } = first;
  const { message: _games, ...edited } = games;
  const panels = [legacy, { ...edited, title: "Meus favoritos" }, { ...rel, message: "" }];
  const docs = { guild: { ...defaultGuildDoc(server), self_roles: { panels } }, welcome: defaultWelcomeDoc(server), birthday: defaultBirthdayDoc(server) };
  const values = dashboardValuesFromDocs(docs)["self_roles.panels"] as typeof panels;
  assert.deepEqual(values, [first, { ...edited, title: "Meus favoritos", message: "" }, { ...rel, message: "" }]);
  assert.equal("message" in panels[0], false);
});

test("rejeita opções duplicadas, IDs inseguros e menus grandes demais", () => {
  const [first, second] = defaultRolePanels();
  const options = [{ label: "Teste", role_id: server }];
  for (const bad of [
    [], [first, first], [{ ...first, options: [] }],
    [{ ...first, message: "a".repeat(181) }], [{ ...first, message: "duas\nlinhas" }],
    [{ ...first, options: ["Valorant", "valorant"] }],
    [{ ...first, options }, { ...second, options }],
    [{ ...first, channel_id: Number(server) }],
    [{ ...first, options: Array.from({ length: 26 }, (_, i) => String(i)) }],
  ]) assert.throws(() => normalizeRolePanels(bad), DashboardConfigValueError);
});

test("Idade e Pings completam os cinco rascunhos antigos uma vez e respeitam exclusões", () => {
  const presets = defaultRolePanels();
  const panels = presets.slice(0, 5);
  panels[0].message = "Minha pergunta";
  const docs = { guild: { ...defaultGuildDoc(server), self_roles: { panels } }, welcome: defaultWelcomeDoc(server), birthday: defaultBirthdayDoc(server) };
  assert.deepEqual(dashboardValuesFromDocs(docs)["self_roles.panels"], [...panels, ...presets.slice(5)]);
  assert.equal(panels.length, 5);
  const withoutAge = [...panels, presets[6]];
  const plan = planDashboardUpdates(docs, { "self_roles.panels": withoutAge });
  assert.deepEqual(plan.values["self_roles.panels"], withoutAge);
  assert.deepEqual(dashboardValuesFromDocs(docs)["self_roles.panels"], withoutAge);
});

test("não duplica Idade nem Pings quando já há opções equivalentes", () => {
  const panels = defaultRolePanels().slice(0, 5);
  panels.push({ ...panels[0], id: "custom", title: "Avisos", options: [{ label: "Bump", role_id: "" }] });
  const posts = { years: { panel: { id: "years", title: "Faixa", options: [{ label: "−18" }] } } };
  const docs = { guild: { ...defaultGuildDoc(server), self_roles: { panels, posts } }, welcome: defaultWelcomeDoc(server), birthday: defaultBirthdayDoc(server) };
  assert.deepEqual(dashboardValuesFromDocs(docs)["self_roles.panels"], panels);
});
