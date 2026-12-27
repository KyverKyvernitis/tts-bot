import { Long, MongoClient, MongoServerError, type ClientSession, type Document, type ObjectId } from "mongodb";
import { BIRTHDAY_DOC_CONFIG, WELCOME_DOC_CONFIG } from "../config/dashboardDocumentIds.js";
import { defaultBirthdayDoc, defaultGuildDoc, defaultWelcomeDoc } from "../config/dashboardDocumentDefaults.js";
import { applyLegacyFeatureFlags } from "../config/dashboardLegacyCompat.js";
import { deepMerge } from "../config/dashboardObjectUtils.js";
import { snowflakeToLong } from "../config/dashboardSnowflakes.js";
import { DASHBOARD_PREFIX_KEYS, isDashboardTimeZone } from "../config/dashboardValidation.js";
import type { CreateDashboardConfigServiceOptions } from "../config/dashboardTypes.js";
import type { DashboardDocs, DashboardUpdatePlan } from "./dashboardConfigModel.js";
import { DashboardPublicationError, effectiveGuild, guildFields, publication } from "./dashboardPublication.js";

type Stored = Document & { _id?: ObjectId | string };
type Planner = (docs: DashboardDocs) => DashboardUpdatePlan;
export type DashboardConfigRepository = ReturnType<typeof createDashboardConfigRepository>;

function expected(value: unknown) {
  // No MongoDB, igualdade com null também aceitaria um campo removido.
  if (value === null) return { $exists: true, $eq: null };
  return value === undefined ? { $exists: false } : { $eq: value };
}

function merge(type: string, raw: Document, defaults: Document) {
  const merged = deepMerge(defaults, raw);
  if (type === "guild") {
    merged.type = "guild";
    // db.py só herda o prefixo antigo quando a chave de gTTS está ausente.
    if (raw.gtts_prefix === undefined) merged.gtts_prefix = raw.tts_prefix || defaults.gtts_prefix;
    for (const key of DASHBOARD_PREFIX_KEYS) {
      if (merged[key] == null || merged[key] === "") merged[key] = defaults[key];
    }
  }
  applyLegacyFeatureFlags(type, raw, merged);
  return merged;
}

