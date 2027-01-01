//! Uma conexão por pedido, sem retentativa. O processo Python e as views
//! continuam vivos. Nenhum byte de um pedido antigo é lido pela conexão nova.
use super::{remaining, FeedbackAction, FeedbackRequest, LegacyError, MAX_LINE};
use std::{
    fs,
    io::{self, Read, Write},
    net::Shutdown,
    os::unix::{
        fs::{FileTypeExt, MetadataExt},
        net::UnixStream,
    },
    path::{Path, PathBuf},
    time::Instant,
};

// O sistema de arquivos pode devolver o mesmo inode logo após unlink.
// Uma mudança no nó, inclusive de permissões, invalida a resposta pendente.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) struct SocketId {
    device: u64,
    inode: u64,
    changed: (i64, i64),
}

/// O supervisor usa a mesma abertura limitada da ponte, inclusive na prova
/// de inicialização. O endereço é fixo para toda a vida das threads de abertura.
pub struct TimedSocket {
    path: PathBuf,
    connector: super::connector::Connector,
    generation: Option<SocketId>,
}

impl TimedSocket {
    pub fn new(path: PathBuf) -> Self {
        Self {
            path,
            connector: Default::default(),
            generation: None,
        }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Só depois de recolher o filho anterior. As aberturas atrasadas
    /// continuam contando para o limite, inclusive durante a troca de cog.
    pub fn new_generation(&mut self) {
        self.generation = None;
    }

    pub fn open(&mut self, deadline: Instant) -> Result<UnixStream, LegacyError> {
        remaining(deadline)?;
        let id = SocketId::inspect(&self.path)?;
        if self.generation.is_some_and(|old| old != id) {
            return Err(LegacyError::Unavailable);
        }
        let stream = self.connector.connect(&self.path, id, deadline)?;
        id.check(&self.path)?;
        remaining(deadline)?;
        self.generation = Some(id);
        Ok(stream)
    }

    pub fn check(&self) -> Result<(), LegacyError> {
        self.generation
            .ok_or(LegacyError::Unavailable)?
            .check(&self.path)
    }
}

impl SocketId {
    fn inspect(path: &Path) -> Result<Self, LegacyError> {
        use LegacyError::Unavailable;
        let parent =
            fs::symlink_metadata(path.parent().ok_or(Unavailable)?).map_err(|_| Unavailable)?;
        let node = fs::symlink_metadata(path).map_err(|_| Unavailable)?;
        if !parent.is_dir()
            || parent.mode() & 0o777 != 0o700
            || !node.file_type().is_socket()
            || node.mode() & 0o777 != 0o600
            || parent.uid() != node.uid()
        {
            return Err(Unavailable);
        }
        Ok(Self {
            device: node.dev(),
            inode: node.ino(),
            changed: (node.ctime(), node.ctime_nsec()),
        })
    }

    pub(super) fn check(&self, path: &Path) -> Result<(), LegacyError> {
        if Self::inspect(path)? != *self {
            return Err(LegacyError::Unavailable);
        }
        Ok(())
    }
}

fn failed(error: io::Error) -> LegacyError {
    match error.kind() {
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => LegacyError::Expired,
        _ => LegacyError::Unavailable,
    }
}

fn send(socket: &mut UnixStream, mut bytes: &[u8], deadline: Instant) -> Result<(), LegacyError> {
    while !bytes.is_empty() {
        socket
            .set_write_timeout(Some(remaining(deadline)?))
            .map_err(failed)?;
        match socket.write(bytes) {
            Ok(0) => return Err(LegacyError::Unavailable),
            Ok(n) => bytes = &bytes[n..],
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(failed(e)),
        }
    }
    socket.shutdown(Shutdown::Write).map_err(failed)
}

fn receive(socket: &mut UnixStream, deadline: Instant) -> Result<Vec<u8>, LegacyError> {
    let mut line = Vec::with_capacity(256);
    let mut buf = [0_u8; 4096];
    loop {
        // Um byte por vez não renova o prazo. Exigir EOF depois do LF
        // também impede aceitar a primeira de duas respostas concatenadas.
        socket
            .set_read_timeout(Some(remaining(deadline)?))
            .map_err(failed)?;
        let n = match socket.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(failed(e)),
        };
        if line.len() + n > MAX_LINE || line.last() == Some(&b'\n') || buf[..n - 1].contains(&b'\n')
        {
            return Err(LegacyError::InvalidResponse);
        }
        line.extend_from_slice(&buf[..n]);
    }
    if line.pop() != Some(b'\n') {
        return Err(LegacyError::Unavailable);
    }
    Ok(line)
}

pub(super) fn exchange(
    connector: &mut super::connector::Connector,
    path: &Path,
    mut request: FeedbackRequest,
) -> Result<(FeedbackAction, SocketId), LegacyError> {
    let id = SocketId::inspect(path)?;
    let mut socket = connector.connect(path, id, request.deadline)?;
    id.check(path)?;
    send(&mut socket, &request.encode()?, request.deadline)?;
    let line = receive(&mut socket, request.deadline)?;
    remaining(request.deadline)?;
    id.check(path)?;
    Ok((request.validate(&line)?, id))
}
