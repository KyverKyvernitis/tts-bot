//! The blocking ends of the control channel run independently of rendering.
//! No responder may queue unbounded output or retry a dispatched operation.

use osaka_music::worker::control::{Error, MAX_CONTROL_BYTES};
use std::fs::File;
use std::io::{self, BufRead, BufReader, Read, Write};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender, TrySendError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const CAPACITY: usize = 4;
const RETRY: Duration = Duration::from_millis(1);
// Once stdin has ended, a peer which never reads stdout cannot keep the
// process alive indefinitely. Missing confirmations remain uncertain.
const DRAIN: Duration = Duration::from_secs(1);
// A full input queue can hide EOF from the reader while output is stuck.
// Limit a continuous stall, never the time between incoming commands.
const STALL: Duration = Duration::from_secs(3);

type Packet = Result<Vec<u8>, Error>;

pub enum Event {
    Request(Packet),
    Idle,
    Eof,
}

// Buffer only the first MAX_CONTROL_BYTES bytes. An overlong line still
// owns its entire suffix, even if that suffix looks like another command.
fn read_packet(input: &mut impl BufRead) -> io::Result<Option<Packet>> {
    let mut data = Vec::new();
    let mut overflow = false;
    loop {
        let bytes = match input.fill_buf() {
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            other => other?,
        };
        if bytes.is_empty() {
            return Ok((overflow || !data.is_empty()).then_some(Err(Error::Invalid)));
        }
        let lf = bytes.iter().position(|b| *b == b'\n');
        let len = lf.unwrap_or(bytes.len());
        overflow |= len > MAX_CONTROL_BYTES - data.len();
        if !overflow {
            data.extend_from_slice(&bytes[..len]);
        }
        input.consume(len + usize::from(lf.is_some()));
        if lf.is_some() {
            return Ok(Some(if overflow {
                Err(Error::TooLarge)
            } else if data.is_empty() {
                Err(Error::Invalid)
            } else {
                Ok(data)
            }));
        }
    }
}

fn response(packet: Packet) -> Vec<u8> {
    let status = match packet {
        Ok(bytes) if bytes.len() > MAX_CONTROL_BYTES => "too_large",
        Ok(bytes) if bytes.is_empty() || bytes.contains(&b'\n') => "invalid",
        Ok(mut bytes) => {
            bytes.push(b'\n');
            return bytes;
        }
        Err(Error::Invalid) => "invalid",
        Err(Error::Expired) => "expired",
        Err(Error::TooLarge) => "too_large",
        Err(Error::Offline) => "offline",
        Err(Error::LostReply) => "lost_reply",
        Err(Error::Uncorrelated) => "uncorrelated",
    };
    format!("{{\"ok\":false,\"status\":\"{status}\"}}\n").into_bytes()
}

pub struct Pipe {
    incoming: Receiver<Packet>,
    outgoing: SyncSender<Vec<u8>>,
    writable: Receiver<()>,
    // Reserve one reply slot before accepting another command.
    pending: Option<Vec<u8>>,
    reader: JoinHandle<io::Result<()>>,
    writer: JoinHandle<io::Result<()>>,
    stalled: Option<Instant>,
    eof: bool,
}

fn blocked() -> io::Error {
    io::Error::new(io::ErrorKind::TimedOut, "blocked control replies")
}

fn join(handle: JoinHandle<io::Result<()>>) -> io::Result<()> {
    handle
        .join()
        .map_err(|_| io::Error::other("control thread failed"))?
}

impl Pipe {
    pub fn stdio() -> io::Result<Self> {
        // Own the handles independently. A blocked write never holds the
        // standard library's global stdout lock during process shutdown.
        #[cfg(unix)]
        let (input, output) = {
            use std::os::fd::AsFd;
            (
                File::from(io::stdin().as_fd().try_clone_to_owned()?),
                File::from(io::stdout().as_fd().try_clone_to_owned()?),
            )
        };
        #[cfg(windows)]
        let (input, output) = {
            use std::os::windows::io::AsHandle;
            (
                File::from(io::stdin().as_handle().try_clone_to_owned()?),
                File::from(io::stdout().as_handle().try_clone_to_owned()?),
            )
        };
        Self::open(input, output)
    }

    fn open(
        input: impl Read + Send + 'static,
        mut output: impl Write + Send + 'static,
    ) -> io::Result<Self> {
        let (tx, incoming) = mpsc::sync_channel(CAPACITY);
        let (outgoing, rx) = mpsc::sync_channel::<Vec<u8>>(CAPACITY);
        let (notify, writable) = mpsc::sync_channel(1);
        let writer = thread::Builder::new().name("reply".into()).spawn(move || {
            for bytes in rx {
                // One wakeup suffices. Rendering never waits for write_all.
                let _ = notify.try_send(());
                output.write_all(&bytes)?;
                output.flush()?;
            }
            Ok(())
        })?;
        let reader = thread::Builder::new()
            .name("control".into())
            .spawn(move || {
                let mut input = BufReader::new(input);
                while let Some(frame) = read_packet(&mut input)? {
                    if tx.send(frame).is_err() {
                        break;
                    }
                }
                Ok(())
            })?;
        Ok(Self {
            incoming,
            outgoing,
            writable,
            pending: None,
            reader,
            writer,
            stalled: None,
            eof: false,
        })
    }

