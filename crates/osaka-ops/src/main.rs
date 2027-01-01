//! Uma amostra local de memória. Não altera o host nem o serviço.

#![forbid(unsafe_code)]

use serde_json::{json, Value};
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

const USAGE: &str =
    "osaka-ops [--guilds N] [--active-voice N] [--meminfo ARQUIVO] [--cgroup DIRETÓRIO]";
type Reading<T> = Result<T, &'static str>;

#[derive(Default)]
struct Options {
    guilds: Option<u64>,
    active_voice: Option<u64>,
    meminfo: Option<PathBuf>,
    cgroup: Option<PathBuf>,
}

fn decimal(text: &str) -> Reading<u64> {
    if !text.bytes().all(|b| b.is_ascii_digit()) {
        return Err("invalid");
    }
    text.parse().map_err(|_| "invalid")
}

fn parse(args: &[OsString]) -> Option<Options> {
    let mut opt = Options::default();
    for pair in args.chunks(2) {
        let flag = pair[0].to_str()?;
        let value = pair.get(1)?.to_str()?;
        if value.is_empty() || value.starts_with('-') {
            return None;
        }
        match flag {
            "--guilds" if opt.guilds.is_none() => opt.guilds = Some(decimal(value).ok()?),
            "--active-voice" if opt.active_voice.is_none() => {
                opt.active_voice = Some(decimal(value).ok()?)
            }
            "--meminfo" if opt.meminfo.is_none() => opt.meminfo = Some(value.into()),
            "--cgroup" if opt.cgroup.is_none() => opt.cgroup = Some(value.into()),
            _ => return None,
        }
    }
    if let (Some(guilds), Some(active)) = (opt.guilds, opt.active_voice) {
        if active > guilds {
            return None;
        }
    }
    Some(opt)
}

fn read_file(path: &Path) -> Reading<String> {
    fn reason(error: io::Error) -> &'static str {
        match error.kind() {
            io::ErrorKind::NotFound => "missing",
            io::ErrorKind::PermissionDenied => "denied",
            io::ErrorKind::InvalidData => "invalid",
            _ => "unreadable",
        }
    }
    const LIMIT: u64 = 64 * 1024;
    let mut text = String::new();
    File::open(path)
        .map_err(reason)?
        .take(LIMIT + 1)
        .read_to_string(&mut text)
        .map_err(reason)?;
    if text.len() as u64 > LIMIT {
        return Err("too_large");
    }
    Ok(text)
}

fn observe<T>(name: &str, result: Reading<T>, warnings: &mut Vec<String>) -> Option<T> {
    match result {
        Ok(value) => Some(value),
        Err(reason) => {
            warnings.push(format!("{name}.{reason}"));
            None
        }
    }
}

// Em meminfo os valores vêm em KiB com sufixo kB. Em memory.events são contagens.
fn metric(text: &str, field: &str, kib: bool) -> Reading<u64> {
    let mut rows = text.lines().filter_map(|line| {
        let mut parts = line.split_ascii_whitespace();
        (parts.next() == Some(field)).then_some(parts)
    });
    let mut parts = rows.next().ok_or("missing")?;
    if rows.next().is_some() {
        return Err("duplicate");
    }
    let value = decimal(parts.next().ok_or("invalid")?)?;
    if kib && parts.next() != Some("kB") {
        return Err("invalid_unit");
    }
    if parts.next().is_some() {
        return Err("invalid");
    }
    value.checked_mul(if kib { 1024 } else { 1 }).ok_or("overflow")
}

fn host(text: &str, warnings: &mut Vec<String>) -> Value {
    let mut read = |field: &str, upper: Option<u64>| {
        let result = metric(text, field, true).and_then(|value| {
            if (field == "MemTotal:" && value == 0) || upper.is_some_and(|max| value > max) {
                Err("out_of_range")
            } else {
                Ok(value)
            }
        });
        observe(field.trim_end_matches(':'), result, warnings)
    };
    let total = read("MemTotal:", None);
    let available = read("MemAvailable:", total);
    let swap = read("SwapTotal:", None);
    let free = read("SwapFree:", swap);
    json!({
        "mem_total_bytes": total,
        "mem_available_bytes": available,
        "swap_total_bytes": swap,
        "swap_free_bytes": free,
        "swap_used_bytes": swap.zip(free).map(|(s, f)| s - f)
    })
}

fn cgroup(dir: &Path, load: &impl Fn(&Path) -> Reading<String>, warnings: &mut Vec<String>) -> Value {
    let mut group = json!({});
    for name in [
        "memory.current",
        "memory.peak",
        "memory.max",
        "memory.swap.current",
        "memory.swap.max",
    ] {
        let result = load(&dir.join(name)).and_then(|data| match data.trim() {
            "max" if name.ends_with(".max") => Ok(json!("max")),
            raw => decimal(raw).map(Value::from),
        });
        group[name] = observe(name, result, warnings).unwrap_or(Value::Null);
    }
    let events = observe("memory.events", load(&dir.join("memory.events")), warnings);
    group["memory.events"] = Value::Null;
    if let Some(text) = events {
        let mut counts = json!({});
        for field in ["low", "high", "max", "oom", "oom_kill"] {
            let key = format!("memory.events.{field}");
            counts[field] = json!(observe(&key, metric(&text, field, false), warnings));
        }
        group["memory.events"] = counts;
    }
    group
}

fn sample(opt: &Options, load: impl Fn(&Path) -> Reading<String>) -> (Value, bool) {
    let mut warnings = Vec::new();
    let path = opt.meminfo.as_deref().unwrap_or(Path::new("/proc/meminfo"));
    let data = observe("meminfo", load(path), &mut warnings);
    let memory = data.map(|text| host(&text, &mut warnings));
    let mut valid = warnings.is_empty();
    let group = opt.cgroup.as_deref().map(|dir| {
        let values = cgroup(dir, &load, &mut warnings);
        valid &= values["memory.current"].is_u64();
        values
    });
    let report = json!({
        "schema": "osaka-memory-v1",
        "guilds": opt.guilds,
        "active_voice": opt.active_voice,
        "host": memory,
        "cgroup_v2": group,
        "warnings": warnings
    });
    (report, valid)
}

fn main() -> ExitCode {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.len() == 1 && (args[0] == "--help" || args[0] == "-h") {
        println!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    let Some(opt) = parse(&args) else {
        eprintln!("Argumentos inválidos. Uso de {USAGE}");
        return ExitCode::from(2);
    };
    let (report, valid) = sample(&opt, read_file);
    println!("{report}");
    ExitCode::from(u8::from(!valid))
}

#[cfg(test)]
mod tests;
