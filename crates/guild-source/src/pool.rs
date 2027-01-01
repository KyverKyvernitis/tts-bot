//! Sessões persistentes com FIFO por guilda e um conjunto fixo de threads.
//! O mutex protege apenas o escalonamento. A criação da fonte e o trabalho,
//! inclusive qualquer espera pelo banco, acontecem fora dele.

use crate::{BotSession, Source};
use osaka_store::GuildId;
use std::{
    collections::{BTreeMap, VecDeque},
    fmt, io,
    panic::{catch_unwind, AssertUnwindSafe},
    sync::{mpsc, Arc, Condvar, Mutex},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SubmitError {
    Full,
    GuildLimit,
    Closed,
    Failed,
}

impl fmt::Display for SubmitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Full => "limite de trabalhos atingido",
            Self::GuildLimit => "limite de sessões atingido",
            Self::Closed => "fila encerrada",
            Self::Failed => "sessão indisponível após falha interna",
        })
    }
}

impl std::error::Error for SubmitError {}

#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct PoolMetrics {
    pub workers: usize,
    pub guilds: usize,
    pub queued: usize,
    pub running: usize,
    pub outstanding: usize,
    pub peak_queued: usize,
    pub peak_running: usize,
    pub peak_outstanding: usize,
    pub submitted: usize,
    pub completed: usize,
    pub rejected: usize,
    /// Inclui os trabalhos cancelados da mesma sessão após pânico.
    pub failed: usize,
    /// Trabalhos concluídos cujo receptor já havia sido descartado.
    pub abandoned: usize,
    pub max_wait_us: u64,
    pub max_run_us: u64,
}

// O resultado aguarda a devolução da vaga. A resposta sai antes de outra
// thread assumir a sessão. Cada canal recebe uma única mensagem.
trait Task<S: Source>: Send {
    fn run(&mut self, session: &mut BotSession<S>);
    fn publish(&mut self) -> bool;
}

struct Request<F, R> {
    action: Option<F>,
    result: Option<R>,
    reply: mpsc::Sender<R>,
}

impl<S: Source, F, R> Task<S> for Request<F, R>
where
    F: FnOnce(&mut BotSession<S>) -> R + Send,
    R: Send,
{
    fn run(&mut self, session: &mut BotSession<S>) {
        self.result = Some(self.action.take().unwrap()(session));
    }

    fn publish(&mut self) -> bool {
        if let Err(mpsc::SendError(value)) = self.reply.send(self.result.take().unwrap()) {
            // O destrutor de R, como o de F, também deve rodar fora do mutex.
            self.result = Some(value);
            return false;
        }
        true
    }
}

struct Pending<S: Source> {
    since: Instant,
    task: Box<dyn Task<S>>,
}

struct Guild<S: Source> {
    session: Option<Box<BotSession<S>>>,
    jobs: VecDeque<Pending<S>>,
    running: bool,
    failed: bool,
}

struct State<S: Source> {
    guilds: BTreeMap<u64, Guild<S>>,
    // Uma entrada por guilda com trabalho pendente e sem execução em curso.
    ready: VecDeque<GuildId>,
    closed: bool,
    metrics: PoolMetrics,
}

struct Shared<S: Source> {
    state: Mutex<State<S>>,
    wake: Condvar,
    factory: Box<dyn Fn(GuildId) -> S + Send + Sync>,
}

/// O limite de trabalhos conta a espera e a execução. O limite de guildas
/// conta todas as sessões residentes, inclusive ociosas. Não há expulsão
/// automática de recibos, reservas ou histórico de comandos.
pub struct GuildPool<S: Source> {
    shared: Arc<Shared<S>>,
    threads: Vec<JoinHandle<()>>,
    max_jobs: usize,
    max_guilds: usize,
}

