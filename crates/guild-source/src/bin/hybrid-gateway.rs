//! O controlador de teste fornece contexto e frames por canais lógicos
//! separados. Sem login, tokens ou envio ao Discord.
#![forbid(unsafe_code)]
#[cfg(unix)]
#[path = "hybrid-gateway/supervised.rs"]
mod supervised;
#[cfg(unix)]
#[path = "hybrid-gateway/worker.rs"]
mod worker;
use guild_source::{
    gateway::{decode_line, Gateway, GatewayError, MAX_LINE},
    hybrid::Hybrid,
    pool::GuildPool,
    MongoSource, Source,
};
use osaka_store::GuildId;
use serde_json::{json, Value};
use std::{
    env,
    io::{self, BufRead, Read, Write},
    num::NonZeroU16,
    path::PathBuf,
    process::ExitCode,
    sync::{
        atomic::{AtomicU64, Ordering},
        mpsc::{self, Receiver, RecvTimeoutError, SyncSender, TryRecvError},
        Arc,
    },
    thread,
    time::{Duration, Instant},
};

type Result<T> = std::result::Result<T, &'static str>;
type Output = SyncSender<Value>;

#[derive(Clone)]
struct Clock {
    start: Instant,
    scripted: Option<Arc<AtomicU64>>,
}

impl Clock {
    fn now(&self) -> u64 {
        self.scripted.as_ref().map_or_else(
            || self.start.elapsed().as_millis() as u64,
            |time| time.load(Ordering::Relaxed),
        )
    }
}

struct Options {
    port: Option<NonZeroU16>,
    scripted: bool,
    receipts: Option<PathBuf>,
    #[cfg(unix)]
    supervisor: Option<supervised::Config>,
    #[cfg(unix)]
    worker: Option<worker::Config>,
}

fn options() -> Option<Options> {
    let mut args = env::args_os().skip(1).peekable();
    let port = match args.next()?.to_str()? {
        "--port" => {
            let number = args.next()?;
            let port = number.to_str()?;
            if !port.bytes().all(|c| c.is_ascii_digit()) {
                return None;
            }
            Some(port.parse().ok()?)
        }
        "--fixture" => None,
        _ => return None,
    };
    let mut options = Options {
        port,
        scripted: false,
        receipts: None,
        #[cfg(unix)]
        supervisor: None,
        #[cfg(unix)]
        worker: None,
    };
    if args.peek().is_some_and(|s| s == "--receipts") {
        args.next();
        let dir = args.next()?;
        if dir.is_empty() || dir.to_string_lossy().starts_with("--") {
            return None;
        }
        options.receipts = Some(dir.into());
    }
    match args.peek() {
        None => (),
        Some(s) if s == "--scripted" => {
            args.next();
            options.scripted = true;
        }
        #[cfg(unix)]
        Some(s) if s == "--supervised" || s == "--supervised-pair" => {
            let s = args.next()?;
            options.supervisor = Some(supervised::Config {
                pair: s == "--supervised-pair",
                root: args.next()?.into(),
                python: args.next()?.into(),
                initial: args.next()?.into_string().ok()?,
            });
        }
        #[cfg(unix)]
        Some(s) if s == "--worker-lab" || s == "--voice-lab" => (),
        _ => return None,
    }
    #[cfg(unix)]
    if let Some(flag) = args.next() {
        if flag != "--worker-lab" && flag != "--voice-lab" {
            return None;
        }
        let executable = args.next()?;
        if !std::path::Path::new(&executable).is_absolute() || port.is_some() {
            return None;
        }
        options.worker = Some(worker::Config {
            voice: flag == "--voice-lab",
            argv: std::iter::once(executable).chain(args.by_ref()).collect(),
        });
    }
    args.next().is_none().then_some(options)
}

fn read(clock: Clock, input: SyncSender<(u64, Vec<u8>)>) -> io::Result<()> {
    let mut stream = io::stdin().lock();
    loop {
        let mut line = Vec::new();
        let n = (&mut stream)
            .take((MAX_LINE + 1) as u64)
            .read_until(b'\n', &mut line)?;
        if n == 0 {
            return Ok(());
        }
        if n > MAX_LINE || !line.ends_with(b"\n") {
            return Err(io::ErrorKind::InvalidData.into());
        }
        if input.send((clock.now(), line)).is_err() {
            return Ok(());
        }
    }
}

fn write(output: Receiver<Value>) -> io::Result<()> {
    let mut stdout = io::stdout().lock();
    for item in output {
        serde_json::to_writer(&mut stdout, &item)?;
        writeln!(stdout)?;
        stdout.flush()?;
    }
    Ok(())
}

fn emit(out: &Output, item: Value) -> Result<()> {
    out.try_send(item).map_err(|_| "output_unavailable")
}

#[derive(Clone)]
struct LabSource {
    mongo: Option<MongoSource>,
    fixture_guilds: u64,
}

