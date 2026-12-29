//! Uma sessão de laboratório com MongoDB. O replay sem banco continua em bot.
#![forbid(unsafe_code)]

use guild_source::{BotSession, MongoSource};
use serde::de::{Error, MapAccess, Visitor};
use serde_json::{Map, Value};
use std::{
    env, fmt,
    io::{self, BufRead, Read, Write},
    num::NonZeroU16,
    process::ExitCode,
    sync::mpsc::{self, SyncSender},
    thread,
};

// Mesmos limites do protocolo bot --replay, contando delimitadores.
const MAX_LINE: usize = 256 * 1024;
const MAX_SESSION: usize = 16 * 1024 * 1024;

fn parse_port() -> Option<NonZeroU16> {
    let mut args = env::args_os().skip(1);
    if args.next()? != "--port" {
        return None;
    }
    let raw = args.next()?;
    let port = raw.to_str()?;
    if args.next().is_some() || !port.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    port.parse().ok()
}

// Desserializar diretamente em Value apagaria um segundo op ou guild_id.
struct Envelope;

impl<'de> Visitor<'de> for Envelope {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("um evento com chaves únicas")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Value, A::Error> {
        let mut fields = Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if fields.contains_key(&key) {
                return Err(A::Error::custom("chave duplicada no evento"));
            }
            fields.insert(key, map.next_value()?);
        }
        Ok(Value::Object(fields))
    }
}

fn decode(line: &[u8]) -> serde_json::Result<Value> {
    use serde::Deserializer;
    let mut input = serde_json::Deserializer::from_slice(line);
    let event = input.deserialize_map(Envelope)?;
    input.end()?;
    Ok(event)
}

fn receive(mut input: impl BufRead, sender: SyncSender<Vec<u8>>) -> io::Result<()> {
    let mut left = MAX_SESSION;
    loop {
        let mut line = Vec::new();
        let limit = left.min(MAX_LINE);
        let size = (&mut input)
            .take((limit + 1) as u64)
            .read_until(b'\n', &mut line)?;
        if size == 0 {
            return Ok(());
        }
        if size > limit {
            return Err(io::ErrorKind::InvalidData.into());
        }
        left -= size;
        if sender.send(line).is_err() {
            return Ok(());
        }
    }
}

fn run(port: NonZeroU16) -> io::Result<()> {
    // A entrada continua lendo enquanto o trabalhador aguarda o driver
    // síncrono. A fila limita o uso de memória e mantém a ordem das decisões.
    let (send, incoming) = mpsc::sync_channel(4);
    let reader = thread::Builder::new()
        .name("ndjson".into())
        .spawn(move || receive(io::stdin().lock(), send))?;

    // Esta thread é a única dona do cliente e da fila de voz. Não chamar
    // o driver síncrono dentro de uma tarefa do runtime assíncrono.
    let source = MongoSource::loopback(port).map_err(io::Error::other)?;
    let mut session = BotSession::new(source);
    let mut output = io::stdout().lock();
    for line in incoming {
        let reply = decode(&line)
            .and_then(|event| session.step(event))
            .map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
        serde_json::to_writer(&mut output, &reply).map_err(io::Error::other)?;
        writeln!(output)?;
        output.flush()?;
    }
    reader
        .join()
        .map_err(|_| io::Error::other("falha na entrada"))?
}

fn main() -> ExitCode {
    let Some(port) = parse_port() else {
        eprintln!("Uso: bot-mongo --port PORTA < eventos.ndjson");
        return ExitCode::from(2);
    };
    if run(port).is_err() {
        eprintln!("Sessão interrompida. Confira as operações, o formato NDJSON e os limites.");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
