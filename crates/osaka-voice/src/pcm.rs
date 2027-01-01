//! Entrega de PCM ao mixer do worker. A leitura pode bloquear e ocorre fora
//! do consumidor. A autorização e o repasse de um quadro são uma só operação
//! sob o acesso exclusivo que também ordena o painel e a limpeza.
use super::{
    ActiveQueue, CancelError, ClearReceipt, Playback, Reservation, Terminal, VoiceConsumer,
};
use osaka_store::Error;
use std::collections::BTreeSet;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, Weak};

/// 960 pares L/R s16le a 48 kHz, 20 ms por quadro.
pub const PCM_FRAME_BYTES: usize = 3840;
pub type PcmFrame = [u8; PCM_FRAME_BYTES];

/// Adaptador do leitor nativo. Um vetor vazio indica EOF limpo. Falhas
/// e caudas truncadas devem ser reportadas, inclusive após o último quadro.
/// O cancelamento deve acordar leituras em curso e recolher o processo
/// sem fechar o replay comum. `reaped` só vale após o fim do processo.
pub trait PcmSource: Send + Sync + 'static {
    fn read_frame(&self) -> Result<Vec<u8>, String>;
    fn cancel(&self);
    fn reaped(&self) -> bool;
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PcmEvent {
    /// Ainda não há dados ou a reserva não pode começar neste instante.
    Pending,
    /// Índice do quadro entregue, a partir de zero.
    Frame(usize),
    Ended(Terminal),
}

// Dois consumidores independentes podem receber o mesmo Arc por engano.
// A identidade da alocação é estável enquanto existir a referência fraca.
// A trava protege só a aquisição e a devolução, sem ler ou cancelar sob ela.
static SOURCES: Mutex<BTreeSet<usize>> = Mutex::new(BTreeSet::new());

struct SourceLease(usize);

impl SourceLease {
    fn acquire(source: &Arc<dyn PcmSource>) -> Option<Self> {
        let key = Arc::as_ptr(source).cast::<()>().addr();
        let mut sources = SOURCES.lock().unwrap_or_else(|err| err.into_inner());
        sources.insert(key).then(|| Self(key))
    }
}

impl Drop for SourceLease {
    fn drop(&mut self) {
        SOURCES
            .lock()
            .unwrap_or_else(|err| err.into_inner())
            .remove(&self.0);
    }
}

/// O dono da fila e o leitor compartilham o sinal de interrupção, nunca
/// uma trava em torno da leitura bloqueante.
pub(super) struct Stream {
    token: u64,
    _lease: SourceLease,
    // O recibo pode sobreviver à fonte e ao arquivo temporário do replay.
    source: Weak<dyn PcmSource>,
    stopped: AtomicBool,
    acknowledged_stop: AtomicBool,
}

impl Stream {
    pub(super) fn stop(&self) {
        if !self.stopped.swap(true, Ordering::AcqRel) {
            if let Some(source) = self.source.upgrade().filter(|s| !s.reaped()) {
                source.cancel();
            }
        }
    }

    pub(super) fn proves(&self, outcome: Terminal) -> bool {
        outcome == Terminal::Cancelled && self.acknowledged_stop.load(Ordering::Acquire)
    }
}

impl ActiveQueue {
    // Drop pode ocorrer na thread de leitura, sem acesso ao dono da fila.
    // Recolher o grupo abandonado na volta ao consumidor. Se já há um
    // _clear, finish recusa a transição e a confirmação continua obrigatória.
    pub(super) fn reap_abandoned(&mut self) {
        if let Some(s) = &self.playing_pcm {
            if s.proves(Terminal::Cancelled) && self.queue.finish(s.token) {
                self.queue.discard_group(s.token);
                self.playing_pcm = None;
            }
        }
        if let Some(s) = &self.reserved_pcm {
            if s.proves(Terminal::Cancelled) {
                self.queue.abort_reservation(s.token);
            }
        }
        self.stop_revoked();
    }

    pub(super) fn stop_revoked(&mut self) {
        if self
            .reserved_pcm
            .as_ref()
            .is_some_and(|s| self.queue.reserved() != Some(s.token))
        {
            self.reserved_pcm.take().unwrap().stop();
        }
    }
}

impl Drop for ActiveQueue {
    fn drop(&mut self) {
        for stream in self.reserved_pcm.iter().chain(&self.playing_pcm) {
            stream.stop();
        }
    }
}

/// Uma reserva tem um único leitor. Pode haver um quadro aguardando a vez
/// da fonte, inclusive enquanto a fala anterior ainda toca.
#[must_use]
pub struct PcmExecutor {
    reservation: Reservation,
    playback: Playback,
    stream: Arc<Stream>,
    source: Option<Arc<dyn PcmSource>>,
    expected: Option<usize>,
    staged: Option<Result<Vec<u8>, String>>,
    frames: usize,
    terminal: Option<Terminal>,
}

