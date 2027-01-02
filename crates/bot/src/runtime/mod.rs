//! Execução híbrida local via NDJSON de laboratório, sem login ou publicação.
//! Respostas trazem o id do pedido e podem chegar fora de ordem.
mod feedback;
mod help;
pub use help::validate_help;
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
    last_delivery: u64,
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
            last_delivery: 0,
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

    /// Somente para a saída já admitida no Gateway. A sequência é gerada
    /// pelo núcleo, independente dos snowflakes e das gerações do auxiliar.
    /// O Gateway é o único dono do histórico dos eventos nessa rota.
    pub fn submit_admitted(
        &mut self,
        delivery: u64,
        event: u64,
        request: Value,
        start: Instant,
    ) -> Check<()> {
        if delivery <= self.last_delivery {
            return Err("duplicate");
        }
        self.last_delivery = delivery;
        if request["event_id"].as_str() != Some(event.to_string().as_str()) || event == 0 {
            return Err("wrong_id");
        }
        let job = match request["op"].as_str() {
            Some("feedback.resolve_prompt") => {
                let bytes = serde_json::to_vec(&request).map_err(|_| "invalid_feedback")?;
                crate::legacy::FeedbackRequest::parse(&bytes).map_err(|e| e.code())?;
                let message: Feedback =
                    serde_json::from_value(request).map_err(|_| "invalid_feedback")?;
                let deadline = message.deadline(start)?;
                Work::Feedback(message, deadline)
            }
            Some("help.open") => {
                let message = help::Help::parse(request)?;
                let deadline = message.deadline(start);
                Work::Help(message, deadline)
            }
            _ => return Err("unsupported"),
        };
        self.send(delivery, job)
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

#[cfg(test)]
mod tests {
    use super::*;

    fn help(event: u64) -> Value {
        json!({"v":1,"op":"help.open","event_id":event.to_string(),"guild_id":"1",
            "channel_id":"11","actor_id":"12","bot_prefix":"_","source":"slash",
            "subject":null,"remaining_ms":1500})
    }

    #[test]
    fn authorized_handoff_survives_a_long_session_without_a_second_history() {
        // O teste isola a fila real do CogHost. A retenção dos IDs de
        // Discord, inclusive no reinício, é verificada no Gateway.
        let (tx, rx) = mpsc::sync_channel(8);
        let (done, ack) = mpsc::sync_channel(1);
        let worker = std::thread::spawn(move || {
            for (sequence, job) in rx {
                assert!(matches!(job, Work::Help(_, _)));
                done.send(sequence).unwrap();
            }
            Ok(())
        });
        let mut host = CogHost {
            tx,
            seen: HashSet::new(),
            last_delivery: 0,
            worker,
        };
        for seq in 1..=20_000 {
            // Snowflakes recebidos em ordem decrescente.
            let id = 30_000 - seq;
            host.submit_admitted(seq, id, help(id), Instant::now())
                .unwrap();
            assert_eq!(ack.recv().unwrap(), seq);
        }
        assert!(host.seen.is_empty());
        assert_eq!(
            host.submit_admitted(19_999, 1, help(1), Instant::now()),
            Err("duplicate")
        );
        assert_eq!(
            host.submit_admitted(20_001, 2, help(1), Instant::now()),
            Err("wrong_id")
        );
        assert_eq!(
            host.submit_admitted(20_001, 2, help(2), Instant::now()),
            Err("duplicate")
        );
        host.shutdown().unwrap();
    }

    #[test]
    fn saturated_queue_does_not_reopen_a_delivery() {
        let (tx, rx) = mpsc::sync_channel(1);
        let worker = std::thread::spawn(|| Ok(()));
        let mut host = CogHost {
            tx,
            seen: HashSet::new(),
            last_delivery: 0,
            worker,
        };
        host.submit_admitted(1, 9, help(9), Instant::now()).unwrap();
        assert_eq!(
            host.submit_admitted(2, 8, help(8), Instant::now()),
            Err("queue_full")
        );
        assert_eq!(rx.recv().unwrap().0, 1);
        assert_eq!(
            host.submit_admitted(2, 8, help(8), Instant::now()),
            Err("duplicate")
        );
        assert!(rx.try_recv().is_err());
        host.shutdown().unwrap();
    }
}
