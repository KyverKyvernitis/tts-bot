//! Uma fonte nativa e o mesmo estado de comandos, reservas e recibos por sessão.
use crate::{replay_event, ReplayOp, Source};
use bot::Replay;
use osaka_store::{Error, GuildId};
use serde_json::{json, Value};

/// A fonte pertence ao processo. Os eventos só podem solicitar uma consulta.
pub struct BotSession<S: Source> {
    source: S,
    replay: Replay,
}

impl<S: Source> BotSession<S> {
    pub(crate) fn bot_prefix(&self, guild: GuildId) -> Option<&str> {
        self.replay.bot_prefix(guild)
    }

    pub fn new(source: S) -> Self {
        Self {
            source,
            replay: Replay::default(),
        }
    }

    pub(crate) fn enable_long_running(&mut self) {
        self.replay.enable_long_running();
    }

    /// Erros de formato interrompem a entrada. Recusas do domínio incluem o
    /// estado após a operação, inclusive se a fila foi suspensa ou invalidada.
    pub fn step(&mut self, event: Value) -> serde_json::Result<Value> {
        // O discriminante precisa ser textual antes de desserializar o enum
        // do replay. Um índice de variante não pode selecionar uma leitura.
        let Some(op) = event.get("op").and_then(Value::as_str) else {
            return Err(serde::de::Error::custom("op deve ser texto"));
        };
        if event.get("records").is_some() {
            return Err(serde::de::Error::custom("records é reservado à fonte"));
        }
        if !matches!(op, "observe" | "refresh" | "reconfirm") {
            return self.replay.step(event);
        }
        if !event.as_object().is_some_and(|fields| fields.len() == 2) {
            return Err(serde::de::Error::custom(
                "a leitura aceita só guild_id e op",
            ));
        }
        let id: GuildId = serde_json::from_value(event["guild_id"].clone())?;
        let result = if op == "refresh" {
            // O marcador precisa existir antes da consulta, mesmo se ela falhar.
            self.replay
                .refresh_from(id, |guild| self.source.fetch(guild))
                .map(|()| json!({}))
        } else {
            let receipts = if op == "reconfirm" {
                self.replay
                    .reconfirm_from(id, |guild| self.source.fetch(guild))
            } else {
                match self.source.fetch(id) {
                    Ok(records) => {
                        return self
                            .replay
                            .step(replay_event(id, ReplayOp::Observe, records));
                    }
                    // Uma falha de conversão sem lote bruto também deve passar
                    // pela política de suspensão. Não há imagem para confirmar.
                    Err(error) => self.replay.reconfirm_from(id, |_| Err(error)),
                }
            };
            receipts.map(|keys| json!({"new_receipts": keys.len()}))
        };

        // status consulta a própria fila do bot, sem voltar ao banco.
        let mut status = self.replay.step(json!({"op":"status", "guild_id":id}))?;
        let mut reply = match result {
            Ok(value) => json!({"ok":true, "result":value}),
            Err(error) => json!({"ok":false, "error":code(error)}),
        };
        reply["guild_id"] = status["guild_id"].take();
        reply["state"] = status["state"].take();
        Ok(reply)
    }
}

// Os códigos públicos do replay são definidos em bot/src/voice.rs.
fn code(error: Error) -> &'static str {
    match error {
        Error::InvalidGuildId => "invalid_guild_id",
        Error::NotGuild => "not_guild",
        Error::InvalidDocument => "invalid_document",
        Error::InvalidRevision => "invalid_revision",
        Error::Conflict => "conflict",
        Error::InvalidUpdate => "invalid_update",
        Error::UnknownReceipt => "unknown_receipt",
        Error::NotApplied => "not_applied",
        Error::Unavailable => "unavailable",
        Error::Unauthorized => "unauthorized",
        Error::Suspended => "suspended",
    }
}
