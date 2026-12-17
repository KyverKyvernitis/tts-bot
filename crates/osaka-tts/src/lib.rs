//! In-memory, one-bot/one-guild comparison for the v1 speech contract.
//!
//! Feed a finite trace in (at_ms, seq) order. Snapshots at admission and first
//! frame are authoritative reads in that order, not the last periodic poll.
//! Only TTS decisions leave this model. It has no mixer, synthesis or network.
pub mod queue;

use queue::{Admission, CutReceipt, GuildQueue, Snapshot};
use std::collections::HashMap;
use tts_policy::pending::Entry;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Session {
    pub bot_id: u64,
    pub worker_id: String,
    /// Generation of the voice session, independent of the local queue.
    pub generation: u64,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Play {
    pub token: u64,
    pub tts_request_id: String,
    pub command_id: String,
}

/// An intent for the original executor, never a request to stop music.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Cancel {
    pub guild_id: u64,
    pub session: Session,
    pub tts_request_id: String,
    pub command_id: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Completed,
    Cancelled,
    FailedBeforeStart,
    Partial,
    Unknown,
}

#[derive(Debug)]
struct Attempt {
    play: Play,
    origin: Session,
    first_frame_observed: bool,
    outcome: Option<Outcome>,
}

/// History is scoped to the trace. Durable receipts belong to the executor.
pub struct Comparator {
    guild_id: u64,
    session: Session,
    queue: GuildQueue,
    attempts: HashMap<String, Attempt>,
    active: Option<String>,
    clears: HashMap<String, Option<Cancel>>,
    cancelling: Option<Cancel>,
}

fn check_id(value: &str, limit: usize) -> Result<(), String> {
    if value.trim().is_empty() || value.chars().count() > limit {
        return Err(format!(
            "expected a nonempty identifier of at most {limit} characters"
        ));
    }
    Ok(())
}

impl Comparator {
    pub fn new(guild_id: u64, session: Session, capacity: usize) -> Result<Self, String> {
        Ok(Self {
            guild_id,
            session,
            queue: GuildQueue::new(capacity)?,
            attempts: HashMap::new(),
            active: None,
            clears: HashMap::new(),
            cancelling: None,
        })
    }

    pub fn queue(&self) -> &GuildQueue {
        &self.queue
    }

    /// Rebinding cannot transfer an in-flight request to a new executor.
    pub fn bind(&mut self, session: Session) {
        if session.bot_id == self.session.bot_id {
            self.session = session;
        }
    }

    pub fn observe(&mut self, snapshot: Snapshot) -> Result<CutReceipt, String> {
        self.queue.observe(snapshot)
    }

    pub fn admit(&mut self, snapshot: Snapshot, entries: Vec<Entry>) -> Result<Admission, String> {
        if self.cancelling.is_some() {
            // Reconciling a snapshot cannot acknowledge an outstanding cancel.
            self.observe(snapshot)?;
            return Ok(Admission::default());
        }
        self.queue.admit(snapshot, entries)
    }

    pub fn reserve(&mut self) -> Option<u64> {
        self.queue.reserve()
    }

    pub fn prepared(&mut self, token: u64) -> bool {
        self.queue.prepared(token)
    }

    /// Count a start only at a valid first frame, never on reservation.
    pub fn try_start(&mut self, snapshot: Snapshot, play: Play) -> Result<bool, String> {
        self.record(snapshot, play, true)
    }

    /// A dispatch with no reply is not evidence of zero frames. Hold the
    /// reservation until the original executor resolves this attempt.
    pub fn unconfirmed(&mut self, snapshot: Snapshot, play: Play) -> Result<bool, String> {
        self.record(snapshot, play, false)
    }

    fn record(
        &mut self,
        snapshot: Snapshot,
        play: Play,
        first_frame: bool,
    ) -> Result<bool, String> {
        check_id(&play.command_id, 96)?;
        check_id(&play.tts_request_id, 80)?;
        if let Some(old) = self.attempts.get(&play.command_id) {
            return if old.play == play {
                Ok(false)
            } else {
                Err("conflicting play command".into())
            };
        }
        if self.clears.contains_key(&play.command_id) {
            return Err("command already used for cancellation".into());
        }
        if self
            .clears
            .values()
            .flatten()
            .any(|c| c.tts_request_id == play.tts_request_id)
        {
            // A cancelled play arriving late cannot occupy the prefetch slot.
            self.queue.abort_reservation(play.token);
            return Ok(false);
        }
        if self.active.is_some()
            || self.attempts.values().any(|a| {
                a.play.tts_request_id == play.tts_request_id
                    && (a.play.token != play.token || a.outcome != Some(Outcome::FailedBeforeStart))
            })
        {
            return Ok(false);
        }
        if first_frame {
            if !self.queue.try_start(snapshot, play.token)? {
                return Ok(false);
            }
        } else if !self.queue.can_start(snapshot, play.token)? {
            return Ok(false);
        }
        self.active = Some(play.command_id.clone());
        self.attempts.insert(
            play.command_id.clone(),
            Attempt {
                play,
                origin: self.session.clone(),
                first_frame_observed: first_frame,
                outcome: (!first_frame).then_some(Outcome::Unknown),
            },
        );
        Ok(true)
    }

