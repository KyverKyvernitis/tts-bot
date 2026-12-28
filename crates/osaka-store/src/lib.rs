//! Comparador em memória de configurações de servidor e recibos do painel.
//! Recebe documentos sintéticos. Não abre conexões nem escreve no banco.

#![forbid(unsafe_code)]

mod batch;
mod bot_read;
mod guild_id;
mod suspension;
#[cfg(test)]
mod tests;
mod wire;

pub use batch::*;
pub use bot_read::BotRead;
pub use guild_id::GuildId;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::{collections::BTreeMap, fmt};
use suspension::Suspension;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    InvalidGuildId,
    NotGuild,
    InvalidDocument,
    InvalidRevision,
    Conflict,
    InvalidUpdate,
    UnknownReceipt,
    NotApplied,
    Unavailable,
    Unauthorized,
    Suspended,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::InvalidGuildId => "ID de servidor inválido ou fora do intervalo",
            Self::NotGuild => "esperado um documento de servidor",
            Self::InvalidDocument => "formato inválido de configuração do servidor",
            Self::InvalidRevision => "revisões incompatíveis com o estado do servidor",
            Self::Conflict => "a revisão esperada mudou",
            Self::InvalidUpdate => "alteração incompatível com a seção",
            Self::UnknownReceipt => "recibo desconhecido ou substituído",
            Self::NotApplied => "efeito ainda não aplicado",
            Self::Unauthorized => "operação sem autorização vigente",
            Self::Suspended => "aguardando uma leitura coerente do servidor",
            Self::Unavailable => "consumidor indisponível",
        })
    }
}

impl std::error::Error for Error {}

// Um registro legado pode omitir o tipo ou conservá-lo nulo ou vazio.
// Tanto a leitura íntegra quanto os indícios parciais usam a mesma origem.
enum GuildSource {
    Typed,
    Legacy,
}

fn is_profile(kind: Option<&Value>, user_id: Option<&Value>) -> bool {
    kind.is_some_and(|value| value == "user") || user_id.is_some_and(|value| !value.is_null())
}

fn guild_source(kind: Option<&Value>, user_id: Option<&Value>) -> Option<GuildSource> {
    if is_profile(kind, user_id) {
        return None;
    }
    match kind {
        None | Some(Value::Null) => Some(GuildSource::Legacy),
        Some(Value::String(s)) if s.is_empty() => Some(GuildSource::Legacy),
        Some(Value::String(s)) if s == "guild" => Some(GuildSource::Typed),
        _ => None,
    }
}

/// Estado efetivo do servidor. A origem dos valores distingue uma leitura
/// legada de uma imagem v1 que omitiu um campo necessário.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(try_from = "wire::Record", into = "wire::Record")]
pub struct GuildDocument {
    pub guild_id: GuildId,
    pub dashboard_revision: u64,
    pub dashboard_section_revisions: BTreeMap<String, u64>,
    pub dashboard_changed_sections: Vec<String>,
    pub tts_enabled: bool,
    pub tts_last_disabled_revision: u64,
    pub extra: BTreeMap<String, Value>,
    enabled_present: bool,
    cut_present: bool,
}

impl GuildDocument {
    // Só a origem da revisão pode fornecer os carimbos. Quando TTS ainda
    // está em zero, continua valendo a precedência das preferências antigas.
    fn retain_preferences(source: &Map<String, Value>, other: &mut Map<String, Value>) {
        if source
            .get("dashboard_section_revisions")
            .and_then(|s| s["tts"].as_u64())
            .is_some_and(|revision| revision > 0)
        {
            other.remove("tts_enabled");
        }
        for key in [
            "dashboard_changed_sections",
            "dashboard_section_revisions",
            "tts_last_disabled_revision",
        ] {
            other.remove(key);
        }
    }

