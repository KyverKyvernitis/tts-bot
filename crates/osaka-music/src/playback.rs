//! Replay model. A retained journal stands in for a verified restoration.
//! No filesystem, transport, timers or audio output.

use crate::admission::{Admission, Gate, QueueState};
use crate::compatibility::Wire;
use crate::history::History;
use crate::protocol::{valid_id, RouteError};
use crate::protocol::{Action, Command, Origin, Outcome, Receipt, Scope};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

mod music;
pub mod worker_mixer;
pub use music::HistoryCursor;

#[derive(Debug, PartialEq, Eq)]
pub enum Decision {
    Accepted,
    Replay(Option<Receipt>),
    Cancelled,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reject {
    Invalid,
    Conflict,
    WrongOwner,
    Busy,
    Expired,
    Stale,
}

/// Synthesis and network observations are independent of mixer consumption.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Progress {
    pub effective_engine: Option<String>,
    pub first_packet: bool,
    pub audio_received: bool,
    pub first_frame: bool,
}

impl Progress {
    // Out-of-order telemetry is not a mixer counter. It still precludes
    // certainty that the executor produced no output.
    fn output_observed(&self) -> bool {
        self.first_frame || self.first_packet || self.audio_received
    }
}

#[derive(Serialize, Deserialize)]
struct Entry {
    command: Command,
    admission: Admission,
    cancel_ack: bool,
    progress: Progress,
    receipt: Option<Receipt>,
}

impl Entry {
    fn record(&mut self, outcome: Outcome, observed: Option<bool>) {
        self.receipt = Some(Receipt {
            scope: self.command.scope,
            command_id: self.command.command_id.clone(),
            tts_request_id: self.command.tts_request_id.clone(),
            worker_id: self.command.origin.worker_id.clone(),
            generation: self.command.origin.generation,
            first_frame_observed: observed,
            partial_playback: outcome == Outcome::Partial,
            outcome,
            ok: outcome == Outcome::Completed,
        });
    }

    fn terminal(&self) -> bool {
        self.receipt
            .as_ref()
            .is_some_and(|r| r.outcome != Outcome::Unknown)
    }

    fn interrupt(&mut self) {
        if !self.terminal() {
            self.record(Outcome::Unknown, self.progress.first_frame.then_some(true));
        }
    }
}

#[derive(Default, Serialize, Deserialize)]
struct Session {
    music: History,
    // A restored journal keeps playback evidence, never the live reader.
    #[serde(skip)]
    mixer_epoch: u64,
    requests: music::Requests,
    gate: Gate,
    preferred: Option<String>,
    owner: Option<Origin>,
    uncertain: bool,
    retired: Option<u64>,
    // command_id -> exact immutable content and progress
    journal: HashMap<String, Entry>,
    // tts_request_id -> most recent play command, even after completion
    latest: HashMap<String, String>,
    cancelled: HashSet<String>,
    active: Option<String>,
}

/// A validated, still-pending attempt and the slot it occupies.
struct Pending<'a> {
    entry: &'a mut Entry,
    active: &'a mut Option<String>,
    gate: &'a Gate,
}

impl Pending<'_> {
    // Only the absence of any output evidence at the owner permits a retry.
    // Keep the source occupied if a packet may already have escaped.
    fn fail_before_frame(self) {
        if !self.entry.progress.output_observed() {
            self.entry.record(Outcome::FailedBeforeStart, Some(false));
            *self.active = None;
        } else if !self.entry.progress.first_frame {
            self.entry.interrupt();
        }
    }
}

impl Session {
    fn original(&self, cmd: &Command) -> Result<&Entry, Reject> {
        let entry = self.journal.get(&cmd.command_id).ok_or(Reject::Stale)?;
        if entry.command != *cmd {
            return Err(Reject::Conflict);
        }
        Ok(entry)
    }

    fn target(&self, cmd: &Command) -> Result<&Entry, Reject> {
        let Action::Query { target_command_id } = &cmd.action else {
            return self.original(cmd);
        };
        let entry = self.journal.get(target_command_id).ok_or(Reject::Stale)?;
        if entry.command.origin != cmd.origin || entry.command.tts_request_id != cmd.tts_request_id
        {
            return Err(Reject::WrongOwner);
        }
        if matches!(entry.command.action, Action::Query { .. }) {
            return Err(Reject::Invalid);
        }
        Ok(entry)
    }

