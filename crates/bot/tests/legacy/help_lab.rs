//! Cliente NDJSON de laboratório. Os pedidos já estão roteados pelo
//! controlador, que também pode invalidar uma concessão de teste.
//! Não expor estes controles em um Gateway.
#![forbid(unsafe_code)]
use bot::{
    legacy::{
        FeedbackRequest, HelpAccess, HelpRequest, LegacyBridge, LegacyError, Pending, PendingHelp,
        MAX_LINE,
    },
    Replay,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, HashSet},
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    sync::mpsc,
    thread,
};

#[derive(Deserialize)]
struct Route {
    op: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Access {
    op: String,
    guild_id: String,
    channel_id: String,
    actor_id: String,
    utility: bool,
}

type Key = (String, String, String);

#[derive(Default)]
struct Context {
    denied: HashSet<Key>,
    grants: HashMap<Key, (String, HelpAccess)>,
}

impl Context {
    fn change(&mut self, line: &[u8]) -> Result<(), LegacyError> {
        let update: Access =
            serde_json::from_slice(line).map_err(|_| LegacyError::InvalidRequest)?;
        let k = (update.guild_id, update.channel_id, update.actor_id);
        if update.op != "legacy.access"
            || [&k.0, &k.1, &k.2]
                .iter()
                .any(|s| s.parse::<u64>().is_err() || s.starts_with(['0', '+']))
        {
            return Err(LegacyError::InvalidRequest);
        }
        if let Some((_, old)) = self.grants.remove(&k) {
            old.revoke();
        }
        if update.utility {
            self.denied.remove(&k);
        } else if self.denied.len() < 1024 {
            self.denied.insert(k);
        } else {
            return Err(LegacyError::Limit);
        }
        Ok(())
    }

    // As entradas desta bancada representam contexto sintético já autenticado.
    // O Gateway real fornece seu próprio cache de membro e configuração.
    fn grant(&mut self, line: &[u8]) -> Result<HelpAccess, LegacyError> {
        let value: Value = serde_json::from_slice(line).map_err(|_| LegacyError::InvalidRequest)?;
        let field = |name: &str| value[name].as_str().unwrap().to_owned();
        let k = (field("guild_id"), field("channel_id"), field("actor_id"));
        let prefix = field("bot_prefix");
        if let Some((previous, access)) = self.grants.get(&k) {
            if previous == &prefix {
                return Ok(access.clone());
            }
            access.revoke();
        } else if self.grants.len() >= 4096 {
            return Err(LegacyError::Limit);
        }
        let access = HelpAccess::new(&k.0, &k.1, &k.2, &prefix, !self.denied.contains(&k));
        self.grants.insert(k, (prefix, access.clone()));
        Ok(access)
    }
}

enum Task {
    Feedback(Pending),
    Help(PendingHelp),
}

fn emit(value: &impl Serialize) -> io::Result<()> {
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, value)?;
    writeln!(output)?;
    output.flush()
}

fn error(id: Option<&str>, err: LegacyError) -> io::Result<()> {
    emit(&json!({"v":1,"event_id":id,"status":"error","code":err.code()}))
}

