//! One local owner per bot/guild. A claim is a replay barrier, never an
//! assertion that audio actually reached the mixer or an external listener.
use osaka_music::protocol::Scope;
use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Write};
use std::path::Path;

pub(super) struct Fence {
    journal: File,
    previous: HashSet<String>,
}

fn damaged() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "incomplete worker journal")
}

impl Fence {
    pub fn acquire(dir: &Path, scope: Scope, generation: u64) -> io::Result<Self> {
        fs::create_dir_all(dir)?;
        let path = dir.join(format!("{}-{}.log", scope.bot_id, scope.guild_id));
        let mut journal = File::options()
            .create(true)
            .append(true)
            .read(true)
            .open(path)?;
        journal.try_lock().map_err(io::Error::from)?;
        let mut previous = HashSet::new();
        let mut last = 0;
        let mut reader = BufReader::new(&journal);
        let mut line = String::new();
        while reader.read_line(&mut line)? != 0 {
            let record = line.strip_suffix('\n').ok_or_else(damaged)?;
            if let Some(epoch) = record.strip_prefix("generation ") {
                let next = epoch.parse::<u64>().map_err(|_| damaged())?;
                if next <= last {
                    return Err(damaged());
                }
                last = next;
            } else if let Some(id) = record.strip_prefix("request ") {
                if last == 0 || id.is_empty() || id.chars().any(char::is_whitespace) {
                    return Err(damaged());
                }
                previous.insert(id.to_owned());
            } else {
                return Err(damaged());
            }
            line.clear();
        }
        if generation <= last {
            return Err(io::Error::other(
                "generation must increase after process exit",
            ));
        }
        writeln!(journal, "generation {generation}")?;
        journal.sync_all()?;
        File::open(dir)?.sync_all()?;
        Ok(Self { journal, previous })
    }

    pub fn blocked(&self, id: &str) -> bool {
        self.previous.contains(id)
    }

    /// IDs were validated by Request::decode_at and contain no whitespace.
    /// Commit before opening a reader. On failure the session must stop.
    pub fn claim(&mut self, id: &str) -> io::Result<()> {
        writeln!(self.journal, "request {id}")?;
        self.journal.sync_data()
    }
}
