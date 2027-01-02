//! Fronteira local de feedback e ajuda. Uma ponte por núcleo, mantida entre
//! trocas do auxiliar. O receptor decide a rota antes de chamar submit.
//! O ping continua em Replay e nunca entra nesta fila.
mod connector;
mod help;
mod transport;
mod wire;

pub use help::{HelpAccess, HelpAction, HelpDelivery, HelpRequest, HelpSource};
use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};
use transport::SocketId;
pub use transport::TimedSocket;
pub use wire::{Action, FeedbackAction, FeedbackRequest, MAX_LINE};

const RECEIPT_LIMIT: usize = 4096;
const MAX_QUEUE: usize = 256;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LegacyError {
    InvalidRequest,
    InvalidResponse,
    Expired,
    Duplicate,
    Conflict,
    Busy,
    Unavailable,
    ModuleUnavailable,
    Denied,
    Internal,
    Limit,
}

impl LegacyError {
    pub fn code(self) -> &'static str {
        match self {
            Self::InvalidRequest => "invalid_request",
            Self::InvalidResponse => "invalid_response",
            Self::Expired => "expired",
            Self::Duplicate => "duplicate",
            Self::Conflict => "conflict",
            Self::Busy => "busy",
            Self::Unavailable => "unavailable",
            Self::ModuleUnavailable => "module_unavailable",
            Self::Denied => "denied",
            Self::Internal => "internal",
            Self::Limit => "limit",
        }
    }
}

impl std::fmt::Display for LegacyError {
    fn fmt(&self, fmt: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        fmt.write_str(self.code())
    }
}

impl std::error::Error for LegacyError {}

fn remaining(deadline: Instant) -> Result<Duration, LegacyError> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|d| !d.is_zero())
        .ok_or(LegacyError::Expired)
}

// O tipo da operação é escolhido pelo núcleo. A resposta nunca escolhe a rota.
enum Request {
    Feedback(FeedbackRequest),
    Help(HelpRequest, HelpAccess),
}

enum Reply {
    Feedback(FeedbackAction),
    Help(HelpAction),
}

impl Request {
    fn id(&self) -> &str {
        match self {
            Self::Feedback(req) => req.event_id(),
            Self::Help(req, _) => req.event_id(),
        }
    }

    fn deadline(&self) -> Instant {
        match self {
            Self::Feedback(req) => req.deadline,
            Self::Help(req, _) => req.deadline,
        }
    }

    fn identity(&self) -> wire::Identity {
        match self {
            Self::Feedback(req) => req.identity(),
            Self::Help(req, _) => req.identity(),
        }
    }

    fn check(&self) -> Result<(), LegacyError> {
        remaining(self.deadline())?;
        if let Self::Help(req, access) = self {
            req.ready(access)?;
        }
        Ok(())
    }

    fn encode(&mut self) -> Result<Vec<u8>, LegacyError> {
        match self {
            Self::Feedback(req) => req.encode(),
            Self::Help(req, access) => req.encode(access),
        }
    }

    fn validate(self, line: &[u8]) -> Result<Reply, LegacyError> {
        match self {
            Self::Feedback(req) => req.validate(line).map(Reply::Feedback),
            Self::Help(req, access) => req.validate_body(line, &access).map(Reply::Help),
        }
    }
}

type Delivery = Result<(Reply, SocketId), LegacyError>;

struct Job {
    request: Request,
    reply: mpsc::SyncSender<Delivery>,
}

/// Um único destinatário para a resposta. O cliente também impõe o prazo
/// caso uma chamada de sistema do trabalhador fique bloqueada.
#[derive(Debug)]
pub struct Pending {
    path: Arc<PathBuf>,
    reply: mpsc::Receiver<Delivery>,
    deadline: Instant,
}

impl Pending {
    /// Aguardar fora do heartbeat, do caminho de ping e da fila de voz.
    pub fn wait(self) -> Result<FeedbackAction, LegacyError> {
        match self.receive()? {
            Reply::Feedback(action) => Ok(action),
            Reply::Help(_) => Err(LegacyError::InvalidResponse),
        }
    }

    fn receive(self) -> Result<Reply, LegacyError> {
        let result = self
            .reply
            .recv_timeout(remaining(self.deadline)?)
            .map_err(|e| match e {
                mpsc::RecvTimeoutError::Timeout => LegacyError::Expired,
                mpsc::RecvTimeoutError::Disconnected => LegacyError::Unavailable,
            })?;
        remaining(self.deadline)?;
        let (action, generation) = result?;
        // Uma resposta já enfileirada pode pertencer a um auxiliar substituído.
        generation.check(&self.path)?;
        remaining(self.deadline)?;
        Ok(action)
    }
}

/// A retirada da ajuda usa os mesmos controles de prazo e geração do feedback.
#[derive(Debug)]
pub struct PendingHelp(Pending);

impl PendingHelp {
    pub fn wait(self) -> Result<HelpAction, LegacyError> {
        match self.0.receive()? {
            Reply::Help(action) => {
                action.check()?;
                Ok(action)
            }
            Reply::Feedback(_) => Err(LegacyError::InvalidResponse),
        }
    }
}

