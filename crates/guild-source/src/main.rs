//! Exporta somente observe e refresh. Uma reconfirmação não é um evento JSON.
#![forbid(unsafe_code)]

use guild_source::{replay_event, MongoSource, ReplayOp, Source};
use osaka_store::GuildId;
use std::{
    env,
    error::Error,
    io::{self, Write},
    num::NonZeroU16,
};

const USAGE: &str = "uso: guild-source --port PORTA observe|refresh GUILD_ID";
const MAX_LINE: usize = 256 * 1024;

fn parse(args: &[String]) -> Result<(NonZeroU16, ReplayOp, GuildId), &'static str> {
    let [flag, port, op, id] = args else {
        return Err(USAGE);
    };
    if flag != "--port" || !port.bytes().all(|b| b.is_ascii_digit()) {
        return Err(USAGE);
    }
    let op = match op.as_str() {
        "observe" => ReplayOp::Observe,
        "refresh" => ReplayOp::Refresh,
        _ => return Err(USAGE),
    };
    let id: GuildId = id.parse().map_err(|_| USAGE)?;
    id.to_bson_long().map_err(|_| USAGE)?;
    Ok((port.parse().map_err(|_| USAGE)?, op, id))
}

fn main() -> Result<(), Box<dyn Error>> {
    let (port, op, id) = parse(&env::args().skip(1).collect::<Vec<_>>())?;
    let rows = MongoSource::loopback(port)?.fetch(id)?;
    let mut line = serde_json::to_vec(&replay_event(id, op, rows))?;
    line.push(b'\n');
    if line.len() > MAX_LINE {
        return Err("evento excede o limite de bot --replay".into());
    }
    io::stdout().lock().write_all(&line)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_uris_untrusted_confirmation_and_noncanonical_ids() {
        for input in [
            ["--port", "mongodb://localhost/lab", "observe", "1"],
            ["--uri", "27017", "observe", "1"],
            ["--port", "0", "observe", "1"],
            ["--port", "65536", "observe", "1"],
            ["--port", "27017", "reconfirm", "1"],
            ["--port", "27017", "observe", "01"],
            ["--port", "27017", "observe", "9223372036854775808"],
        ] {
            assert!(parse(&input.map(String::from)).is_err());
        }
    }
}
