//! Pending music is separate from playing tracks. Only an existing, explicitly
//! claimed phone session can turn pending occurrences into playback.
use super::{Playback, Reject};
use crate::{
    history::Track,
    protocol::{Origin, Scope},
};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, VecDeque};

#[derive(Default, Serialize, Deserialize)]
pub(super) struct Requests {
    // Keep names of delivered and stopped occurrences throughout this trace.
    seen: HashMap<String, Track>,
    waiting: VecDeque<String>,
}

/// Captured when asking the owner for history, never when the answer arrives.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HistoryCursor {
    scope: Scope,
    origin: Origin,
    playback_token: u64,
}

impl Playback {
    pub fn history_cursor(&self, scope: Scope) -> Option<HistoryCursor> {
        let s = self.sessions.get(&scope)?;
        if s.uncertain {
            return None;
        }
        Some(HistoryCursor {
            scope,
            origin: s.owner.clone()?,
            playback_token: s.music.playback_token(),
        })
    }

    pub fn receive_history(&mut self, cursor: &HistoryCursor, size: Option<usize>) -> bool {
        self.music_mut(cursor.scope, &cursor.origin)
            .is_ok_and(|music| music.observe_remote_size(cursor.playback_token, size))
    }

    /// Returns false on exact redelivery. The same URL may be requested twice.
    pub fn request_track(&mut self, scope: Scope, track: Track) -> Result<bool, Reject> {
        if scope.bot_id == 0 || scope.guild_id == 0 || !track.valid() {
            return Err(Reject::Invalid);
        }
        let s = self.sessions.entry(scope).or_default();
        let id = &track.queue_item_id;
        if let Some(old) = s.requests.seen.get(id) {
            return if old == &track {
                Ok(false)
            } else {
                Err(Reject::Conflict)
            };
        }
        if s.music
            .current()
            .into_iter()
            .chain(s.music.queue())
            .chain(s.music.played())
            .any(|t| t.queue_item_id == *id)
        {
            return Err(Reject::Conflict);
        }
        s.requests.waiting.push_back(id.clone());
        s.requests.seen.insert(id.clone(), track);
        Ok(true)
    }

    pub fn pending_music(&self, scope: Scope) -> usize {
        self.sessions
            .get(&scope)
            .map_or(0, |s| s.requests.waiting.len())
    }

    /// Existing-voice-only. This never claims or creates a session.
    pub fn deliver_music(&mut self, scope: Scope, origin: &Origin) -> Result<usize, Reject> {
        let s = self.sessions.get_mut(&scope).ok_or(Reject::WrongOwner)?;
        if s.uncertain
            || s.owner.as_ref() != Some(origin)
            || s.preferred.as_ref().is_some_and(|w| w != &origin.worker_id)
        {
            return Err(Reject::WrongOwner);
        }
        let count = s.requests.waiting.len();
        while let Some(id) = s.requests.waiting.front() {
            if !s.music.enqueue(s.requests.seen[id].clone()) {
                return Err(Reject::Conflict);
            }
            s.requests.waiting.pop_front();
        }
        Ok(count)
    }

    /// Forget offline work and invalidate old music callbacks. Leave the
    /// owner's speech source and the request deduplication record alone.
    pub fn stop_music(&mut self, scope: Scope) {
        if let Some(s) = self.sessions.get_mut(&scope) {
            s.requests.waiting.clear();
            s.music.stop();
        }
    }
}
