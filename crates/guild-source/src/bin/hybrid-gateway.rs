//! O controlador de teste fornece contexto e frames por canais lógicos
//! separados. Sem login, tokens ou envio ao Discord.
#![forbid(unsafe_code)]
use guild_source::{
    gateway::{decode_line, Gateway, GatewayError, MAX_LINE},
    hybrid::Hybrid,
    pool::GuildPool,
    MongoSource,
};
use osaka_store::GuildId;
use serde_json::{json, Value};
use std::{
    env,
    io::{self, BufRead, Read, Write},
    num::NonZeroU16,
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

fn options() -> Option<(NonZeroU16, bool)> {
    let mut args = env::args_os().skip(1);
    if args.next()? != "--port" {
        return None;
    }
    let number = args.next()?;
    let port = number.to_str()?;
    if !port.bytes().all(|c| c.is_ascii_digit()) {
        return None;
    }
    let scripted = match args.next() {
        None => false,
        Some(s) if s == "--scripted" && args.next().is_none() => true,
        _ => return None,
    };
    Some((port.parse().ok()?, scripted))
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

struct Lab {
    clock: Clock,
    gateway: Gateway<Vec<Value>>,
    router: Hybrid<MongoSource>,
    reads: Vec<Receiver<Result<Value>>>,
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
        while let Some(reply) = self.router.poll() {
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
}

fn run(port: NonZeroU16, scripted: bool) -> Result<()> {
    let source = MongoSource::loopback(port).map_err(|_| "invalid_port")?;
    let pool = GuildPool::new(4, 64, 256, move |_| source.clone()).map_err(|_| "pool_error")?;
    let clock = Clock {
        start: Instant::now(),
        scripted: scripted.then(|| Arc::new(AtomicU64::new(0))),
    };
    let timer = clock.clone();
    let mut lab = Lab {
        clock: clock.clone(),
        gateway: Gateway::new(Vec::new()),
        router: Hybrid::new(pool, "10".parse().unwrap(), move || timer.now()),
        reads: Vec::new(),
    };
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
                if lab.router.pending() == 0 && lab.reads.is_empty() {
                    break;
                }
                thread::sleep(Duration::from_millis(1));
            }
        }
    }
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
    let Some((port, scripted)) = options() else {
        eprintln!("Uso: hybrid-gateway --port PORTA [--scripted] < roteiro.ndjson");
        return ExitCode::from(2);
    };
    if let Err(reason) = run(port, scripted) {
        eprintln!("Ensaio interrompido ({reason}).");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