    fn retryable(&self, cmd: &Command, now_ms: u64) -> bool {
        self.latest.get(&cmd.tts_request_id) == Some(&cmd.command_id)
            && !self.cancelled.contains(&cmd.tts_request_id)
            && !self.uncertain
            && cmd.transport_timeout_ms(now_ms).is_some()
            && self.original(cmd).is_ok_and(|e| {
                self.gate.permits(e.admission)
                    && !e.progress.output_observed()
                    && e.receipt.as_ref().is_some_and(|r| {
                        r.outcome == Outcome::FailedBeforeStart
                            && r.first_frame_observed == Some(false)
                    })
            })
    }

    // Round-trip only this simulator's own snapshot. No state file or
    // external snapshot reader is needed by the production agent.
    fn restore(&mut self) -> serde_json::Result<()> {
        let journal = serde_json::to_vec(self)?;
        let next_epoch = self.mixer_epoch.wrapping_add(1);
        *self = serde_json::from_slice(&journal)?;
        self.mixer_epoch = next_epoch;
        if let Some(id) = self.active.as_ref().and_then(|r| self.latest.get(r)) {
            self.journal
                .get_mut(id)
                .expect("registered play")
                .interrupt();
        }
        Ok(())
    }

    /// Discard a local reservation only while we can still prove that
    /// no frame was consumed. A lost reply needs an executor receipt.
    fn revoke(&mut self, command_id: &str) -> bool {
        let Some(entry) = self.journal.get_mut(command_id) else {
            return false;
        };
        if self.uncertain
            || entry.progress.first_frame
            || entry.receipt.is_some()
            || self.active.as_ref() != Some(&entry.command.tts_request_id)
            || self
                .latest
                .get(&entry.command.tts_request_id)
                .map(String::as_str)
                != Some(command_id)
        {
            return false;
        }
        if entry.progress.output_observed() {
            entry.interrupt();
            return false;
        }
        self.cancelled.insert(entry.command.tts_request_id.clone());
        entry.record(Outcome::Cancelled, Some(false));
        self.active = None;
        true
    }

    fn check_part(&self, cmd: &Command, admission: Admission, now_ms: u64) -> Result<(), Reject> {
        let Action::Play {
            group,
            part,
            engine,
            voice,
            format,
            ..
        } = &cmd.action
        else {
            return Err(Reject::Invalid);
        };
        let previous = self
            .latest
            .get(&cmd.tts_request_id)
            .map(|id| &self.journal[id]);
        let mut retry = false;
        if let Some(prev) = previous {
            let Action::Play {
                group: old_group,
                part: old_part,
                engine: old_engine,
                voice: old_voice,
                format: old_format,
                ..
            } = &prev.command.action
            else {
                return Err(Reject::Conflict);
            };
            if (group, engine, voice, format) != (old_group, old_engine, old_voice, old_format)
                || !self.gate.permits(prev.admission)
            {
                return Err(Reject::Conflict);
            }
            retry = self.retryable(&prev.command, now_ms)
                && prev.command.deadline_ms == cmd.deadline_ms
                && prev.command.action == cmd.action
                && prev.admission == admission;
            let next = old_part.checked_add(1) == Some(*part)
                && prev
                    .receipt
                    .as_ref()
                    .is_some_and(|r| r.outcome == Outcome::Completed);
            if !retry && !next {
                return Err(Reject::Conflict);
            }
        } else if *part != 1 {
            return Err(Reject::Conflict);
        }
        if !retry
            && admission.token.is_some()
            && self.journal.values().any(|e| {
                e.admission.token == admission.token
                    && e.admission.generation == admission.generation
            })
        {
            return Err(Reject::Conflict);
        }
        Ok(())
    }

