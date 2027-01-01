//! Execução híbrida local via NDJSON de laboratório, sem login ou publicação.
//! Respostas trazem o id do pedido e podem chegar fora de ordem.
mod feedback;
mod process;
mod supervisor;

use crate::Replay;
use feedback::Feedback;
use osaka_release::cogs::Request;
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::io::{self, BufRead, Read, Write};
use std::path::PathBuf;
use std::sync::mpsc::{self, SyncSender, TrySendError};
use std::time::Instant;
use supervisor::{Supervisor, Work};

type Check<T> = Result<T, &'static str>;

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Input {
    Core { id: u64, event: Value },
    Feedback { id: u64, event: Feedback },
    Status { id: u64 },
    Update { id: u64, request: Request },
}

fn emit(id: u64, mut body: Value) -> io::Result<()> {
    body["id"] = json!(id);
    body["core_pid"] = json!(std::process::id());
    let mut out = io::stdout().lock();
    serde_json::to_writer(&mut out, &body).map_err(io::Error::other)?;
    writeln!(out)?;
    out.flush()
}

fn reject(id: u64, code: &str) -> io::Result<()> {
    emit(id, json!({"ok":false,"error":code}))
}

/// Uma única fila para cliques e trocas. O receptor escolhe como coletar os
/// resultados, sem parar o Gateway para esperar a cog ou iniciar outra cópia.
pub struct CogHost {
    tx: SyncSender<(u64, Work)>,
    seen: HashSet<String>,
    worker: std::thread::JoinHandle<io::Result<()>>,
}

impl CogHost {
    pub fn start(
        pair: bool,
        root: PathBuf,
        python: PathBuf,
        initial: &str,
        emit: impl FnMut(u64, Value) -> io::Result<()> + Send + 'static,
    ) -> io::Result<Self> {
        let supervisor = Supervisor::open(pair, root, python, initial).map_err(io::Error::other)?;
        let (tx, rx) = mpsc::sync_channel(8);
        let worker = std::thread::Builder::new()
            .name("supervisor".to_string())
            .spawn(move || supervisor.run(rx, emit))?;
        Ok(Self {
            tx,
            seen: HashSet::new(),
            worker,
        })
    }

    fn send(&self, id: u64, job: Work) -> Check<()> {
        self.tx.try_send((id, job)).map_err(|e| match e {
            TrySendError::Full(_) => "queue_full",
            TrySendError::Disconnected(_) => "supervisor_exit",
        })
    }

    fn admit(&mut self, id: u64, event: Feedback, start: Instant, size: usize) -> Check<()> {
        let deadline = event.deadline(start)?;
        if size > crate::legacy::MAX_LINE {
            return Err("too_large");
        }
        if self.seen.contains(&event.event_id) {
            return Err("duplicate");
        }
        if self.seen.len() >= 4096 {
            return Err("receipt_limit");
        }
        // Mesmo a fila cheia consome o clique até o fim do ensaio.
        self.seen.insert(event.event_id.clone());
        self.send(id, Work::Feedback(event, deadline))
    }

    /// Entrada privada do roteador. Verificar o contrato da #59 antes de
    /// admitir o pedido. O relógio começa antes da conversão.
    pub fn feedback(&mut self, id: u64, request: Value, start: Instant) -> Check<()> {
        let mut bytes = serde_json::to_vec(&request).map_err(|_| "invalid_feedback")?;
        bytes.push(b'\n');
        let parsed = crate::legacy::FeedbackRequest::parse(&bytes).map_err(|e| e.code())?;
        if parsed.event_id() != id.to_string() {
            return Err("wrong_id");
        }
        let event = serde_json::from_value(request).map_err(|_| "invalid_feedback")?;
        self.admit(id, event, start, bytes.len())
    }

    /// Canal local do operador, separado dos eventos do Gateway.
    pub fn control(&self, id: u64, update: Option<Value>) -> Check<()> {
        match update {
            None => self.send(id, Work::Status),
            Some(value) => {
                let request = serde_json::from_value(value).map_err(|_| "invalid_update")?;
                self.send(id, Work::Update(request))
            }
        }
    }

    pub fn shutdown(self) -> io::Result<()> {
        drop(self.tx);
        self.worker
            .join()
            .map_err(|_| io::Error::other("supervisor"))?
    }
}

fn dispatch(host: &mut CogHost) -> io::Result<()> {
    let mut replay = Replay::default();
    let mut input = io::stdin().lock();
    let mut line = Vec::new();
    // Mesmos limites do replay. Sessões de laboratório têm duração finita.
    let mut remaining = super::MAX_REPLAY;
    loop {
        line.clear();
        let limit = remaining.min(super::MAX_LINE);
        let size = (&mut input)
            .take(limit as u64 + 1)
            .read_until(b'\n', &mut line)?;
        if size == 0 {
            return Ok(());
        }
        if size > limit || !line.ends_with(b"\n") {
            return Err(io::ErrorKind::InvalidData.into());
        }
        remaining -= size;
        let start = Instant::now();
        let request: Input =
            serde_json::from_slice(&line).map_err(|_| io::ErrorKind::InvalidData)?;
        let (id, result) = match request {
            Input::Core { id, event } => {
                let reply = replay.step(event).map_err(|_| io::ErrorKind::InvalidData)?;
                emit(id, reply)?;
                continue;
            }
            Input::Status { id } => (id, host.control(id, None)),
            Input::Update { id, request } => (id, host.send(id, Work::Update(request))),
            Input::Feedback { id, event } => (id, host.admit(id, event, start, size)),
        };
        match result {
            Ok(()) => (),
            Err("supervisor_exit") => return Err(io::ErrorKind::BrokenPipe.into()),
            Err(code) => reject(id, code)?,
        }
    }
}

pub fn run(pair: bool, root: PathBuf, python: PathBuf, initial: &str) -> io::Result<()> {
    let mut host = CogHost::start(pair, root, python, initial, emit)?;
    let result = dispatch(&mut host);
    host.shutdown()?;
    result
}
