//! Buckshot #30. Recheck an authorized intent from 03A against current
//! voice state. This observer cannot connect, move or stop a client.

use crate::{playback::Playback, protocol::Scope};
use std::collections::HashMap;

/// Mirror the 03A opening intent without depending on that branch.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Opening {
    SpinIfDisconnected,
    Spin { generation: u64 },
    Reload { generation: u64 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LocalVoice {
    Absent,
    Busy,
    Paused,
    MusicOwned,
    Uncertain,
    Idle { channel_id: u64, generation: u64 },
}

pub struct Snapshot {
    pub admitting: bool,
    pub host_channel: Option<u64>,
    pub voice: LocalVoice,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LobbySound {
    Spin,
    Reload,
}

#[derive(Default)]
pub struct Lobby {
    // (channel, connection generation, first packet read by the local player).
    spins: HashMap<Scope, (u64, u64, bool)>,
}

impl Lobby {
    pub fn disconnect(&mut self, scope: Scope) {
        self.spins.remove(&scope);
    }

    pub fn spin_packet(&mut self, scope: Scope, channel_id: u64, generation: u64) -> bool {
        let Some(spin) = self.spins.get_mut(&scope) else {
            return false;
        };
        if (spin.0, spin.1) != (channel_id, generation) {
            return false;
        }
        spin.2 = true;
        true
    }

    /// No delayed queue. A disconnected client is left to the current flow.
    /// The generation must change even on reconnection to the same channel.
    pub fn decide(
        &mut self,
        playback: &Playback,
        scope: Scope,
        destination: u64,
        intent: Opening,
        current: &Snapshot,
    ) -> Option<LobbySound> {
        let LocalVoice::Idle {
            channel_id,
            generation,
        } = current.voice
        else {
            return None;
        };
        if !current.admitting
            || destination == 0
            || channel_id != destination
            || current.host_channel != Some(destination)
            || playback.owner(scope).is_some()
        {
            return None;
        }
        let started = self.spins.get(&scope) == Some(&(channel_id, generation, true));
        match intent {
            Opening::Spin {
                generation: expected,
            } if expected == generation && !started => {
                self.spins.insert(scope, (channel_id, generation, false));
                Some(LobbySound::Spin)
            }
            Opening::Reload {
                generation: expected,
            } if expected == generation && started => Some(LobbySound::Reload),
            _ => None,
        }
    }
}
