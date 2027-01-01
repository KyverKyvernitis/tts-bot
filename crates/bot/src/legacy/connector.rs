//! UnixStream não oferece connect_timeout. Com o backlog cheio, connect
//! pode continuar no kernel mesmo depois de o pedido expirar. A thread
//! abaixo apenas abre descritores. Nunca recebe um pedido ou envia bytes.
use super::{remaining, transport::SocketId, LegacyError};
use std::{
    io,
    os::unix::net::UnixStream,
    path::Path,
    sync::mpsc::{self, RecvTimeoutError},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

struct Opener {
    start: mpsc::SyncSender<()>,
    ready: mpsc::Receiver<io::Result<UnixStream>>,
    task: JoinHandle<()>,
}

impl Opener {
    fn new(path: &Path) -> Result<Self, LegacyError> {
        let path = path.to_owned();
        let (start, requests) = mpsc::sync_channel(1);
        let (deliver, ready) = mpsc::sync_channel(1);
        let task = thread::Builder::new()
            .name("feedback-connect".into())
            .spawn(move || {
                while requests.recv().is_ok() {
                    if deliver.send(UnixStream::connect(&path)).is_err() {
                        break;
                    }
                }
            })
            .map_err(|_| LegacyError::Internal)?;
        Ok(Self { start, ready, task })
    }
}

/// Uma thread reutilizada em regime normal. Se o listener ficar travado,
/// permite uma substituição sem acumular uma thread por clique ou timeout.
#[derive(Default)]
pub(super) struct Connector {
    idle: Option<Opener>,
    stalled: Vec<(SocketId, JoinHandle<()>)>,
}

impl Connector {
    pub(super) fn connect(
        &mut self,
        path: &Path,
        id: SocketId,
        deadline: Instant,
    ) -> Result<UnixStream, LegacyError> {
        self.stalled.retain(|(_, task)| !task.is_finished());
        if self.stalled.len() >= 2 || self.stalled.iter().any(|(old, _)| *old == id) {
            return Err(LegacyError::Busy);
        }
        let opener = match self.idle.take() {
            Some(opener) => opener,
            None => Opener::new(path)?,
        };
        opener
            .start
            .try_send(())
            .map_err(|_| LegacyError::Internal)?;
        loop {
            let wait = match remaining(deadline).and_then(|left| id.check(path).map(|_| left)) {
                Ok(left) => left.min(Duration::from_millis(25)),
                Err(error) => {
                    // Descartar os dois canais. Um connect que retorne
                    // mais tarde apenas fechará o descritor aberto.
                    self.stalled.push((id, opener.task));
                    return Err(error);
                }
            };
            match opener.ready.recv_timeout(wait) {
                Ok(stream) => {
                    self.idle = Some(opener);
                    return stream.map_err(|_| LegacyError::Unavailable);
                }
                Err(RecvTimeoutError::Timeout) => continue,
                Err(RecvTimeoutError::Disconnected) => return Err(LegacyError::Internal),
            }
        }
    }
}
