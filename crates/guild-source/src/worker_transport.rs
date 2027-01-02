//! Transporte síncrono de laboratório para a camada de voz e o núcleo.
//! Não há acesso à fila de áudio, login, shell ou credenciais herdadas.
//! Use na tarefa de controle, fora da recepção de eventos.
use osaka_music::worker::control::{Error, Transport, MAX_CONTROL_BYTES};
use std::{
    ffi::OsString,
    io::{Read, Write},
    os::{fd::OwnedFd, unix::net::UnixStream},
    path::Path,
    process::{self, Child, Stdio},
    time::{Duration, Instant},
};

pub struct WorkerProcess {
    child: Child,
    pipe: UnixStream,
    usable: bool,
}

impl Drop for WorkerProcess {
    fn drop(&mut self) {
        // Exclusivamente o processo descartável que este ensaio iniciou.
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn remaining(limit: Instant) -> std::io::Result<Option<Duration>> {
    let left = limit.saturating_duration_since(Instant::now());
    if left.is_zero() {
        return Err(std::io::ErrorKind::TimedOut.into());
    }
    Ok(Some(left))
}

impl WorkerProcess {
    pub fn spawn(argv: &[OsString]) -> std::io::Result<Self> {
        if !argv.first().is_some_and(|p| Path::new(p).is_absolute()) {
            return Err(std::io::ErrorKind::InvalidInput.into());
        }
        let (pipe, remote) = UnixStream::pair()?;
        let child = process::Command::new(&argv[0])
            .args(&argv[1..])
            .env_clear()
            .stdin(OwnedFd::from(remote.try_clone()?))
            .stdout(OwnedFd::from(remote))
            .stderr(Stdio::null())
            .spawn()?;
        Ok(Self {
            child,
            pipe,
            usable: true,
        })
    }

    fn exchange(&mut self, data: &[u8], limit: Instant) -> std::io::Result<Vec<u8>> {
        let mut wire = data.to_vec();
        wire.push(b'\n');
        let mut sent = 0;
        while sent < wire.len() {
            self.pipe.set_write_timeout(remaining(limit)?)?;
            let n = self.pipe.write(&wire[sent..])?;
            if n == 0 {
                return Err(std::io::ErrorKind::WriteZero.into());
            }
            sent += n;
        }
        self.read_frame(limit)
    }

    /// Só o mixer-worker iniciado com --ready envia este registro antes de
    /// receber o primeiro comando. O prazo não se renova com bytes parciais.
    pub fn wait_ready(&mut self, limit: Instant) -> std::io::Result<()> {
        let packet = self.read_frame(limit)?;
        let ready = bot::record::decode(&packet).map_err(|_| std::io::ErrorKind::InvalidData)?;
        if ready != serde_json::json!({"v":1,"op":"worker.ready"}) {
            return Err(std::io::ErrorKind::InvalidData.into());
        }
        Ok(())
    }

    fn read_frame(&mut self, limit: Instant) -> std::io::Result<Vec<u8>> {
        let mut response = Vec::new();
        let mut buf = [0; 4096];
        loop {
            self.pipe.set_read_timeout(remaining(limit)?)?;
            let n = self.pipe.read(&mut buf)?;
            if n == 0 || response.len() + n > MAX_CONTROL_BYTES + 1 {
                return Err(std::io::ErrorKind::InvalidData.into());
            }
            if let Some(i) = buf[..n].iter().position(|b| *b == b'\n') {
                if i + 1 != n {
                    return Err(std::io::ErrorKind::InvalidData.into());
                }
                response.extend_from_slice(&buf[..i]);
                remaining(limit)?;
                return Ok(response);
            }
            response.extend_from_slice(&buf[..n]);
        }
    }

    /// Uma requisição por chamada. O cliente conserva a responsabilidade
    /// pela correlação da resposta e pelo vínculo com a reserva de voz.
    pub fn transact<T, E>(
        &mut self,
        limit: Instant,
        f: impl FnOnce(&mut Exchange<'_>) -> Result<T, E>,
    ) -> Result<T, E> {
        let mut packet = Exchange {
            peer: self,
            limit,
            attempted: false,
        };
        let result = f(&mut packet);
        // Se a validação falhou depois do envio, não reutilizar o fluxo.
        if result.is_err() && packet.attempted {
            packet.peer.usable = false;
        }
        result
    }

    pub fn usable(&self) -> bool {
        self.usable
    }

    pub fn invalidate(&mut self) {
        self.usable = false;
    }

    /// Depois de drenar os retornos, enviar EOF e aguardar a gravação final.
    /// A limpeza de emergência em Drop fica limitada ao filho desta sessão.
    pub fn finish(mut self) -> std::io::Result<()> {
        if !self.usable {
            return Ok(());
        }
        self.pipe.shutdown(std::net::Shutdown::Write)?;
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            if let Some(status) = self.child.try_wait()? {
                return if status.success() {
                    Ok(())
                } else {
                    Err(std::io::Error::other("worker_exit"))
                };
            }
            remaining(deadline)?;
            std::thread::sleep(Duration::from_millis(3));
        }
    }
}

/// Só pode ser criado dentro de WorkerProcess::transact.
pub struct Exchange<'a> {
    peer: &'a mut WorkerProcess,
    limit: Instant,
    attempted: bool,
}

impl Transport for Exchange<'_> {
    fn exchange(&mut self, data: &[u8]) -> Result<Vec<u8>, Error> {
        if !self.peer.usable || self.attempted {
            return Err(Error::Offline);
        }
        if Instant::now() >= self.limit {
            return Err(Error::Expired);
        }
        if data.len() > MAX_CONTROL_BYTES {
            return Err(Error::TooLarge);
        }
        if data.is_empty() || data.contains(&b'\n') || data.contains(&b'\r') {
            return Err(Error::Invalid);
        }
        self.attempted = true;
        self.peer.exchange(data, self.limit).map_err(|_| {
            self.peer.usable = false;
            Error::LostReply
        })
    }
}