impl Source for LabSource {
    fn fetch(&mut self, guild: GuildId) -> std::result::Result<Vec<Value>, osaka_store::Error> {
        if let Some(mongo) = &mut self.mongo {
            return mongo.fetch(guild);
        }
        // Só --fixture seleciona a imagem sintética, nunca uma falha do banco.
        if guild.get() > self.fixture_guilds {
            return Err(osaka_store::Error::Unavailable);
        }
        Ok(vec![
            json!({"guild_id":guild,"type":"guild","bot_prefix":"_","dashboard_revision":7,
            "dashboard_section_revisions":{"tts":7},"tts_enabled":true,"tts_last_disabled_revision":0}),
        ])
    }
}

struct Lab {
    clock: Clock,
    gateway: Gateway<Vec<Value>>,
    router: Hybrid<LabSource>,
    reads: Vec<Receiver<Result<Value>>>,
    #[cfg(unix)]
    supervisor: Option<supervised::Cogs>,
    #[cfg(unix)]
    worker: Option<worker::Link>,
}

impl Lab {
    fn control(&mut self, mut row: Value, received: u64) -> Result<Option<Value>> {
        let count = row.as_object().ok_or("invalid_control")?.len();
        if row.get("frame").is_some() {
            let ttl = match (count, row.get("ttl_ms")) {
                (1, None) => 3000,
                (2, Some(v)) => v.as_u64().filter(|t| *t <= 3000).ok_or("invalid_ttl")?,
                _ => return Err("invalid_control"),
            };
            let now = self.clock.now();
            let frame = row["frame"].take();
            let invalidated = frame["op"] == 9 && frame["d"] == false;
            let dispatch = self.gateway.feed(frame, now);
            if invalidated {
                self.router.invalidate_access();
            }
            if let Some(event) = dispatch.map_err(|_| "gateway_error")? {
                let event_id = event.data["id"]
                    .as_str()
                    .and_then(|s| s.parse::<GuildId>().ok());
                // O roteiro avança o relógio em ordem. Em tempo real, incluir
                // no orçamento a espera que já ocorreu na fila da entrada.
                let at = if self.clock.scripted.is_some() {
                    now
                } else {
                    received
                };
                let deadline = at.checked_add(ttl).ok_or("invalid_ttl")?;
                return Ok(self
                    .router
                    .submit(event, deadline)
                    .err()
                    .map(|error| json!({"event_id":event_id,"error":error})));
            }
            return Ok(self.gateway.transport().is_empty().then(|| {
                json!({
                    "ready":self.gateway.is_ready(),"sequence":self.gateway.sequence()
                })
            }));
        }
        #[cfg(unix)]
        if let Some(cogs) = &mut self.supervisor {
            if row.get("reply_for").is_some() {
                return Err("external_reply_disabled");
            }
            if count == 1 && row.get("supervisor").is_some() {
                cogs.control(row["supervisor"].take())?;
                return Ok(None);
            }
        }
        if count == 2 && row.get("reply_for").is_some() {
            let expected = row["reply_for"]
                .as_str()
                .ok_or("invalid_id")?
                .parse::<GuildId>()
                .map_err(|_| "invalid_id")?;
            let line = row["line"].as_str().ok_or("invalid_reply")?;
            return Ok(Some(
                self.router
                    .finish_feedback(expected, line.as_bytes())
                    .unwrap_or_else(|error| json!({"event_id":expected,"error":error})),
            ));
        }
        if count != 1 {
            return Err("invalid_control");
        }
        #[cfg(unix)]
        if row.get("worker").is_some() || row.get("voice").is_some() {
            let link = self.worker.as_mut().ok_or("worker_disabled")?;
            link.submit(row, &self.clock)?;
            return Ok(None);
        }
        if row["cache"].is_object() {
            let access = row["cache"].take();
            if !access["card"].is_null() && !access["card"].is_object() {
                return Err("invalid_cache");
            }
            self.router
                .cache(serde_json::from_value(access).map_err(|_| "invalid_cache")?)?;
            return Ok(Some(json!({"cached":true})));
        }
        if let Some(id) = row["reconfirm"].as_str() {
            if self.reads.len() >= 8 {
                return Err("busy");
            }
            self.reads.push(
                self.router
                    .reconfirm(id.parse().map_err(|_| "invalid_id")?)?,
            );
            return Ok(None);
        }
        if let Some(step) = row["advance_ms"].as_u64() {
            let clock = self.clock.scripted.as_ref().ok_or("real_clock")?;
            let now = self.clock.now().checked_add(step).ok_or("invalid_time")?;
            clock.store(now, Ordering::Relaxed);
            return Ok(Some(json!({"now_ms":now})));
        }
        if row["metrics"] == true {
            return Ok(Some(json!(self.router.metrics())));
        }
        Err("invalid_control")
    }

