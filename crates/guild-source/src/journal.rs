//! Diário local de recibos da #56. O receptor só oferece operações à fila.
//! O ACK de um lote sai após sync_all. Uma falha de escrita ou de validação
//! encerra o gravador. Não há retomada automática de efeitos incertos.
//!
//! Um diretório exclusivo contém um marcador com trava, a imagem vigente e,
//! durante a compactação, sua substituta. A troca atômica só acontece depois
//! de incorporar à cópia as operações admitidas durante a compactação.

use bot::receipts::{Window, CAPACITY};
use std::{
    fs::{self, File},
    io::{self, ErrorKind, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    sync::mpsc::{self, Receiver, Sender, SyncSender, TrySendError},
    thread::{self, JoinHandle},
};

const WAL: &str = "receipts.wal";
const LOCK: &str = "receipts.lock";
const NEXT: &str = "receipts.next";
const QUEUE: usize = 256;
const BATCH: usize = 64;
const COMPACT: usize = CAPACITY;
const TAIL: usize = 1024;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum State {
    Pending,
    Done,
    /// O processo anterior registrou admissão sem conclusão durável.
    Uncertain,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Record {
    pub event: u64,
    pub signature: u64,
    /// Instante da operação, em milissegundos, em ordem não decrescente.
    pub at_ms: u64,
    pub state: State,
}

type Request = (Record, Sender<io::Result<()>>);

pub struct Journal {
    input: Option<SyncSender<Request>>,
    worker: Option<JoinHandle<io::Result<()>>>,
    _lock: File,
    floor: u64,
    latest_ms: u64,
}

impl Journal {
    /// Abrir antes do laço do Gateway. A lista retornada já está em ordem
    /// de conclusão para Window::restore, inclusive os eventos incertos.
    pub fn open(dir: &Path) -> io::Result<(Self, Vec<Record>)> {
        let (lock, fresh) = lock(dir)?;
        let mut image = if fresh {
            Image::default()
        } else {
            let file = File::open(dir.join(WAL))?;
            let mut bytes = Vec::new();
            file.take(MAX_BYTES as u64 + 1).read_to_end(&mut bytes)?;
            Image::decode(&bytes)?
        };
        image.recover();
        let records = image.records();
        let floor = image.window.floor();
        let latest_ms = image.latest;
        // Uma cópia que não chegou ao rename nunca é a fonte de verdade.
        if dir.join(NEXT).try_exists()? {
            fs::remove_file(dir.join(NEXT))?;
        }
        let log = Log::snapshot(dir, floor, latest_ms, &records)?;
        install(dir)?;
        let writer = Writer {
            dir: dir.into(),
            image,
            log,
            rotation: None,
        };
        Ok((Self::start(lock, writer)?, records))
    }

    fn start(lock: File, writer: Writer) -> io::Result<Self> {
        let floor = writer.image.window.floor();
        let latest_ms = writer.image.latest;
        let (input, requests) = mpsc::sync_channel(QUEUE);
        let worker = thread::Builder::new()
            .name("receipts".into())
            .spawn(move || writer.run(requests))?;
        Ok(Self {
            input: Some(input),
            worker: Some(worker),
            _lock: lock,
            floor,
            latest_ms,
        })
    }

    /// Piso da imagem devolvida por open, não uma consulta ao gravador.
    pub fn floor(&self) -> u64 {
        self.floor
    }

    /// Último instante da imagem devolvida por open.
    pub fn latest_ms(&self) -> u64 {
        self.latest_ms
    }

    /// WouldBlock recusa a admissão imediatamente. Abandonar o receptor de
    /// resposta não cancela uma gravação já aceita.
    pub fn try_append(&self, record: Record) -> io::Result<Receiver<io::Result<()>>> {
        if record.event == 0 || record.state == State::Uncertain {
            return Err(ErrorKind::InvalidInput.into());
        }
        let (tx, rx) = mpsc::channel();
        self.input
            .as_ref()
            .unwrap()
            .try_send((record, tx))
            .map_err(|e| match e {
                TrySendError::Full(_) => ErrorKind::WouldBlock,
                TrySendError::Disconnected(_) => ErrorKind::BrokenPipe,
            })?;
        Ok(rx)
    }

    /// Drena a fila e comunica a falha final. Usar fora do laço do Gateway.
    pub fn close(mut self) -> io::Result<()> {
        self.drain()
    }

    fn drain(&mut self) -> io::Result<()> {
        self.input.take();
        match self.worker.take() {
            Some(worker) => join(worker),
            None => Ok(()),
        }
    }
}

impl Drop for Journal {
    fn drop(&mut self) {
        let _ = self.drain();
    }
}

fn invalid() -> io::Error {
    io::Error::new(ErrorKind::InvalidData, "diário de recibos inválido")
}

fn join<T>(worker: JoinHandle<io::Result<T>>) -> io::Result<T> {
    worker
        .join()
        .map_err(|_| io::Error::other("falha no gravador de recibos"))?
}

// A trava fica num arquivo estável, nunca no inode substituído pelo rename.
// Não interpretar a perda isolada do marcador ou do WAL como primeiro uso.
fn lock(dir: &Path) -> io::Result<(File, bool)> {
    if !dir.try_exists()? {
        fs::create_dir(dir)?;
        let parent = dir
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        File::open(parent)?.sync_all()?;
    }
    if !dir.symlink_metadata()?.is_dir() {
        return Err(invalid());
    }
    let mut fresh = true;
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        if !entry.file_type()?.is_file()
            || !matches!(entry.file_name().to_str(), Some(LOCK | WAL | NEXT))
        {
            return Err(invalid());
        }
        fresh = false;
    }
    let mut file = File::options()
        .read(true)
        .write(true)
        .create_new(fresh)
        .open(dir.join(LOCK))?;
    file.try_lock().map_err(io::Error::from)?;
    if fresh {
        file.write_all(MAGIC)?;
        file.sync_all()?;
    } else {
        let mut marker = [0; 8];
        if file.metadata()?.len() != 8 || file.read_exact(&mut marker).is_err() || &marker != MAGIC
        {
            return Err(invalid());
        }
    }
    Ok((file, fresh))
}

fn install(dir: &Path) -> io::Result<()> {
    fs::rename(dir.join(NEXT), dir.join(WAL))?;
    File::open(dir)?.sync_all()
}

// Palavras u64 little-endian. Cabeçalho, imagem compactada, operações e rodapé.
// O zero do rodapé é proibido como ID. Um corte na fronteira de registros
// não transforma um prefixo intacto em diário completo.
const MAGIC: &[u8; 8] = b"OSAKAW01";
const HEADER: usize = 32;
const FRAME: usize = 32;
const FOOTER: usize = 16;
const MAX_BYTES: usize = HEADER + FRAME * (CAPACITY + COMPACT + BATCH + TAIL) + FOOTER;

// FNV-1a detecta alterações acidentais. Não autentica o arquivo.
pub(crate) const SEED: u64 = 0xcbf29ce484222325;
pub(crate) fn checksum(seed: u64, bytes: &[u8]) -> u64 {
    bytes
        .iter()
        .fold(seed, |h, b| (h ^ u64::from(*b)).wrapping_mul(0x100000001b3))
}

fn word(bytes: &[u8], index: usize) -> u64 {
    u64::from_le_bytes(bytes[8 * index..8 * (index + 1)].try_into().unwrap())
}

#[derive(Default)]
struct Image {
    window: Window<Record>,
    latest: u64,
}

impl Image {
    fn records(&self) -> Vec<Record> {
        self.window.records().map(|(_, r, _)| *r).collect()
    }

    fn apply(&mut self, r: Record) -> io::Result<()> {
        if r.event == 0 || r.at_ms < self.latest {
            return Err(invalid());
        }
        match r.state {
            State::Pending => self
                .window
                .admit(r.event, r, r.at_ms)
                .map_err(|_| invalid())?,
            State::Done => {
                let prior = self.window.get(r.event).ok_or_else(invalid)?;
                if prior.signature != r.signature || !self.window.complete(r.event, r.at_ms) {
                    return Err(invalid());
                }
                *self.window.get_mut(r.event).unwrap() = r;
            }
            State::Uncertain => return Err(invalid()),
        }
        self.latest = r.at_ms;
        Ok(())
    }

    fn recover(&mut self) {
        for mut r in self.records() {
            if r.state == State::Pending {
                r.state = State::Uncertain;
                r.at_ms = self.latest;
                self.window.complete(r.event, self.latest);
                *self.window.get_mut(r.event).unwrap() = r;
            }
        }
    }

    fn decode(bytes: &[u8]) -> io::Result<Self> {
        if !(HEADER + FOOTER..=MAX_BYTES).contains(&bytes.len())
            || !(bytes.len() - HEADER - FOOTER).is_multiple_of(FRAME)
            || &bytes[..8] != MAGIC
        {
            return Err(invalid());
        }
        let (body, footer) = bytes.split_at(bytes.len() - FOOTER);
        if word(footer, 0) != 0 || word(footer, 1) != checksum(SEED, body) {
            return Err(invalid());
        }
        let floor = word(body, 1);
        let latest = word(body, 2);
        let count = word(body, 3);
        if count > CAPACITY as u64 || count > ((body.len() - HEADER) / FRAME) as u64 {
            return Err(invalid());
        }
        let mut frames = body[HEADER..].as_chunks::<FRAME>().0.iter().map(|frame| {
            let state = match word(frame, 3) {
                1 => State::Pending,
                2 => State::Done,
                3 => State::Uncertain,
                _ => return Err(invalid()),
            };
            Ok(Record {
                event: word(frame, 0),
                signature: word(frame, 1),
                at_ms: word(frame, 2),
                state,
            })
        });
        let mut snapshot = Vec::with_capacity(count as usize);
        for frame in frames.by_ref().take(count as usize) {
            let r = frame?;
            if r.event == 0 || r.at_ms > latest {
                return Err(invalid());
            }
            let done = (r.state != State::Pending).then_some(r.at_ms);
            snapshot.push((r.event, r, done));
        }
        let window = Window::restore(floor, snapshot).map_err(|_| invalid())?;
        let mut image = Image { window, latest };
        for frame in frames {
            image.apply(frame?)?;
        }
        Ok(image)
    }
}

struct Log {
    file: File,
    sum: u64,
    operations: usize,
}

impl Log {
    fn snapshot(dir: &Path, floor: u64, latest: u64, records: &[Record]) -> io::Result<Self> {
        let file = File::create_new(dir.join(NEXT))?;
        let mut header = MAGIC.to_vec();
        for field in [floor, latest, records.len() as u64] {
            header.extend(field.to_le_bytes());
        }
        let mut log = Self {
            file,
            sum: SEED,
            operations: 0,
        };
        log.write(header, records)?;
        Ok(log)
    }

    fn append(&mut self, records: &[Record]) -> io::Result<()> {
        self.file.seek(SeekFrom::End(-(FOOTER as i64)))?;
        self.write(Vec::new(), records)?;
        self.operations += records.len();
        Ok(())
    }

    fn write(&mut self, mut bytes: Vec<u8>, records: &[Record]) -> io::Result<()> {
        bytes.reserve(FRAME * records.len() + FOOTER);
        for r in records {
            let tag = match r.state {
                State::Pending => 1,
                State::Done => 2,
                State::Uncertain => 3,
            };
            for field in [r.event, r.signature, r.at_ms, tag] {
                bytes.extend(field.to_le_bytes());
            }
        }
        self.sum = checksum(self.sum, &bytes);
        bytes.extend(0_u64.to_le_bytes());
        bytes.extend(self.sum.to_le_bytes());
        self.file.write_all(&bytes)?;
        self.file.sync_all()
    }
}

struct Rotation {
    copy: JoinHandle<io::Result<Log>>,
    tail: Vec<Record>,
}

struct Writer {
    dir: PathBuf,
    image: Image,
    log: Log,
    rotation: Option<Rotation>,
}

impl Writer {
    fn run(mut self, requests: Receiver<Request>) -> io::Result<()> {
        while let Ok(first) = requests.recv() {
            let mut batch = vec![first];
            batch.extend(requests.try_iter().take(BATCH - 1));
            let records: Vec<_> = batch.iter().map(|(r, _)| *r).collect();
            let result = self.append(&records);
            for (_, response) in batch {
                let ack = result.as_ref().map(|_| ()).map_err(|e| e.kind().into());
                let _ = response.send(ack);
            }
            result?;
        }
        self.install_copy()
    }

    fn append(&mut self, records: &[Record]) -> io::Result<()> {
        if self
            .rotation
            .as_ref()
            .is_some_and(|r| r.copy.is_finished() || r.tail.len() + records.len() > TAIL)
        {
            self.install_copy()?;
        }
        for r in records {
            self.image.apply(*r)?;
        }
        self.log.append(records)?;
        if let Some(rotation) = &mut self.rotation {
            // O WAL original continua durável enquanto a cópia está em curso.
            rotation.tail.extend_from_slice(records);
        } else if self.log.operations >= COMPACT {
            let dir = self.dir.clone();
            let floor = self.image.window.floor();
            let latest = self.image.latest;
            let snapshot = self.image.records();
            let copy = thread::Builder::new()
                .name("receipts-copy".into())
                .spawn(move || Log::snapshot(&dir, floor, latest, &snapshot))?;
            self.rotation = Some(Rotation {
                copy,
                tail: Vec::new(),
            });
        }
        Ok(())
    }

    fn install_copy(&mut self) -> io::Result<()> {
        if let Some(rotation) = self.rotation.take() {
            let mut replacement = join(rotation.copy)?;
            if !rotation.tail.is_empty() {
                replacement.append(&rotation.tail)?;
            }
            install(&self.dir)?;
            self.log = replacement;
        }
        Ok(())
    }
}

impl Drop for Writer {
    fn drop(&mut self) {
        // Também em caso de falha, não libere a trava com uma cópia em curso.
        if let Some(rotation) = self.rotation.take() {
            let _ = rotation.copy.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn a_stalled_copy_allows_new_commits_then_applies_backpressure() -> io::Result<()> {
        let dir = std::env::temp_dir().join(format!("wal-copy-{}", std::process::id()));
        fs::create_dir(&dir)?;
        let (lock, _) = lock(&dir)?;
        let first = Record {
            event: 1,
            signature: 11,
            at_ms: 1,
            state: State::Pending,
        };
        let mut image = Image::default();
        image.apply(first)?;
        let log = Log::snapshot(&dir, 0, 1, &[first])?;
        install(&dir)?;

        // Suspenda só a cópia. O mesmo gravador precisa continuar confirmando
        // o sufixo no WAL antigo até chegar ao limite declarado.
        let timeout = Duration::from_secs(5);
        let (resume, gate) = mpsc::channel();
        let path = dir.clone();
        let copy = thread::spawn(move || {
            gate.recv_timeout(timeout).unwrap();
            Log::snapshot(&path, 0, 1, &[first])
        });
        let writer = Writer {
            dir: dir.clone(),
            image,
            log,
            rotation: Some(Rotation {
                copy,
                tail: Vec::new(),
            }),
        };
        let journal = Journal::start(lock, writer)?;
        let mut responses = Vec::new();
        for i in 0..TAIL {
            let event = (i / 2 + 2) as u64;
            let state = if i % 2 == 0 {
                State::Pending
            } else {
                State::Done
            };
            responses.push(journal.try_append(Record {
                event,
                state,
                ..first
            })?);
            if responses.len() == BATCH {
                for response in responses.drain(..) {
                    response.recv_timeout(timeout).unwrap()?;
                }
            }
        }
        let durable = Image::decode(&fs::read(dir.join(WAL))?)?;
        assert_eq!(durable.window.len(), TAIL / 2 + 1);
        assert!(durable.window.is_pending(1));
        assert!(!durable.window.is_pending(2));

        for i in 0..=QUEUE + BATCH {
            match journal.try_append(Record {
                event: 10_000 + i as u64,
                ..first
            }) {
                Ok(ack) => responses.push(ack),
                Err(err) if err.kind() == ErrorKind::WouldBlock => break,
                Err(err) => return Err(err),
            }
        }
        let admitted = responses.len();
        assert!((QUEUE..=QUEUE + BATCH).contains(&admitted));
        resume.send(()).unwrap();
        for response in responses {
            response.recv_timeout(timeout).unwrap()?;
        }
        let done = Record {
            state: State::Done,
            at_ms: 2,
            ..first
        };
        journal.try_append(done)?.recv_timeout(timeout).unwrap()?;
        journal.close()?;

        let (journal, records) = Journal::open(&dir)?;
        assert_eq!(records.len(), TAIL / 2 + 1 + admitted);
        assert_eq!(records[TAIL / 2], done);
        assert_eq!(
            records
                .iter()
                .filter(|r| r.state == State::Uncertain)
                .count(),
            admitted
        );
        journal.close()?;
        fs::remove_dir_all(&dir)
    }
}
