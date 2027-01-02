//! Controle local de laboratório. Só o operador escolhe o processo e
//! fornece comandos normalizados. Frames do Discord não são comandos.
#[path = "voice.rs"]
mod voice;
use super::{emit, Clock, Output, Result};
use guild_source::worker_transport::WorkerProcess;
use osaka_music::{
    protocol::{Action, Command},
    worker::control::{Error, Operation, Request},
};
use osaka_voice::Playback;
use serde_json::{json, Value};
use std::{
    ffi::OsString,
    sync::mpsc::{self, Receiver, SyncSender, TryRecvError},
    thread,
    time::{Duration, Instant},
};

const CAPACITY: usize = 8;
const TIMEOUT_MS: u64 = 3000;

fn send(peer: &mut WorkerProcess, c: Command, limit: Instant, clock: &Clock) -> Value {
    let req = Request {
        scope: c.scope,
        origin: c.origin.clone(),
        command_id: c.command_id.clone(),
        deadline_ms: c.deadline_ms,
        action: match c.action {
            Action::Play { .. } => Operation::Tts(c),
            Action::Cancel => Operation::Cancel(c),
            Action::Query { .. } => Operation::Query(c),
        },
    };
    let now = clock.now();
    let error = |code| json!({"local_command_id":req.command_id,"error":code});
    if !peer.usable() {
        return error("offline");
    }
    if Instant::now() >= limit || req.deadline_ms <= now {
        return error("expired");
    }
    let result = peer.transact(limit, |exchange| req.send_at(exchange, now));
    match result {
        Ok(value) if clock.now() < req.deadline_ms && Instant::now() < limit => value,
        Ok(_) => {
            // Não há como deduzir se executou. Nunca repetir o comando
            // nem consumir uma resposta tardia como se fosse a próxima.
            peer.invalidate();
            error("unknown")
        }
        Err(_) if !peer.usable() => error("unknown"),
        Err(Error::Expired) => error("expired"),
        _ => error("invalid_command"),
    }
}

pub(super) struct Config {
    pub argv: Vec<OsString>,
    pub voice: bool,
}

impl Config {
    pub fn launch(mut self) -> Result<(WorkerProcess, bool)> {
        let ready = self.argv.iter().skip(1).any(|arg| arg == "--ready");
        if self.voice && !ready {
            self.argv.push("--ready".into());
        }
        let mut peer = WorkerProcess::spawn(&self.argv).map_err(|_| "worker_start")?;
        if self.voice || ready {
            peer.wait_ready(Instant::now() + Duration::from_millis(TIMEOUT_MS))
                .map_err(|_| "worker_not_ready")?;
        }
        Ok((peer, self.voice))
    }
}

struct Job {
    cmd: Command,
    target: Option<Playback>,
    limit: Instant,
}

pub(super) struct Link {
    voice: bool,
    tx: SyncSender<Job>,
    results: Receiver<Value>,
    thread: thread::JoinHandle<Result<()>>,
    count: usize,
}

impl Link {
    pub fn open((mut peer, voice): (WorkerProcess, bool), clock: Clock) -> Result<Self> {
        let (tx, work) = mpsc::sync_channel::<Job>(CAPACITY);
        let (done, results) = mpsc::sync_channel(CAPACITY);
        let thread = thread::Builder::new()
            .name("worker-control".into())
            .spawn(move || {
                let mut sessions = voice::Sessions::default();
                for Job { cmd, target, limit } in work {
                    let output = if let Some(target) = target {
                        let result = sessions.send(&mut peer, target, cmd, clock.now(), limit);
                        json!({"voice":result})
                    } else {
                        json!({"worker":send(&mut peer,cmd,limit,&clock)})
                    };
                    if done.send(output).is_err() {
                        break;
                    }
                }
                peer.finish().map_err(|_| "worker_exit")
            })
            .map_err(|_| "worker_start")?;
        Ok(Self {
            voice,
            tx,
            results,
            thread,
            count: 0,
        })
    }

    pub fn submit(&mut self, mut row: Value, clock: &Clock) -> Result<()> {
        if self.count >= CAPACITY {
            return Err("worker_busy");
        }
        // Modo fixado pelo operador. Não liberar a rota bruta na sessão
        // controlada, mesmo quando uma intenção é recusada.
        let (row, reservation) = if self.voice {
            let mut envelope = row["voice"].take();
            if !envelope.as_object().is_some_and(|v| {
                v.len() == 2 && v.contains_key("target") && v.contains_key("command")
            }) {
                return Err("invalid_voice");
            }
            (envelope["command"].take(), Some(envelope["target"].take()))
        } else {
            (row["worker"].take(), None)
        };
        let c: Command = serde_json::from_value(row.clone()).map_err(|_| "invalid_command")?;
        // Os campos achatados de Command não impõem deny_unknown_fields.
        if serde_json::to_value(&c).map_err(|_| "invalid_command")? != row {
            return Err("invalid_command");
        }
        let target = reservation.map(|t| voice::target(t, &c)).transpose()?;
        let left = c.deadline_ms.saturating_sub(clock.now()).min(TIMEOUT_MS);
        let limit = Instant::now() + Duration::from_millis(left);
        self.tx
            .try_send(Job {
                cmd: c,
                target,
                limit,
            })
            .map_err(|_| "worker_unavailable")?;
        self.count += 1;
        Ok(())
    }

    pub fn poll(&mut self, out: &Output) -> Result<()> {
        while self.pending() {
            match self.results.try_recv() {
                Ok(reply) => {
                    self.count -= 1;
                    emit(out, reply)?;
                }
                Err(TryRecvError::Empty) => break,
                Err(TryRecvError::Disconnected) => return Err("worker_thread"),
            }
        }
        Ok(())
    }

    pub fn pending(&self) -> bool {
        self.count != 0
    }

    pub fn shutdown(self) -> Result<()> {
        drop(self.tx);
        self.thread.join().map_err(|_| "worker_thread")?
    }
}
