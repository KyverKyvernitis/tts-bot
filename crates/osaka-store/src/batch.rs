//! Projeção em memória de uma gravação do painel. Este comparador recebe
//! campos já validados pelo serviço, na ordem em que foram aceitos.

use crate::{Error, GuildDocument, GuildId};
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DashboardUpdate<'a> {
    TtsEnabled(bool),
    /// Fuso já normalizado e validado pelo painel.
    GeneralTimezone(&'a str),
    BirthdayAnnounceHour(u8),
}

#[derive(Clone, Copy, Debug)]
pub struct DashboardBatch<'a> {
    pub guild_id: GuildId,
    pub expected_revision: u64,
    pub updates: &'a [DashboardUpdate<'a>],
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DashboardDocuments {
    pub guild: GuildDocument,
    /// Documento `birthday_config` do mesmo servidor, se existir.
    pub birthday: Option<Value>,
}

impl DashboardDocuments {
    /// `authorize_now` verifica o acesso atual do ator ao servidor no momento
    /// da aplicação. Na ausência de prova vigente deve devolver `false`.
    /// `stage_birthday` simula a segunda escrita sem publicar efeitos externos.
    /// Em conflito o chamador precisa reler os documentos e reavaliar o lote.
    pub fn apply_batch(
        &mut self,
        batch: DashboardBatch<'_>,
        authorize_now: impl FnOnce(GuildId) -> bool,
        stage_birthday: impl FnOnce(&Value) -> Result<(), Error>,
    ) -> Result<(), Error> {
        if batch.guild_id != self.guild.guild_id || !authorize_now(batch.guild_id) {
            return Err(Error::Unauthorized);
        }
        if batch.updates.is_empty() {
            return Ok(());
        }

        let mut sections = Vec::new();
        let mut enabled = None;
        let mut timezone = None;
        let mut hour = None;
        for &update in batch.updates {
            match update {
                DashboardUpdate::TtsEnabled(value) if enabled.is_none() => {
                    enabled = Some(value);
                    sections.push("tts");
                }
                DashboardUpdate::GeneralTimezone(value)
                    if timezone.is_none() && !value.is_empty() && value.len() <= 64 =>
                {
                    timezone = Some(value);
                    sections.push("general");
                }
                DashboardUpdate::BirthdayAnnounceHour(value) if hour.is_none() && value <= 23 => {
                    hour = Some(value);
                    sections.push("birthday");
                }
                _ => return Err(Error::InvalidUpdate),
            }
        }
        // O painel acrescenta o efeito no calendário após as seções explícitas.
        // O fuso em si pertence a guild, sem escrita em birthday_config.
        if timezone.is_some() && hour.is_none() {
            sections.push("birthday");
        }
        let mut guild = self
            .guild
            .advance_sections(batch.expected_revision, &sections, enabled)?;
        if let Some(zone) = timezone {
            guild.extra.insert("timezone".into(), zone.into());
        }

        let mut birthday = self.birthday.clone();
        if let Some(hour) = hour {
            let doc = birthday.get_or_insert_with(
                || json!({"type": "birthday_config", "guild_id": guild.guild_id}),
            );
            let id: GuildId = serde_json::from_value(doc["guild_id"].clone())
                .map_err(|_| Error::InvalidGuildId)?;
            if id != guild.guild_id || doc["type"] != "birthday_config" {
                return Err(Error::InvalidDocument);
            }
            doc["announce_hour"] = hour.into();
            stage_birthday(doc)?;
        }
        // Nenhum valor nem carimbo fica visível antes do sucesso de todo o lote.
        *self = Self { guild, birthday };
        Ok(())
    }
}

impl GuildDocument {
    pub(super) fn advance_sections(
        &self,
        expected_revision: u64,
        sections: &[&str],
        tts_enabled: Option<bool>,
    ) -> Result<Self, Error> {
        if self.dashboard_revision != expected_revision {
            return Err(Error::Conflict);
        }
        let updates_tts = sections.contains(&"tts");
        if sections.is_empty()
            || sections.iter().any(|s| s.trim().is_empty())
            || (!updates_tts && tts_enabled.is_some())
        {
            return Err(Error::InvalidUpdate);
        }
        self.validate()?;
        let revision = expected_revision
            .checked_add(1)
            .ok_or(Error::InvalidRevision)?;
        let mut next = self.clone();
        next.dashboard_revision = revision;
        next.dashboard_changed_sections.clear();
        for &section in sections {
            next.dashboard_section_revisions
                .insert(section.into(), revision);
            next.dashboard_changed_sections.push(section.into());
        }
        if let Some(enabled) = tts_enabled {
            if self.tts_enabled && !enabled {
                next.tts_last_disabled_revision = revision;
            }
            next.tts_enabled = enabled;
        }
        if updates_tts {
            // Uma base antiga pode omitir a marca de TTS. Só um desligamento
            // novo fornece o corte que faltava nessa história já iniciada.
            if self.tts_revision() > 0
                && !self.cut_present
                && next.tts_last_disabled_revision != revision
            {
                return Err(Error::InvalidRevision);
            }
            next.mark_tts_complete();
        }
        Ok(next)
    }
}