impl VoiceConsumer {
    /// Associa uma fonte exclusiva à reserva. Leitores independentes podem
    /// compartilhar o mesmo replay. A quantidade prevista é opcional.
    pub fn prepare_pcm(
        &mut self,
        reservation: Reservation,
        playback: Playback,
        source: Arc<dyn PcmSource>,
        expected: Option<usize>,
    ) -> Result<PcmExecutor, Error> {
        let Some(lease) = SourceLease::acquire(&source) else {
            self.abort(&reservation);
            return Err(Error::Conflict);
        };
        if playback.guild_id != reservation.guild
            || playback.play.token != reservation.token
            || !playback.valid_ids()
            || !self.prepared(&reservation)
        {
            self.abort(&reservation);
            source.cancel();
            return Err(Error::InvalidUpdate);
        }
        let stream = Arc::new(Stream {
            token: reservation.token,
            _lease: lease,
            source: Arc::downgrade(&source),
            stopped: AtomicBool::new(false),
            acknowledged_stop: AtomicBool::new(false),
        });
        let slot = self.active.get_mut(&reservation.guild.get()).unwrap();
        slot.reserved_pcm = Some(stream.clone());
        Ok(PcmExecutor {
            reservation,
            playback,
            stream,
            source: Some(source),
            expected,
            staged: None,
            frames: 0,
            terminal: None,
        })
    }
}

impl PcmExecutor {
    pub(super) fn control(&self) -> Arc<Stream> {
        Arc::clone(&self.stream)
    }

    pub fn reservation(&self) -> &Reservation {
        &self.reservation
    }

    pub fn frames(&self) -> usize {
        self.frames
    }

    /// Pode rodar em outra thread. Uma chamada repetida não avança a
    /// fonte se o quadro anterior ainda não chegou ao consumidor.
    pub fn read(&mut self) {
        if self.staged.is_none() && !self.stream.stopped.load(Ordering::Acquire) {
            self.staged = self.source.as_ref().map(|source| source.read_frame());
        }
    }

    /// Entrega síncrona. O destino recebe exatamente um quadro autorizado
    /// ou não é chamado. Mantenha a leitura e qualquer espera fora daqui.
    pub fn consume(
        &mut self,
        voice: &mut VoiceConsumer,
        output: impl FnOnce(&PcmFrame),
    ) -> PcmEvent {
        if let Some(result) = self.terminal {
            return PcmEvent::Ended(result);
        }
        if self.stream.stopped.load(Ordering::Acquire) {
            self.staged = None;
            if !self.acknowledge_stop() {
                return PcmEvent::Pending;
            }
            self.terminal = Some(Terminal::Cancelled);
            return PcmEvent::Ended(Terminal::Cancelled);
        }
        let r = &self.reservation;
        if !voice
            .active
            .get(&r.guild.get())
            .is_some_and(|slot| r.belongs_to(slot))
        {
            return PcmEvent::Pending;
        }
        let Some(data) = &self.staged else {
            return PcmEvent::Pending;
        };
        let at_limit = self.expected == Some(self.frames);
        let result = match data {
            Ok(bytes)
                if bytes.is_empty() && self.frames > 0 && (self.expected.is_none() || at_limit) =>
            {
                Terminal::Completed
            }
            Ok(bytes) if bytes.len() == PCM_FRAME_BYTES && !at_limit => {
                if self.frames == 0 {
                    match voice.start(r, Some(self.playback.clone()), Some(&self.stream)) {
                        Ok(true) => {}
                        Ok(false) | Err(Error::Suspended) => return PcmEvent::Pending,
                        Err(_) => return self.end(voice, Terminal::Partial),
                    }
                }
                let index = self.frames;
                let frame = bytes.as_slice().try_into().expect("quadro de 3840 bytes");
                output(frame);
                self.frames += 1;
                self.staged = None;
                return PcmEvent::Frame(index);
            }
            _ => Terminal::Partial,
        };
        self.end(voice, result)
    }

    fn end(&mut self, voice: &mut VoiceConsumer, terminal: Terminal) -> PcmEvent {
        let source = self.source.as_ref().expect("leitor em execução");
        if !source.reaped() {
            if terminal == Terminal::Partial {
                source.cancel();
            }
            if !source.reaped() {
                return PcmEvent::Pending;
            }
        }
        let r = &self.reservation;
        if self.frames == 0 {
            voice.abort(r);
        } else {
            let slot = voice.active.get_mut(&r.guild.get()).unwrap();
            if !slot.queue.finish(r.token) {
                return PcmEvent::Pending;
            }
            slot.playing_pcm = None;
            if terminal == Terminal::Partial {
                slot.queue.discard_group(r.token);
                slot.stop_revoked();
            }
        }
        self.staged = None;
        self.source = None;
        self.terminal = Some(terminal);
        PcmEvent::Ended(terminal)
    }

    /// A resposta pode se perder. Repetir esta entrega usa o recibo original.
    pub fn confirm(
        &self,
        voice: &mut VoiceConsumer,
        command_id: &str,
    ) -> Result<(ClearReceipt, bool), CancelError> {
        if self.frames == 0 || self.terminal != Some(Terminal::Cancelled) {
            return Err(CancelError::CancelPending);
        }
        voice.receive(
            self.playback.guild_id,
            command_id,
            &self.playback,
            Some(Terminal::Cancelled),
            Some(&self.reservation),
        )
    }

    fn acknowledge_stop(&mut self) -> bool {
        if !self.source.as_ref().is_some_and(|source| source.reaped()) {
            return false;
        }
        self.source = None;
        self.stream.acknowledged_stop.store(true, Ordering::Release);
        true
    }
}

impl Drop for PcmExecutor {
    fn drop(&mut self) {
        if self.terminal.is_none() {
            self.stream.stop();
            self.acknowledge_stop();
        }
    }
}
