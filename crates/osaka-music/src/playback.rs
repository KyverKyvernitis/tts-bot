//! Replay model. A retained journal stands in for a verified restoration.
//! No filesystem, transport, timers or audio output.

use crate::history::History;
use crate::protocol::{Action, Command, Origin, Outcome, Receipt, Scope};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, HashSet};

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

#[derive(Serialize, Deserialize)]
struct Entry {
    command: Command,
    progress: Progress,
    receipt: Option<Receipt>,
}

impl Entry {
    fn record(&mut self, outcome: Outcome, observed: Option<bool>) {
        self.receipt = Some(Receipt {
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
            && cmd.remaining_ms(now_ms) > 0
            && self.original(cmd).is_ok_and(|e| {
                !e.progress.first_frame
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
        *self = serde_json::from_slice(&journal)?;
        if let Some(id) = self.active.as_ref().and_then(|r| self.latest.get(r)) {
            self.journal
                .get_mut(id)
                .expect("registered play")
                .interrupt();
        }
        Ok(())
    }

    fn admit(&mut self, cmd: &Command, now_ms: u64) -> Result<Decision, Reject> {
        if self.journal.contains_key(&cmd.command_id) {
            self.original(cmd)?;
            return Ok(Decision::Replay(self.target(cmd)?.receipt.clone()));
        }
        if self.owner.as_ref() != Some(&cmd.origin) {
            return Err(Reject::WrongOwner);
        }
        if cmd.remaining_ms(now_ms) == 0 {
            return Err(Reject::Expired);
        }
        let request = &cmd.tts_request_id;
        let mut entry = Entry {
            command: cmd.clone(),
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
                // Install the barrier before acknowledgement. No fixed 60 s TTL.
                self.cancelled.insert(request.clone());
                Decision::Accepted
            }
            Action::Play { .. } if self.cancelled.contains(request) => {
                entry.record(Outcome::Cancelled, Some(false));
                Decision::Cancelled
            }
            Action::Play { .. } => {
                if self.uncertain {
                    return Err(Reject::WrongOwner);
                }
                if let Some(id) = self.latest.get(request) {
                    let previous = &self.journal[id].command;
                    if !self.retryable(previous, now_ms)
                        || previous.deadline_ms != cmd.deadline_ms
                        || previous.action != cmd.action
                    {
                        return Err(Reject::Conflict);
                    }
                }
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
    preferences: HashMap<Scope, String>,
}

impl Playback {
    /// Changing a preference cannot transfer a live source.
    pub fn bind(&mut self, scope: Scope, worker_id: String) {
        self.preferences.insert(scope, worker_id);
    }

    pub fn preferred_worker(&self, scope: Scope) -> Option<&str> {
        self.preferences.get(&scope).map(String::as_str)
    }

    pub fn owner(&self, scope: Scope) -> Option<&Origin> {
        self.sessions.get(&scope)?.owner.as_ref()
    }

    pub fn claim(&mut self, scope: Scope, origin: Origin) -> bool {
        if scope.guild_id == 0 || scope.bot_id == 0 || origin.worker_id.trim().is_empty() {
            return false;
        }
        let session = self.sessions.entry(scope).or_default();
        if session.uncertain || session.retired.is_some_and(|g| origin.generation <= g) {
            return false;
        }
        if let Some(owner) = &session.owner {
            return owner == &origin;
        }
        session.owner = Some(origin);
        true
    }

    pub fn lose_owner(&mut self, scope: Scope) {
        if let Some(session) = self.sessions.get_mut(&scope) {
            session.uncertain = session.owner.is_some();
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
        let s = self.sessions.get_mut(&scope).ok_or(Reject::WrongOwner)?;
        if s.uncertain || s.owner.as_ref() != Some(origin) {
            return Err(Reject::WrongOwner);
        }
        Ok(&mut s.music)
    }

    pub fn receipt(&self, cmd: &Command) -> Option<&Receipt> {
        let session = self.sessions.get(&cmd.scope)?;
        session.original(cmd).ok()?;
        session.target(cmd).ok()?.receipt.as_ref()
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

    pub fn submit(&mut self, cmd: &Command, now_ms: u64) -> Result<Decision, Reject> {
        cmd.validate().map_err(|_| Reject::Invalid)?;
        self.sessions
            .get_mut(&cmd.scope)
            .ok_or(Reject::WrongOwner)?
            .admit(cmd, now_ms)
    }

    fn pending(&mut self, cmd: &Command, now_ms: u64) -> Result<&mut Progress, Reject> {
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
        if cmd.remaining_ms(now_ms) == 0 {
            return Err(Reject::Expired);
        }
        Ok(&mut s
            .journal
            .get_mut(&cmd.command_id)
            .ok_or(Reject::Stale)?
            .progress)
    }

    pub fn synthesized(&mut self, play: &Command, engine: &str, now_ms: u64) -> Result<(), Reject> {
        if engine.trim().is_empty() {
            return Err(Reject::Invalid);
        }
        let p = self.pending(play, now_ms)?;
        if p.effective_engine.as_deref().is_some_and(|e| e != engine) {
            return Err(Reject::Conflict);
        }
        p.effective_engine = Some(engine.into());
        Ok(())
    }

    pub fn first_packet(&mut self, play: &Command, now_ms: u64) -> Result<(), Reject> {
        self.pending(play, now_ms)?.first_packet = true;
        Ok(())
    }

    pub fn audio_received(&mut self, play: &Command, now_ms: u64) -> Result<(), Reject> {
        self.pending(play, now_ms)?.audio_received = true;
        Ok(())
    }

    pub fn first_frame(&mut self, play: &Command, now_ms: u64) -> Result<bool, Reject> {
        let progress = self.pending(play, now_ms)?;
        Ok(!std::mem::replace(&mut progress.first_frame, true))
    }

    pub fn lose_response(&mut self, cmd: &Command) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&cmd.scope).ok_or(Reject::Stale)?;
        s.original(cmd)?;
        if !matches!(cmd.action, Action::Query { .. }) {
            s.journal
                .get_mut(&cmd.command_id)
                .ok_or(Reject::Stale)?
                .interrupt();
        }
        Ok(())
    }

    pub fn report(&mut self, play: &Command, receipt: Receipt) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&play.scope).ok_or(Reject::Stale)?;
        if s.owner.as_ref() != Some(&play.origin)
            || receipt.worker_id != play.origin.worker_id
            || receipt.generation != play.origin.generation
            || receipt.command_id != play.command_id
            || receipt.tts_request_id != play.tts_request_id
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
        if entry.progress.first_frame && receipt.first_frame_observed != Some(true) {
            return Err(Reject::Conflict);
        }
        let entry = s.journal.get_mut(&play.command_id).ok_or(Reject::Stale)?;
        entry.progress.first_frame |= receipt.first_frame_observed == Some(true);
        if receipt.outcome != Outcome::Unknown {
            s.active = None;
        }
        entry.receipt = Some(receipt);
        Ok(())
    }

    /// A late cancellation acknowledgement cannot overwrite natural
    /// completion or interrupt an unrelated source.
    pub fn confirm_cancel(&mut self, cancel: &Command) -> Result<(), Reject> {
        let s = self.sessions.get_mut(&cancel.scope).ok_or(Reject::Stale)?;
        if s.owner.as_ref() != Some(&cancel.origin) || !matches!(cancel.action, Action::Cancel) {
            return Err(Reject::Stale);
        }
        if s.original(cancel)?.terminal() {
            return Ok(());
        }
        let mut frame = Some(false);
        if let Some(id) = s.latest.get(&cancel.tts_request_id) {
            let play = s.journal.get_mut(id).ok_or(Reject::Stale)?;
            frame = match &play.receipt {
                Some(r) => r.first_frame_observed,
                None => Some(play.progress.first_frame),
            };
            if !play.terminal() {
                play.record(Outcome::Cancelled, frame);
                s.active = None;
            }
        }
        s.journal
            .get_mut(&cancel.command_id)
            .ok_or(Reject::Stale)?
            .record(Outcome::Cancelled, frame);
        Ok(())
    }

    /// Keep the journal, ownership fences and source identity. Any active
    /// request now requires reconciliation even before a first frame.
    pub fn restart(&mut self) -> serde_json::Result<()> {
        self.preferences.clear();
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
