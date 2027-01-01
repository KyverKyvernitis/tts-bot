//! Persistent local worker. Control connections are disposable. Only the
//! worker owns the playhead, receipt journal and single synchronous output.
pub mod control;

use crate::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    mixer::Mixer,
    playback::{Decision, Playback, Reject},
    protocol::{valid_id, Action, Command, Origin, Outcome, Receipt, Scope},
    worker_mixer::{LocalMixer, MusicFrame, Rendered, SpeechFrame},
};
use control::{Operation, Request};
use serde_json::{json, Value};
use std::collections::{hash_map::Entry, HashMap};

/// One worker per (bot, guild). There is no global reader or audio lock.
#[derive(Default)]
pub struct Workers {
    sessions: HashMap<Scope, Worker>,
}

impl Workers {
    /// Reopening a live session is idempotent, including its gain and cursor.
    /// A successor must wait for a clean disconnect of the old owner.
    pub fn open(
        &mut self,
        scope: Scope,
        origin: Origin,
        mixer: Mixer,
        capacity: usize,
    ) -> Result<&mut Worker, Reject> {
        match self.sessions.entry(scope) {
            Entry::Vacant(slot) => Ok(slot.insert(Worker::open(scope, origin, mixer, capacity)?)),
            Entry::Occupied(slot) => {
                let worker = slot.into_mut();
                if worker.closed {
                    if capacity == 0 || origin.generation <= worker.origin.generation {
                        return Err(Reject::Stale);
                    }
                    worker.output.renew(&origin, mixer)?;
                    worker.origin = origin;
                    worker.closed = false;
                    worker.available = true;
                    worker.channel = None;
                    worker.capacity = capacity;
                } else if worker.origin != origin {
                    return Err(Reject::WrongOwner);
                }
                Ok(worker)
            }
        }
    }

    pub fn get_mut(&mut self, scope: Scope) -> Option<&mut Worker> {
        self.sessions.get_mut(&scope)
    }
}

// Control history, never PCM. Retain command identity even after skip or
// cancellation. Query and status reads do not add entries.
struct Applied {
    request: Request,
    reply: Value,
    frames: u64,
    admission: Option<Admission>,
}

pub struct Worker {
    output: LocalMixer,
    scope: Scope,
    origin: Origin,
    channel: Option<u64>,
    capacity: usize,
    available: bool,
    closed: bool,
    controls: HashMap<String, Applied>,
    pending: Option<String>,
}

impl Worker {
    pub fn open(
        scope: Scope,
        origin: Origin,
        mixer: Mixer,
        capacity: usize,
    ) -> Result<Self, Reject> {
        let mut state = Playback::default();
        if capacity == 0 || origin.generation == 0 || !state.claim(scope, origin.clone()) {
            return Err(Reject::Invalid);
        }
        Ok(Self {
            output: LocalMixer::new(state, scope, &origin, mixer)?,
            scope,
            origin,
            channel: None,
            capacity,
            available: true,
            closed: false,
            controls: HashMap::new(),
            pending: None,
        })
    }

    pub fn playback(&self) -> &Playback {
        self.output.state()
    }
    pub fn mixer(&mut self) -> &mut Mixer {
        self.output.mixer()
    }

    /// A failed control connection does not destroy the source or the mixer.
    pub fn set_available(&mut self, available: bool) {
        self.available = available;
    }

    pub fn serve(&mut self, bytes: &[u8], now_ms: u64) -> Result<Vec<u8>, control::Error> {
        if !self.available {
            return Err(control::Error::Offline);
        }
        control::serve(bytes, now_ms, |req| self.dispatch(req, now_ms))
    }

    /// `ok` acknowledges handling the control. Only the correlated receipt
    /// establishes an outcome. Replays and queries never open a reader.
    pub fn dispatch(&mut self, request: Request, now_ms: u64) -> Value {
        match self.apply(request, now_ms) {
            Ok(value) => value,
            Err(reason) => json!({"ok":false,"fresh":false,"status":match reason {
                Reject::WrongOwner => "wrong_owner", Reject::Busy => "busy",
                Reject::Conflict => "conflict", Reject::Stale => "stale",
                Reject::Invalid => "invalid", Reject::Expired => "expired",
            }}),
        }
    }

