//! Laboratório local, sem registro de comandos ou conexão com o Discord.
//! Recebe somente o pedido autenticado de feedback, o replay de ping e
//! o controle local legacy.stats. As respostas de cliques podem intercalar
//! as de ping e são correlacionadas por event_id.
#![forbid(unsafe_code)]

use bot::{
    legacy::{FeedbackRequest, LegacyBridge, LegacyError, Pending, MAX_LINE},
    Replay,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{
    io::{self, BufRead, Read, Write},
    path::PathBuf,
    process::ExitCode,
    sync::mpsc,
    thread,
};

#[derive(Deserialize)]
struct Route {
    op: String,
}

fn emit(value: &impl serde::Serialize) -> io::Result<()> {
    let mut output = io::stdout().lock();
    serde_json::to_writer(&mut output, value)?;
    writeln!(output)?;
    output.flush()
}

fn error(id: Option<&str>, err: LegacyError) -> io::Result<()> {
    emit(&json!({"v":1, "event_id":id, "status":"error", "code":err.code()}))
}

fn run(bridge: &LegacyBridge, replies: mpsc::SyncSender<(String, Pending)>) -> io::Result<()> {
    let mut replay = Replay::default();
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
        // Roteie pelos bytes originais. Nem um objeto de ping nem o
        // conteúdo de uma mensagem podem fornecer os campos de feedback.
        match serde_json::from_slice::<Route>(&line)
            .ok()
            .map(|r| r.op)
            .as_deref()
        {
            Some("feedback.resolve_prompt") => {
                let request = match FeedbackRequest::parse(&line) {
                    Ok(request) => request,
                    Err(err) => {
                        error(None, err)?;
                        continue;
                    }
                };
                let id = request.event_id().to_owned();
                match bridge.submit(request) {
                    Ok(pending) => match replies.try_send((id, pending)) {
                        Ok(()) => {}
                        Err(mpsc::TrySendError::Full((id, _))) => {
                            error(Some(&id), LegacyError::Busy)?
                        }
                        Err(mpsc::TrySendError::Disconnected(_)) => {
                            return Err(io::ErrorKind::BrokenPipe.into())
                        }
                    },
                    Err(err) => error(Some(&id), err)?,
                }
            }
            Some("legacy.stats") => {
                let mut stats = json!(bridge.stats());
                stats["op"] = json!("legacy.stats");
                stats["pid"] = json!(std::process::id());
                emit(&stats)?;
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
                        Ok(value) => emit(&value)?,
                        Err(_) => error(None, LegacyError::InvalidRequest)?,
                    }
                }
            }
            _ => error(None, LegacyError::InvalidRequest)?,
        }
    }
}

fn demo() -> io::Result<()> {
    let mut args = std::env::args_os().skip(1);
    let invalid = || io::Error::from(io::ErrorKind::InvalidInput);
    if args.next().as_deref() != Some("--socket".as_ref()) {
        return Err(invalid());
    }
    let path = PathBuf::from(args.next().ok_or_else(invalid)?);
    let capacity = match args.next().as_deref() {
        None => 8,
        Some(name) if name == "--capacity" => args
            .next()
            .and_then(|s| s.to_str()?.parse().ok())
            .ok_or_else(invalid)?,
        _ => return Err(invalid()),
    };
    if args.next().is_some() {
        return Err(invalid());
    }
    let bridge = LegacyBridge::new(path, capacity).map_err(|_| invalid())?;
    let (sender, receiver) = mpsc::sync_channel::<(String, Pending)>(capacity + 1);
    let consumer = thread::spawn(move || -> io::Result<()> {
        for (id, pending) in receiver {
            match pending.wait() {
                Ok(action) => emit(&action)?,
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

fn main() -> ExitCode {
    match demo() {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => {
            eprintln!("Uso local: legacy_feedback --socket PATH [--capacity 8] < eventos.ndjson");
            ExitCode::FAILURE
        }
    }
}
