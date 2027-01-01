//! A thread de leitura e o dono da sessão se alternam na posse do mesmo
//! executor. Só ele armazena PCM, no máximo um quadro aguardando consumo.
use crate::pcm::{PcmExecutor, Stream};
use std::io;
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, SyncSender, TryRecvError};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::Duration;

pub(super) struct Reader {
    control: Arc<Stream>,
    request: Option<SyncSender<PcmExecutor>>,
    response: Receiver<PcmExecutor>,
    thread: Option<JoinHandle<()>>,
    current: Option<PcmExecutor>,
    consumed: usize,
}

fn disconnected() -> io::Error {
    io::Error::new(io::ErrorKind::BrokenPipe, "leitor PCM encerrado")
}

impl Reader {
    pub(super) fn spawn(mut exec: PcmExecutor) -> io::Result<Self> {
        let control = exec.control();
        let consumed = exec.frames();
        let (request, next) = mpsc::sync_channel(1);
        let (done, response) = mpsc::sync_channel(1);
        let thread = thread::Builder::new()
            .name("tts-pcm-reader".into())
            .stack_size(256 * 1024)
            .spawn(move || loop {
                // A leitura bloqueante não tem acesso à fila nem ao mixer.
                exec.read();
                if done.send(exec).is_err() {
                    break;
                }
                match next.recv() {
                    Ok(returned) => exec = returned,
                    Err(_) => break,
                }
            })?;
        Ok(Self {
            control,
            request: Some(request),
            response,
            thread: Some(thread),
            current: None,
            consumed,
        })
    }

    /// Ausência de resposta neste tick não indica EOF. O consumidor pode
    /// chamar consume novamente em caso de Pending, sem outra leitura.
    pub(super) fn poll(&mut self) -> io::Result<Option<&mut PcmExecutor>> {
        if self.current.is_none() {
            match self.response.try_recv() {
                Ok(exec) => self.current = Some(exec),
                Err(TryRecvError::Empty) => return Ok(None),
                Err(TryRecvError::Disconnected) => return Err(disconnected()),
            }
        }
        Ok(self.current.as_mut())
    }

    /// Barreira opcional para o ensaio. O mixer usa somente poll.
    pub(super) fn ready(&mut self, timeout: Duration) -> io::Result<bool> {
        if self.current.is_none() {
            match self.response.recv_timeout(timeout) {
                Ok(exec) => self.current = Some(exec),
                Err(RecvTimeoutError::Timeout) => return Ok(false),
                Err(RecvTimeoutError::Disconnected) => return Err(disconnected()),
            }
        }
        Ok(true)
    }

    /// Só Frame(i) autoriza buscar o próximo quadro. Em Pending ou Ended
    /// o executor permanece com a sessão, inclusive para a prova terminal.
    pub(super) fn advance(&mut self) -> io::Result<()> {
        let exec = self
            .current
            .take_if(|exec| exec.frames() > self.consumed)
            .ok_or_else(|| {
                io::Error::new(io::ErrorKind::InvalidInput, "nenhum quadro consumido")
            })?;
        self.consumed = exec.frames();
        self.request
            .as_ref()
            .expect("leitor ativo")
            .try_send(exec)
            .map_err(|_| disconnected())
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        // Acorda tanto o leitor parado no pipe quanto o que aguarda a
        // devolução do executor. Nenhuma espera é feita em poll ou advance.
        self.control.stop();
        self.request.take();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pcm::{PcmEvent, PcmSource, PCM_FRAME_BYTES};
    use crate::{Play, Playback, Session, Terminal, VoiceConsumer};
    use serde_json::json;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::OnceLock;
    use tts_policy::pending::Entry;

    #[derive(Default)]
    struct TwoFrames {
        reads: AtomicUsize,
        thread: OnceLock<thread::ThreadId>,
    }

    impl PcmSource for TwoFrames {
        fn read_frame(&self) -> Result<Vec<u8>, String> {
            let id = thread::current().id();
            assert_eq!(*self.thread.get_or_init(|| id), id);
            match self.reads.fetch_add(1, Ordering::Relaxed) {
                n @ 0..=1 => Ok(vec![n as u8; PCM_FRAME_BYTES]),
                2 => Ok(Vec::new()),
                _ => panic!("leitura após EOF"),
            }
        }

        fn cancel(&self) {
            self.reads.store(3, Ordering::Relaxed);
        }

        fn reaped(&self) -> bool {
            self.reads.load(Ordering::Relaxed) == 3
        }
    }

    #[test]
    fn the_same_reader_advances_only_after_consumption() {
        let mut voice = VoiceConsumer::new(2).unwrap();
        let id = "1".parse().unwrap();
        voice
            .observe_records(
                id,
                [json!({
                    "guild_id":id, "dashboard_revision":7, "dashboard_section_revisions":{"tts":7},
                    "tts_enabled":true, "tts_last_disabled_revision":0
                })],
            )
            .unwrap();
        let entry = Entry {
            token: 1,
            group: "a".into(),
            signature: "a".into(),
        };
        assert!(voice.admit(id, vec![entry]).unwrap().accepted);
        let reservation = voice.reserve(id).unwrap();
        let playback = Playback {
            guild_id: id,
            session: Session {
                bot_id: 10,
                worker_id: "w1".into(),
                generation: 7,
            },
            play: Play {
                token: 1,
                command_id: "c1".into(),
                tts_request_id: "f1".into(),
            },
        };
        let source = Arc::new(TwoFrames::default());
        let exec = voice
            .prepare_pcm(reservation, playback, source.clone(), Some(2))
            .unwrap();
        let mut reader = Reader::spawn(exec).unwrap();
        for index in 0..=2 {
            assert!(reader.ready(Duration::from_secs(3)).unwrap());
            assert_ne!(source.thread.get().copied(), Some(thread::current().id()));
            assert_eq!(
                reader.advance().unwrap_err().kind(),
                io::ErrorKind::InvalidInput
            );
            assert!(reader.ready(Duration::ZERO).unwrap());
            assert_eq!(source.reads.load(Ordering::Relaxed), index + 1);
            let exec = reader.poll().unwrap().unwrap();
            let event = exec.consume(&mut voice, |pcm| {
                assert!(pcm.iter().all(|&byte| usize::from(byte) == index));
            });
            if index < 2 {
                assert_eq!(event, PcmEvent::Frame(index));
                reader.advance().unwrap();
            } else {
                assert_eq!(event, PcmEvent::Ended(Terminal::Completed));
            }
            assert!(reader.advance().is_err());
        }
    }
}