    fn poll(&mut self, out: &Output) -> Result<()> {
        match self.gateway.tick(self.clock.now()) {
            Ok(()) => (),
            Err(GatewayError::AckTimeout) => emit(out, json!({"error":"ack_timeout"}))?,
            Err(_) => return Err("clock_error"),
        }
        for frame in self.gateway.transport_mut().drain(..) {
            emit(out, json!({"gateway":frame}))?;
        }
        #[cfg(unix)]
        if let Some(link) = &mut self.worker {
            link.poll(out)?;
        }
        #[cfg(unix)]
        if let Some(cogs) = &mut self.supervisor {
            cogs.poll(&mut self.router, out)?;
        }
        while let Some(reply) = self.router.poll() {
            #[cfg(unix)]
            if let Some(cogs) = &mut self.supervisor {
                if reply.get("request").is_some() {
                    cogs.forward(&mut self.router, out, reply)?;
                    continue;
                }
            }
            emit(out, reply)?;
        }
        let mut i = 0;
        while i < self.reads.len() {
            match self.reads[i].try_recv() {
                Ok(Ok(reply)) => emit(out, json!({"reconfirmed":reply}))?,
                Err(TryRecvError::Empty) => {
                    i += 1;
                    continue;
                }
                _ => emit(out, json!({"error":"unavailable"}))?,
            }
            self.reads.remove(i);
        }
        Ok(())
    }

    fn finished(&self) -> bool {
        #[cfg(unix)]
        if self.worker.as_ref().is_some_and(worker::Link::pending) {
            return false;
        }
        #[cfg(unix)]
        if self
            .supervisor
            .as_ref()
            .is_some_and(supervised::Cogs::pending)
        {
            return false;
        }
        self.router.pending() == 0 && self.reads.is_empty()
    }
}

fn run(options: Options) -> Result<()> {
    let source = LabSource {
        fixture_guilds: if options.receipts.is_some() { 100 } else { 2 },
        mongo: options
            .port
            .map(MongoSource::loopback)
            .transpose()
            .map_err(|_| "invalid_port")?,
    };
    let pool = GuildPool::new(4, 64, 256, move |_| source.clone()).map_err(|_| "pool_error")?;
    // O mixer rejeita sent_ms no futuro. A confirmação de inicialização vem
    // depois que o worker já abriu o estado e iniciou seu relógio monotônico.
    #[cfg(unix)]
    let peer = options.worker.map(worker::Config::launch).transpose()?;
    let clock = Clock {
        start: Instant::now(),
        scripted: options.scripted.then(|| Arc::new(AtomicU64::new(0))),
    };
    let timer = clock.clone();
    let bot = "10".parse().unwrap();
    let now = move || timer.now();
    let router = match options.receipts {
        Some(dir) => Hybrid::with_receipts(pool, bot, now, &dir).map_err(|_| "invalid_receipts")?,
        None => Hybrid::new(pool, bot, now),
    };
    let mut lab = Lab {
        clock: clock.clone(),
        gateway: Gateway::new(Vec::new()),
        router,
        reads: Vec::new(),
        #[cfg(unix)]
        supervisor: options
            .supervisor
            .map(supervised::Cogs::start)
            .transpose()?,
        #[cfg(unix)]
        worker: peer
            .map(|args| worker::Link::open(args, clock.clone()))
            .transpose()?,
    };
    #[cfg(unix)]
    if lab.supervisor.is_some() {
        lab.router.enable_supervised_help();
    }
    let (sender, input) = mpsc::sync_channel(32);
    let (out, output) = mpsc::sync_channel(128);
    let writer = thread::spawn(move || write(output));
    let reader = thread::spawn(move || read(clock, sender));
    loop {
        lab.poll(&out)?;
        match input.recv_timeout(Duration::from_millis(1)) {
            Ok((received, line)) => {
                let reply = decode_line(&line)
                    .map_err(|_| "invalid_line")
                    .and_then(|row| lab.control(row, received))
                    .unwrap_or_else(|error| Some(json!({"error":error})));
                if let Some(item) = reply {
                    emit(&out, item)?;
                }
            }
            Err(RecvTimeoutError::Timeout) => (),
            Err(RecvTimeoutError::Disconnected) => {
                if lab.finished() {
                    break;
                }
                thread::sleep(Duration::from_millis(1));
            }
        }
    }
    #[cfg(unix)]
    if let Some(cogs) = lab.supervisor.take() {
        cogs.shutdown()?;
    }
    #[cfg(unix)]
    if let Some(link) = lab.worker.take() {
        link.shutdown()?;
    }
    lab.router.close().map_err(|_| "receipt_failure")?;
    drop(out);
    writer
        .join()
        .map_err(|_| "output_failure")?
        .map_err(|_| "output_failure")?;
    reader
        .join()
        .map_err(|_| "input_failure")?
        .map_err(|_| "input_failure")
}

fn main() -> ExitCode {
    let Some(options) = options() else {
        eprintln!("Uso: hybrid-gateway (--port PORTA | --fixture) [--receipts DIR] [--scripted] < roteiro.ndjson");
        #[cfg(unix)]
        eprintln!("Modo supervisionado em tempo real: acrescente (--supervised | --supervised-pair) RAIZ PYTHON_ABSOLUTO VERSAO");
        #[cfg(unix)]
        eprintln!("Controle opcional em --fixture somente, no fim da linha: (--worker-lab | --voice-lab) BINARIO_ABSOLUTO [ARG...]");
        return ExitCode::from(2);
    };
    if let Err(reason) = run(options) {
        eprintln!("Ensaio interrompido ({reason}).");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
