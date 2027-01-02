//! Local sessions selected by the supervisor, not by the first packet.
//! stdin/stdout are control only. Audio stays on the worker side.
mod config;
mod fence;
#[cfg(test)]
mod tests;
mod voice;

use config::Config;
use fence::Fence;
use osaka_music::{
    mixer::{Mixer, PcmFrame, FRAME_BYTES, FRAME_MS},
    protocol::{Action, Origin, Scope},
    worker::{
        control::{self, Error, Operation, Request},
        Worker,
    },
    worker_mixer::MusicFrame,
};
use serde_json::{json, Value};
use std::{
    collections::HashMap,
    fmt::Debug,
    fs::{self, File},
    io::{self, Write},
    path::Path,
    time::{Duration, Instant},
};
use voice::Voice;

fn check<T, E: Debug>(result: Result<T, E>) -> io::Result<T> {
    result.map_err(|e| io::Error::other(format!("session error: {e:?}")))
}

fn ensure(ok: bool) -> io::Result<()> {
    if ok {
        Ok(())
    } else {
        Err(io::Error::other("inconsistent voice proof"))
    }
}

struct Capture {
    pcm: File,
    events: File,
}

impl Capture {
    fn new(dir: &Path, scope: Scope) -> io::Result<Self> {
        fs::create_dir_all(dir)?;
        let stem = dir.join(format!("{}-{}", scope.bot_id, scope.guild_id));
        Ok(Self {
            pcm: File::create_new(stem.with_extension("pcm"))?,
            events: File::create_new(stem.with_extension("jsonl"))?,
        })
    }
}

fn music(position_ms: u64) -> PcmFrame {
    let mut frame = [0; FRAME_BYTES];
    let left = (1_000 + 2 * ((position_ms / FRAME_MS) % 15_000) as i16).to_le_bytes();
    for (j, pair) in frame.as_chunks_mut::<4>().0.iter_mut().enumerate() {
        pair[..2].copy_from_slice(&left);
        pair[2..].copy_from_slice(&(-(1_000 + 2 * j as i16)).to_le_bytes());
    }
    frame
}

struct Session {
    scope: Scope,
    worker: Worker,
    voice: Voice,
    fence: Fence,
    // A second command ID cannot masquerade as the first play.
    plays: HashMap<String, String>,
    capture: Option<Capture>,
    closed: bool,
    failed: bool,
}

fn reject(bytes: &[u8], now: u64, status: &str) -> Result<Vec<u8>, Error> {
    control::serve(
        bytes,
        now,
        |_| json!({"ok":false,"fresh":false,"status":status}),
    )
}

impl Session {
    fn open(config: &Config, scope: Scope) -> io::Result<Self> {
        let worker = check(Worker::open(
            scope,
            config.origin.clone(),
            Mixer::new(1.0, config.duck),
            4,
        ))?;
        let voice = Voice::new(scope, &config.origin)?;
        let fence = Fence::acquire(&config.state, scope, config.origin.generation)?;
        let capture = config
            .capture
            .as_deref()
            .map(|dir| Capture::new(dir, scope))
            .transpose()?;
        Ok(Self {
            scope,
            worker,
            voice,
            fence,
            plays: HashMap::new(),
            capture,
            closed: false,
            failed: false,
        })
    }

    fn serve(
        &mut self,
        request: Request,
        bytes: &[u8],
        now: u64,
        manual: bool,
    ) -> Result<Vec<u8>, Error> {
        if self.failed {
            return Err(Error::Offline);
        }
        if let Operation::Tts(c) = &request.action {
            if self.fence.blocked(&c.tts_request_id) {
                return reject(bytes, now, "uncertain");
            }
            if self
                .plays
                .get(&c.tts_request_id)
                .is_some_and(|id| id != &c.command_id)
            {
                return reject(bytes, now, "conflict");
            }
            if !matches!(&c.action,Action::Play { engine,format,part:1,.. } if engine=="test" && format=="pcm")
            {
                return reject(bytes, now, "unsupported_source");
            }
        }
        if request.command_id.starts_with("local-expiry-") {
            return reject(bytes, now, "invalid");
        }
        if self.voice.poll_end(&mut self.worker, manual).is_err() {
            self.failed = true;
            return Err(Error::Offline);
        }
        let response = self.worker.serve(bytes, now)?;
        let reply: Value = serde_json::from_slice(&response).map_err(|_| Error::Invalid)?;
        if reply["fresh"] == true && reply["ok"] == true {
            let effect = match request.action {
                Operation::Tts(c) => {
                    self.plays
                        .insert(c.tts_request_id.clone(), c.command_id.clone());
                    self.fence
                        .claim(&c.tts_request_id)
                        .and_then(|_| self.voice.prepare(&mut self.worker, c, now))
                }
                Operation::Cancel(c) => self
                    .voice
                    .stop(&mut self.worker, Some(c))
                    .and_then(|_| self.voice.poll_end(&mut self.worker, manual)),
                Operation::Disconnect => {
                    self.closed = true;
                    Ok(())
                }
                _ => Ok(()),
            };
            if let Err(e) = effect {
                // A possible side effect was not proved. Never return a
                // successful ACK or let this session serve a cached one.
                self.failed = true;
                eprintln!("worker session unavailable: {e}");
                return Err(Error::LostReply);
            }
        }
        Ok(response)
    }

