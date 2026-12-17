//! Comparador em memória de configurações de servidor e recibos do painel.
//! Recebe documentos sintéticos. Não abre conexões nem escreve no banco.

#![forbid(unsafe_code)]

mod guild_id;
#[cfg(test)]
mod tests;

pub use guild_id::GuildId;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::{collections::BTreeMap, fmt};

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
            Self::Unavailable => "consumidor indisponível",
        })
    }
}

impl std::error::Error for Error {}

fn enabled_by_default() -> bool {
    true
}

/// Imagem coerente do servidor. Os campos sem revisão do legado começam em zero.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub struct GuildDocument {
    pub guild_id: GuildId,
    #[serde(default)]
    pub dashboard_revision: u64,
    #[serde(default)]
    pub dashboard_section_revisions: BTreeMap<String, u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub dashboard_changed_sections: Vec<String>,
    #[serde(default = "enabled_by_default")]
    pub tts_enabled: bool,
    #[serde(default)]
    pub tts_last_disabled_revision: u64,
    #[serde(flatten)]
    pub extra: BTreeMap<String, Value>,
}

impl GuildDocument {
    /// Reúne os registros de um único servidor como em reload_guild_cache.
    /// Mesclar antes de preencher os padrões preserva as preferências legadas
    /// quando o documento com type=guild omite uma chave.
    pub fn from_records(records: impl IntoIterator<Item = Value>) -> Result<Self, Error> {
        let mut legacy = Map::new();
        let mut typed = Map::new();
        let mut guild = None;
        for record in records {
            let Value::Object(fields) = record else {
                return Err(Error::InvalidDocument);
            };
            let raw = fields.get("guild_id").ok_or(Error::InvalidGuildId)?;
            let id: GuildId =
                serde_json::from_value(raw.clone()).map_err(|_| Error::InvalidGuildId)?;
            if guild.replace(id).is_some_and(|other| other != id)
                || fields.get("user_id").is_some_and(|id| !id.is_null())
            {
                return Err(Error::NotGuild);
            }
            match fields.get("type") {
                None => legacy.extend(fields),
                Some(kind) if kind == "guild" => typed.extend(fields),
                _ => return Err(Error::NotGuild),
            }
        }
        guild.ok_or(Error::InvalidGuildId)?;
        legacy.extend(typed);
        legacy.insert("type".into(), Value::from("guild"));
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

    fn validate(&self) -> Result<(), Error> {
        if self.extra.get("type").is_some_and(|kind| kind != "guild")
            || self.extra.get("user_id").is_some_and(|id| !id.is_null())
        {
            return Err(Error::NotGuild);
        }
        let tts = self.section_revision("tts");
        let cut = self.tts_last_disabled_revision;
        if self
            .dashboard_section_revisions
            .iter()
            .any(|(section, &revision)| {
                section.trim().is_empty() || revision > self.dashboard_revision
            })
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
        // Um escritor legado pode ter avançado só a revisão global. Não
        // consumir essa revisão até que a seção correspondente esteja visível.
        if !self
            .dashboard_section_revisions
            .values()
            .any(|&revision| revision == self.dashboard_revision)
        {
            return Err(Error::InvalidRevision);
        }
        for (section, &previous) in &old.dashboard_section_revisions {
            let next = self.section_revision(section);
            if next != previous && next <= old.dashboard_revision {
                return Err(Error::InvalidRevision);
            }
        }
        let cut_changed = self.tts_last_disabled_revision != old.tts_last_disabled_revision;
        if (cut_changed && self.tts_last_disabled_revision <= old.dashboard_revision)
            || (old.tts_enabled && !self.tts_enabled && !cut_changed)
            || (old.tts_enabled != self.tts_enabled
                && self.section_revision("tts") <= old.dashboard_revision)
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
        if self.dashboard_revision != expected_revision {
            return Err(Error::Conflict);
        }
        if section.trim().is_empty() || (section != "tts" && tts_enabled.is_some()) {
            return Err(Error::InvalidUpdate);
        }
        self.validate()?;
        let revision = expected_revision
            .checked_add(1)
            .ok_or(Error::InvalidRevision)?;
        let mut next = self.clone();
        next.dashboard_revision = revision;
        next.dashboard_section_revisions
            .insert(section.into(), revision);
        next.dashboard_changed_sections = vec![section.into()];
        if let Some(enabled) = tts_enabled {
            if self.tts_enabled && !enabled {
                next.tts_last_disabled_revision = revision;
            }
            next.tts_enabled = enabled;
        }
        Ok(next)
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
    receipts: BTreeMap<String, BTreeMap<u64, Receipt>>,
}

/// Estado da simulação, inclusive aplicações ainda não confirmadas. A serialização
/// permite retomar um ensaio a partir de uma imagem produzida pelo próprio Store.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct Store {
    guilds: BTreeMap<u64, GuildState>,
}

impl Store {
    pub fn get(&self, guild_id: GuildId) -> Option<&GuildDocument> {
        self.guilds
            .get(&guild_id.get())
            .map(|guild| &guild.document)
    }

    /// Devolve apenas novas notificações. As pendentes sobrevivem à releitura.
    pub fn observe(&mut self, document: GuildDocument) -> Result<Vec<ReceiptKey>, Error> {
        let guild_id = document.guild_id;
        let Some(guild) = self.guilds.get_mut(&guild_id.get()) else {
            // A primeira leitura estabelece a base, sem recriar efeitos antigos.
            document.validate()?;
            self.guilds.insert(
                guild_id.get(),
                GuildState {
                    document,
                    receipts: BTreeMap::new(),
                },
            );
            return Ok(Vec::new());
        };

        let old = &guild.document;
        if document.dashboard_revision <= old.dashboard_revision {
            return Ok(Vec::new());
        }
        document.validate_after(old)?;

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
        let (document, receipt) = self.receipt_mut(key)?;
        match *receipt {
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
