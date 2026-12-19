//! In-memory, one-bot/one-guild comparison for the v1 speech contract.
//!
//! Feed a finite trace in (at_ms, seq) order. The executor consumes its
//! first frame inside the queue's authorization step, never on dispatch.
//! No mixer, synthesis or network runs in this crate.
mod cancel;
pub mod queue;

use cancel::Cancellation;
use queue::{Admission, CutReceipt, GuildQueue, Part, Snapshot, Stamp};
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

/// Input and authorized synthesis identity for one prepared part. A valid
/// fallback on the first part fixes the voice for the remaining parts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Speech {
    pub text: String,
    /// The original choice, retained for comparison even after a fallback.
    pub requested_engine: String,
    /// Send this authorized engine to the executor. The observed engine
    /// must come independently from the synthesis result.
    pub effective_engine: String,
    pub voice: String,
    pub format: String,
}

/// Immutable correlation data passed to the simulated executor.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Dispatch {
    pub guild_id: u64,
    pub origin: Session,
    pub play: Play,
    pub stamp: Stamp,
    pub part: Part,
    pub attempt: u32,
    pub deadline_ms: u64,
    /// Absent in the short v1 queue-only cases.
    pub speech: Option<Speech>,
}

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

#[derive(Clone, Copy, PartialEq, Eq)]
enum Frame {
    Sent,
    /// Transmission uncertain, but the local gate has never opened.
    SendUnconfirmed,
    /// The gate opened once. The executor may already have played the frame.
    AwaitingReceipt,
    Confirmed,
    /// A terminal non-start, or a confirmed revocation before the gate opened.
    NotStarted,
}

struct Attempt {
    sent: Dispatch,
    frame: Frame,
    outcome: Option<Outcome>,
}

/// History is scoped to the trace. Durable receipts belong to the executor.
pub struct Comparator {
    guild_id: u64,
    session: Session,
    preferred: Option<Session>,
    queue: GuildQueue,
    prepared_speech: HashMap<u64, Speech>,
    attempts: HashMap<String, Attempt>,
    active: Option<String>,
    cancels: HashMap<String, Cancellation>,
    cancelling: Option<String>,
}

fn check_id(value: &str, limit: usize) -> Result<(), String> {
    if value.is_empty()
        || value.chars().any(|c| c.is_whitespace() || c.is_control())
        || value.chars().count() > limit
    {
        return Err("invalid or lossy identifier".into());
    }
    Ok(())
}

impl Comparator {
    pub fn new(guild_id: u64, session: Session, capacity: usize) -> Result<Self, String> {
        if guild_id == 0 || session.bot_id == 0 {
            return Err("missing guild or bot".into());
        }
        check_id(&session.worker_id, usize::MAX)?;
        Ok(Self {
            guild_id,
            session,
            preferred: None,
            queue: GuildQueue::new(capacity)?,
            prepared_speech: HashMap::new(),
            attempts: HashMap::new(),
            active: None,
            cancels: HashMap::new(),
            cancelling: None,
        })
    }

    pub fn queue(&self) -> &GuildQueue {
        &self.queue
    }

    /// A routing preference alone cannot transfer ownership or a live source.
    pub fn bind(&mut self, session: Session) {
        if session != self.session
            && session.bot_id == self.session.bot_id
            && session.generation >= self.session.generation
            && check_id(&session.worker_id, usize::MAX).is_ok()
        {
            self.preferred = Some(session);
        }
    }

    /// Input is the executor's proof of release and subsequent claim.
    pub fn transfer(&mut self, previous: &Session, next: &Session) -> bool {
        if self.active.is_some()
            || previous != &self.session
            || next.bot_id != previous.bot_id
            || next.generation <= previous.generation
            || !self
                .preferred
                .as_ref()
                .is_some_and(|p| p.worker_id == next.worker_id && next.generation >= p.generation)
        {
            return false;
        }
        self.session = next.clone();
        self.preferred = None;
        true
    }

    pub fn invalidate(&mut self, revision: u64) {
        self.queue.invalidate(revision);
    }

    pub fn observe(&mut self, snapshot: Snapshot) -> Result<CutReceipt, String> {
        self.queue.observe(snapshot)
    }

    pub fn admit(&mut self, snapshot: Snapshot, entries: Vec<Entry>) -> Result<Admission, String> {
        // The group crosses the same wire as the request and command IDs.
        // Reject the entire batch before reconcile can change the queue.
        for entry in &entries {
            check_id(&entry.group, usize::MAX)?;
        }
        if self.cancelling.is_some() {
            // Reconciling a snapshot cannot acknowledge an outstanding cancel.
            return self.queue.admit(snapshot, Vec::new());
        }
        self.queue.admit(snapshot, entries)
    }