    fn apply(&mut self, req: Request, now_ms: u64) -> Result<Value, Reject> {
        if !self.available {
            return Ok(json!({"ok":false, "status":"offline", "fresh":false}));
        }
        if req.scope != self.scope || req.origin != self.origin {
            return Err(Reject::WrongOwner);
        }
        if !valid_id(&req.command_id) {
            return Err(Reject::Invalid);
        }
        if req.deadline_ms <= now_ms {
            return Err(Reject::Expired);
        }
        if let Operation::Tts(c) | Operation::Cancel(c) | Operation::Query(c) = &req.action {
            if c.command_id != req.command_id
                || c.scope != req.scope
                || c.origin != req.origin
                || c.deadline_ms != req.deadline_ms
                || c.validate().is_err()
            {
                return Err(Reject::Invalid);
            }
        }

        self.retire_pending(|play| play.deadline_ms <= now_ms)?;
        if let Some(old) = self.controls.get(&req.command_id) {
            if old.request != req {
                return Err(Reject::Conflict);
            }
            if let Operation::Tts(play) = &req.action {
                return self.lookup(play, &req.command_id);
            }
            let mut cached = old.reply.clone();
            cached["fresh"] = false.into();
            return Ok(cached);
        }
        if let Operation::Query(query) = &req.action {
            let Action::Query { target_command_id } = &query.action else {
                return Err(Reject::Invalid);
            };
            return self.lookup(query, target_command_id);
        }
        if self.closed {
            return Err(Reject::Stale);
        }
        if matches!(req.action, Operation::Status) {
            return Ok(self.status());
        }

        let scope = self.scope;
        match &req.action {
            Operation::Enqueue {
                track,
                voice_channel_id,
            } => {
                if *voice_channel_id == 0 || self.channel.is_some_and(|id| id != *voice_channel_id)
                {
                    return Err(Reject::Conflict);
                }
                let state = self.output.playback();
                if state.music(scope).unwrap().queue().len() >= self.capacity {
                    return Err(Reject::Busy);
                }
                state.request_track(scope, track.clone())?;
                state.deliver_music(scope, &self.origin)?;
                self.channel = Some(*voice_channel_id);
            }
            Operation::Pause | Operation::Resume => {
                let h = self.output.playback().music_mut(scope, &self.origin)?;
                if !h.update_playback(
                    h.playback_token(),
                    h.position_ms(),
                    matches!(req.action, Operation::Pause),
                ) {
                    return Err(Reject::Stale);
                }
            }
            Operation::Skip | Operation::Previous => {
                let h = self.output.playback().music_mut(scope, &self.origin)?;
                let changed = if matches!(req.action, Operation::Previous) {
                    if h.current().is_some() && h.queue().len() >= self.capacity {
                        return Err(Reject::Busy);
                    }
                    h.previous()
                } else {
                    h.skip()
                };
                if !changed {
                    return Err(Reject::Stale);
                }
            }
            Operation::Volume(percent) if *percent <= 150 => {
                self.mixer().set_music_volume(f64::from(*percent) / 100.0);
            }
            Operation::Stop => self.output.playback().stop_music(scope),
            Operation::Disconnect => {
                if self.pending.is_some() || !self.output.playback().release(scope, &self.origin) {
                    return Err(Reject::Busy);
                }
                self.output.playback().stop_music(scope);
                self.closed = true;
            }
            Operation::Tts(play) if matches!(play.action, Action::Play { .. }) => {
                // This is intent only. 04B retains the queue and authorizes
                // actual delivery in the consume callback.
                if self.pending.is_some() || self.playback().active(scope).is_some() {
                    return Err(Reject::Busy);
                }
                if play.transport_timeout_ms(now_ms).is_none() {
                    return Err(Reject::Expired);
                }
                self.pending = Some(play.command_id.clone());
            }
            Operation::Cancel(cmd) if cmd.action == Action::Cancel => {
                self.output.playback().submit(cmd, now_ms)?;
            }
            _ => return Err(Reject::Invalid),
        }

        let mut reply = self.status();
        reply["fresh"] = true.into();
        if matches!(req.action, Operation::Tts(_)) {
            reply["status"] = "pending".into();
            reply["frames"] = 0.into();
        }
        self.controls.insert(
            req.command_id.clone(),
            Applied {
                request: req,
                reply: reply.clone(),
                frames: 0,
                admission: None,
            },
        );
        Ok(reply)
    }

    fn status(&self) -> Value {
        let h = self.playback().music(self.scope).expect("claimed session");
        json!({"ok":true, "fresh":false,
            "status":if self.closed {"disconnected"} else if h.paused() {"paused"} else if h.current().is_some() {"playing"} else {"idle"},
            "token":h.playback_token(), "queue_size":h.queue().len(),
            "history_size":h.history_size(), "position_ms":h.position_ms(),
            "paused":h.paused(), "voice_channel_id":self.channel,
            "queue_item_id":h.current().map(|t| &t.queue_item_id),
            "controls":self.controls.len(),
        })
    }

