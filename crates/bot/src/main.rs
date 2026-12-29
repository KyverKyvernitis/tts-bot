//! Laboratório sem rede. Só lê um fluxo explícito de eventos sintéticos.
#![forbid(unsafe_code)]

use bot::Replay;
use std::io::{self, BufRead, Read, Write};
use std::process::ExitCode;

const MAX_LINE: usize = 256 * 1024;
const MAX_REPLAY: usize = 16 * 1024 * 1024;

fn run(mut input: impl BufRead, mut output: impl Write) -> io::Result<()> {
    let mut replay = Replay::default();
    let mut line = Vec::new();
    let mut remaining = MAX_REPLAY;
    loop {
        line.clear();
        let limit = remaining.min(MAX_LINE);
        let size = (&mut input)
            .take((limit + 1) as u64)
            .read_until(b'\n', &mut line)?;
        if size == 0 {
            return Ok(());
        }
        if size > limit {
            return Err(io::ErrorKind::InvalidData.into());
        }
        remaining -= size;
        // Uma linha truncada pode esconder uma desativação. Não continuar
        // com os eventos seguintes se não for possível interpretar o JSON.
        let event = serde_json::from_slice(&line)
            .map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
        let reply = replay
            .step(event)
            .map_err(|_| io::Error::from(io::ErrorKind::InvalidData))?;
        serde_json::to_writer(&mut output, &reply).map_err(io::Error::other)?;
        writeln!(output)?;
        output.flush()?;
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1);
    if args.next().as_deref() != Some(std::ffi::OsStr::new("--replay")) || args.next().is_some() {
        eprintln!("Uso: bot --replay < eventos.ndjson");
        return ExitCode::from(2);
    }
    match run(io::stdin().lock(), io::stdout().lock()) {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => {
            eprintln!("Ensaio interrompido. Verifique o fluxo NDJSON e os limites de entrada.");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stops_before_any_following_command_on_broken_input() {
        for mut bytes in [b"{\n".to_vec(), vec![b' '; MAX_LINE + 1]] {
            bytes.extend_from_slice(b"{\"guild_id\":1,\"op\":\"status\"}\n");
            let mut out = Vec::new();
            assert!(run(bytes.as_slice(), &mut out).is_err());
            assert!(out.is_empty());
        }
    }
}