impl<S: Source + Send + 'static> GuildPool<S> {
    pub fn new(
        workers: usize,
        max_jobs: usize,
        max_guilds: usize,
        factory: impl Fn(GuildId) -> S + Send + Sync + 'static,
    ) -> io::Result<Self> {
        if workers == 0 || max_jobs == 0 || max_guilds == 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "limites devem ser positivos",
            ));
        }
        let mut pool = Self {
            shared: Arc::new(Shared {
                state: Mutex::new(State {
                    guilds: BTreeMap::new(),
                    ready: VecDeque::new(),
                    closed: false,
                    metrics: PoolMetrics {
                        workers,
                        ..PoolMetrics::default()
                    },
                }),
                wake: Condvar::new(),
                factory: Box::new(factory),
            }),
            threads: Vec::new(),
            max_jobs,
            max_guilds,
        };
        for index in 0..workers {
            let shared = Arc::clone(&pool.shared);
            pool.threads.push(
                thread::Builder::new()
                    .name(format!("guild-{index}"))
                    .spawn(move || shared.work())?,
            );
        }
        Ok(pool)
    }

    /// Nunca aguarda uma vaga ou a fonte. O chamador pode usar try_recv
    /// enquanto atende o Gateway. Abandonar a resposta não cancela a ação.
    /// Um pânico desconecta os receptores afetados e isola aquela sessão.
    pub fn try_submit<R: Send + 'static>(
        &self,
        id: GuildId,
        action: impl FnOnce(&mut BotSession<S>) -> R + Send + 'static,
    ) -> Result<mpsc::Receiver<R>, SubmitError> {
        let mut state = self.shared.state.lock().unwrap();
        let existing = state.guilds.get(&id.get());
        let error = if state.closed {
            Some(SubmitError::Closed)
        } else if existing.is_some_and(|g| g.failed) {
            Some(SubmitError::Failed)
        } else if state.metrics.outstanding >= self.max_jobs {
            Some(SubmitError::Full)
        } else if existing.is_none() && state.guilds.len() >= self.max_guilds {
            Some(SubmitError::GuildLimit)
        } else {
            None
        };
        if let Some(error) = error {
            state.metrics.rejected = state.metrics.rejected.saturating_add(1);
            return Err(error);
        }

        let (reply, receiver) = mpsc::channel();
        let guild = state.guilds.entry(id.get()).or_insert_with(|| Guild {
            session: None,
            jobs: VecDeque::new(),
            running: false,
            failed: false,
        });
        let ready = !guild.running && guild.jobs.is_empty();
        guild.jobs.push_back(Pending {
            since: Instant::now(),
            task: Box::new(Request {
                action: Some(action),
                result: None,
                reply,
            }),
        });
        if ready {
            state.ready.push_back(id);
        }
        state.metrics.guilds = state.guilds.len();
        let m = &mut state.metrics;
        m.submitted = m.submitted.saturating_add(1);
        m.queued += 1;
        m.outstanding += 1;
        m.peak_queued = m.peak_queued.max(m.queued);
        m.peak_outstanding = m.peak_outstanding.max(m.outstanding);
        drop(state);
        if ready {
            self.shared.wake.notify_one();
        }
        Ok(receiver)
    }

    pub fn metrics(&self) -> PoolMetrics {
        self.shared.state.lock().unwrap().metrics
    }

    /// Deixa de aceitar trabalhos sem aguardar os já admitidos.
    pub fn close(&self) {
        self.shared.close();
    }

    /// Drena os trabalhos fora do laço do Gateway. A espera depende do
    /// término das ações e dos limites de tempo da fonte.
    pub fn shutdown(mut self) -> PoolMetrics {
        self.close();
        for worker in self.threads.drain(..) {
            worker.join().expect("falha interna no escalonador");
        }
        self.metrics()
    }
}

impl<S: Source> Drop for GuildPool<S> {
    fn drop(&mut self) {
        self.shared.close();
    }
}

fn micros(duration: Duration) -> u64 {
    duration.as_micros().try_into().unwrap_or(u64::MAX)
}

impl<S: Source> Shared<S> {
    fn close(&self) {
        self.state.lock().unwrap().closed = true;
        self.wake.notify_all();
    }

    fn work(&self) {
        loop {
            let mut state = self.state.lock().unwrap();
            while state.ready.is_empty() {
                if state.closed {
                    return;
                }
                state = self.wake.wait(state).unwrap();
            }
            let id = state.ready.pop_front().unwrap();
            let guild = state.guilds.get_mut(&id.get()).unwrap();
            guild.running = true;
            let mut session = guild.session.take();
            let mut job = guild.jobs.pop_front().unwrap();
            if guild.jobs.is_empty() {
                // Uma rajada não reserva sua capacidade em cada sessão ociosa.
                guild.jobs = VecDeque::new();
            }
            let m = &mut state.metrics;
            m.queued -= 1;
            m.running += 1;
            m.peak_running = m.peak_running.max(m.running);
            m.max_wait_us = m.max_wait_us.max(micros(job.since.elapsed()));
            drop(state);

            let started = Instant::now();
            let success = catch_unwind(AssertUnwindSafe(|| {
                let bot =
                    session.get_or_insert_with(|| Box::new(BotSession::new((self.factory)(id))));
                job.task.run(bot);
            }))
            .is_ok();
            let elapsed = micros(started.elapsed());

            let mut state = self.state.lock().unwrap();
            let guild = state.guilds.get_mut(&id.get()).unwrap();
            guild.session = session;
            guild.running = false;
            let mut cancelled = VecDeque::new();
            if !success {
                // Uma sessão parcialmente modificada não pode ser reutilizada
                // nem substituída por uma cópia vazia sem histórico.
                guild.failed = true;
                cancelled = std::mem::take(&mut guild.jobs);
            }
            let ready = !guild.jobs.is_empty();
            if ready {
                state.ready.push_back(id);
            }
            let m = &mut state.metrics;
            m.max_run_us = m.max_run_us.max(elapsed);
            m.running -= 1;
            m.queued -= cancelled.len();
            m.outstanding -= 1 + cancelled.len();
            if success {
                m.completed = m.completed.saturating_add(1);
                if !job.task.publish() {
                    m.abandoned = m.abandoned.saturating_add(1);
                }
            } else {
                m.failed = m.failed.saturating_add(1 + cancelled.len());
            }
            drop(state);
            if ready {
                self.wake.notify_one();
            }
            for item in std::iter::once(job).chain(cancelled) {
                let _ = catch_unwind(AssertUnwindSafe(|| drop(item)));
            }
        }
    }
}
