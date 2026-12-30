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
  const update = { ...panel, channel_id, options: [{ label: "A", role_id }], message_id: "proibido" };
  const plan = planDashboardUpdates(docs, {
    "self_roles.panels": [update], "self_roles.posts": { pronouns: { message_id: "proibido" } },
  });
  assert.deepEqual(plan.saved, ["self_roles.panels"]);
  assert.deepEqual(plan.changedSections, ["self_roles"]);
  assert.deepEqual(Object.keys(plan.patches.get("guild")!), ["self_roles.panels"]);
  assert.deepEqual(plan.values["self_roles.panels"], [{ ...panel, channel_id, options: [{ label: "A", role_id }] }]);
  assert.deepEqual(plan.values["color_roles.slots"], before["color_roles.slots"]);
});

test("rejeita opções duplicadas, IDs inseguros e menus grandes demais", () => {
  const [first, second] = defaultRolePanels();
  const options = [{ label: "Teste", role_id: server }];
  for (const bad of [
    [], [first, first], [{ ...first, options: [] }],
    [{ ...first, options: ["Valorant", "valorant"] }],
    [{ ...first, options }, { ...second, options }],
    [{ ...first, channel_id: Number(server) }],
    [{ ...first, options: Array.from({ length: 26 }, (_, i) => String(i)) }],
  ]) assert.throws(() => normalizeRolePanels(bad), DashboardConfigValueError);
});