    /// Reúne os registros de um único servidor como em reload_guild_cache.
    /// Mesclar antes de preencher os padrões preserva as preferências legadas
    /// quando o documento com type=guild omite uma chave.
    pub fn from_records(records: impl IntoIterator<Item = Value>) -> Result<Self, Error> {
        let mut legacy = None;
        let mut typed = None;
        let mut guild = None;
        for record in records {
            let Value::Object(fields) = record else {
                return Err(Error::InvalidDocument);
            };
            let raw = fields.get("guild_id").ok_or(Error::InvalidGuildId)?;
            let id: GuildId =
                serde_json::from_value(raw.clone()).map_err(|_| Error::InvalidGuildId)?;
            if guild.replace(id).is_some_and(|other| other != id) {
                return Err(Error::NotGuild);
            }
            let slot = match guild_source(fields.get("type"), fields.get("user_id")) {
                Some(GuildSource::Typed) => &mut typed,
                Some(GuildSource::Legacy) => &mut legacy,
                None => return Err(Error::NotGuild),
            };
            // Duas fontes da mesma classe não têm precedência definida.
            if slot.replace(fields).is_some() {
                return Err(Error::InvalidDocument);
            }
        }
        guild.ok_or(Error::InvalidGuildId)?;
        let mut legacy = legacy.unwrap_or_default();
        let mut typed = typed.unwrap_or_default();
        if typed.contains_key("dashboard_revision") {
            Self::retain_preferences(&typed, &mut legacy);
        } else if legacy.contains_key("dashboard_revision") {
            Self::retain_preferences(&legacy, &mut typed);
        }
        legacy.extend(typed);
        let doc: Self =
            serde_json::from_value(Value::Object(legacy)).map_err(|_| Error::InvalidDocument)?;
        doc.validate()?;
        Ok(doc)
    }

    /// Prefixo efetivo para o comparador de comandos. A leitura não modifica
    /// um valor vazio ou ausente no documento de origem.
    pub fn bot_prefix(&self) -> &str {
        self.extra
            .get("bot_prefix")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or("_")
    }

    fn section_revision(&self, section: &str) -> u64 {
        self.dashboard_section_revisions
            .get(section)
            .copied()
            .unwrap_or(0)
    }

    /// A ausência de revisão TTS no legado corresponde a zero, inclusive
    /// quando a revisão global avança apenas por outra seção.
    pub fn tts_revision(&self) -> u64 {
        self.section_revision("tts")
    }

    fn missing_cut(&self) -> bool {
        self.tts_revision() > 0 && !self.cut_present
    }

    fn mark_tts_complete(&mut self) {
        self.enabled_present = true;
        self.cut_present = true;
    }

    fn validate_sections(&self) -> Result<(), Error> {
        let stamps = &self.dashboard_section_revisions;
        // O painel legado gravava a última lista de mudanças sem um mapa.
        // Isso serve de primeira referência, nunca para avançar o cache.
        if stamps.is_empty() {
            return Ok(());
        }
        if !stamps.values().any(|&rev| rev == self.dashboard_revision)
            || stamps
                .iter()
                .any(|(section, &rev)| section.trim().is_empty() || rev > self.dashboard_revision)
            || self
                .dashboard_changed_sections
                .iter()
                .any(|section| stamps.get(section) != Some(&self.dashboard_revision))
        {
            return Err(Error::InvalidRevision);
        }
        Ok(())
    }

    fn is_guild_record(&self) -> bool {
        guild_source(self.extra.get("type"), self.extra.get("user_id")).is_some()
    }

    fn validate(&self) -> Result<(), Error> {
        if !self.is_guild_record() {
            return Err(Error::NotGuild);
        }
        self.validate_sections()?;
        let tts = self.tts_revision();
        let cut = self.tts_last_disabled_revision;
        // Uma edição do campo público ou de extra não pode fabricar uma
        // marca na próxima serialização de uma referência incompleta.
        if (!self.cut_present && cut != 0)
            || self.extra.contains_key("tts_last_disabled_revision")
            || (tts > 0 && !self.enabled_present)
            || (tts > 0
                && !self.cut_present
                && self.dashboard_changed_sections.iter().any(|s| s == "tts"))
            || cut > tts
            || (cut != 0 && cut == tts && self.tts_enabled)
        {
            return Err(Error::InvalidRevision);
        }
        Ok(())
    }

