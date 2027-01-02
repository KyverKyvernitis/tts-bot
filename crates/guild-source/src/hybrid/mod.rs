//! O dono do Gateway admite trabalho e consulta resultados prontos.
//! Só este núcleo pode transformar uma resposta do auxiliar numa ação.
mod context;
mod durable;
mod feedback;
mod help;
pub use crate::gateway::MAX_LINE;
pub use context::{Access, Card};

use crate::{
    gateway::{Dispatch, DispatchKind},
    pool::{GuildPool, PoolMetrics, SubmitError},
    BotSession, Source,
};
use context::{id, Key, Route};
use durable::Durable;
use osaka_store::GuildId;
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    hash::BuildHasher,
    io,
    path::Path,
    sync::{
        mpsc::{Receiver, TryRecvError},
        Arc,
    },
};

type Result<T> = std::result::Result<T, &'static str>;
type Clock = Arc<dyn Fn() -> u64 + Send + Sync>;
const ACCESS_LIMIT: usize = 1024;
const EVENT_LIMIT: usize = 4096;
const PENDING_LIMIT: usize = 64;
const FEEDBACK_LIMIT: usize = 16;

struct Permit {
    event: u64,
    access: Arc<Access>,
    deadline: u64,
    help: Option<&'static str>,
    forwarded: bool,
}

struct Plan {
    permit: Permit,
    route: Route,
}

enum Ready {
    Ping(Value),
    Helper(Option<help::Card>),
}

struct Pending {
    permit: Permit,
    rx: Receiver<Result<Ready>>,
}

/// A instância sobrevive a RECONNECT. O transporte não pode alimentar o
/// cache, renovar prazos nem substituir uma decisão já tomada.
pub struct Hybrid<S: Source> {
    pool: GuildPool<S>,
    clock: Clock,
    bot: GuildId,
    access: HashMap<Key, Arc<Access>>,
    receipts: HashMap<u64, u64>,
    durable: Option<Durable>,
    pending: Vec<Pending>,
    feedback: HashMap<u64, Permit>,
    help_enabled: bool,
    delivery: u64,
}

fn rejected(err: SubmitError) -> &'static str {
    match err {
        SubmitError::Full => "busy",
        SubmitError::GuildLimit => "guild_limit",
        SubmitError::Closed | SubmitError::Failed => "unavailable",
    }
}

