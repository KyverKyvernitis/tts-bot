//! Only VoiceSession can start a reservation and prove its terminal.
//! The worker learns of a frame *inside* the authorized consume callback.
use super::{check, ensure};
use osaka_music::{
    admission::QueueState,
    mixer::{PcmFrame, FRAME_BYTES},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
    worker::Worker,
    worker_mixer::{Audio, MusicFrame, SpeechFrame},
};
use osaka_voice::{
    pcm::{PcmEvent, PcmSource},
    session::VoiceSession,
    Play, Playback, Session, Terminal,
};
use serde_json::json;
use std::{
    io,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc,
    },
    time::Duration,
};
use tts_policy::pending::Entry;

const LENGTH: usize = 1_800;
const ENABLED: QueueState = QueueState {
    enabled: true,
    revision: 7,
    last_disabled: 0,
    generation: 0,
};

// Match the deterministic speech in osaka-voice/tests/pcm/native.rs. No
// command can select a URL, a device, a file path or a child executable.
#[derive(Default)]
struct Signal {
    next: AtomicUsize,
    done: AtomicBool,
}

impl PcmSource for Signal {
    fn read_frame(&self) -> Result<Vec<u8>, String> {
        let i = self.next.fetch_add(1, Ordering::Relaxed);
        if i >= LENGTH || self.reaped() {
            self.cancel();
            return Ok(Vec::new());
        }
        let mut bytes = vec![0; FRAME_BYTES];
        for (j, pair) in bytes.as_chunks_mut::<4>().0.iter_mut().enumerate() {
            let left = (1 + i + j) as i16;
            let right = -((18 + 3 * i + 7 * j) as i16);
            pair[..2].copy_from_slice(&left.to_le_bytes());
            pair[2..].copy_from_slice(&right.to_le_bytes());
        }
        Ok(bytes)
    }
    fn cancel(&self) {
        self.done.store(true, Ordering::Release);
    }
    fn reaped(&self) -> bool {
        self.done.load(Ordering::Acquire)
    }
}

struct Active {
    command: Command,
    source: Playback,
    queue: QueueState,
    frames: usize,
    stop: Option<Stop>,
}

struct Stop {
    id: String,
    control: Option<Command>,
}

pub(super) struct Voice {
    owner: VoiceSession,
    active: Option<Active>,
    next_token: u64,
}

impl Voice {
    pub fn new(scope: Scope, origin: &Origin) -> io::Result<Self> {
        let identity = Session {
            bot_id: scope.bot_id,
            worker_id: origin.worker_id.clone(),
            generation: origin.generation,
        };
        let guild = check(scope.guild_id.to_string().parse())?;
        let mut owner = check(VoiceSession::new(guild, identity.clone(), 4))?;
        let on = json!({
            "type":"guild", "guild_id":guild, "dashboard_revision":ENABLED.revision,
            "dashboard_section_revisions":{"tts":ENABLED.revision},
            "dashboard_changed_sections":["tts"], "tts_enabled":true,
            "tts_last_disabled_revision":0
        });
        check(owner.observe_records(&identity, [on]))?;
        Ok(Self {
            owner,
            active: None,
            next_token: 2,
        })
    }

    pub fn prepare(&mut self, worker: &mut Worker, play: Command, now: u64) -> io::Result<()> {
        let Action::Play { group, engine, .. } = &play.action else {
            return Err(io::Error::other("expected speech"));
        };
        ensure(self.active.is_none())?;
        let token = self.next_token;
        self.next_token += 1;
        let queue = QueueState {
            generation: self.owner.queue().map_or(0, |q| q.generation()),
            ..ENABLED
        };
        // A previous, targeted cancellation can already have barred this
        // play. Do not allocate a reader on replay or rejection.
        if !check(worker.prepare(&play, queue.admission(Some(token)), queue, engine, now))? {
            return Ok(());
        }
        let source = Playback {
            guild_id: check(play.scope.guild_id.to_string().parse())?,
            session: self.owner.origin().clone(),
            play: Play {
                token,
                command_id: play.command_id.clone(),
                tts_request_id: play.tts_request_id.clone(),
            },
        };
        let entry = Entry {
            token,
            group: group.clone(),
            signature: play.command_id.clone(),
        };
        ensure(check(self.owner.admit(&source.session, vec![entry]))?.accepted)?;
        let (_, fresh) = check(
            self.owner
                .prepare(source.clone(), Some(LENGTH), || Arc::new(Signal::default())),
        )?;
        ensure(fresh)?;
        self.active = Some(Active {
            command: play,
            source,
            queue,
            frames: 0,
            stop: None,
        });
        Ok(())
    }

    pub fn stop(&mut self, worker: &mut Worker, control: Option<Command>) -> io::Result<()> {
        let Some(a) = &mut self.active else {
            return Ok(());
        };
        if a.stop.is_some()
            || control
                .as_ref()
                .is_some_and(|c| c.tts_request_id != a.command.tts_request_id)
        {
            return Ok(());
        }
        let id = control.as_ref().map_or_else(
            || format!("local-expiry-{}", a.source.play.token),
            |c| c.command_id.clone(),
        );
        let (barrier, _) = check(self.owner.clear(&a.source.session, &id))?;
        if a.frames != 0 {
            ensure(barrier.target.as_ref() == Some(&a.source))?;
            check(self.owner.ack_cancel(&id, &a.source))?;
        } else {
            ensure(barrier.target.is_none() && barrier.confirmed)?;
        }
        if let Some(c) = &control {
            check(worker.acknowledge_cancel(c))?;
        }
        a.stop = Some(Stop { id, control });
        Ok(())
    }