    // Uma nova leitura não pode apagar uma marca nem reescrever o passado.
    fn validate_after(&self, old: &Self) -> Result<(), Error> {
        self.validate()?;
        if self.dashboard_revision == old.dashboard_revision {
            if self.dashboard_section_revisions != old.dashboard_section_revisions
                || self.tts_enabled != old.tts_enabled
                || self.tts_last_disabled_revision != old.tts_last_disabled_revision
                || (old.cut_present && !self.cut_present)
                || (old.enabled_present && !self.enabled_present)
            {
                return Err(Error::InvalidRevision);
            }
            return Ok(());
        }
        // Uma seção antiga não pode desaparecer nem surgir retroativamente.
        if self.dashboard_section_revisions.is_empty()
            || old
                .dashboard_section_revisions
                .iter()
                .any(|(section, &previous)| self.section_revision(section) < previous)
            || self
                .dashboard_section_revisions
                .iter()
                .any(|(section, &next)| {
                    next != old.section_revision(section) && next <= old.dashboard_revision
                })
        {
            return Err(Error::InvalidRevision);
        }
        if self.tts_revision() > old.dashboard_revision
            && (!self.cut_present || !self.enabled_present)
        {
            return Err(Error::InvalidRevision);
        }
        // Até uma atualização de outra seção precisa conservar o zero
        // explícito. O valor padrão de um campo ausente também seria zero.
        if old.tts_revision() > 0 && old.cut_present && !self.cut_present {
            return Err(Error::InvalidRevision);
        }
        // Um corte histórico pode preencher a lacuna se já era possível
        // no último estado conhecido. Ele não explica um novo desligamento.
        let cut = self.tts_last_disabled_revision;
        let historical = old.missing_cut()
            && self.cut_present
            && (cut < old.tts_revision() || (cut == old.tts_revision() && !old.tts_enabled));
        let cut_changed = !historical && cut != old.tts_last_disabled_revision;
        if (cut_changed && self.tts_last_disabled_revision <= old.dashboard_revision)
            || (cut_changed
                && !old.tts_enabled
                && self.tts_last_disabled_revision == old.dashboard_revision + 1)
            || (old.tts_enabled && !self.tts_enabled && !cut_changed)
            || (old.tts_enabled != self.tts_enabled
                && self.tts_revision() <= old.dashboard_revision)
        {
            return Err(Error::InvalidRevision);
        }
        Ok(())
    }

    /// Simula a escrita condicional de uma seção já autorizada e validada.
    /// O chamador só observa a nova imagem após a confirmação da escrita.
    pub fn advance(
        &self,
        expected_revision: u64,
        section: &str,
        tts_enabled: Option<bool>,
    ) -> Result<Self, Error> {
        self.advance_sections(expected_revision, &[section], tts_enabled)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReceiptKey {
    pub guild_id: GuildId,
    pub section: String,
    /// Revisão da seção, que pode ser anterior à revisão global da leitura.
    pub revision: u64,
}

#[derive(Clone, Copy, Debug, Serialize, Deserialize)]
enum Receipt {
    Pending,
    Applied(usize),
    Confirmed(usize),
}

#[derive(Clone, Debug, Deserialize, Serialize)]
struct GuildState {
    document: GuildDocument,
    #[serde(skip)]
    bot_read: bot_read::PendingRead,
    receipts: BTreeMap<String, BTreeMap<u64, Receipt>>,
}

/// Estado da simulação, inclusive aplicações ainda não confirmadas. A serialização
/// permite retomar um ensaio a partir de uma imagem produzida pelo próprio Store.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct Store {
    guilds: BTreeMap<u64, GuildState>,
    // A revisão global e os carimbos ainda não reconciliados sobrevivem
    // ao reinício sem avançar a imagem aceita ou criar recibos.
    #[serde(default)]
    suspended: BTreeMap<u64, Suspension>,
}

enum Observation {
    Typed,
    Records(Suspension),
    Confirmation,
}

impl Store {
    /// Ao voltar de uma versão antiga, prefira a imagem original preservada.
    /// Se o leitor antigo regravou uma cópia, ele pode ter consumido eventos
    /// e eliminado a suspensão. Cada servidor restaurado aguarda a fonte.
    pub fn from_rewritten_snapshot(bytes: &[u8]) -> Result<Self, Error> {
        let mut store: Self = serde_json::from_slice(bytes).map_err(|_| Error::InvalidDocument)?;
        for (&id, state) in &store.guilds {
            let floor = store.suspended.entry(id).or_default();
            floor.global = floor.global.max(state.document.dashboard_revision);
        }
        // Uma primeira leitura parcial pode existir sem documento aceito.
        for floor in store.suspended.values_mut() {
            floor.require_confirmation();
        }
        Ok(store)
    }