#[derive(Clone, Copy, Default, Debug, serde::Serialize)]
pub struct Stats {
    /// Limite da fila, além de um pedido em execução.
    pub capacity: usize,
    pub queued: usize,
    pub peak: usize,
    pub in_flight: usize,
    /// Tentativas no adaptador, inclusive quando não existe socket.
    pub attempts: usize,
}

#[derive(Default)]
struct State {
    stats: Stats,
    seen: HashMap<String, wire::Identity>,
}

/// Acesso ao socket ocorre exclusivamente no trabalhador. Nenhum lock
/// compartilhado permanece adquirido durante conexão, escrita ou leitura.
pub struct LegacyBridge {
    path: Arc<PathBuf>,
    jobs: mpsc::SyncSender<Job>,
    state: Arc<Mutex<State>>,
}

impl LegacyBridge {
    /// O diretório do socket deve ser privado (0700). A ponte pode ser
    /// criada com o auxiliar desligado. A supervisão pertence ao núcleo.
    pub fn new(path: impl AsRef<Path>, capacity: usize) -> Result<Self, LegacyError> {
        if !(1..=MAX_QUEUE).contains(&capacity) {
            return Err(LegacyError::InvalidRequest);
        }
        let path = Arc::new(std::path::absolute(path).map_err(|_| LegacyError::InvalidRequest)?);
        let state = Arc::new(Mutex::new(State {
            stats: Stats {
                capacity,
                ..Stats::default()
            },
            ..State::default()
        }));
        let (jobs, receiver) = mpsc::sync_channel(capacity);
        let bridge = Self {
            path: path.clone(),
            jobs,
            state: state.clone(),
        };
        thread::Builder::new()
            .name("legacy".into())
            .spawn(move || serve(&path, receiver, &state))
            .map_err(|_| LegacyError::Internal)?;
        Ok(bridge)
    }

    /// Reserva o ID antes de testar prazo e capacidade. Nenhuma recusa
    /// pode virar uma nova chance por reentrega ou mudança de permissão.
    pub fn submit(&self, request: FeedbackRequest) -> Result<Pending, LegacyError> {
        self.enqueue(Request::Feedback(request))
    }

    /// A permissão é fornecida pelo receptor por fora dos bytes do pedido.
    /// A mesma fila e a mesma tabela de IDs atendem às duas famílias.
    pub fn submit_help(
        &self,
        request: HelpRequest,
        access: &HelpAccess,
    ) -> Result<PendingHelp, LegacyError> {
        self.enqueue(Request::Help(request, access.clone()))
            .map(PendingHelp)
    }

    fn enqueue(&self, request: Request) -> Result<Pending, LegacyError> {
        let mut state = self.state.lock().map_err(|_| LegacyError::Internal)?;
        let identity = request.identity();
        if let Some(prior) = state.seen.get(request.id()) {
            return Err(if prior == &identity {
                LegacyError::Duplicate
            } else {
                LegacyError::Conflict
            });
        }
        // Não remover um recibo antigo para abrir uma segunda execução.
        if state.seen.len() >= RECEIPT_LIMIT {
            return Err(LegacyError::Limit);
        }
        state.seen.insert(request.id().to_owned(), identity);
        let deadline = request.deadline();
        request.check()?;
        let stats = &mut state.stats;
        if stats.queued >= stats.capacity {
            return Err(LegacyError::Busy);
        }
        let (sender, reply) = mpsc::sync_channel(1);
        self.jobs
            .try_send(Job {
                request,
                reply: sender,
            })
            .map_err(|e| match e {
                mpsc::TrySendError::Full(_) => LegacyError::Busy,
                mpsc::TrySendError::Disconnected(_) => LegacyError::Unavailable,
            })?;
        stats.queued += 1;
        stats.peak = stats.peak.max(stats.queued);
        Ok(Pending {
            path: self.path.clone(),
            reply,
            deadline,
        })
    }

    /// Conveniência para um consumidor dedicado. No Gateway use submit.
    pub fn resolve(&self, request: FeedbackRequest) -> Result<FeedbackAction, LegacyError> {
        self.submit(request)?.wait()
    }

    pub fn stats(&self) -> Stats {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).stats
    }
}

fn serve(path: &Path, jobs: mpsc::Receiver<Job>, state: &Mutex<State>) {
    let mut connector = connector::Connector::default();
    for Job { request, reply } in jobs {
        {
            let Ok(mut state) = state.lock() else { break };
            let stats = &mut state.stats;
            stats.queued -= 1;
            if let Err(error) = request.check() {
                let _ = reply.send(Err(error));
                continue;
            }
            stats.in_flight = 1;
            stats.attempts += 1;
        }
        let result = transport::exchange(&mut connector, path, request);
        let Ok(mut state) = state.lock() else { break };
        state.stats.in_flight = 0;
        drop(state);
        let _ = reply.send(result);
    }
}
