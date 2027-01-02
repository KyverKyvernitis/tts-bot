//! Ordena as leituras, os comandos e a voz de um ensaio sem efeitos externos.
//! Os eventos descrevem uma simulação local, inclusive permissões e relógio.
#![forbid(unsafe_code)]

mod commands;
#[cfg(unix)]
pub mod legacy;
mod ping;
pub mod receipts;
pub mod record;
#[cfg(unix)]
pub mod runtime;
mod source;
mod voice;

pub use commands::validate_help_arguments;
use commands::Commands;
pub use osaka_discord::python_lowercase;
use osaka_store::GuildId;
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{json, Value};
use std::collections::BTreeMap;

pub const MAX_LINE: usize = 256 * 1024;
pub const MAX_REPLAY: usize = 16 * 1024 * 1024;

/// Uma instância por ensaio. A fila e os recibos pertencem ao VoiceConsumer.
/// As reservas aqui são apenas as credenciais de execução emitidas por ele.
pub struct Replay {
    consumer: VoiceConsumer,
    handles: BTreeMap<(u64, u64), Reservation>,
    commands: Commands,
}

impl Default for Replay {
    fn default() -> Self {
        Self {
            consumer: VoiceConsumer::new(20).expect("capacidade positiva"),
            handles: BTreeMap::new(),
            commands: Commands::default(),
        }
    }
}

impl Replay {
    /// Ler o prefixo da imagem confirmada na mesma tarefa que roteia a mensagem.
    pub fn bot_prefix(&self, guild: GuildId) -> Option<&str> {
        self.consumer.store().get(guild).map(|doc| doc.bot_prefix())
    }

    /// Ative antes do primeiro comando de uma sessão persistente. O receptor
    /// fornece `now_ms` monotônico e IDs de evento únicos para esta instância.
    /// Repetir a chamada conserva a janela e os recibos já admitidos.
    pub fn enable_long_running(&mut self) {
        self.commands.enable_long_running();
    }

    /// Falha de formato interrompe o ensaio. Recusas de domínio retornam
    /// ok=false com o estado observado, permitindo testar a recuperação.
    pub fn step(&mut self, mut event: Value) -> serde_json::Result<Value> {
        let guild = event
            .as_object_mut()
            .and_then(|fields| fields.remove("guild_id"))
            .unwrap_or(Value::Null);
        let id: GuildId = serde_json::from_value(guild)?;
        let op = serde_json::from_value(event)?;
        let result = self.apply(id, op);
        self.retain_live_handles(id);
        let queue = self.consumer.queue(id);
        let store = self.consumer.store();
        let doc = store.get(id);
        let ready =
            store.voice(id).is_ok_and(|d| d.tts_enabled) && !queue.is_some_and(|q| q.suspended());
        let state = json!({
            "revision": doc.map(|d| d.dashboard_revision),
            "tts_revision": doc.map(|d| d.tts_revision()),
            "tts_enabled": doc.map(|d| d.tts_enabled),
            "voice_ready": ready,
            "generation": queue.map(|q| q.generation()),
            "playing": queue.and_then(|q| q.current()),
            "reserved": queue.and_then(|q| q.reserved()),
            "next": queue.and_then(|q| q.next()),
            "discarded": queue.map(|q| q.discarded()).unwrap_or_default(),
        });
        let mut reply = json!({"guild_id": id.to_string(), "ok": result.is_ok()});
        reply["state"] = state;
        match result {
            Ok(value) => reply["result"] = value,
            Err(code) => reply["error"] = Value::from(code),
        }
        Ok(reply)
    }

    fn retain_live_handles(&mut self, id: GuildId) {
        let queue = self.consumer.queue(id);
        let playing = queue.and_then(|q| q.current());
        let reserved = queue.and_then(|q| q.reserved());
        // Um corte pode revogar B enquanto A ainda está tocando, inclusive
        // quando a operação devolveu erro. A fila é a autoridade nos dois casos.
        self.handles.retain(|&(guild, token), _| {
            guild != id.get() || playing == Some(token) || reserved == Some(token)
        });
    }
}