    /// Exija uma nova leitura direta se uma conversão externa perdeu os
    /// registros. Se ainda estiverem disponíveis, prefira observe_records
    /// para preservar a revisão mínima e os indícios específicos de corte.
    pub fn require_voice_confirmation(&mut self, guild_id: GuildId) {
        self.cancel_bot_read(guild_id);
        self.suspended
            .entry(guild_id.get())
            .or_default()
            .require_confirmation();
    }

    /// O chamador deve obter esta imagem da fonte atual do servidor,
    /// sem reutilizar a cópia regravada nem uma resposta em cache.
    pub fn reconfirm_voice(
        &mut self,
        guild_id: GuildId,
        document: GuildDocument,
    ) -> Result<Vec<ReceiptKey>, Error> {
        if document.guild_id != guild_id {
            return Err(Error::NotGuild);
        }
        // Uma divergência, inclusive depois de uma confirmação bem-sucedida,
        // só pode ser resolvida por outra leitura direta da fonte.
        self.require_voice_confirmation(guild_id);
        let keys = self.observe_document(document, Observation::Confirmation)?;
        self.voice(guild_id)?;
        Ok(keys)
    }

    /// Última imagem válida para inspeção. Para admitir ou promover uma fala,
    /// o consumidor deve consultar `voice` na mesma ordem das escritas.
    pub fn get(&self, guild_id: GuildId) -> Option<&GuildDocument> {
        self.guilds
            .get(&guild_id.get())
            .map(|guild| &guild.document)
    }

    /// Uma referência histórica pode fornecer preferências sem autorizar
    /// a voz. Verifique a marca mesmo em cópias antigas já restauradas.
    pub fn voice(&self, guild_id: GuildId) -> Result<&GuildDocument, Error> {
        let document = self.get(guild_id);
        if self.suspended.contains_key(&guild_id.get())
            || document.is_some_and(GuildDocument::missing_cut)
        {
            return Err(Error::Suspended);
        }
        document.ok_or(Error::Unavailable)
    }

    /// Fronteira para leituras externas. Inclui falhas ocorridas antes de
    /// obter um GuildDocument, sem liberar a imagem antiga por engano.
    pub fn observe_records(
        &mut self,
        guild_id: GuildId,
        records: impl IntoIterator<Item = Value>,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let records: Vec<_> = records.into_iter().collect();
        // Um lote só de perfis de outros servidores não é evidência sobre
        // esta guilda. Em lotes mistos ainda é preciso procurar um corte.
        if !records.is_empty()
            && records.iter().all(|record| {
                is_profile(record.get("type"), record.get("user_id"))
                    && serde_json::from_value::<GuildId>(record["guild_id"].clone())
                        .is_ok_and(|other| other != guild_id)
            })
        {
            self.cancel_bot_read(guild_id);
            return Err(Error::NotGuild);
        }
        let previous = self.get(guild_id);
        let known = previous.map_or(0, |doc| doc.dashboard_revision);
        let hints = Suspension::from_records(guild_id, previous, &records);
        let error = match GuildDocument::from_records(records) {
            Ok(doc) if doc.guild_id == guild_id => {
                return self.observe_document(doc, Observation::Records(hints));
            }
            Ok(_) => Error::NotGuild,
            Err(error) => error,
        };
        // A observação interrompe a consulta mesmo quando a imagem é antiga
        // e falha na conversão antes de chegar a observe_document.
        self.cancel_bot_read(guild_id);
        if hints.global >= known || hints.needs_confirmation() {
            self.suspended
                .entry(guild_id.get())
                .or_default()
                .merge(hints);
        }
        Err(error)
    }