fn run(bridge: &LegacyBridge, replies: mpsc::SyncSender<(String, Task)>) -> io::Result<()> {
    let mut replay = Replay::default();
    let mut ctx = Context::default();
    let mut input = io::stdin().lock();
    let mut line = Vec::new();
    loop {
        line.clear();
        if (&mut input)
            .take(MAX_LINE as u64 + 1)
            .read_until(b'\n', &mut line)?
            == 0
        {
            return Ok(());
        }
        if line.len() > MAX_LINE || !line.ends_with(b"\n") {
            if !line.ends_with(b"\n") {
                input.skip_until(b'\n')?;
            }
            error(None, LegacyError::InvalidRequest)?;
            continue;
        }
        let (id, task) = match serde_json::from_slice::<Route>(&line)
            .ok()
            .map(|r| r.op)
            .as_deref()
        {
            Some("feedback.resolve_prompt") => {
                let request = match FeedbackRequest::parse(&line) {
                    Ok(request) => request,
                    Err(e) => {
                        error(None, e)?;
                        continue;
                    }
                };
                (
                    request.event_id().to_string(),
                    bridge.submit(request).map(Task::Feedback),
                )
            }
            Some("help.open") => {
                let request = match HelpRequest::parse(&line) {
                    Ok(request) => request,
                    Err(e) => {
                        error(None, e)?;
                        continue;
                    }
                };
                (
                    request.event_id().to_string(),
                    ctx.grant(&line)
                        .and_then(|access| bridge.submit_help(request, &access))
                        .map(Task::Help),
                )
            }
            Some("legacy.access") => {
                match ctx.change(&line) {
                    Ok(()) => emit(&json!({"ok":true}))?,
                    Err(e) => error(None, e)?,
                }
                continue;
            }
            Some("legacy.stats") => {
                let mut stats = json!(bridge.stats());
                stats["op"] = json!("legacy.stats");
                stats["pid"] = json!(std::process::id());
                emit(&stats)?;
                continue;
            }
            Some("observe" | "refresh" | "command") => {
                let Ok(event) = serde_json::from_slice::<Value>(&line) else {
                    error(None, LegacyError::InvalidRequest)?;
                    continue;
                };
                if event["op"] == "command" && !event["command"]["ping"].is_object() {
                    error(None, LegacyError::InvalidRequest)?;
                } else {
                    match replay.step(event) {
                        Ok(out) => emit(&out)?,
                        Err(_) => error(None, LegacyError::InvalidRequest)?,
                    }
                }
                continue;
            }
            _ => {
                error(None, LegacyError::InvalidRequest)?;
                continue;
            }
        };
        match task {
            Err(e) => error(Some(&id), e)?,
            Ok(pending) => {
                if let Err(e) = replies.try_send((id, pending)) {
                    match e {
                        mpsc::TrySendError::Full((id, _)) => error(Some(&id), LegacyError::Busy)?,
                        mpsc::TrySendError::Disconnected(_) => {
                            return Err(io::ErrorKind::BrokenPipe.into())
                        }
                    }
                }
            }
        }
    }
}

fn main() -> io::Result<()> {
    let invalid = || io::Error::from(io::ErrorKind::InvalidInput);
    let mut args = std::env::args_os().skip(1);
    let mut delivery = false;
    let mut capacity = 8;
    let mut path = None;
    while let Some(arg) = args.next() {
        match arg.to_str() {
            Some("--delivery") => delivery = true,
            Some("--socket") => path = Some(PathBuf::from(args.next().ok_or_else(invalid)?)),
            Some("--capacity") => {
                capacity = args
                    .next()
                    .and_then(|s| s.to_str()?.parse().ok())
                    .ok_or_else(invalid)?
            }
            _ => return Err(invalid()),
        }
    }
    let bridge = LegacyBridge::new(path.ok_or_else(invalid)?, capacity).map_err(|_| invalid())?;
    let (sender, receiver) = mpsc::sync_channel::<(String, Task)>(capacity + 1);
    let consumer = thread::spawn(move || -> io::Result<()> {
        for (id, task) in receiver {
            let response = match task {
                Task::Feedback(f) => f.wait().map(|action| emit(&action)),
                Task::Help(h) if delivery => {
                    h.wait().and_then(|a| a.into_delivery()).map(|d| emit(&d))
                }
                Task::Help(h) => h.wait().map(|action| emit(&action)),
            };
            match response {
                Ok(sent) => sent?,
                Err(err) => error(Some(&id), err)?,
            }
        }
        Ok(())
    });
    run(&bridge, sender)?;
    consumer
        .join()
        .map_err(|_| io::Error::other("falha no consumidor"))?
}
