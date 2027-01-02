//! Leituras de laboratório. Nenhuma operação de escrita ou URI configurável.
#![forbid(unsafe_code)]

use osaka_store::{Error, GuildId};
use serde_json::Value;

/// Uma chamada faz uma consulta completa da guilda, sem reutilizar o cache.
/// Mantenha os registros separados, inclusive quando a imagem for ambígua.
pub trait Source {
    fn fetch(&mut self, id: GuildId) -> Result<Vec<Value>, Error>;
}

mod consumer;
pub use consumer::{observe, reconfirm, refresh, replay_event, ReplayOp};

mod mongo;
pub use mongo::MongoSource;

mod session;
pub use session::BotSession;

pub mod gateway;
pub mod hybrid;
pub mod pool;

#[cfg(unix)]
pub mod worker_transport;