    /// Devolve apenas novas notificações. As pendentes sobrevivem à releitura.
    pub fn observe(&mut self, document: GuildDocument) -> Result<Vec<ReceiptKey>, Error> {
        self.observe_document(document, Observation::Typed)
    }

    fn observe_document(
        &mut self,
        document: GuildDocument,
        origin: Observation,
    ) -> Result<Vec<ReceiptKey>, Error> {
        let guild_id = document.guild_id;
        self.cancel_bot_read(guild_id);
        let revision = document.dashboard_revision;
        let previous = self
            .guilds
            .get(&guild_id.get())
            .map(|guild| &guild.document);
        let from_source = matches!(origin, Observation::Confirmation);
        // Na mesma revisão a única mudança permitida ao completar a
        // referência é a marca. Compare a imagem inteira antes de gravá-la.
        let completed = previous
            .filter(|old| {
                revision == old.dashboard_revision && old.missing_cut() && document.cut_present
            })
            .map(|old| GuildDocument {
                tts_last_disabled_revision: document.tts_last_disabled_revision,
                cut_present: true,
                ..old.clone()
            });
        let comparison = completed.as_ref().or(previous);
        let mut validation = match comparison {
            Some(old) if revision < old.dashboard_revision => {
                // Uma mudança de outra seção pode ter avançado a revisão global
                // sem substituir a revisão de voz que esta imagem contradiz.
                let conflict = match &origin {
                    Observation::Records(hints) => hints.needs_confirmation(),
                    _ => document.contradicts_active_tts(old),
                };
                if conflict {
                    self.suspended
                        .entry(guild_id.get())
                        .or_default()
                        .require_confirmation();
                }
                return if from_source || conflict {
                    Err(Error::InvalidRevision)
                } else {
                    Ok(Vec::new())
                };
            }
            Some(old) => document.validate_after(old),
            None => document.validate(),
        };
        // A confirmação exige uma imagem completa. Na mesma revisão ela não
        // pode atestar um conteúdo diferente daquele que ficará disponível.
        // Conservar os indícios de uma leitura incompleta no caminho de erro.
        if (from_source || completed.is_some())
            && validation.is_ok()
            && (!document.enabled_present
                || !document.cut_present
                || document.tts_revision() == 0
                || comparison
                    .is_some_and(|old| old.dashboard_revision == revision && old != &document))
        {
            validation = Err(Error::InvalidRevision);
        }
        if let Err(error) = validation {
            let floor = self.suspended.entry(guild_id.get()).or_default();
            if let Observation::Records(hints) = origin {
                // A imagem mesclada pode ter herdado uma preferência sem
                // revisão. Só o registro que forneceu a revisão dá evidência.
                floor.merge(hints);
            } else if error != Error::NotGuild {
                floor.include(&document, previous);
            }
            return Err(error);
        }
        if let Some(floor) = self.suspended.get_mut(&guild_id.get()) {
            if revision < floor.global {
                // Uma leitura intermediária também pode revelar uma seção nova.
                floor.include(&document, previous);
                return Ok(Vec::new());
            }
            if floor.needs_confirmation() && !from_source {
                floor.include(&document, previous);
                return Err(Error::Suspended);
            }
            if !floor.reconcile(&document, previous) {
                floor.include(&document, previous);
                return Err(Error::InvalidRevision);
            }
            self.suspended.remove(&guild_id.get());
        }
        let Some(guild) = self.guilds.get_mut(&guild_id.get()) else {
            // A primeira leitura estabelece a base, sem recriar efeitos antigos.
            self.guilds.insert(
                guild_id.get(),
                GuildState {
                    document,
                    bot_read: Default::default(),
                    receipts: BTreeMap::new(),
                },
            );
            return Ok(Vec::new());
        };

        let old = &guild.document;
        if revision == old.dashboard_revision {
            if let Some(completed) = completed {
                guild.document = completed;
            }
            return Ok(Vec::new());
        }

        let mut changes = Vec::new();
        for (section, &revision) in &document.dashboard_section_revisions {
            if revision <= old.dashboard_revision {
                continue;
            }
            let receipts = guild.receipts.entry(section.clone()).or_default();
            // Só a última imagem é aplicável. Um recibo já aplicado precisa
            // continuar disponível mesmo se a resposta original se perdeu.
            let previous = old.section_revision(section);
            if matches!(receipts.get(&previous), Some(Receipt::Pending)) {
                receipts.remove(&previous);
            }
            receipts.insert(revision, Receipt::Pending);
            changes.push(ReceiptKey {
                guild_id,
                section: section.clone(),
                revision,
            });
        }
        guild.document = document;
        changes.sort_by_key(|key| key.revision);
        Ok(changes)
    }

