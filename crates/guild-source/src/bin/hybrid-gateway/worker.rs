//! Controle local de laboratório. Só o operador escolhe o processo e
//! fornece comandos normalizados. Frames do Discord não são comandos.
use super::{emit, Clock, Output, Result};
use guild_source::worker_transport::WorkerProcess;
use osaka_music::{
    protocol::{Action, Command},
    worker::control::{Error, Operation, Request},
};
use serde_json::{json, Value};
use std::{
    ffi::OsString,
    sync::mpsc::{self, Receiver, SyncSender, TryRecvError},
    thread,
    time::{Duration, Instant},
};

const CAPACITY: usize = 8;
const TIMEOUT_MS: u64 = 3000;

fn send(peer: &mut WorkerProcess, req: Request, limit: Instant, clock: &Clock) -> Value {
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

pub(super) struct Link {
    tx: SyncSender<(Request, Instant)>,
    results: Receiver<Value>,
    thread: thread::JoinHandle<()>,
    count: usize,
}

impl Link {
    pub fn open(argv: Vec<OsString>, clock: Clock) -> Result<Self> {
        let mut peer = WorkerProcess::spawn(&argv).map_err(|_| "worker_start")?;
        let (tx, work) = mpsc::sync_channel(CAPACITY);
        let (done, results) = mpsc::sync_channel(CAPACITY);
        let thread = thread::Builder::new()
            .name("worker-control".into())
            .spawn(move || {
                for (req, limit) in work {
                    if done.send(send(&mut peer, req, limit, &clock)).is_err() {
                        break;
                    }
                }
            })
            .map_err(|_| "worker_start")?;
        Ok(Self {
            tx,
            results,
            thread,
            count: 0,
        })
    }

    pub fn submit(&mut self, row: Value, clock: &Clock) -> Result<()> {
        if self.count >= CAPACITY {
            return Err("worker_busy");
        }
        let c: Command = serde_json::from_value(row.clone()).map_err(|_| "invalid_command")?;
        // Os campos achatados de Command não impõem deny_unknown_fields.
        if serde_json::to_value(&c).map_err(|_| "invalid_command")? != row {
            return Err("invalid_command");
        }
        let left = c.deadline_ms.saturating_sub(clock.now()).min(TIMEOUT_MS);
        let limit = Instant::now() + Duration::from_millis(left);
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
        self.tx
            .try_send((req, limit))
            .map_err(|_| "worker_unavailable")?;
        self.count += 1;
        Ok(())
    }

    pub fn poll(&mut self, out: &Output) -> Result<()> {
        while self.pending() {
            match self.results.try_recv() {
                Ok(reply) => {
                    self.count -= 1;
                    emit(out, json!({"worker":reply}))?;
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
        self.thread.join().map_err(|_| "worker_thread")
    }
}