    pub fn reserve(&mut self) -> Option<u64> {
        self.queue.reserve()
    }

    pub fn prepared(&mut self, token: u64) -> bool {
        self.queue.prepared(token)
    }

    pub fn abort_reservation(&mut self, token: u64) -> bool {
        self.queue.abort_reservation(token)
    }

    pub fn prepare_speech(&mut self, token: u64, mut speech: Speech) -> Result<bool, String> {
        if self.queue.reserved() != Some(token) {
            return Ok(false);
        }
        for engine in [&mut speech.requested_engine, &mut speech.effective_engine] {
            *engine = tts_policy::normalize_engine(&engine.as_str().into(), "");
        }
        if speech.text.trim().is_empty()
            || speech.requested_engine.trim().is_empty()
            || speech.effective_engine.trim().is_empty()
            || speech.format.trim().is_empty()
            || (speech.requested_engine == "gtts" && speech.effective_engine != "gtts")
        {
            return Err("invalid speech or explicit gTTS override".into());
        }
        if self.prepared_speech.iter().any(|(&t, s)| {
            self.queue.same_group(t, token)
                && (s.requested_engine != speech.requested_engine
                    || s.effective_engine != speech.effective_engine
                    || s.voice != speech.voice
                    || s.format != speech.format
                    || (t == token && s.text != speech.text))
        }) {
            return Err("speech changed within the request".into());
        }
        if !self.queue.prepared(token) {
            return Ok(false);
        }
        self.prepared_speech.insert(token, speech);
        Ok(true)
    }

    /// Queue-only shortcuts for traces where submission and consumption
    /// share a timestamp. Timed traces keep the original absolute deadline.
    pub fn try_start(&mut self, snapshot: Snapshot, play: Play) -> Result<bool, String> {
        self.try_start_until(snapshot, play, 0, u64::MAX)
    }

    pub fn try_start_until(
        &mut self,
        snapshot: Snapshot,
        play: Play,
        now_ms: u64,
        deadline_ms: u64,
    ) -> Result<bool, String> {
        let Some(sent) = self.dispatch(snapshot, play, now_ms, deadline_ms)? else {
            return Ok(false);
        };
        self.consume_first_frame(snapshot, &sent, now_ms, || true)
    }

    pub fn unconfirmed(&mut self, snapshot: Snapshot, play: Play) -> Result<bool, String> {
        Ok(self.dispatch(snapshot, play, 0, u64::MAX)?.is_some())
    }

    pub fn dispatch(
        &mut self,
        snapshot: Snapshot,
        play: Play,
        now_ms: u64,
        deadline_ms: u64,
    ) -> Result<Option<Dispatch>, String> {
        check_id(&play.command_id, 96)?;
        check_id(&play.tts_request_id, 80)?;
        if let Some(old) = self.attempts.get(&play.command_id) {
            return if old.sent.play == play && old.sent.deadline_ms == deadline_ms {
                Ok(None)
            } else {
                Err("conflicting play command".into())
            };
        }
        if self.cancels.contains_key(&play.command_id) {
            return Err("command already used for cancellation".into());
        }
        if self.active.is_some()
            || self.preferred.is_some()
            || !self.queue.can_start(snapshot, play.token)?
        {
            return Ok(None);
        }
        let part = self.queue.part(play.token).expect("reserved part").clone();
        let mut predecessor_completed = part.index == 1;
        let mut attempt = 1;
        for prior in self.attempts.values() {
            let old = &prior.sent;
            let same_request = old.play.tts_request_id == play.tts_request_id;
            if same_request != self.queue.same_group(old.play.token, play.token) {
                return Err("request changed or reused for another occurrence".into());
            }
            if !same_request {
                continue;
            }
            if old.speech.is_some() != self.prepared_speech.contains_key(&play.token) {
                return Err("inconsistent synthesis metadata within the request".into());
            }
            if old.play.token == play.token {
                if prior.outcome != Some(Outcome::FailedBeforeStart)
                    || deadline_ms != old.deadline_ms
                {
                    return Ok(None);
                }
                attempt += 1;
            } else if old.part.index + 1 == part.index && prior.outcome == Some(Outcome::Completed)
            {
                predecessor_completed = true;
            }
        }
        if self.cancelled(&play.tts_request_id) {
            self.queue.abort_reservation(play.token);
            return Ok(None);
        }
        if !predecessor_completed {
            return Ok(None);
        }
        // The phone bridge has a minimum 1 s timeout. Never round up.
        if deadline_ms.saturating_sub(now_ms) < 1000 {
            self.queue.abort_reservation(play.token);
            return Ok(None);
        }
        let sent = Dispatch {
            guild_id: self.guild_id,
            origin: self.session.clone(),
            stamp: self.queue.stamp(play.token).expect("reserved item"),
            speech: self.prepared_speech.get(&play.token).cloned(),
            play,
            part,
            attempt,
            deadline_ms,
        };
        let id = sent.play.command_id.clone();
        self.attempts.insert(
            id.clone(),
            Attempt {
                sent: sent.clone(),
                frame: Frame::Sent,
                outcome: Some(Outcome::Unknown),
            },
        );
        self.active = Some(id);
        Ok(Some(sent))
    }