    fn lookup(&self, cmd: &Command, target: &str) -> Result<Value, Reject> {
        let old = self.controls.get(target).ok_or(Reject::Stale)?;
        let Operation::Tts(play) = &old.request.action else {
            return Err(Reject::Invalid);
        };
        if cmd.origin != play.origin || cmd.tts_request_id != play.tts_request_id {
            return Err(Reject::Conflict);
        }
        let receipt = self.playback().receipt(play);
        let status = match receipt.map(|r| &r.outcome) {
            Some(Outcome::Unknown) => "unknown",
            Some(_) => "ended",
            None if old.frames > 0 => "playing",
            None => "pending",
        };
        Ok(json!({"ok":true, "status":status, "fresh":false,
            "frames":old.frames, "receipt":receipt}))
    }

    fn retire_pending(&mut self, should_stop: impl FnOnce(&Command) -> bool) -> Result<(), Reject> {
        if let Some(id) = &self.pending {
            if let Operation::Tts(play) = &self.controls[id].request.action {
                if should_stop(play) {
                    self.output.playback().reject_unprepared(play)?;
                    self.pending = None;
                }
            }
        }
        Ok(())
    }

    /// Mirror the actual reservation once. An identical reentry is read-only.
    pub fn prepare(
        &mut self,
        play: &Command,
        admission: Admission,
        snapshot: QueueState,
        engine: &str,
        now_ms: u64,
    ) -> Result<bool, Reject> {
        if self.closed || play.scope != self.scope || play.origin != self.origin {
            return Err(Reject::WrongOwner);
        }
        let applied = self
            .controls
            .get_mut(&play.command_id)
            .ok_or(Reject::Stale)?;
        if !matches!(&applied.request.action, Operation::Tts(c) if c == play)
            || admission.token.is_none()
        {
            return Err(Reject::Conflict);
        }
        if let Some(prior) = applied.admission {
            return if prior == admission {
                Ok(false)
            } else {
                Err(Reject::Conflict)
            };
        }
        if self.pending.as_ref() != Some(&play.command_id) {
            return Err(Reject::Stale);
        }
        let state = self.output.playback();
        self.pending = None;
        let admitted = state
            .observe_queue(self.scope, snapshot)
            .and_then(|_| state.submit_via(play, Wire::Current, Some(admission), now_ms));
        let decision = match admitted {
            Ok(decision) => decision,
            Err(reason) => {
                state.reject_unprepared(play)?;
                return Err(reason);
            }
        };
        applied.admission = Some(admission);
        if decision != Decision::Accepted {
            return Ok(false);
        }
        state.synthesized(play, engine, now_ms)?;
        Ok(true)
    }

    pub fn observe_queue(&mut self, snapshot: QueueState) -> Result<Option<String>, Reject> {
        self.output.playback().observe_queue(self.scope, snapshot)
    }

    pub fn lose_response(&mut self, cmd: &Command) -> Result<(), Reject> {
        self.output.playback().lose_response(cmd)
    }

    pub fn acknowledge_cancel(&mut self, cmd: &Command) -> Result<(), Reject> {
        self.output.playback().acknowledge_cancel(cmd)
    }

    pub fn confirm_cancel(&mut self, cmd: &Command) -> Result<(), Reject> {
        self.output.playback().confirm_cancel(cmd)?;
        self.retire_pending(|play| play.tts_request_id == cmd.tts_request_id)
    }

    /// Partial results and remote evidence still need the original command.
    pub fn report(&mut self, play: &Command, proof: Receipt) -> Result<(), Reject> {
        self.output.playback().report(play, proof)
    }

    /// The authoritative speech callback and the music clock meet here.
    /// Count only complete, accepted frames. There is no PCM backlog.
    pub fn render<'a>(
        &'a mut self,
        music: Option<MusicFrame<'a>>,
        speech: Option<SpeechFrame<'_>>,
        now_ms: u64,
    ) -> Result<Rendered<'a>, Reject> {
        if self.closed {
            return Err(Reject::WrongOwner);
        }
        let out = self.output.render(music, speech, now_ms)?;
        if let Some(s) = speech {
            if out.speech == Ok(true) {
                self.controls
                    .get_mut(&s.play.command_id)
                    .expect("prepared command")
                    .frames = s.index + 1;
            }
        }
        Ok(out)
    }
}