    fn render(&mut self, now: u64, due: u64, epoch: Instant, manual: bool) -> io::Result<()> {
        if self.closed || self.failed {
            return Ok(());
        }
        let h = self
            .worker
            .playback()
            .music(self.scope)
            .expect("open session");
        let queue = h.queue().len();
        let signal = h
            .current()
            .filter(|_| !h.paused())
            .map(|_| music(h.position_ms()));
        let track = signal
            .as_ref()
            .map(|frame| MusicFrame::pcm(h.playback_token(), frame));
        let (pcm, speech) = self.voice.render(&mut self.worker, track, now, manual)?;
        if let (Some(bytes), Some(capture)) = (pcm, &mut self.capture) {
            capture.pcm.write_all(&bytes)?;
            let at = epoch.elapsed().as_micros();
            writeln!(
                capture.events,
                "{}",
                json!({"at_us":at,"due_us":due*1000,"speech":speech,"queue":queue})
            )?;
        }
        Ok(())
    }
}

pub struct Runtime {
    sessions: HashMap<Scope, Session>,
    origin: Origin,
    epoch: Instant,
    manual: bool,
    clock: u64,
    ticks: u64,
    start: u64,
    limit: Option<u64>,
}

impl Runtime {
    pub fn new() -> io::Result<Self> {
        let cfg = Config::parse()?;
        let mut sessions = HashMap::new();
        for &guild_id in &cfg.guilds {
            let scope = Scope {
                bot_id: cfg.bot,
                guild_id,
            };
            sessions.insert(scope, Session::open(&cfg, scope)?);
        }
        // Optional supervisor handshake. The parent must start its clock
        // after this epoch. Keep the ordinary JSONL stream unchanged.
        let epoch = Instant::now();
        if cfg.ready {
            let mut out = io::stdout().lock();
            writeln!(out, "{}", json!({"v":1,"op":"worker.ready"}))?;
            out.flush()?;
        }
        Ok(Self {
            sessions,
            origin: cfg.origin,
            epoch,
            manual: cfg.manual,
            clock: 0,
            ticks: 0,
            start: cfg.start_ms,
            limit: cfg.limit,
        })
    }
    pub fn manual(&self) -> bool {
        self.manual
    }

    pub fn epoch(&self) -> Instant {
        self.epoch
    }

    pub fn serve(&mut self, bytes: &[u8], elapsed: u64) -> Result<Vec<u8>, Error> {
        // Only an explicit deterministic trace can use sent_ms as a step.
        // In a real process a delayed LF is charged to the worker clock.
        let now = if self.manual {
            let sent = serde_json::from_slice::<Value>(bytes).map_err(|_| Error::Invalid)?
                ["sent_ms"]
                .as_u64()
                .ok_or(Error::Invalid)?;
            if sent.saturating_sub(self.clock) > 90_000 {
                return Err(Error::Invalid);
            }
            self.clock.max(sent)
        } else {
            elapsed
        };
        let req = Request::decode_at(bytes, now)?;
        if req.origin != self.origin || !self.sessions.contains_key(&req.scope) {
            return reject(bytes, now, "wrong_owner");
        }
        if self.manual {
            while self.clock + FRAME_MS <= now {
                self.tick(self.clock + FRAME_MS)
                    .map_err(|_| Error::Offline)?;
            }
        }
        self.sessions
            .get_mut(&req.scope)
            .unwrap()
            .serve(req, bytes, now, self.manual)
    }

    pub fn tick(&mut self, now: u64) -> io::Result<()> {
        self.clock += FRAME_MS;
        if self.clock < self.start || self.limit.is_some_and(|n| self.ticks >= n) {
            return Ok(());
        }
        self.ticks += 1;
        // One budget for the entire process, not a timeout per guild.
        // At expiry Pending still leaves music live on the original clock.
        if !self.manual {
            let until = Instant::now() + Duration::from_millis(FRAME_MS / 5);
            for session in self
                .sessions
                .values_mut()
                .filter(|s| !s.failed && !s.closed)
            {
                if let Err(err) = session
                    .voice
                    .stage(until.saturating_duration_since(Instant::now()))
                {
                    session.failed = true;
                    eprintln!("worker reader unavailable: {err}");
                }
            }
        }
        for session in self.sessions.values_mut() {
            let delivery = if self.manual {
                now
            } else {
                self.epoch.elapsed().as_millis() as u64
            };
            if let Err(err) = session.render(delivery, self.clock, self.epoch, self.manual) {
                session.failed = true;
                eprintln!("worker output unavailable: {err}");
            }
        }
        Ok(())
    }

    pub fn finish(&mut self) -> io::Result<()> {
        let failed = self.sessions.values().any(|s| s.failed);
        // Drop joins the per-session readers before releasing their fences.
        self.sessions.clear();
        if failed {
            return Err(io::Error::other("incomplete worker session"));
        }
        Ok(())
    }
}