    pub fn outcome(&self, command_id: &str) -> Option<Outcome> {
        self.attempts.get(command_id)?.outcome
    }

    /// None means that no receipt confirmed or ruled out playback.
    pub fn first_frame(&self, command_id: &str) -> Option<bool> {
        let attempt = self.attempts.get(command_id)?;
        if attempt.first_frame_observed {
            Some(true)
        } else if attempt.outcome == Some(Outcome::FailedBeforeStart) {
            Some(false)
        } else {
            None
        }
    }

    /// Return the session to query even if the track ended or the binding changed.
    pub fn lost_response(&mut self, command_id: &str) -> Option<Session> {
        if self.active.as_deref() != Some(command_id) {
            return None;
        }
        let attempt = self.attempts.get_mut(command_id)?;
        attempt.outcome = Some(Outcome::Unknown);
        Some(attempt.origin.clone())
    }

    /// This is only permission to reconsider a valid reservation. The next
    /// start still requires an authoritative snapshot and a new command ID.
    pub fn retry_allowed(&self, command_id: &str) -> bool {
        self.active.is_none()
            && !self.queue.suspended()
            && self.attempts.get(command_id).is_some_and(|a| {
                a.outcome == Some(Outcome::FailedBeforeStart)
                    && self.queue.reserved() == Some(a.play.token)
            })
    }

    /// Resolve a play receipt. A contradictory failure cannot erase a known frame.
    pub fn resolve(
        &mut self,
        origin: &Session,
        command_id: &str,
        tts_request_id: &str,
        outcome: Outcome,
    ) -> bool {
        if self.active.as_deref() != Some(command_id) || self.cancelling.is_some() {
            return false;
        }
        let attempt = self.attempts.get_mut(command_id).expect("active attempt");
        if &attempt.origin != origin || attempt.play.tts_request_id != tts_request_id {
            return false;
        }
        match outcome {
            Outcome::FailedBeforeStart if !attempt.first_frame_observed => (),
            Outcome::Completed | Outcome::Partial => {
                if attempt.first_frame_observed {
                    if !self.queue.finish(attempt.play.token) {
                        return false;
                    }
                } else {
                    // The reply itself is the first evidence of playback.
                    // A cut may have released this token and reserved another.
                    self.queue.release_reservation(attempt.play.token);
                    attempt.first_frame_observed = true;
                }
            }
            _ => return false,
        }
        attempt.outcome = Some(outcome);
        self.active = None;
        true
    }

    /// Duplicate clears recover their own intent and never clear newer items.
    pub fn clear(&mut self, command_id: &str) -> Result<Option<Cancel>, String> {
        check_id(command_id, 96)?;
        if let Some(prior) = self.clears.get(command_id) {
            return Ok(prior.clone());
        }
        if self.attempts.contains_key(command_id) || self.cancelling.is_some() {
            return Err("conflicting or outstanding cancellation".into());
        }
        let intent = self.active.as_ref().map(|id| {
            let a = &self.attempts[id];
            Cancel {
                guild_id: self.guild_id,
                session: a.origin.clone(),
                tts_request_id: a.play.tts_request_id.clone(),
                command_id: command_id.to_owned(),
            }
        });
        self.queue.clear();
        self.cancelling = intent.clone();
        self.clears.insert(command_id.to_owned(), intent.clone());
        Ok(intent)
    }

    pub fn confirm_cancel(&mut self, receipt: &Cancel) -> bool {
        if self.cancelling.as_ref() != Some(receipt) {
            return false;
        }
        let id = self
            .active
            .as_ref()
            .expect("cancellation targets an active attempt");
        let attempt = self.attempts.get_mut(id).expect("active attempt");
        if attempt.first_frame_observed && !self.queue.confirm_cancel(attempt.play.token) {
            return false;
        }
        attempt.outcome = Some(Outcome::Cancelled);
        self.active = None;
        self.cancelling = None;
        true
    }

    /// Import an executor cancellation for a request whose play has not arrived.
    /// It survives a simulated executor restart because the comparator is the caller.
    pub fn cancelled_before_play(&mut self, cancel: Cancel) -> Result<(), String> {
        check_id(&cancel.command_id, 96)?;
        check_id(&cancel.tts_request_id, 80)?;
        if cancel.guild_id != self.guild_id
            || cancel.session != self.session
            || self.attempts.contains_key(&cancel.command_id)
            || self
                .attempts
                .values()
                .any(|a| a.play.tts_request_id == cancel.tts_request_id)
        {
            return Err("cancellation does not target a pending request".into());
        }
        if let Some(old) = self.clears.get(&cancel.command_id) {
            return if old.as_ref() == Some(&cancel) {
                Ok(())
            } else {
                Err("conflicting cancellation".into())
            };
        }
        self.clears.insert(cancel.command_id.clone(), Some(cancel));
        Ok(())
    }
}
