import assert from "node:assert/strict";
import test from "node:test";
import { defaultBirthdayDoc, defaultGuildDoc, defaultWelcomeDoc } from "../src/config/dashboardDocumentDefaults.js";
import { dashboardValuesFromDocs, planDashboardUpdates } from "../src/services/dashboardConfigModel.js";
import { defaultRolePanels, normalizeRolePanels } from "../src/config/dashboardRolePanels.js";
import { DashboardConfigValueError } from "../src/config/dashboardTypes.js";

const server = "112233445566778899";

test("cinco menus independentes usam os mesmos modelos do bot", () => {
  const presets = defaultRolePanels();
  assert.deepEqual(presets.map(p => p.options.length), [3, 12, 2, 5, 2]);
  assert.ok(presets.every(p => p.message.endsWith("?")));
  assert.equal(presets.find(p => p.id === "relationship")?.multiple, false);
  presets[0].title = "Alterado";
  assert.equal(defaultRolePanels()[0].title, "Pronomes");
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
  assert.deepEqual(Object.keys(plan.patches.get("guild")!), ["self_roles.panels"]);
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