    /// Inclui efeitos ainda por executar e recibos que aguardam confirmação.
    pub fn pending(&self, guild_id: GuildId) -> Vec<ReceiptKey> {
        let mut keys = Vec::new();
        if let Some(guild) = self.guilds.get(&guild_id.get()) {
            for (section, receipts) in &guild.receipts {
                for (&revision, state) in receipts {
                    if !matches!(state, Receipt::Confirmed(_)) {
                        keys.push(ReceiptKey {
                            guild_id: guild.document.guild_id,
                            section: section.clone(),
                            revision,
                        });
                    }
                }
            }
        }
        keys.sort_by_key(|key| key.revision);
        keys
    }

    fn receipt_mut(&mut self, key: &ReceiptKey) -> Result<(&GuildDocument, &mut Receipt), Error> {
        let guild = self
            .guilds
            .get_mut(&key.guild_id.get())
            .ok_or(Error::UnknownReceipt)?;
        let receipt = guild
            .receipts
            .get_mut(&key.section)
            .and_then(|entries| entries.get_mut(&key.revision))
            .ok_or(Error::UnknownReceipt)?;
        Ok((&guild.document, receipt))
    }

    pub fn apply(
        &mut self,
        key: &ReceiptKey,
        consumer: impl FnOnce(&GuildDocument) -> usize,
    ) -> Result<usize, Error> {
        self.try_apply(key, |doc| Ok(consumer(doc)))
    }

    /// O consumidor simulado devolve a contagem aplicada, incluindo zero para
    /// uma fila ausente. Um erro antes do efeito mantém a entrega pendente.
    pub fn try_apply(
        &mut self,
        key: &ReceiptKey,
        consumer: impl FnOnce(&GuildDocument) -> Result<usize, Error>,
    ) -> Result<usize, Error> {
        let suspended = matches!(self.voice(key.guild_id), Err(Error::Suspended));
        let (document, receipt) = self.receipt_mut(key)?;
        match *receipt {
            Receipt::Pending if suspended => Err(Error::Suspended),
            Receipt::Pending => {
                let result = consumer(document)?;
                *receipt = Receipt::Applied(result);
                Ok(result)
            }
            Receipt::Applied(result) | Receipt::Confirmed(result) => Ok(result),
        }
    }

    pub fn confirm(&mut self, key: &ReceiptKey) -> Result<(), Error> {
        let (_, receipt) = self.receipt_mut(key)?;
        match *receipt {
            Receipt::Pending => return Err(Error::NotApplied),
            Receipt::Applied(result) => *receipt = Receipt::Confirmed(result),
            Receipt::Confirmed(_) => {}
        }
        Ok(())
    }
}
