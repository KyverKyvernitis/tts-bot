//! Somente esta tarefa toca no filho e no diário de atualizações.
//! Uma troca é uma barreira entre dois pedidos, sem reenvio em caso de dúvida.
use super::{feedback::Feedback, help::Help, process::Worker, Check};
use crate::legacy::TimedSocket;
use osaka_release::cogs::{Request, Store};
use serde_json::{json, Value};
use std::io;
use std::path::PathBuf;
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::time::{Duration, Instant};

pub enum Work {
    Status,
    Update(Request),
    Feedback(Feedback, Instant),
    Help(Help, Instant),
}

pub struct Supervisor {
    worker: Option<Worker>,
    store: Store,
    python: PathBuf,
    socket: Option<TimedSocket>,
    retry_at: Instant,
    backoff: Duration,
    starts: u64,
    last_error: Option<&'static str>,
    help: bool,
}

const MIN_RETRY: Duration = Duration::from_millis(100);

impl Supervisor {
    pub fn open(pair: bool, root: PathBuf, python: PathBuf, initial: &str) -> Check<Self> {
        if !python.is_absolute() || !python.is_file() {
            return Err("invalid_python");
        }
        let root = root.canonicalize().map_err(|_| "invalid_root")?;
        let store = Store::open(&root, initial)?;
        Ok(Self {
            store,
            python,
            socket: (!pair).then(|| TimedSocket::new(root.join("feedback.sock"))),
            worker: None,
            retry_at: Instant::now(),
            backoff: MIN_RETRY,
            starts: 0,
            last_error: None,
            help: false,
        })
    }

    fn start(&mut self, (path, help): (PathBuf, bool)) -> Check<()> {
        self.starts += 1;
        let w = Worker::start(&self.python, &path, self.socket.as_mut())?;
        if help {
            let deadline = Instant::now() + Duration::from_millis(1500);
            let stream = w.connect(self.socket.as_mut(), deadline)?;
            Help::probe(stream, deadline).map_err(|_| "help_probe_failed")?;
            if self.socket.as_ref().is_some_and(|s| s.check().is_err()) {
                return Err("help_probe_failed");
            }
        }
        self.help = help;
        self.worker = Some(w);
        self.last_error = None;
        Ok(())
    }

    fn failed(&mut self, why: &'static str) {
        self.worker = None;
        self.last_error = Some(why);
        self.retry_at = Instant::now() + self.backoff;
        self.backoff = (self.backoff * 2).min(Duration::from_secs(5));
    }

    fn recover(&mut self) {
        if let Some(w) = &mut self.worker {
            if w.alive() {
                return;
            }
            self.failed("worker_exit");
        }
        if self.retry_at <= Instant::now() {
            let result = self
                .store
                .verified_release(self.store.current())
                .and_then(|path| self.start(path));
            if let Err(e) = result {
                self.failed(e);
            }
        }
    }

    fn update(&mut self, req: Request) -> Check<Value> {
        if let Some(impact) = self.store.replay(&req)? {
            return Ok(json!({"impact":impact,"replayed":true}));
        }
        let plan = self.store.prepare(req.clone())?;
        let path = self.store.verified_release(plan.target())?;
        let impact = plan.impact.clone();
        self.worker = None;
        let result = self.start(path).and_then(|()| self.store.commit(plan));
        self.backoff = MIN_RETRY;
        match result {
            Ok(synced) => Ok(json!({"impact":impact,"replayed":false,"directory_synced":synced})),
            Err(e) => {
                self.worker = None;
                self.retry_at = Instant::now();
                self.recover();
                self.store.reject(req)?;
                Err(e)
            }
        }
    }

    fn call(
        &mut self,
        deadline: Instant,
        send: impl FnOnce(std::os::unix::net::UnixStream) -> Check<Value>,
    ) -> Check<Value> {
        if deadline <= Instant::now() {
            return Err("expired");
        }
        let worker = self.worker.as_ref().ok_or("offline")?;
        let result = match worker.connect(self.socket.as_mut(), deadline) {
            // Nenhum byte saiu do núcleo. Um atraso no accept não exige
            // sacrificar a cog nem repetir o clique depois do prazo.
            Err(code @ ("expired" | "busy")) => return Err(code),
            Err(code) => Err(code),
            Ok(conn) => send(conn).and_then(|reply| {
                if let Some(socket) = &self.socket {
                    socket.check().map_err(|e| e.code())?;
                }
                Ok(reply)
            }),
        };
        match result {
            Ok(reply) => {
                self.backoff = MIN_RETRY;
                Ok(reply)
            }
            Err(code @ ("worker_rejected" | "busy")) => Err(code),
            Err(code) => {
                self.failed(code);
                Err(code)
            }
        }
    }

    fn handle(&mut self, job: Work) -> Value {
        let start = Instant::now();
        let result = match job {
            Work::Status => Ok(Value::Null),
            Work::Update(req) => self.update(req),
            Work::Feedback(request, deadline) => self.call(deadline, |conn| {
                request.call(conn, deadline).map(|reply| json!(reply))
            }),
            Work::Help(_, _) if !self.help => Err("help_unavailable"),
            Work::Help(request, deadline) => {
                self.call(deadline, |conn| request.call(conn, deadline))
            }
        };
        let mut reply = json!({
            "ok":result.is_ok(), "generation":self.store.generation(),
            "active": self.store.current().name, "worker_ready": self.worker.is_some(),
            "help_ready": self.help && self.worker.is_some(),
            "worker_pid":self.worker.as_ref().map(Worker::pid),
            "starts":self.starts,"worker_error":self.last_error,"elapsed_us":start.elapsed().as_micros()
        });
        match result {
            Ok(value) => reply["result"] = value,
            Err(e) => reply["error"] = json!(e),
        }
        reply
    }

    pub fn run(
        mut self,
        jobs: Receiver<(u64, Work)>,
        mut emit: impl FnMut(u64, Value) -> io::Result<()>,
    ) -> io::Result<()> {
        loop {
            self.recover();
            match jobs.recv_timeout(Duration::from_millis(100)) {
                Ok((id, job)) => {
                    self.recover();
                    emit(id, self.handle(job))?;
                }
                Err(RecvTimeoutError::Timeout) => (),
                Err(RecvTimeoutError::Disconnected) => return Ok(()),
            }
        }
    }
}
