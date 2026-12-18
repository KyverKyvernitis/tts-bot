//! Recheck 03A's authorized Buckshot opening against the current local call.
//! One Lobby per trace. It cannot queue, connect, move or stop a client.

use crate::{playback::Playback, protocol::Scope};
use std::collections::{HashMap, HashSet};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Opening {
    SpinIfDisconnected,
    Spin { generation: u64 },
    Reload { generation: u64 },
}

/// Projection of an authorized 03A Dispatch. The source channel belongs
/// to Identity. The destination is the host's authorized voice channel.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AuthorizedOpening {
    pub scope: Scope,
    pub event_id: u64,
    pub actor_id: u64,
    pub channel_id: u64,
    pub voice_channel_id: u64,
    pub deadline_ms: u64,
    /// Both IDs come from VoiceIntent::Buckshot in 03A. The opening
    /// must refer to the same event as the dispatch identity.
    pub opening_id: u64,
    pub attempt_id: u64,
    pub opening: Opening,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LocalVoice {
    Absent,
    Busy,
    Paused,
    MusicOwned,
    Remote,
    Uncertain,
    Idle { channel_id: u64, generation: u64 },
}

/// The current host and round are checked again at the point of admission.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Snapshot {
    pub admitting: bool,
    pub host_id: u64,
    pub host_channel: Option<u64>,
    pub voice: LocalVoice,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LobbySound {
    Spin,
    Reload,
}

/// The player must return this entire identity with either observation.
/// The channel here is the voice destination, not the source text channel.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Attempt {
    pub scope: Scope,
    /// Echo as SpinAttempt::opening_id on the 03A side.
    pub event_id: u64,
    pub channel_id: u64,
    pub generation: u64,
    pub attempt_id: u64,
    pub sound: LobbySound,
}

impl AuthorizedOpening {
    fn attempt(self) -> Option<Attempt> {
        let (generation, sound) = match self.opening {
            Opening::SpinIfDisconnected => return None,
            Opening::Spin { generation } => (generation, LobbySound::Spin),
            Opening::Reload { generation } => (generation, LobbySound::Reload),
        };
        if self.opening_id != self.event_id
            || [
                self.scope.bot_id,
                self.scope.guild_id,
                self.event_id,
                self.actor_id,
                self.channel_id,
                self.voice_channel_id,
                self.attempt_id,
                generation,
            ]
            .contains(&0)
        {
            return None;
        }
        Some(Attempt {
            scope: self.scope,
            event_id: self.event_id,
            channel_id: self.voice_channel_id,
            generation,
            attempt_id: self.attempt_id,
            sound,
        })
    }
}

/// Only a first delivery with a valid identity can prove that a particular
/// opening was refused before playback. A duplicate must never release the
/// original spin still pending in the 03A dispatcher.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Admission {
    Play(Attempt),
    RefusedBeforePacket(Attempt),
    Ignored,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Phase {
    New,
    Pending(Attempt),
    FailedBeforePacket,
    FirstPacketRead,
    Disconnected,
}

struct Connection {
    channel_id: Option<u64>,
    generation: u64,
    phase: Phase,
}

#[derive(Default)]
pub struct Lobby {
    // Same key as the 03A dispatcher. A changed actor, destination or
    // connection generation cannot turn a redelivery into a new opening.
    seen: HashSet<(Scope, u64)>,
    calls: HashMap<Scope, Connection>,
}

impl Lobby {
    /// Retain the generation fence even after an explicit disconnect.
    pub fn disconnect(&mut self, scope: Scope, generation: u64) -> bool {
        let Some(call) = self.calls.get_mut(&scope) else {
            return false;
        };
        if call.generation != generation || call.phase == Phase::Disconnected {
            return false;
        }
        call.phase = Phase::Disconnected;
        true
    }

    /// Only the first observation from this precise pending source counts.
    /// A delayed callback must not complete a later attempt on the same call.
    fn resolve(&mut self, attempt: Attempt, phase: Phase) -> bool {
        let Some(call) = self.calls.get_mut(&attempt.scope) else {
            return false;
        };
        if call.phase != Phase::Pending(attempt) {
            return false;
        }
        call.phase = phase;
        true
    }

    pub fn first_packet(&mut self, attempt: Attempt) -> bool {
        self.resolve(attempt, Phase::FirstPacketRead)
    }

    /// Requires proof from the local player. Silence or timeout is insufficient.
    /// A failed reload preserves the first packet of the earlier spin.
    pub fn failed_before_packet(&mut self, attempt: Attempt) -> bool {
        let phase = match attempt.sound {
            LobbySound::Spin => Phase::FailedBeforePacket,
            LobbySound::Reload => Phase::FirstPacketRead,
        };
        self.resolve(attempt, phase)
    }

    /// The trusted local observation can retire an old source even if the
    /// event predates a reconnection. No channel is bound until admission.
    fn observe(&mut self, scope: Scope, voice: LocalVoice) -> Option<(&mut Connection, u64)> {
        let (channel_id, generation) = match voice {
            LocalVoice::Absent => {
                if let Some(call) = self.calls.get_mut(&scope) {
                    call.phase = Phase::Disconnected;
                }
                return None;
            }
            LocalVoice::Idle {
                channel_id,
                generation,
            } => (channel_id, generation),
            _ => return None,
        };
        let new_call = || Connection {
            channel_id: None,
            generation,
            phase: Phase::New,
        };
        let call = self.calls.entry(scope).or_insert_with(new_call);
        if generation > call.generation {
            *call = new_call();
        }
        if generation != call.generation || call.channel_id.is_some_and(|bound| bound != channel_id)
        {
            return None;
        }
        Some((call, channel_id))
    }

    /// A new connection must have a higher generation, even in the same
    /// channel. Pending attempts block new effects until proof or disconnect.
    pub fn admit(
        &mut self,
        playback: &Playback,
        intent: AuthorizedOpening,
        current: &Snapshot,
        now_ms: u64,
    ) -> Admission {
        let fresh = self.seen.insert((intent.scope, intent.event_id));
        let local = self.observe(intent.scope, current.voice);
        let Some(attempt) = intent.attempt().filter(|_| fresh) else {
            return Admission::Ignored;
        };
        let Some((call, channel_id)) = local else {
            return Admission::RefusedBeforePacket(attempt);
        };
        if now_ms >= intent.deadline_ms
            || !current.admitting
            || current.host_id != intent.actor_id
            || current.host_channel != Some(attempt.channel_id)
            || channel_id != attempt.channel_id
            || call.generation != attempt.generation
            || playback.owner(intent.scope).is_some()
            || !matches!(
                (attempt.sound, call.phase),
                (LobbySound::Spin, Phase::New | Phase::FailedBeforePacket)
                    | (LobbySound::Reload, Phase::FirstPacketRead)
            )
        {
            return Admission::RefusedBeforePacket(attempt);
        }
        call.channel_id = Some(channel_id);
        call.phase = Phase::Pending(attempt);
        Admission::Play(attempt)
    }

    /// Projection for traces that only count sounds. Use admit for feedback
    /// to 03A, since silence alone is not proof of a failed attempt.
    pub fn decide(
        &mut self,
        playback: &Playback,
        intent: AuthorizedOpening,
        current: &Snapshot,
        now_ms: u64,
    ) -> Option<Attempt> {
        match self.admit(playback, intent, current, now_ms) {
            Admission::Play(attempt) => Some(attempt),
            _ => None,
        }
    }
}
