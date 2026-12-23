//! Política da abertura da #30. O executor de voz fornece a observação e
//! revalida o anfitrião, a rodada e a posse antes de tocar. Não há fila.

use crate::{Authorization, Destination, Dispatcher, Evidence, Refusal, VoiceIntent};

/// Sem resultado conclusivo do executor o giro continua pendente.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Spin {
    FailedBeforePacket,
    FirstPacketRead,
}

pub(super) enum Receipt {
    Pending,
    Completed(Spin),
    Disconnected,
}

/// Correlação do recibo do giro. A geração muda inclusive ao reconectar
/// no mesmo canal. O ID da abertura é o ID do evento original.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SpinAttempt {
    pub bot_id: u64,
    pub guild_id: u64,
    pub channel_id: u64,
    pub generation: u64,
    pub opening_id: u64,
    pub attempt_id: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Call {
    Disconnected,
    Idle { channel_id: u64, generation: u64 },
    Playing,
    Paused,
    MusicOwned,
    Remote,
    Stale,
}

/// Apenas o executor pode decidir se ainda é seguro conectar ou reutilizar.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Opening {
    SpinIfDisconnected,
    Spin { generation: u64 },
    Reload { generation: u64 },
}

impl<'a> Dispatcher<'a> {
    /// Aceita um único resultado para o giro solicitado nesta conexão.
    /// Um pacote atrasado não transforma uma falha já confirmada em recarga.
    #[must_use]
    pub fn observe_spin(&mut self, attempt: SpinAttempt, result: Spin) -> bool {
        let Some((expected, outcome)) = self.spins.get_mut(&(attempt.bot_id, attempt.guild_id))
        else {
            return false;
        };
        if *expected != attempt || !matches!(outcome, Receipt::Pending) {
            return false;
        }
        *outcome = Receipt::Completed(result);
        true
    }

    pub(super) fn opening(&mut self, auth: Authorization<'a>) -> Result<Destination<'a>, Refusal> {
        if !auth.permissions.open_lobby {
            return Err(Refusal::Denied);
        }
        let Evidence::Lobby { call, attempt_id } = auth.evidence else {
            return Err(Refusal::VoiceUnavailable);
        };
        if attempt_id == 0 {
            return Err(Refusal::InvalidTarget);
        }
        let id = auth.identity;
        let scope = (id.bot_id, id.guild_id);
        let channel_id = auth.voice_channel()?;
        let opening = match call {
            Call::Disconnected => {
                // A desconexão invalida o pacote e qualquer observação
                // atrasada da mesma geração, mesmo no mesmo canal.
                if let Some((_, receipt)) = self.spins.get_mut(&scope) {
                    *receipt = Receipt::Disconnected;
                }
                Opening::SpinIfDisconnected
            }
            Call::Idle {
                channel_id: current,
                generation,
            } if current == channel_id && generation > 0 => {
                let attempt = SpinAttempt {
                    bot_id: id.bot_id,
                    guild_id: id.guild_id,
                    channel_id,
                    generation,
                    opening_id: id.event_id,
                    attempt_id,
                };
                self.on_idle(attempt)?
            }
            _ => return Err(Refusal::VoiceUnavailable),
        };
        Ok(Destination::Voice {
            channel_id,
            intent: VoiceIntent::Buckshot {
                opening_id: id.event_id,
                attempt_id,
                opening,
            },
        })
    }

    fn on_idle(&mut self, attempt: SpinAttempt) -> Result<Opening, Refusal> {
        let scope = (attempt.bot_id, attempt.guild_id);
        let generation = attempt.generation;
        if let Some((previous, outcome)) = self.spins.get(&scope) {
            if previous.generation > generation {
                return Err(Refusal::VoiceUnavailable);
            }
            if previous.generation == generation {
                if previous.channel_id != attempt.channel_id {
                    return Err(Refusal::VoiceUnavailable);
                }
                match outcome {
                    Receipt::Pending | Receipt::Disconnected => {
                        return Err(Refusal::VoiceUnavailable)
                    }
                    Receipt::Completed(Spin::FirstPacketRead) => {
                        return Ok(Opening::Reload { generation })
                    }
                    Receipt::Completed(Spin::FailedBeforePacket) => {}
                }
            }
        }
        self.spins.insert(scope, (attempt, Receipt::Pending));
        Ok(Opening::Spin { generation })
    }
}
