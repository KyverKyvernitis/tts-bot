//! Execução híbrida local via NDJSON de laboratório, sem login ou publicação.
//! Respostas trazem o id do pedido e podem chegar fora de ordem.
mod feedback;
mod process;
mod supervisor;

use bot::Replay;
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

fn dispatch(tx: SyncSender<(u64, Work)>) -> io::Result<()> {
    let mut replay = Replay::default();
    let mut seen = HashSet::new();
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
        let (id, job) = match request {
            Input::Core { id, event } => {
                let reply = replay.step(event).map_err(|_| io::ErrorKind::InvalidData)?;
                emit(id, reply)?;
                continue;
            }
            Input::Status { id } => (id, Work::Status),
            Input::Update { id, request } => (id, Work::Update(request)),
            Input::Feedback { id, event } => {
                let deadline = match event.deadline(start) {
                    Ok(d) => d,
                    Err(e) => {
                        reject(id, e)?;
                        continue;
                    }
                };
                if size > 65536 {
                    reject(id, "too_large")?;
                    continue;
                }
                if seen.contains(&event.event_id) {
                    reject(id, "duplicate")?;
                    continue;
                }
                // Não esquecer recibos em circulação para admitir mais cliques.
                if seen.len() >= 4096 {
                    reject(id, "receipt_limit")?;
                    continue;
                }
                seen.insert(event.event_id.clone());
                (id, Work::Feedback(event, deadline))
            }
        };
        match tx.try_send((id, job)) {
            Ok(()) => (),
            Err(TrySendError::Full((_, denied))) => {
                if let Work::Feedback(event, _) = denied {
                    seen.remove(&event.event_id);
                }
                reject(id, "queue_full")?
            }
            Err(TrySendError::Disconnected(_)) => return Err(io::ErrorKind::BrokenPipe.into()),
        }
    }
}

pub fn run(pair: bool, root: PathBuf, python: PathBuf, initial: &str) -> io::Result<()> {
    let supervisor = Supervisor::open(pair, root, python, initial).map_err(io::Error::other)?;
    let (tx, rx) = mpsc::sync_channel(8);
    let worker = std::thread::Builder::new()
        .name("supervisor".to_string())
        .spawn(move || supervisor.run(rx))?;
    let result = dispatch(tx);
    worker
        .join()
        .map_err(|_| io::Error::other("supervisor"))??;
    result
}
