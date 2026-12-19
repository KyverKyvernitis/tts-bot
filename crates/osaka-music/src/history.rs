//! Offline model of a direct, non-looping queue for one voice session.
//! Each play of a track gets a fresh playback token, even on Previous.

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use std::collections::VecDeque;

/// Retain caller metadata, including requester name, archive references and segments.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Track {
    pub queue_item_id: String,
    #[serde(rename = "webpage_url")]
    pub url: String,
    pub requester_id: u64,
    #[serde(flatten)]
    pub metadata: Map<String, Value>,
}

impl Track {
    pub fn new(id: impl Into<String>, url: impl Into<String>, requester_id: u64) -> Self {
        Self {
            queue_item_id: id.into(),
            url: url.into(),
            requester_id,
            metadata: Map::new(),
        }
    }

    pub(crate) fn valid(&self) -> bool {
        crate::protocol::valid_id(&self.queue_item_id)
            && !["queue_item_id", "webpage_url", "requester_id"]
                .iter()
                .any(|key| self.metadata.contains_key(*key))
    }

    fn rewind(mut self) -> Self {
        if let Some(offset) = self.metadata.get_mut("start_offset_seconds") {
            *offset = Value::from(0);
        }
        self
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct History {
    current: Option<Track>,
    queue: VecDeque<Track>,
    played: VecDeque<Track>,
    playback_token: u64,
    position_ms: u64,
    paused: bool,
}

impl History {
    pub fn current(&self) -> Option<&Track> {
        self.current.as_ref()
    }

    pub fn queue(&self) -> &VecDeque<Track> {
        &self.queue
    }

    /// Oldest first. The last occurrence is the target of Previous.
    pub fn played(&self) -> &VecDeque<Track> {
        &self.played
    }

    pub fn history_size(&self) -> usize {
        self.played.len()
    }

    pub fn previous_available(&self) -> bool {
        !self.played.is_empty()
    }

    /// Apply an already correlated phone report. Missing data leaves the
    /// mirror alone. A positive count cannot reconstruct missing occurrences.
    pub fn observe_remote_size(&mut self, token: u64, size: Option<usize>) -> bool {
        if token != self.playback_token {
            return false;
        }
        if size == Some(0) {
            self.played.clear();
        }
        true
    }

    pub fn playback_token(&self) -> u64 {
        self.playback_token
    }

    pub fn position_ms(&self) -> u64 {
        self.position_ms
    }

    pub fn paused(&self) -> bool {
        self.paused
    }

    pub fn update_playback(&mut self, token: u64, position_ms: u64, paused: bool) -> bool {
        if self.current.is_none() || token != self.playback_token {
            return false;
        }
        self.position_ms = position_ms;
        self.paused = paused;
        true
    }

    fn start_next(&mut self) {
        self.playback_token += 1;
        self.current = self.queue.pop_front();
        self.position_ms = 0;
        self.paused = false;
    }

    /// The first admission starts playback. Never merge requests by URL.
    pub fn enqueue(&mut self, track: Track) -> bool {
        // Flattening attached metadata must never replace an identity field.
        if !track.valid()
            || self
                .current
                .iter()
                .chain(&self.queue)
                .chain(&self.played)
                .any(|t| t.queue_item_id == track.queue_item_id)
        {
            return false;
        }
        self.queue.push_back(track);
        if self.current.is_none() {
            self.start_next();
        }
        true
    }

    /// The callback belongs to one playback, including when the same track
    /// is playing again after a skip followed by Previous.
    pub fn finish(&mut self, token: u64) -> bool {
        if token != self.playback_token {
            return false;
        }
        let Some(track) = self.current.take() else {
            return false;
        };
        self.played.push_back(track.rewind());
        // MUSIC_AGENT_HISTORY_MAXSIZE defaults to 25.
        if self.played.len() > 25 {
            self.played.pop_front();
        }
        self.start_next();
        true
    }

    pub fn skip(&mut self) -> bool {
        self.finish(self.playback_token)
    }

    pub(crate) fn stop(&mut self) {
        *self = Self {
            playback_token: self.playback_token + 1,
            ..Self::default()
        };
    }

    pub fn previous(&mut self) -> bool {
        let Some(previous) = self.played.pop_back() else {
            return false;
        };
        if let Some(interrupted) = self.current.take() {
            self.queue.push_front(interrupted.rewind());
        }
        self.queue.push_front(previous);
        self.start_next();
        true
    }
}
