//! Política da abertura da #30. O executor de voz fornece a observação e
//! revalida o anfitrião, a rodada e a posse antes de tocar. Não há fila.

use crate::{Authorization, Destination, Evidence, Refusal, VoiceIntent};

/// Situação do giro anterior na mesma conexão, segundo o executor de voz.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Spin {
    New,
    FailedBeforePacket,
    FirstPacketRead,
    Unknown,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Call {
    Disconnected,
    Idle {
        channel_id: u64,
        generation: u64,
        spin: Spin,
    },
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

impl<'a> Authorization<'a> {
    pub(crate) fn opening(&self) -> Result<Destination<'a>, Refusal> {
        if !self.permissions.open_lobby {
            return Err(Refusal::Denied);
        }
        let channel_id = self.voice_channel()?;
        let opening = match self.evidence {
            Evidence::Lobby(Call::Disconnected) => Opening::SpinIfDisconnected,
            Evidence::Lobby(Call::Idle {
                channel_id: current,
                generation,
                spin,
            }) if current == channel_id => match spin {
                Spin::New | Spin::FailedBeforePacket => Opening::Spin { generation },
                Spin::FirstPacketRead => Opening::Reload { generation },
                Spin::Unknown => return Err(Refusal::VoiceUnavailable),
            },
            _ => return Err(Refusal::VoiceUnavailable),
        };
        Ok(Destination::Voice {
            channel_id,
            intent: VoiceIntent::Buckshot(opening),
        })
    }
}