export function createDashboardConfigRepository(options: CreateDashboardConfigServiceOptions) {
  let client: MongoClient | undefined;
  function mongo() {
    if (!options.mongoUri) throw new Error("mongodb_not_configured");
    // O driver conecta no primeiro uso. Todas as operações da sessão devem
    // compartilhar o mesmo cliente, inclusive em leituras iniciais concorrentes.
    client ??= new MongoClient(options.mongoUri);
    return client;
  }

  function collection() {
    return mongo().db(options.mongoDbName).collection<Stored>(options.mongoCollectionName);
  }

  async function load(guildId: string, session?: ClientSession, guildOnly = false) {
    const guild_id = snowflakeToLong(guildId);
    if (guild_id.lessThanOrEqual(0) || guild_id.toString() !== guildId) throw new Error("invalid_guild_id");
    const types = guildOnly ? ["guild"] : ["guild", WELCOME_DOC_CONFIG, BIRTHDAY_DOC_CONFIG];
    // Em db.py, o legado sem usuário admite type ausente, nulo ou vazio.
    // O MongoDB inclui o campo ausente ao buscar null.
    const records = await collection().find({
      guild_id, user_id: null, type: { $in: [...types, null, ""] },
    }, { session }).limit(types.length + 2).toArray();
    const byType = new Map<string | undefined, Stored>();
    for (const row of records) {
      // Os três formatos representam uma única fonte. Duas fontes legadas
      // tornariam a preferência efetiva dependente da ordem do cursor.
      const kind = row.type == null || row.type === "" ? undefined : row.type;
      // Uma igualdade do MongoDB também pode casar com um elemento de array.
      if ((!Long.isLong(row.guild_id) && !Number.isSafeInteger(row.guild_id)) ||
          String(row.guild_id) !== guildId || byType.has(kind) || row.user_id != null ||
          (kind !== undefined && !types.includes(kind))) {
        throw new DashboardPublicationError("invalid_revision");
      }
      byType.set(kind, row);
    }
    const typed = byType.get("guild");
    const raw = effectiveGuild(typed ?? {}, byType.get(undefined) ?? {});
    const guild = merge("guild", raw, defaultGuildDoc(guildId));
    return { guild_id, typed, raw, guild, byType };
  }

  async function read(guildId: string, session?: ClientSession) {
    const { guild_id, typed, raw, guild, byType } = await load(guildId, session);
    const birthday = byType.get(BIRTHDAY_DOC_CONFIG) ?? {};
    if (!isDashboardTimeZone(raw.timezone)) {
      guild.timezone = isDashboardTimeZone(birthday.timezone)
        ? String(birthday.timezone).trim()
        : "America/Sao_Paulo";
    }
    const docs = {
      guild,
      welcome: merge(WELCOME_DOC_CONFIG, byType.get(WELCOME_DOC_CONFIG) ?? {}, defaultWelcomeDoc(guildId)),
      birthday: merge(BIRTHDAY_DOC_CONFIG, birthday, defaultBirthdayDoc(guildId)),
    };
    return { guild_id, typed, raw, docs };
  }

  async function saveDocs(guildId: string, planFor: Planner, authorizePublication: () => Promise<void>) {
    async function prepare(session?: ClientSession) {
      const { guild_id, typed, raw, docs } = await read(guildId, session);
      const plan = planFor(docs);
      // A condição na guild tipada não protege uma revisão que vive só no legado.
      if (plan.saved.length && typed?.dashboard_revision === undefined && raw.dashboard_revision !== undefined) {
        throw new DashboardPublicationError("legacy_revision_conflict");
      }
      return { guild_id, typed, raw, plan };
    }

    // Valide inclusive no standalone antes de decidir se o lote exige transação.
    const first = await prepare();
    if (!first.plan.saved.length) return { plan: first.plan, revision: undefined };
    const multi = [...first.plan.patches.keys()].some(scope => scope !== "guild");
    let attempts = 0;
    async function attempt(session?: ClientSession) {
      if (++attempts > 3) throw new DashboardPublicationError("revision_conflict");
      // Em conflito e em cada snapshot, repetir a leitura e todo o planejamento.
      const { guild_id, typed, raw, plan } = !session && attempts === 1 ? first : await prepare(session);
      const secondary = [...plan.patches].filter(([scope]) => scope !== "guild");
      if (secondary.length && !session) throw new DashboardPublicationError("transaction_unavailable");
      const { revision, fields } = publication(raw, plan);
      const { values, guards } = guildFields(fields, typed, raw);
      // O bot grava sem avançar a revisão. Proteger o conjunto validado e
      // a voz devolvida na resposta, mesmo se o PATCH alterar só tts.enabled.
      if (typed) {
        for (const key of [...DASHBOARD_PREFIX_KEYS, "tts_prefix", "tts_defaults"]) {
          guards[key] ??= expected(typed[key]);
        }
      }
      const coll = collection();
      const identity = { type: "guild", guild_id };
      const writeOptions = session ? { session } : { writeConcern: { w: "majority" as const } };
      await authorizePublication();
      if (typed) {
        const result = await coll.updateOne({
          ...identity, ...guards, _id: typed._id, user_id: null,
          dashboard_revision: expected(typed.dashboard_revision),
          dashboard_section_revisions: expected(typed.dashboard_section_revisions),
          tts_last_disabled_revision: expected(typed.tts_last_disabled_revision),
          tts_enabled: expected(typed.tts_enabled),
        }, { $set: values }, writeOptions);
        if (!result.acknowledged) throw new Error("publication_unconfirmed");
        if (result.matchedCount !== 1) throw new DashboardPublicationError("revision_conflict");
      } else {
        // Se o bot criou a guild desde a leitura, não sobrescrever nem criar
        // outra com um _id diferente. Replanejar contra a guild encontrada.
        try {
          const result = await coll.updateOne(identity,
            { $setOnInsert: { _id: "guild:" + guildId, ...values } }, { ...writeOptions, upsert: true });
          if (!result.acknowledged) throw new Error("publication_unconfirmed");
          if (result.upsertedCount !== 1) throw new DashboardPublicationError("revision_conflict");
        } catch (error) {
          if (error instanceof MongoServerError && error.code === 11000) {
            throw new DashboardPublicationError("revision_conflict");
          }
          throw error;
        }
      }
      for (const [scope, patch] of secondary) {
        const type = scope === "welcome" ? WELCOME_DOC_CONFIG : BIRTHDAY_DOC_CONFIG;
        const result = await coll.updateOne({ type, guild_id, user_id: null }, { $set: patch }, { session, upsert: true });
        if (!result.acknowledged) throw new Error("publication_unconfirmed");
      }
      return { plan, revision };
    }

    for (;;) {
      try {
        if (!multi) return await attempt();
        // O driver trata confirmação incerta sem executar as escritas de novo.
        return await mongo().withSession(s => s.withTransaction(() => attempt(s), {
          readConcern: { level: "snapshot" }, writeConcern: { w: "majority" }, readPreference: "primary",
        }));
      } catch (error) {
        if (error instanceof DashboardPublicationError && error.code === "revision_conflict" && attempts < 3) continue;
        if (multi && error instanceof MongoServerError && error.code === 20) {
          throw new DashboardPublicationError("transaction_unavailable");
        }
        throw error;
      }
    }
  }

  return {
    async readAll(guildId: string) { return (await read(guildId)).docs; },
    async readGuild(guildId: string) { return (await load(guildId, undefined, true)).guild; },
    saveDocs,
    async close() { await client?.close(); },
  };
}