impl<S: Source + Send + 'static> Hybrid<S> {
    /// Relógio monotônico em milissegundos, compartilhado com a recepção.
    pub fn new(
        pool: GuildPool<S>,
        bot: GuildId,
        clock: impl Fn() -> u64 + Send + Sync + 'static,
    ) -> Self {
        Self {
            pool,
            bot,
            clock: Arc::new(clock),
            access: HashMap::new(),
            receipts: HashMap::new(),
            durable: None,
            pending: Vec::new(),
            feedback: HashMap::new(),
            help_enabled: false,
            delivery: 0,
        }
    }

    #[cfg(unix)]
    pub fn enable_supervised_help(&mut self) {
        self.help_enabled = true;
    }

    /// Modo contínuo. O diretório pertence exclusivamente a este núcleo
    /// e precisa sobreviver às reinicializações. Abrir antes de conectar.
    pub fn with_receipts(
        pool: GuildPool<S>,
        bot: GuildId,
        clock: impl Fn() -> u64 + Send + Sync + 'static,
        dir: &Path,
    ) -> io::Result<Self> {
        let mut this = Self::new(pool, bot, clock);
        this.durable = Some(Durable::open(dir, (this.clock)())?);
        Ok(this)
    }

    /// Encerrar depois de drenar pending() com poll(), fora do heartbeat.
    /// Chamadas de feedback sem término permanecem incertas na retomada.
    pub fn close(self) -> io::Result<()> {
        if let Some(durable) = self.durable {
            durable.close()?;
        }
        Ok(())
    }

    /// Atualização pelo provedor confiável. Substituir o Arc invalida
    /// decisões em trânsito mesmo se o membro recuperar a mesma permissão.
    pub fn cache(&mut self, access: Access) -> Result<()> {
        let now = (self.clock)();
        let key = access.key();
        if access.card.as_ref().is_some_and(|card| !card.valid()) {
            self.access.remove(&key);
            return Err("invalid_card");
        }
        if access.until_ms <= now {
            self.access.remove(&key);
            return Err("expired");
        }
        if self.access.len() >= ACCESS_LIMIT && !self.access.contains_key(&key) {
            self.access.retain(|_, a| a.until_ms > now);
            if self.access.len() >= ACCESS_LIMIT {
                return Err("cache_limit");
            }
        }
        self.access.insert(key, Arc::new(access));
        Ok(())
    }

    /// Uma sessão invalidada precisa de contexto novo. Preservar recibos.
    pub fn invalidate_access(&mut self) {
        self.access.clear();
        self.discard_feedback(|_| true);
    }

    pub fn metrics(&self) -> PoolMetrics {
        self.pool.metrics()
    }

    pub fn pending(&self) -> usize {
        self.pending.len() + self.durable.as_ref().map_or(0, Durable::pending)
    }

    /// Reconciliação explícita na mesma FIFO, apenas com uma consulta nativa.
    pub fn reconfirm(&self, guild: GuildId) -> Result<Receiver<Result<Value>>> {
        // Não ultrapasse o comando da mesma guilda que aguarda o disco.
        if self
            .durable
            .as_ref()
            .is_some_and(|d| d.scheduled().any(|id| id == guild))
        {
            return Err("busy");
        }
        self.pool
            .try_submit(guild, move |session| {
                session
                    .step(json!({"op":"reconfirm","guild_id":guild}))
                    .map_err(|_| "invalid_document")
            })
            .map_err(rejected)
    }

    /// O prazo absoluto pertence ao receptor, nunca a um campo de d.
    pub fn submit(&mut self, dispatch: Dispatch, deadline_ms: u64) -> Result<()> {
        let event = id(&dispatch.data["id"])?.get();
        if let Some(durable) = &mut self.durable {
            let now = (self.clock)();
            let busy = self.pending.len() + durable.scheduled().count() >= PENDING_LIMIT;
            let active = self.pending.len() + self.feedback.len();
            let (access, bot, help_enabled) = (&self.access, self.bot, self.help_enabled);
            // Capturar a autorização (ou a recusa) já na recepção. Uma
            // alteração de cache durante o sync não concede nova autoridade.
            return durable.admit(bot, event, dispatch, now, active, |d| {
                Self::plan(
                    access,
                    bot,
                    event,
                    d,
                    (now, deadline_ms),
                    busy,
                    help_enabled,
                )
            });
        }
        // A sequência muda em retomadas. Guardar um resumo do evento original
        // sem armazenar o texto. Uma recusa também consome o ID neste bot.
        let signature = self
            .receipts
            .hasher()
            .hash_one((dispatch.kind == DispatchKind::MessageCreate, &dispatch.data));
        if let Some(first) = self.receipts.get(&event) {
            return Err(if *first == signature {
                "duplicate"
            } else {
                "conflict"
            });
        }
        if self.receipts.len() >= EVENT_LIMIT {
            return Err("event_limit");
        }
        self.receipts.insert(event, signature);
        let plan = Self::plan(
            &self.access,
            self.bot,
            event,
            dispatch,
            ((self.clock)(), deadline_ms),
            self.pending.len() >= PENDING_LIMIT,
            self.help_enabled,
        )?;
        self.launch(plan)
    }

    fn plan(
        cache: &HashMap<Key, Arc<Access>>,
        bot: GuildId,
        event: u64,
        dispatch: Dispatch,
        (now, deadline_ms): (u64, u64),
        busy: bool,
        help_enabled: bool,
    ) -> Result<Plan> {
        if now >= deadline_ms {
            return Err("expired");
        }
        let access = cache
            .get(&context::key(&dispatch)?)
            .ok_or("unknown_member")?
            .clone();
        let deadline = deadline_ms.min(access.until_ms);
        if now >= deadline {
            return Err("expired");
        }
        let route = access.resolve(dispatch, bot, help_enabled)?;
        if busy {
            return Err("busy");
        }

        Ok(Plan {
            permit: Permit {
                event,
                access,
                deadline,
                help: None,
                forwarded: false,
            },
            route,
        })
    }

    fn launch(&mut self, Plan { permit, route }: Plan) -> Result<()> {
        let continuous = self.durable.is_some();
        if continuous {
            self.check(&permit)?;
        }
        let (event, deadline) = (permit.event, permit.deadline);
        let access = permit.access.clone();
        let bot = self.bot;
        let clock = self.clock.clone();
        let rx = self
            .pool
            .try_submit(access.guild_id, move |session| {
                if clock() >= deadline {
                    return Err("expired");
                }
                if continuous {
                    session.enable_long_running();
                }
                current(session, access.guild_id, || clock() >= deadline)?;
                let now = clock();
                if now >= deadline {
                    return Err("expired");
                }
                match route {
                    Route::Feedback => Ok(Ready::Helper(None)),
                    Route::Help(input) => {
                        help::resolve(session, &access, bot, event, input, now, deadline)
                            .map(|card| Ready::Helper(Some(card)))
                    }
                    Route::Ping(input) => {
                        let reply = session.step(json!({
                        "guild_id":access.guild_id,"op":"command",
                        "command":{
                            "bot_id":bot,"actor_id":access.actor_id,"channel_id":access.channel_id,
                            "event_id":event.to_string(),"utility":access.utility,
                            "now_ms":now,"deadline_ms":deadline,"input":input,
                            "ping":{"ack_elapsed_us":0,"metrics":{"mongo_ok":true,"ready":true}}
                        }
                    })).map_err(|_| "invalid_command")?;
                        Ok(Ready::Ping(reply))
                    }
                }
            })
            .map_err(rejected)?;
        self.pending.push(Pending { permit, rx });
        Ok(())
    }

    fn check(&self, permit: &Permit) -> Result<u64> {
        let now = (self.clock)();
        if now >= permit.deadline {
            return Err("expired");
        }
        if !self
            .access
            .get(&permit.access.key())
            .is_some_and(|a| Arc::ptr_eq(a, &permit.access))
        {
            return Err("revoked");
        }
        Ok(permit.deadline - now)
    }

    fn complete(&mut self, event: u64) -> Result<()> {
        if let Some(durable) = &mut self.durable {
            durable.complete(event, (self.clock)())?;
        }
        Ok(())
    }

    fn discard_feedback(&mut self, discard: impl Fn(&Permit) -> bool) {
        let removed = self
            .feedback
            .iter()
            .filter_map(|(&id, p)| discard(p).then_some(id))
            .collect::<Vec<_>>();
        for id in removed {
            self.feedback.remove(&id);
            // A falha fica latente no diário e bloqueia novas decisões.
            let _ = self.complete(id);
        }
    }

    /// Ações seguem a FIFO por guilda. Uma expiração independe do banco
    /// e também pode vencer atrás de outra consulta da mesma guilda.
    pub fn poll(&mut self) -> Option<Value> {
        let now = (self.clock)();
        if let Some(i) = self.pending.iter().position(|p| now >= p.permit.deadline) {
            // Descartar o receptor retira definitivamente a permissão. O pool
            // mantém a vaga e a ordem até a leitura terminar, sem nova entrega.
            let event = self.pending.remove(i).permit.event;
            let error = self.complete(event).err().unwrap_or("expired");
            return Some(json!({"event_id":event.to_string(),"error":error}));
        }
        while let Some((event, plan)) = self.durable.as_mut().and_then(Durable::next) {
            if let Err(err) = plan.and_then(|plan| self.launch(plan)) {
                let error = self.complete(event).err().unwrap_or(err);
                return Some(json!({"event_id":event.to_string(),"error":error}));
            }
        }
        let mut visited = HashSet::new();
        let (index, result) = self.pending.iter().enumerate().find_map(|(i, p)| {
            if !visited.insert(p.permit.access.guild_id.get()) {
                return None;
            }
            match p.rx.try_recv() {
                Err(TryRecvError::Empty) => None,
                Err(TryRecvError::Disconnected) => Some((i, Err("unavailable"))),
                Ok(r) => Some((i, r)),
            }
        })?;
        let mut permit = self.pending.remove(index).permit;
        let event = permit.event;
        let valid = self.durable.as_ref().map_or(Ok(()), Durable::healthy);
        let mut output = valid
            .and_then(|_| self.check(&permit))
            .and_then(|_| match result? {
                Ready::Ping(mut reply) => {
                    reply["event_id"] = json!(event.to_string());
                    Ok(reply)
                }
                Ready::Helper(help) => {
                    let now = (self.clock)();
                    self.discard_feedback(|p| p.deadline <= now);
                    if let Some(durable) = &self.durable {
                        durable.healthy()?;
                    }
                    let remaining = self.check(&permit)?;
                    if self.feedback.len() >= FEEDBACK_LIMIT {
                        return Err("helper_busy");
                    }
                    let request = if let Some(card) = help {
                        permit.help = Some(card.source);
                        card.request(&permit.access, event, remaining)
                    } else {
                        feedback::request(&permit.access, event, remaining)
                    };
                    self.feedback.insert(event, permit);
                    Ok(json!({"event_id":event.to_string(),"request":request}))
                }
            });
        if !self.feedback.contains_key(&event) {
            if let Err(error) = self.complete(event) {
                output = Err(error);
            }
        }
        Some(output.unwrap_or_else(|err| json!({"event_id":event.to_string(),"error":err})))
    }

    /// O ID do Discord pode chegar fora de ordem. Cada autorização do
    /// roteador é transferida uma única vez com um número local crescente.
    pub fn take_delivery(&mut self, expected: GuildId) -> Result<(u64, u64)> {
        if let Some(durable) = &self.durable {
            durable.healthy()?;
        }
        let permit = self.feedback.get(&expected.get()).ok_or("not_pending")?;
        if permit.forwarded {
            return Err("duplicate");
        }
        let remaining = self.check(permit)?;
        self.delivery = self.delivery.checked_add(1).ok_or("delivery_limit")?;
        self.feedback
            .get_mut(&expected.get())
            .expect("permissão ativa")
            .forwarded = true;
        Ok((self.delivery, remaining))
    }

    /// O adaptador mantém a chave da chamada separada da linha recebida.
    /// Consumir antes de validar também torna as recusas definitivas.
    pub fn finish_feedback(&mut self, expected: GuildId, line: &[u8]) -> Result<Value> {
        let permit = self.feedback.remove(&expected.get()).ok_or("not_pending")?;
        let result = self
            .check(&permit)
            .and_then(|_| {
                if let Some(source) = permit.help {
                    if !permit.forwarded {
                        return Err("not_sent");
                    }
                    help::finish(&permit.access, permit.event, source, line)
                } else {
                    feedback::validate(&permit.access, permit.event, line)
                }
            })
            .and_then(|action| self.check(&permit).map(|_| action));
        self.complete(permit.event)?;
        result
    }

    /// Uma falha local não produz linha da cog. Liberar só a autorização
    /// pendente, preservando o recibo do evento para impedir nova execução.
    pub fn abandon_feedback(&mut self, expected: GuildId) {
        if self.feedback.remove(&expected.get()).is_some() {
            let _ = self.complete(expected.get());
        }
    }
}

// O Store da #48 mantém o prefixo e a revisão. Uma falha nunca autoriza
// despachar com o último prefixo visto. Na primeira leitura e ao mudar a
// revisão, observe o painel antes de validar os campos que o bot atualiza.
fn current<S: Source>(
    session: &mut BotSession<S>,
    guild: GuildId,
    expired: impl Fn() -> bool,
) -> Result<()> {
    let mut step = |op| {
        if expired() {
            return Err("expired");
        }
        session
            .step(json!({"op":op,"guild_id":guild}))
            .map_err(|_| "invalid_document")
    };
    let mut reply = if step("status")?["state"]["revision"].is_null() {
        step("observe")?
    } else {
        let refresh = step("refresh")?;
        if refresh["ok"] == true {
            return Ok(());
        }
        if refresh["error"] == "conflict" {
            step("observe")?
        } else {
            refresh
        }
    };
    if reply["ok"] == true {
        reply = step("refresh")?;
    }
    if reply["ok"] == true {
        return Ok(());
    }
    Err(match reply["error"].as_str() {
        Some("suspended") => "suspended",
        Some("invalid_revision") => "invalid_revision",
        Some("conflict") => "revision_changed",
        Some("unavailable") => "unavailable",
        _ => "invalid_document",
    })
}