    /// For a queue-only trace or an executor that checks the actual synthesis
    /// inside the callback. Call consume_synthesized when the observation is
    /// available separately. A send alone never confirms a first frame.
    pub fn consume_first_frame(
        &mut self,
        snapshot: Snapshot,
        sent: &Dispatch,
        now_ms: u64,
        consume: impl FnOnce() -> bool,
    ) -> Result<bool, String> {
        self.consume(snapshot, sent, now_ms, None, consume)
    }

    /// Check the observed engine against the authorized choice, including an
    /// explicit fallback. Voice, format and text belong to the exact dispatch.
    pub fn consume_synthesized(
        &mut self,
        snapshot: Snapshot,
        sent: &Dispatch,
        now_ms: u64,
        observed_engine: &str,
        consume: impl FnOnce() -> bool,
    ) -> Result<bool, String> {
        self.consume(snapshot, sent, now_ms, Some(observed_engine), consume)
    }

    fn consume(
        &mut self,
        snapshot: Snapshot,
        sent: &Dispatch,
        now_ms: u64,
        observed_engine: Option<&str>,
        consume: impl FnOnce() -> bool,
    ) -> Result<bool, String> {
        let id = &sent.play.command_id;
        let Some(attempt) = self.attempts.get_mut(id) else {
            return Ok(false);
        };
        if self.active.as_ref() != Some(id)
            || &attempt.sent != sent
            || attempt.frame != Frame::Sent
            || self.cancelling.is_some()
            || self.preferred.is_some()
            || !self.queue.can_start(snapshot, sent.play.token)?
        {
            return Ok(false);
        }
        if now_ms >= sent.deadline_ms {
            self.queue.abort_reservation(sent.play.token);
            return Ok(false);
        }
        if let Some(observed) = observed_engine {
            let observed = tts_policy::normalize_engine(&observed.into(), "");
            if !sent
                .speech
                .as_ref()
                .is_some_and(|s| s.effective_engine == observed)
            {
                // This source cannot play. Revoke it and require the origin's
                // receipt before advancing, even on a later untyped callback.
                self.queue.abort_reservation(sent.play.token);
                return Ok(false);
            }
        }
        // Record both sides of the handoff before the only call capable of
        // starting audio. A lost answer cannot turn B back into a pending item.
        if !self.queue.await_receipt(sent.play.token) {
            return Ok(false);
        }
        attempt.frame = Frame::AwaitingReceipt;
        if !consume() {
            return Ok(false);
        }
        // Exclusive access prevents any intervening cut or substitution.
        self.queue.commit_start(sent.play.token);
        attempt.frame = Frame::Confirmed;
        attempt.outcome = None;
        Ok(true)
    }

    /// Revoke only unsounded dispatches whose gate never opened. After an
    /// unconfirmed consumption the origin must report what actually happened.
    pub fn revocation(&self) -> Option<&Dispatch> {
        let a = self.attempts.get(self.active.as_ref()?)?;
        (matches!(a.frame, Frame::Sent | Frame::SendUnconfirmed)
            && self.queue.reserved() != Some(a.sent.play.token))
        .then_some(&a.sent)
    }

    pub fn outcome(&self, command_id: &str) -> Option<Outcome> {
        self.attempts.get(command_id)?.outcome
    }

    pub fn first_frame(&self, command_id: &str) -> Option<bool> {
        let attempt = self.attempts.get(command_id)?;
        match attempt.frame {
            Frame::Confirmed => Some(true),
            Frame::NotStarted => Some(false),
            _ => None,
        }
    }