    fn admit(
        &mut self,
        cmd: &Command,
        wire: Wire,
        reservation: Option<Admission>,
        now_ms: u64,
    ) -> Result<Decision, Reject> {
        if self.journal.contains_key(&cmd.command_id) {
            let prior = self.original(cmd)?;
            if reservation.is_some_and(|a| a != prior.admission) {
                return Err(Reject::Conflict);
            }
            return Ok(Decision::Replay(self.target(cmd)?.receipt.clone()));
        }
        if self.owner.as_ref() != Some(&cmd.origin) {
            return Err(Reject::WrongOwner);
        }
        cmd.validate_route(wire, now_ms).map_err(|err| match err {
            RouteError::Expired => Reject::Expired,
            RouteError::Invalid | RouteError::Unsupported => Reject::Invalid,
        })?;
        let request = &cmd.tts_request_id;
        let admission = reservation.unwrap_or_else(|| self.gate.current.admission(None));
        let mut entry = Entry {
            command: cmd.clone(),
            admission,
            cancel_ack: false,
            progress: Progress::default(),
            receipt: None,
        };
        let decision = match &cmd.action {
            Action::Query { .. } => Decision::Replay(self.target(cmd)?.receipt.clone()),
            Action::Cancel => {
                if let Some(id) = self.latest.get(request) {
                    if self.journal[id].command.origin != cmd.origin {
                        return Err(Reject::WrongOwner);
                    }
                }
                // A request barrier covers all remaining parts, even before c2 returns.
                self.cancelled.insert(request.clone());
                Decision::Accepted
            }
            Action::Play { .. } if self.cancelled.contains(request) => {
                entry.record(Outcome::Cancelled, Some(false));
                Decision::Cancelled
            }
            Action::Play { .. } => {
                if self.uncertain
                    || self
                        .preferred
                        .as_ref()
                        .is_some_and(|w| w != &cmd.origin.worker_id)
                {
                    return Err(Reject::WrongOwner);
                }
                if !self.gate.permits(admission) {
                    return Err(Reject::Stale);
                }
                self.check_part(cmd, admission, now_ms)?;
                if self.active.is_some() {
                    return Err(Reject::Busy);
                }
                self.latest.insert(request.clone(), cmd.command_id.clone());
                self.active = Some(request.clone());
                Decision::Accepted
            }
        };
        self.journal.insert(cmd.command_id.clone(), entry);
        Ok(decision)
    }
}

#[derive(Default)]
pub struct Playback {
    sessions: HashMap<Scope, Session>,
}

impl Playback {
    /// Changing a preference cannot transfer a live source.
    pub fn bind(&mut self, scope: Scope, worker_id: String) -> bool {
        if scope.bot_id == 0 || scope.guild_id == 0 || !valid_id(&worker_id) {
            return false;
        }
        self.sessions.entry(scope).or_default().preferred = Some(worker_id);
        true
    }

    pub fn preferred_worker(&self, scope: Scope) -> Option<&str> {
        self.sessions.get(&scope)?.preferred.as_deref()
    }

    pub fn owner(&self, scope: Scope) -> Option<&Origin> {
        self.sessions.get(&scope)?.owner.as_ref()
    }

    pub fn claim(&mut self, scope: Scope, origin: Origin) -> bool {
        if scope.guild_id == 0 || scope.bot_id == 0 || !valid_id(&origin.worker_id) {
            return false;
        }
        let session = self.sessions.entry(scope).or_default();
        if session.uncertain || session.retired.is_some_and(|g| origin.generation <= g) {
            return false;
        }
        if let Some(owner) = &session.owner {
            return owner == &origin;
        }
        if session
            .preferred
            .as_ref()
            .is_some_and(|w| w != &origin.worker_id)
        {
            return false;
        }
        session.owner = Some(origin);
        true
    }

    pub fn lose_owner(&mut self, scope: Scope) {
        if let Some(session) = self.sessions.get_mut(&scope) {
            session.uncertain = session.owner.is_some();
            if let Some(id) = session.active.as_ref().and_then(|r| session.latest.get(r)) {
                if let Some(play) = session.journal.get_mut(id) {
                    play.interrupt();
                }
            }
        }
    }

    /// Explicit confirmation of the previous emitter's exit.
    pub fn release(&mut self, scope: Scope, origin: &Origin) -> bool {
        let Some(session) = self.sessions.get_mut(&scope) else {
            return false;
        };
        if session.owner.as_ref() != Some(origin) || session.active.is_some() {
            return false;
        }
        session.owner = None;
        session.retired = Some(origin.generation);
        session.uncertain = false;
        true
    }

    pub fn active(&self, scope: Scope) -> Option<&str> {
        self.sessions.get(&scope)?.active.as_deref()
    }

    pub fn music(&self, scope: Scope) -> Option<&History> {
        Some(&self.sessions.get(&scope)?.music)
    }

    /// Check the generation on music callbacks, including a remote count
    /// of zero. The successor inherits the full history and playhead.
    pub fn music_mut(&mut self, scope: Scope, origin: &Origin) -> Result<&mut History, Reject> {
        Ok(&mut self.owned_session(scope, origin)?.music)
    }