    fn complete(&mut self, worker: &mut Worker, terminal: Terminal) -> io::Result<()> {
        let a = self.active.take().expect("terminal for active speech");
        let proof = self
            .owner
            .receipt(&a.source)
            .ok_or_else(|| io::Error::other("missing voice receipt"))?;
        ensure(proof.frames == a.frames && proof.terminal == Some(terminal))?;
        if let Some(stop) = &a.stop {
            ensure(terminal == Terminal::Cancelled)?;
            if a.frames != 0 {
                let (cut, _) = check(self.owner.confirm_cancel(&stop.id, &a.source))?;
                ensure(
                    cut.confirmed
                        && cut.target.as_ref() == Some(&a.source)
                        && cut.outcome == Some(terminal),
                )?;
            }
        }
        // A generic ACK cannot know whether the first sample was delivered.
        // The terminal from the owning reader does, even at frame zero.
        let cancel = a.stop.and_then(|stop| stop.control);
        let outcome = match terminal {
            Terminal::Cancelled if cancel.is_some() => Outcome::Cancelled,
            Terminal::Completed if a.frames == LENGTH => Outcome::Completed,
            Terminal::Completed => return Err(io::Error::other("premature EOF")),
            _ if a.frames == 0 => Outcome::FailedBeforeStart,
            _ => Outcome::Partial,
        };
        let play = &a.command;
        check(worker.report(
            play,
            Receipt {
                scope: play.scope,
                worker_id: play.origin.worker_id.clone(),
                generation: play.origin.generation,
                command_id: play.command_id.clone(),
                tts_request_id: play.tts_request_id.clone(),
                outcome,
                ok: outcome == Outcome::Completed,
                first_frame_observed: Some(a.frames > 0),
                partial_playback: outcome == Outcome::Partial,
            },
        ))?;
        if let Some(command) = cancel {
            check(worker.confirm_cancel(&command))?;
        }
        if terminal == Terminal::Completed {
            worker.mixer().defer_speech_eof();
        }
        Ok(())
    }

    /// A delayed clock can schedule two adjacent callbacks before the
    /// synthetic reader has been scheduled again. Stage at most one frame
    /// under the caller's shared time budget, without consuming it.
    pub fn stage(&mut self, budget: Duration) -> io::Result<()> {
        if let Some(a) = &self.active {
            if !budget.is_zero() && a.stop.is_none() {
                check(self.owner.wait_ready(&a.source, budget))?;
            }
        }
        Ok(())
    }

    /// Poll a stop/EOF even without another music tick. Only the deterministic
    /// reference waits here. A live render never waits for I/O.
    pub fn poll_end(&mut self, worker: &mut Worker, manual: bool) -> io::Result<()> {
        let Some(a) = &self.active else { return Ok(()) };
        if a.stop.is_none() && a.frames != LENGTH {
            return Ok(());
        }
        if manual {
            ensure(check(
                self.owner.wait_ready(&a.source, Duration::from_secs(2)),
            )?)?;
        }
        match check(self.owner.consume(&a.source, |_| {}))? {
            PcmEvent::Pending => Ok(()),
            PcmEvent::Ended(terminal) => self.complete(worker, terminal),
            PcmEvent::Frame(_) => Err(io::Error::other("unexpected speech past barrier")),
        }
    }

    pub fn render(
        &mut self,
        worker: &mut Worker,
        music: Option<MusicFrame<'_>>,
        now: u64,
        manual: bool,
    ) -> io::Result<(Option<PcmFrame>, bool)> {
        if self
            .active
            .as_ref()
            .is_some_and(|a| a.frames < LENGTH && now >= a.command.deadline_ms)
        {
            self.stop(worker, None)?;
        }
        if let Some(a) = &mut self.active {
            if manual {
                ensure(check(
                    self.owner.wait_ready(&a.source, Duration::from_secs(2)),
                )?)?;
            }
            let mut output = None;
            let event = check(self.owner.consume(&a.source, |pcm| {
                let frame = SpeechFrame {
                    play: &a.command,
                    admission: a.queue.admission(Some(a.source.play.token)),
                    snapshot: a.queue,
                    index: a.frames as u64,
                    pcm,
                    volume: 1.0,
                };
                if let Ok(mixed) = worker.render(music, Some(frame), now) {
                    if let (Ok(true), Audio::Pcm(bytes)) = (mixed.speech, mixed.audio) {
                        output = Some(*bytes);
                    }
                }
            }))?;
            match event {
                PcmEvent::Frame(i) => {
                    ensure(i == a.frames && output.is_some() && a.stop.is_none())?;
                    a.frames += 1;
                    self.poll_end(worker, manual)?;
                    return Ok((output, true));
                }
                PcmEvent::Ended(terminal) => self.complete(worker, terminal)?,
                PcmEvent::Pending => (),
            }
        }
        let mixed = check(worker.render(music, None, now))?;
        let pcm = match mixed.audio {
            Audio::Idle => None,
            Audio::Pcm(bytes) => Some(*bytes),
            Audio::Opus(_) => return Err(io::Error::other("unexpected Opus in PCM lab")),
        };
        Ok((pcm, false))
    }
}
