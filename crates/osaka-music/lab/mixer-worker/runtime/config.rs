use osaka_music::{mixer::FRAME_MS, protocol::Origin};
use std::{env, io, path::PathBuf};

pub(super) struct Config {
    pub state: PathBuf,
    pub capture: Option<PathBuf>,
    pub origin: Origin,
    pub bot: u64,
    pub guilds: Vec<u64>,
    pub duck: f64,
    pub manual: bool,
    pub ready: bool,
    pub start_ms: u64,
    pub limit: Option<u64>,
}

fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, "expected --state DIR --generation N [--bot N] [--guild N ...] [--worker ID] [--duck 0..1] [--capture DIR] [--manual] [--ready] [--start-ms N] [--limit N]")
}

impl Config {
    pub fn parse() -> io::Result<Self> {
        let mut args = env::args().skip(1);
        let mut state = None;
        let mut capture = None;
        let mut generation = 0;
        let mut worker_id = "w1".to_owned();
        let mut bot = 41;
        let mut guilds = Vec::new();
        let mut duck = 1.0;
        let mut manual = false;
        let mut ready = false;
        let mut start_ms = FRAME_MS;
        let mut limit = None;
        while let Some(flag) = args.next() {
            if flag == "--ready" {
                ready = true;
                continue;
            }
            if flag == "--manual" {
                manual = true;
                continue;
            }
            let value = args.next().ok_or_else(invalid)?;
            let number = || {
                value
                    .parse::<u64>()
                    .ok()
                    .filter(|&n| n > 0)
                    .ok_or_else(invalid)
            };
            match flag.as_str() {
                "--state" if state.is_none() => state = Some(PathBuf::from(value)),
                "--capture" => capture = Some(PathBuf::from(value)),
                "--generation" if generation == 0 => generation = number()?,
                "--worker" => worker_id = value,
                "--bot" => bot = number()?,
                "--guild" => {
                    let id = number()?;
                    if guilds.contains(&id) {
                        return Err(invalid());
                    }
                    guilds.push(id);
                }
                "--duck" => duck = value.parse().map_err(|_| invalid())?,
                "--start-ms" => start_ms = number()?,
                "--limit" => limit = Some(number()?),
                _ => return Err(invalid()),
            }
        }
        if generation == 0
            || !(0.0..=1.0).contains(&duck)
            || !start_ms.is_multiple_of(FRAME_MS)
            || worker_id.is_empty()
            || worker_id
                .chars()
                .any(|c| c.is_control() || c.is_whitespace())
        {
            return Err(invalid());
        }
        if guilds.is_empty() {
            guilds.push(42);
        }
        Ok(Self {
            state: state.ok_or_else(invalid)?,
            capture,
            origin: Origin {
                worker_id,
                generation,
            },
            bot,
            guilds,
            duck,
            manual,
            ready,
            start_ms,
            limit,
        })
    }
}