    pub fn lost_response(&mut self, command_id: &str) -> Option<Session> {
        if self.active.as_deref() != Some(command_id) {
            return None;
        }
        let attempt = self.attempts.get_mut(command_id)?;
        if attempt.frame == Frame::Sent {
            attempt.frame = Frame::SendUnconfirmed;
        }
        attempt.outcome = Some(Outcome::Unknown);
        Some(attempt.sent.origin.clone())
    }

    pub fn retry_allowed(&self, command_id: &str) -> bool {
        self.retry_allowed_at(command_id, 0)
    }

    pub fn retry_allowed_at(&self, command_id: &str, now_ms: u64) -> bool {
        self.active.is_none()
            && self.preferred.is_none()
            && !self.queue.suspended()
            && self.attempts.get(command_id).is_some_and(|a| {
                a.outcome == Some(Outcome::FailedBeforeStart)
                    && !self.cancelled(&a.sent.play.tts_request_id)
                    && self.queue.reserved() == Some(a.sent.play.token)
                    && a.sent.deadline_ms.saturating_sub(now_ms) >= 1000
                    && !self.attempts.values().any(|other| {
                        other.sent.play.token == a.sent.play.token
                            && other.sent.attempt > a.sent.attempt
                    })
            })
    }

    /// Local trace shorthand. Remote receipts must supply their original scope.
    pub fn resolve(
        &mut self,
        origin: &Session,
        command_id: &str,
        tts_request_id: &str,
        outcome: Outcome,
    ) -> bool {
        self.resolve_for(self.guild_id, origin, command_id, tts_request_id, outcome)
    }

    /// For a receipt accompanied by its complete original dispatch. A
    /// modified part, token, attempt number or synthesis is a different play.
    pub fn resolve_dispatch(&mut self, sent: &Dispatch, outcome: Outcome) -> bool {
        if !self
            .attempts
            .get(&sent.play.command_id)
            .is_some_and(|a| a.sent == *sent)
        {
            return false;
        }
        self.resolve_for(
            sent.guild_id,
            &sent.origin,
            &sent.play.command_id,
            &sent.play.tts_request_id,
            outcome,
        )
    }

    /// After the origin validates its receipt, the unique command ID selects
    /// exactly one attempt. A retry always has its own command ID.
    pub fn resolve_for(
        &mut self,
        guild_id: u64,
        origin: &Session,
        command_id: &str,
        tts_request_id: &str,
        outcome: Outcome,
    ) -> bool {
        if guild_id != self.guild_id || self.active.as_deref() != Some(command_id) {
            return false;
        }
        let revoked = self.revocation().is_some();
        let attempt = self.attempts.get_mut(command_id).expect("active attempt");
        let token = attempt.sent.play.token;
        if &attempt.sent.origin != origin || attempt.sent.play.tts_request_id != tts_request_id {
            return false;
        }
        match outcome {
            Outcome::FailedBeforeStart if attempt.frame != Frame::Confirmed => {
                // A cut may already have detached this reservation. Never
                // restore a token that no longer belongs to the attempt.
                if attempt.frame == Frame::AwaitingReceipt {
                    self.queue.restore_after_non_start(token);
                }
                attempt.frame = Frame::NotStarted;
            }
            Outcome::Completed | Outcome::Partial if !revoked => {
                match attempt.frame {
                    Frame::Confirmed => {
                        if !self.queue.settle_current(token) {
                            return false;
                        }
                    }
                    Frame::AwaitingReceipt => {
                        // A verified terminal can confirm an earlier start
                        // across a cut or clear. This never promotes a token.
                        self.queue.release_reservation(token);
                    }
                    Frame::Sent | Frame::SendUnconfirmed => {
                        // Legacy traces may supply a terminal directly, but
                        // only while the original reservation is still valid.
                        if self.queue.suspended() || !self.queue.release_reservation(token) {
                            return false;
                        }
                    }
                    Frame::NotStarted => return false,
                }
                attempt.frame = Frame::Confirmed;
            }
            Outcome::Cancelled => {
                if attempt.frame == Frame::Confirmed && !self.queue.settle_current(token) {
                    return false;
                }
                // Cancellation alone cannot tell whether a frame was heard.
                // This requires both a closed gate and the origin's proof.
                if revoked {
                    attempt.frame = Frame::NotStarted;
                }
            }
            _ => return false,
        }
        if matches!(outcome, Outcome::Cancelled | Outcome::Partial) {
            self.queue.discard_group(token);
        }
        attempt.outcome = Some(outcome);
        self.active = None;
        self.cancelling = None;
        true
    }
}