    fn owned_session(&mut self, scope: Scope, origin: &Origin) -> Result<&mut Session, Reject> {
        let s = self.sessions.get_mut(&scope).ok_or(Reject::WrongOwner)?;
        if s.uncertain || s.owner.as_ref() != Some(origin) {
            return Err(Reject::WrongOwner);
        }
        Ok(s)
    }

    pub fn receipt(&self, cmd: &Command) -> Option<&Receipt> {
        let session = self.sessions.get(&cmd.scope)?;
        session.original(cmd).ok()?;
        session.target(cmd).ok()?.receipt.as_ref()
    }

    /// A control was accepted but the executor never acquired a reader.
    /// Keep its own negative evidence without replacing a previous part
    /// in latest or making this failed admission the active reservation.
    pub(crate) fn reject_unprepared(&mut self, play: &Command) -> Result<(), Reject> {
        let s = self.owned_session(play.scope, &play.origin)?;
        if !matches!(play.action, Action::Play { .. }) || s.journal.contains_key(&play.command_id) {
            return Err(Reject::Conflict);
        }
        let mut entry = Entry {
            command: play.clone(),
            admission: s.gate.current.admission(None),
            cancel_ack: false,
            progress: Progress::default(),
            receipt: None,
        };
        let outcome = if s.cancelled.contains(&play.tts_request_id) {
            Outcome::Cancelled
        } else {
            Outcome::FailedBeforeStart
        };
        entry.record(outcome, Some(false));
        s.journal.insert(play.command_id.clone(), entry);
        Ok(())
    }

    pub fn progress(&self, cmd: &Command) -> Option<&Progress> {
        if !matches!(cmd.action, Action::Play { .. }) {
            return None;
        }
        Some(&self.sessions.get(&cmd.scope)?.original(cmd).ok()?.progress)
    }

    pub fn starts(&self, play: &Command) -> u32 {
        u32::from(self.progress(play).is_some_and(|p| p.first_frame))
    }

    pub fn can_retry(&self, play: &Command, now_ms: u64) -> bool {
        self.sessions
            .get(&play.scope)
            .is_some_and(|s| s.retryable(play, now_ms))
    }

    /// Observe the queue transition before advancing the mixer clock. Returns
    /// the play revoked before its first frame, at most once.
    pub fn observe_queue(
        &mut self,
        scope: Scope,
        next: QueueState,
    ) -> Result<Option<String>, Reject> {
        if scope.guild_id == 0 || scope.bot_id == 0 {
            return Err(Reject::Invalid);
        }
        let s = self.sessions.entry(scope).or_default();
        s.gate.observe(next)?;
        let Some(id) = s.active.as_ref().and_then(|r| s.latest.get(r)).cloned() else {
            return Ok(None);
        };
        if !next.permits(s.journal[&id].admission) && s.revoke(&id) {
            return Ok(Some(id));
        }
        Ok(None)
    }

    /// Explicit eviction or group preparation failure from 03B.
    pub fn revoke_reservation(
        &mut self,
        play: &Command,
        admission: Admission,
    ) -> Result<bool, Reject> {
        let s = self.sessions.get_mut(&play.scope).ok_or(Reject::Stale)?;
        if admission.token.is_none() || s.original(play)?.admission != admission {
            return Err(Reject::Stale);
        }
        Ok(s.revoke(&play.command_id))
    }

    pub fn submit(&mut self, cmd: &Command, now_ms: u64) -> Result<Decision, Reject> {
        let wire = if matches!(cmd.action, Action::Query { .. }) {
            Wire::V1
        } else {
            Wire::Current
        };
        self.submit_via(cmd, wire, None, now_ms)
    }

    /// The caller selects a supported wire with VoicePath. Reserved speech
    /// must retain the queue's token, original revision and generation.
    pub fn submit_via(
        &mut self,
        cmd: &Command,
        wire: Wire,
        admission: Option<Admission>,
        now_ms: u64,
    ) -> Result<Decision, Reject> {
        cmd.validate().map_err(|_| Reject::Invalid)?;
        if admission
            .is_some_and(|a| a.token.is_none() || !matches!(cmd.action, Action::Play { .. }))
        {
            return Err(Reject::Invalid);
        }
        self.sessions
            .get_mut(&cmd.scope)
            .ok_or(Reject::WrongOwner)?
            .admit(cmd, wire, admission, now_ms)
    }

