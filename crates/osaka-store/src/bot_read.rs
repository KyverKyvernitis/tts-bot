//! Releitura explícita dos campos que o bot escreve sem avançar o painel.
use crate::{Error, GuildDocument, GuildId, Store};
use serde_json::Value;
use std::sync::{Arc, Weak};

const PREFIX: &str = "bot_prefix";
const CHANNEL: &str = "tts_voice_channel_id";
const SESSION: &str = "tts_voice_session_id";

/// Identifica uma consulta à fonte iniciada nesta instância, para um só servidor.
/// Não pode ser reutilizada, serializada ou produzida a partir de uma revisão.
#[derive(Debug)]
pub struct BotRead {
    guild_id: GuildId,
    marker: Arc<()>,
}

#[derive(Debug, Default)]
pub(super) struct PendingRead(Weak<()>);

// Uma cópia independente não herda requisições em voo.
impl Clone for PendingRead {
    fn clone(&self) -> Self {
        Self::default()
    }
}

impl Store {
    /// Chamar antes de consultar a fonte atual, inclusive após perder a resposta
    /// a uma escrita. Uma nova solicitação invalida a anterior da mesma guilda.
    pub fn begin_bot_read(&mut self, guild_id: GuildId) -> Result<BotRead, Error> {
        let state = self
            .guilds
            .get_mut(&guild_id.get())
            .ok_or(Error::Unavailable)?;
        let marker = Arc::new(());
        state.bot_read = PendingRead(Arc::downgrade(&marker));
        Ok(BotRead { guild_id, marker })
    }

    pub(super) fn cancel_bot_read(&mut self, guild_id: GuildId) {
        if let Some(state) = self.guilds.get_mut(&guild_id.get()) {
            state.bot_read = PendingRead::default();
        }
    }

    /// Recebe uma leitura completa da fonte, nunca uma projeção parcial ou o cache.
    /// O marcador ordena as requisições locais, não autentica a origem dos dados.
    /// Uma revisão nova deve passar pelo fluxo normal de observação do painel.
    /// Mesmo com êxito, uma suspensão de voz exige sua própria reconciliação.
    pub fn finish_bot_read(&mut self, read: BotRead, source: GuildDocument) -> Result<(), Error> {
        let id = read.guild_id.get();
        let state = self.guilds.get_mut(&id).ok_or(Error::Unavailable)?;
        if !state.bot_read.0.ptr_eq(&Arc::downgrade(&read.marker)) {
            return Err(Error::Conflict);
        }
        state.bot_read = PendingRead::default();
        if source.guild_id != read.guild_id {
            return Err(Error::NotGuild);
        }
        let old = &mut state.document;
        if source.dashboard_revision < old.dashboard_revision {
            if source.contradicts_active_tts(old) {
                self.suspended.entry(id).or_default().require_confirmation();
            }
            return Err(Error::InvalidRevision);
        }
        // Um perfil pode compartilhar guild_id, mas sua revisão não dá
        // evidência sobre o painel nem sobre um possível corte de voz.
        if !source.is_guild_record() {
            return Err(Error::NotGuild);
        }
        if source.dashboard_revision > old.dashboard_revision {
            // Não ignorar a possível evidência de um corte enquanto o chamador
            // encaminha a imagem completa ao observador do painel.
            self.suspended
                .entry(id)
                .or_default()
                .include(&source, Some(old));
            return Err(Error::Conflict);
        }
        if source.validate_after(old).is_err()
            || source.dashboard_changed_sections != old.dashboard_changed_sections
            || source.enabled_present != old.enabled_present
            || source.cut_present != old.cut_present
        {
            let floor = self.suspended.entry(id).or_default();
            floor.include(&source, Some(old));
            floor.require_confirmation();
            return Err(Error::InvalidRevision);
        }

        // A revisão aceita ainda pode estar abaixo de uma leitura pendente.
        // Não publicar uma sessão antiga enquanto a fonte resolve essa diferença.
        if self
            .suspended
            .get(&id)
            .is_some_and(|floor| floor.global > source.dashboard_revision)
        {
            return Err(Error::Conflict);
        }
        validate_fields(&source)?;
        for key in [PREFIX, CHANNEL, SESSION] {
            if let Some(value) = source.extra.get(key) {
                old.extra.insert(key.into(), value.clone());
            } else {
                old.extra.remove(key);
            }
        }
        Ok(())
    }
}

fn validate_fields(doc: &GuildDocument) -> Result<(), Error> {
    if doc.extra.get(PREFIX).is_some_and(|v| !v.is_string()) {
        return Err(Error::InvalidDocument);
    }
    let channel = match doc.extra.get(CHANNEL) {
        None => 0,
        Some(Value::String(text)) if text.bytes().all(|b| b.is_ascii_digit()) => {
            text.parse::<u64>().map_err(|_| Error::InvalidDocument)?
        }
        Some(value) => value.as_u64().ok_or(Error::InvalidDocument)?,
    };
    // O legado pode ter canal sem UUID. Uma identidade sozinha é ambígua.
    if let Some(session) = doc.extra.get(SESSION) {
        if channel == 0 || !session.as_str().is_some_and(|s| !s.trim().is_empty()) {
            return Err(Error::InvalidDocument);
        }
    }
    Ok(())
}