    pub fn answer(&mut self, packet: Packet) {
        debug_assert!(self.pending.is_none());
        self.pending = Some(response(packet));
    }

    pub fn poll(&mut self, wait: Duration) -> io::Result<Event> {
        if self.writer.is_finished() {
            return Err(io::ErrorKind::BrokenPipe.into());
        }
        if let Some(reply) = self.pending.take() {
            match self.outgoing.try_send(reply) {
                Ok(()) => self.stalled = None,
                Err(TrySendError::Disconnected(_)) => return Err(io::ErrorKind::BrokenPipe.into()),
                Err(TrySendError::Full(bytes)) => {
                    self.pending = Some(bytes);
                    let limit = if self.reader.is_finished() {
                        DRAIN
                    } else {
                        STALL
                    };
                    let elapsed = self.stalled.get_or_insert_with(Instant::now).elapsed();
                    if elapsed >= limit {
                        return Err(blocked());
                    }
                    let _ = self.writable.recv_timeout(wait.min(limit - elapsed));
                    return Ok(Event::Idle);
                }
            }
        }
        Ok(match self.incoming.recv_timeout(wait) {
            Ok(frame) => Event::Request(frame),
            Err(RecvTimeoutError::Timeout) => Event::Idle,
            Err(RecvTimeoutError::Disconnected) => {
                self.eof = true;
                Event::Eof
            }
        })
    }

    pub fn finish(self) -> io::Result<()> {
        drop(self.incoming);
        drop(self.outgoing);
        // On a failed peer, the other thread can still be blocked in a
        // system call. Nothing in either thread owns the mixer or a child.
        let start = Instant::now();
        while !self.writer.is_finished() {
            if self.pending.is_some() || start.elapsed() >= DRAIN {
                return Err(blocked());
            }
            thread::sleep(RETRY);
        }
        join(self.writer)?;
        if self.eof || self.reader.is_finished() {
            join(self.reader)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn lf_is_excluded_from_the_limit_and_a_long_suffix_stays_on_its_line() {
        let exact = vec![b' '; MAX_CONTROL_BYTES];
        let mut bytes = exact.clone();
        bytes.push(b'\n');
        bytes.extend_from_slice(&exact);
        bytes.extend_from_slice(b" {\"action\":\"skip\"}\n\n{}\r\n{}");
        let mut input = BufReader::with_capacity(7, Cursor::new(bytes));
        assert_eq!(read_packet(&mut input).unwrap(), Some(Ok(exact)));
        assert_eq!(read_packet(&mut input).unwrap(), Some(Err(Error::TooLarge)));
        assert_eq!(read_packet(&mut input).unwrap(), Some(Err(Error::Invalid)));
        assert_eq!(read_packet(&mut input).unwrap(), Some(Ok(b"{}\r".to_vec())));
        assert_eq!(read_packet(&mut input).unwrap(), Some(Err(Error::Invalid)));
        assert_eq!(read_packet(&mut input).unwrap(), None);
    }

    #[test]
    fn each_reply_has_one_lf_including_failures() {
        let invalid = b"{\"ok\":false,\"status\":\"invalid\"}\n";
        let too_large = b"{\"ok\":false,\"status\":\"too_large\"}\n";
        assert_eq!(response(Ok(vec![])), invalid);
        assert_eq!(response(Ok(b"{}\n{}".to_vec())), invalid);
        assert_eq!(response(Ok(vec![0; MAX_CONTROL_BYTES + 1])), too_large);
        assert_eq!(response(Err(Error::TooLarge)), too_large);
        let exact = response(Ok(vec![b' '; MAX_CONTROL_BYTES]));
        assert_eq!(exact.len(), MAX_CONTROL_BYTES + 1);
        assert_eq!(exact.last(), Some(&b'\n'));
    }

    struct Gate {
        first: Option<mpsc::Sender<()>>,
        release: Receiver<()>,
        records: mpsc::Sender<Vec<u8>>,
    }

    impl Write for Gate {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            if let Some(first) = self.first.take() {
                first.send(()).unwrap();
                self.release.recv_timeout(Duration::from_secs(3)).unwrap();
            }
            self.records.send(bytes.to_vec()).unwrap();
            Ok(bytes.len())
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    #[test]
    fn saturated_writer_keeps_the_clock_free_then_drains_in_order() {
        let (started, first) = mpsc::channel();
        let (unlock, release) = mpsc::channel();
        let (records, results) = mpsc::channel();
        let output = Gate {
            first: Some(started),
            release,
            records,
        };
        let count = CAPACITY + 2;
        let input: String = (0..count).map(|i| format!("{i}\n")).collect();
        let mut pipe = Pipe::open(Cursor::new(input.clone()), output).unwrap();
        for i in 0..count {
            let Event::Request(Ok(bytes)) = pipe.poll(DRAIN).unwrap() else {
                panic!()
            };
            if i == 1 {
                first.recv_timeout(DRAIN).unwrap();
            }
            pipe.answer(Ok(bytes));
        }
        assert!(matches!(pipe.poll(Duration::ZERO).unwrap(), Event::Idle));
        assert!(pipe.pending.is_some());
        unlock.send(()).unwrap();
        while matches!(pipe.poll(DRAIN).unwrap(), Event::Idle) {}
        pipe.finish().unwrap();
        assert_eq!(
            results.into_iter().flatten().collect::<Vec<_>>(),
            input.as_bytes()
        );
    }
}