    fn pending(&mut self, cmd: &Command, now_ms: u64) -> Result<Pending<'_>, Reject> {
        let s = self
            .sessions
            .get_mut(&cmd.scope)
            .ok_or(Reject::WrongOwner)?;
        if s.uncertain || s.owner.as_ref() != Some(&cmd.origin) {
            return Err(Reject::WrongOwner);
        }
        let entry = s.original(cmd)?;
        if s.latest.get(&cmd.tts_request_id) != Some(&cmd.command_id)
            || s.active.as_ref() != Some(&cmd.tts_request_id)
            || s.cancelled.contains(&cmd.tts_request_id)
            || entry.receipt.is_some()
        {
            return Err(Reject::Stale);
        }
        let pending = Pending {
            entry: s.journal.get_mut(&cmd.command_id).ok_or(Reject::Stale)?,
            active: &mut s.active,
            gate: &s.gate,
        };
        if cmd.remaining_ms(now_ms) == 0 {
            pending.fail_before_frame();
            return Err(Reject::Expired);
        }
        Ok(pending)
    }

    /// Compare what actually produced the audio with the engine authorized
    /// for this command. A fallback must be selected before dispatch.
    pub fn synthesized(&mut self, play: &Command, engine: &str, now_ms: u64) -> Result<(), Reject> {
        let Action::Play {
            engine: selected, ..
        } = &play.action
        else {
            return Err(Reject::Invalid);
        };
        let pending = self.pending(play, now_ms)?;
        let p = &mut pending.entry.progress;
        if engine != selected {
            // A mismatch before the frame invalidates this attempt, even if
            // the caller ignores the error or later supplies a matching name.
            // Late telemetry cannot undo a frame already consumed.
            if !p.first_frame {
                p.effective_engine = Some(engine.into());
                pending.fail_before_frame();
            }
            return Err(if engine.trim().is_empty() {
                Reject::Invalid
            } else {
                Reject::Conflict
            });
        }
        p.effective_engine = Some(engine.into());
        Ok(())
    }

    pub fn first_packet(&mut self, play: &Command, now_ms: u64) -> Result<(), Reject> {
        self.pending(play, now_ms)?.entry.progress.first_packet = true;
        Ok(())
    }

    pub fn audio_received(&mut self, play: &Command, now_ms: u64) -> Result<(), Reject> {
        self.pending(play, now_ms)?.entry.progress.audio_received = true;
        Ok(())
    }

    pub fn first_frame(&mut self, play: &Command, now_ms: u64) -> Result<bool, Reject> {
        // A suspended queue forbids a start. It must not hide telemetry from
        // the current attempt while waiting for the corrected snapshot.
        let pending = self.pending(play, now_ms)?;
        let entry = pending.entry;
        if !entry.progress.first_frame && !pending.gate.permits(entry.admission) {
            return Err(Reject::Stale);
        }
        let Action::Play { engine, .. } = &play.action else {
            return Err(Reject::Invalid);
        };
        match entry.progress.effective_engine.as_ref() {
            Some(observed) if observed != engine => return Err(Reject::Conflict),
            None if entry.admission.token.is_some() => return Err(Reject::Stale),
            _ => {}
        }
        Ok(!std::mem::replace(&mut entry.progress.first_frame, true))
    }

    /// Run inside the queue's exclusive first-frame callback. Check the
    /// exact command (one per attempt) and reservation before applying
    /// the authoritative snapshot, so a stale attempt cannot cut a new one.
    pub fn consume_reserved(
        &mut self,
        play: &Command,
        admission: Admission,
        snapshot: QueueState,
        now_ms: u64,
    ) -> Result<bool, Reject> {
        let s = self.sessions.get(&play.scope).ok_or(Reject::Stale)?;
        if admission.token.is_none()
            || s.uncertain
            || s.owner.as_ref() != Some(&play.origin)
            || s.active.as_ref() != Some(&play.tts_request_id)
            || s.latest.get(&play.tts_request_id) != Some(&play.command_id)
            || s.cancelled.contains(&play.tts_request_id)
        {
            return Err(Reject::Stale);
        }
        let entry = s.original(play)?;
        if entry.admission != admission || entry.receipt.is_some() {
            return Err(Reject::Stale);
        }
        self.observe_queue(play.scope, snapshot)?;
        self.first_frame(play, now_ms)
    }

    pub fn lose_response(&mut self, cmd: &Command) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&cmd.scope).ok_or(Reject::Stale)?;
        s.original(cmd)?;
        match cmd.action {
            Action::Play { .. } => s
                .journal
                .get_mut(&cmd.command_id)
                .ok_or(Reject::Stale)?
                .interrupt(),
            Action::Cancel => {
                if let Some(id) = s.latest.get(&cmd.tts_request_id) {
                    s.journal.get_mut(id).ok_or(Reject::Stale)?.interrupt();
                }
            }
            Action::Query { .. } => {}
        }
        Ok(())
    }

    pub fn report(&mut self, play: &Command, receipt: Receipt) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&play.scope).ok_or(Reject::Stale)?;
        if s.owner.as_ref() != Some(&play.origin)
            || !receipt.matches(play)
            || !matches!(play.action, Action::Play { .. })
            || s.latest.get(&play.tts_request_id) != Some(&play.command_id)
        {
            return Err(Reject::Stale);
        }
        let entry = s.original(play)?;
        if entry.receipt.as_ref() == Some(&receipt) {
            return Ok(());
        }
        if entry.terminal() {
            return Err(Reject::Stale);
        }
        receipt.validate().map_err(|_| Reject::Invalid)?;
        if (entry.progress.first_frame && receipt.first_frame_observed != Some(true))
            || (entry.progress.output_observed() && receipt.first_frame_observed == Some(false))
        {
            return Err(Reject::Conflict);
        }
        let entry = s.journal.get_mut(&play.command_id).ok_or(Reject::Stale)?;
        entry.progress.first_frame |= receipt.first_frame_observed == Some(true);
        if receipt.outcome != Outcome::Unknown {
            s.active = None;
        }
        if receipt.outcome == Outcome::Cancelled {
            s.cancelled.insert(play.tts_request_id.clone());
        }
        entry.receipt = Some(receipt);
        Ok(())
    }

    pub fn cancel_acknowledged(&self, cancel: &Command) -> bool {
        self.sessions
            .get(&cancel.scope)
            .and_then(|s| s.original(cancel).ok())
            .is_some_and(|e| e.cancel_ack)
    }

    /// A generic legacy reply also succeeds when the task is already absent.
    /// This acknowledges c2 only. Reconcile c1 with the original executor.
    pub fn acknowledge_cancel(&mut self, cancel: &Command) -> Result<(), Reject> {
        self.cancel_reply(cancel, false)
    }

    /// Requires positive evidence from the original executor of an actual
    /// interruption or a barrier before delivery. Never infer it from an ACK.
    pub fn confirm_cancel(&mut self, cancel: &Command) -> Result<(), Reject> {
        self.cancel_reply(cancel, true)
    }

    fn cancel_reply(&mut self, cancel: &Command, stopped: bool) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&cancel.scope).ok_or(Reject::Stale)?;
        if s.owner.as_ref() != Some(&cancel.origin) || !matches!(cancel.action, Action::Cancel) {
            return Err(Reject::Stale);
        }
        s.original(cancel)?;
        s.journal
            .get_mut(&cancel.command_id)
            .ok_or(Reject::Stale)?
            .cancel_ack = true;
        if let Some(id) = s.latest.get(&cancel.tts_request_id) {
            let play = s.journal.get_mut(id).ok_or(Reject::Stale)?;
            if play.terminal() {
                return Ok(());
            }
            if stopped {
                let frame = match &play.receipt {
                    Some(r) => r.first_frame_observed,
                    None if !play.progress.first_frame && play.progress.output_observed() => None,
                    None => Some(play.progress.first_frame),
                };
                play.record(Outcome::Cancelled, frame);
                s.active = None;
            } else {
                play.interrupt();
            }
        }
        Ok(())
    }

    /// Keep the journal, ownership fences and source identity. Any active
    /// request now requires reconciliation even before a first frame.
    pub fn restart(&mut self) -> serde_json::Result<()> {
        for s in self.sessions.values_mut() {
            s.restore()?;
        }
        Ok(())
    }

    pub fn restart_worker(&mut self, worker: &str) -> serde_json::Result<()> {
        for s in self.sessions.values_mut() {
            if s.owner.as_ref().is_some_and(|o| o.worker_id == worker) {
                s.restore()?;
            }
        }
        Ok(())
    }
}
