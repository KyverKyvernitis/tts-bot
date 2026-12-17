// Referência temporária do lote 03D. Nenhum serviço externo é inicializado.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { allDashboardFields } from "../src/config/dashboardCatalog.js";
import { defaultBirthdayDoc, defaultGuildDoc, defaultWelcomeDoc } from "../src/config/dashboardDocumentDefaults.js";
import { DashboardConfigValidationError, DashboardConfigValueError } from "../src/config/dashboardTypes.js";
import { planDashboardUpdates } from "../src/services/dashboardConfigModel.js";

interface Case {
  id: string;
  current: boolean;
  prefix_unknown?: number;
  entries: [string, unknown][];
  value?: boolean;
  unchanged?: boolean;
  delegate?: boolean;
  error?: string;
  section?: string;
  field?: string;
  sections?: string[];
}

const source = new URL("../../../crates/osaka-config/tests/fixtures/dashboard.json", import.meta.url);
const cases: Case[] = JSON.parse(readFileSync(source, "utf8"));
const catalog = new Set(allDashboardFields().map(field => field.id));
const guildId = "123456789012345678";

for (const scenario of cases) {
  test(`contrato do painel e Rust · ${scenario.id}`, () => {
    const docs = {
      guild: { ...defaultGuildDoc(guildId), tts_enabled: scenario.current },
      welcome: defaultWelcomeDoc(guildId),
      birthday: defaultBirthdayDoc(guildId),
    };
    const updates: Record<string, unknown> = {};
    for (let i = 0; i < (scenario.prefix_unknown ?? 0); i++) {
      const key = `ignored.${i}`;
      assert.ok(!catalog.has(key));
      updates[key] = true;
    }
    for (const [key, value] of scenario.entries) updates[key] = value;
    if (scenario.error) {
      assert.equal(scenario.delegate, true);
      assert.throws(() => planDashboardUpdates(docs, updates), (err: unknown) => {
        if (err instanceof DashboardConfigValidationError) {
          return err.code === scenario.error && err.sectionId === scenario.section;
        }
        return err instanceof DashboardConfigValueError
          && err.code === scenario.error && err.fieldId === scenario.field;
      });
      return;
    }
    const plan = planDashboardUpdates(docs, updates);
    if (scenario.delegate) {
      assert.deepEqual(plan.saved, scenario.entries.map(([key]) => key));
      assert.deepEqual(plan.changedSections, scenario.sections);
      return;
    }
    assert.deepEqual(plan.saved, scenario.unchanged ? [] : ["tts.enabled"]);
    assert.deepEqual(plan.changedSections, scenario.unchanged ? [] : ["tts"]);
    assert.equal(plan.values["tts.enabled"], scenario.unchanged ? scenario.current : scenario.value);
    assert.deepEqual(plan.patches.get("guild"), scenario.unchanged ? undefined : { tts_enabled: scenario.value });
  });
}
