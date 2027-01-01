use super::{feedback, Check};
use crate::legacy::TimedSocket;
use osaka_release::cogs::ENTRY;
use std::fs;
use std::os::fd::OwnedFd;
use std::os::unix::fs::FileTypeExt;
use std::os::unix::net::UnixStream;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

// O pipe fica aberto somente no pai. Mesmo um SIGKILL no núcleo fecha o
// descritor e o auxiliar órfão sai. O script recebe o argv da execução direta.
const LAUNCH: &str = r#"
import os, runpy, sys, threading
os.umask(0o177)

def watch():
    while os.read(0, 1):
        pass
    os._exit(0)

threading.Thread(target=watch, daemon=True).start()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"#;

pub struct Worker {
    child: Child,
    socket: Option<PathBuf>,
    pair: Option<UnixStream>,
}

fn remove_socket(path: &Path) -> Check<()> {
    match fs::symlink_metadata(path) {
        Ok(m) if m.file_type().is_socket() => fs::remove_file(path).map_err(|_| "socket_cleanup"),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        _ => Err("unsafe_socket"),
    }
}

impl Worker {
    pub fn connect(
        &self,
        socket: Option<&mut TimedSocket>,
        deadline: Instant,
    ) -> Check<UnixStream> {
        match (socket, &self.pair) {
            (Some(transport), None) => transport.open(deadline).map_err(|e| e.code()),
            (None, Some(endpoint)) => endpoint.try_clone().map_err(|_| "offline"),
            _ => Err("invalid_transport"),
        }
    }

    pub fn start(
        python: &Path,
        bundle: &Path,
        mut socket: Option<&mut TimedSocket>,
    ) -> Check<Self> {
        let mut cmd = Command::new(python);
        cmd.args(["-I", "-B", "-u"])
            .current_dir(bundle)
            .env_clear()
            .stderr(Stdio::null());
        let pair = if let Some(transport) = socket.as_deref_mut() {
            transport.new_generation();
            let path = transport.path();
            remove_socket(path)?;
            cmd.args(["-c", LAUNCH, ENTRY, "--socket"])
                .arg(path)
                .stdin(Stdio::piped())
                .stdout(Stdio::null());
            None
        } else {
            // Modo explícito de teste. Dois processos e um socket Unix sem nome.
            let (parent, child) = UnixStream::pair().map_err(|_| "pair_failed")?;
            let output = child.try_clone().map_err(|_| "pair_failed")?;
            cmd.args([ENTRY, "--stdio"])
                .stdin(OwnedFd::from(child))
                .stdout(OwnedFd::from(output));
            Some(parent)
        };
        let child = cmd.spawn().map_err(|_| "spawn_failed")?;
        drop(cmd);
        let mut w = Self {
            child,
            socket: socket.as_deref().map(|s| s.path().to_owned()),
            pair,
        };
        let until = Instant::now() + Duration::from_secs(4);
        while Instant::now() < until {
            if !w.alive() {
                return Err("worker_exit");
            }
            if let Ok(conn) = w.connect(socket.as_deref_mut(), until) {
                if feedback::ready(conn, until).is_err()
                    || socket.as_deref().is_some_and(|s| s.check().is_err())
                {
                    return Err("probe_failed");
                }
                if w.alive() {
                    return Ok(w);
                }
                return Err("worker_exit");
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        Err("startup_timeout")
    }

    pub fn alive(&mut self) -> bool {
        matches!(self.child.try_wait(), Ok(None))
    }
    pub fn pid(&self) -> u32 {
        self.child.id()
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        // A próxima geração só abre o socket depois de recolher esta.
        let _ = self.child.kill();
        let _ = self.child.wait();
        if let Some(socket) = &self.socket {
            let _ = remove_socket(socket);
        }
    }
}
