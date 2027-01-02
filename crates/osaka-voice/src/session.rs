//! Uma sessão por guilda no worker. O transporte pode reconectar e consultar
//! o mesmo dono sem iniciar outra leitura. A sessão não toca nem mistura áudio.
//! A fila, as decisões do painel e os recibos de limpeza continuam no consumidor.
mod control;

use crate::cancellation::valid_id;
use crate::pcm::{PcmEvent, PcmFrame, PcmSource};
use crate::reader::Reader;
use crate::{CancelError, ClearReceipt, Playback, Session, Terminal, VoiceConsumer};
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey};
use osaka_tts::queue::{Admission, GuildQueue};
use serde_json::Value;
use std::collections::BTreeMap;
use std::sync::Arc;
use std::time::Duration;
use tts_policy::pending::Entry;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SessionError {
    StaleSession,
    Conflict,
    Busy,
    UnknownPlayback,
    ReaderUnavailable,
    State(Error),
    Cancel(CancelError),
}

/// O índice do próximo quadro é `frames`. Abrir a fonte, ler e receber um
/// ACK não avançam o contador. O recibo não mantém a fonte ou o replay vivo.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SpeechReceipt {
    pub playback: Playback,
    pub expected_frames: Option<usize>,
    pub frames: usize,
    pub terminal: Option<Terminal>,
}

pub struct VoiceSession {
    guild: GuildId,
    origin: Session,
    voice: VoiceConsumer,
    // No máximo a fala atual e uma reserva. Só o executor possui o quadro.
    readers: BTreeMap<String, Reader>,
    receipts: BTreeMap<String, SpeechReceipt>,
    // Um corte de reserva pode não ter alvo. Guardar também quem o pediu.
    cuts: BTreeMap<String, Session>,
}

impl VoiceSession {
    pub fn new(guild: GuildId, origin: Session, capacity: usize) -> Result<Self, SessionError> {
        if origin.bot_id == 0 || !valid_id(&origin.worker_id, usize::MAX) {
            return Err(SessionError::StaleSession);
        }
        Ok(Self {
            guild,
            origin,
            voice: VoiceConsumer::new(capacity).map_err(SessionError::State)?,
            readers: BTreeMap::new(),
            receipts: BTreeMap::new(),
            cuts: BTreeMap::new(),
        })
    }

    pub fn origin(&self) -> &Session {
        &self.origin
    }

    pub fn queue(&self) -> Option<&GuildQueue> {
        self.voice.queue(self.guild)
    }

    // A limpeza de uma reserva não produz alvo para o mixer consultar.
    // Colher também esses terminais, sem esperar pelo leitor nem tocar a
    // fala atual. Se a leitura ainda está saindo do pipe, tentar na volta.
    fn collect_revoked(&mut self) {
        let reserved = self.queue().and_then(GuildQueue::reserved);
        self.readers.retain(|command, reader| {
            let receipt = self.receipts.get_mut(command).expect("recibo do leitor");
            if receipt.frames != 0 || reserved == Some(receipt.playback.play.token) {
                return true;
            }
            // Mesmo sem partida, uma nova ordem não pode ressuscitar o pedido.
            self.voice
                .history
                .entry(self.guild.get())
                .or_default()
                .remember_request(&receipt.playback);
            let Ok(Some(exec)) = reader.poll() else {
                return true;
            };
            if let PcmEvent::Ended(result) = exec.consume(&mut self.voice, |_| {
                unreachable!("reserva revogada não autoriza áudio")
            }) {
                receipt.terminal = Some(result);
                return false;
            }
            true
        });
    }

    fn active(&self, session: &Session) -> Result<(), SessionError> {
        if session != &self.origin {
            return Err(SessionError::StaleSession);
        }
        Ok(())
    }

    /// A reconexão da mesma origem preserva a posição. Uma geração nova só
    /// assume após o terminal, a confirmação dos cortes e o fim das reservas.
    pub fn rebind(&mut self, next: Session) -> Result<(), SessionError> {
        if next == self.origin {
            return Ok(());
        }
        if next.bot_id != self.origin.bot_id
            || next.generation <= self.origin.generation
            || !valid_id(&next.worker_id, usize::MAX)
        {
            return Err(SessionError::StaleSession);
        }
        self.collect_revoked();
        if !self.readers.is_empty()
            || self
                .queue()
                .is_some_and(|q| q.current().is_some() || q.next().is_some())
        {
            return Err(SessionError::Busy);
        }
        self.origin = next;
        Ok(())
    }

    pub fn observe_records(
        &mut self,
        session: &Session,
        records: impl IntoIterator<Item = Value>,
    ) -> Result<Vec<ReceiptKey>, SessionError> {
        self.active(session)?;
        let result = self
            .voice
            .observe_records(self.guild, records)
            .map_err(SessionError::State);
        self.collect_revoked();
        result
    }

    /// Uma fonte contraditória requer leitura autoritativa na sessão ativa.
    pub fn reconfirm_voice(
        &mut self,
        session: &Session,
        fetch: impl FnOnce(GuildId) -> Result<GuildDocument, Error>,
    ) -> Result<Vec<ReceiptKey>, SessionError> {
        self.active(session)?;
        let result = self
            .voice
            .reconfirm_voice(self.guild, fetch)
            .map_err(SessionError::State);
        self.collect_revoked();
        result
    }

    /// Recupera os recibos TTS ainda pendentes após perder uma resposta.
    pub fn pending_panel(&self, session: &Session) -> Result<Vec<ReceiptKey>, SessionError> {
        self.active(session)?;
        Ok(self
            .voice
            .store()
            .pending(self.guild)
            .into_iter()
            .filter(|k| k.section == "tts")
            .collect())
    }

    pub fn confirm_panel(
        &mut self,
        session: &Session,
        key: &ReceiptKey,
    ) -> Result<(), SessionError> {
        self.active(session)?;
        if key.guild_id != self.guild {
            return Err(SessionError::Conflict);
        }
        self.voice.confirm(key).map_err(SessionError::State)
    }

    pub fn admit(
        &mut self,
        session: &Session,
        entries: Vec<Entry>,
    ) -> Result<Admission, SessionError> {
        self.active(session)?;
        if entries.iter().any(|entry| entry.token == 0) {
            return Err(SessionError::Conflict);
        }
        let result = self
            .voice
            .admit(self.guild, entries)
            .map_err(SessionError::State);
        self.collect_revoked();
        result
    }

    /// Consulta sem efeito, inclusive para uma sessão anterior. Ausência de
    /// recibo não prova que outro processo deixou de entregar um quadro.
    pub fn receipt(&self, playback: &Playback) -> Option<&SpeechReceipt> {
        self.receipts
            .get(&playback.play.command_id)
            .filter(|r| &r.playback == playback)
    }

    /// Uma repetição idêntica devolve o recibo e false sem invocar `open`.
    /// Cada fala requer seu próprio leitor. Pode-se compartilhar o replay.
    /// Só a thread do leitor faz read_frame.
    pub fn prepare(
        &mut self,
        playback: Playback,
        expected_frames: Option<usize>,
        open: impl FnOnce() -> Arc<dyn PcmSource>,
    ) -> Result<(SpeechReceipt, bool), SessionError> {
        self.active(&playback.session)?;
        self.collect_revoked();
        let key = &playback.play.command_id;
        if playback.guild_id != self.guild
            || !playback.valid_ids()
            || playback.play.token == 0
            || self.cuts.contains_key(key)
        {
            return Err(SessionError::Conflict);
        }
        if let Some(previous) = self.receipts.get(key) {
            if previous.playback != playback || previous.expected_frames != expected_frames {
                return Err(SessionError::Conflict);
            }
            return Ok((previous.clone(), false));
        }
        if self.readers.len() >= 2 || self.queue().is_some_and(|q| q.reserved().is_some()) {
            return Err(SessionError::Busy);
        }
        let slot = self
            .voice
            .active
            .get(&self.guild.get())
            .ok_or(SessionError::UnknownPlayback)?;
        if slot.queue.next() != Some(playback.play.token) {
            return Err(SessionError::UnknownPlayback);
        }
        // O pedido errado não pode retirar da fila uma parte legítima.
        // Revalidar no primeiro quadro continua obrigatório.
        let previous = slot.previous_part(playback.play.token);
        if self
            .voice
            .history
            .get(&self.guild.get())
            .is_some_and(|h| !h.accepts(&playback, previous))
        {
            return Err(SessionError::Conflict);
        }
        let r = self.voice.reserve(self.guild).ok_or(SessionError::Busy)?;
        let exec = self
            .voice
            .prepare_pcm(r, playback.clone(), open(), expected_frames)
            .map_err(SessionError::State)?;
        let reader = Reader::spawn(exec).map_err(|_| {
            if let Some(slot) = self.voice.active.get_mut(&self.guild.get()) {
                slot.reap_abandoned();
            }
            SessionError::ReaderUnavailable
        })?;
        let receipt = SpeechReceipt {
            playback,
            expected_frames,
            frames: 0,
            terminal: None,
        };
        let key = &receipt.playback.play.command_id;
        self.readers.insert(key.clone(), reader);
        self.receipts.insert(key.clone(), receipt.clone());
        Ok((receipt, true))
    }

    fn terminal(&self, playback: &Playback) -> Result<Option<Terminal>, SessionError> {
        self.active(&playback.session)?;
        self.receipt(playback)
            .map(|r| r.terminal)
            .ok_or(SessionError::UnknownPlayback)
    }

    /// Barreira de laboratório. Não chamar na rotina de renderização.
    pub fn wait_ready(
        &mut self,
        playback: &Playback,
        timeout: Duration,
    ) -> Result<bool, SessionError> {
        if self.terminal(playback)?.is_some() {
            return Ok(true);
        }
        self.readers
            .get_mut(&playback.play.command_id)
            .ok_or(SessionError::ReaderUnavailable)?
            .ready(timeout)
            .map_err(|_| SessionError::ReaderUnavailable)
    }

    /// Uma consulta por tick, sem esperar pelo pipe. Com Pending, o mixer
    /// ainda pode renderizar música. O callback é a única entrega do PCM.
    pub fn consume(
        &mut self,
        playback: &Playback,
        output: impl FnOnce(&PcmFrame),
    ) -> Result<PcmEvent, SessionError> {
        if let Some(outcome) = self.terminal(playback)? {
            return Ok(PcmEvent::Ended(outcome));
        }
        let key = &playback.play.command_id;
        let reader = self
            .readers
            .get_mut(key)
            .ok_or(SessionError::ReaderUnavailable)?;
        let Some(exec) = reader.poll().map_err(|_| SessionError::ReaderUnavailable)? else {
            return Ok(PcmEvent::Pending);
        };
        let event = exec.consume(&mut self.voice, output);
        let receipt = self
            .receipts
            .get_mut(key)
            .expect("recibo vinculado ao leitor");
        match event {
            PcmEvent::Pending => {}
            PcmEvent::Frame(index) => {
                receipt.frames = index + 1;
                reader
                    .advance()
                    .map_err(|_| SessionError::ReaderUnavailable)?;
            }
            PcmEvent::Ended(outcome) => {
                if receipt.frames == 0 {
                    self.voice
                        .history
                        .entry(self.guild.get())
                        .or_default()
                        .remember_request(playback);
                }
                receipt.terminal = Some(outcome);
                self.readers.remove(key);
                self.collect_revoked();
            }
        }
        Ok(event)
    }

    /// A consulta ao recibo também verifica a origem de uma limpeza sem alvo.
    pub fn cancellation(&self, session: &Session, command: &str) -> Option<&ClearReceipt> {
        if self.cuts.get(command)? != session {
            return None;
        }
        self.voice
            .history
            .get(&self.guild.get())?
            .cancellation(command)
    }

    pub fn clear(
        &mut self,
        session: &Session,
        command: &str,
    ) -> Result<(ClearReceipt, bool), SessionError> {
        if let Some(receipt) = self.cancellation(session, command) {
            return Ok((receipt.clone(), false));
        }
        self.active(session)?;
        if self.receipts.contains_key(command)
            || self.cuts.get(command).is_some_and(|s| s != session)
        {
            return Err(SessionError::Conflict);
        }
        let result = self.voice.clear(self.guild, command);
        self.collect_revoked();
        if result.is_ok() || matches!(result, Err(CancelError::CancelPending)) {
            self.cuts.insert(command.to_owned(), session.clone());
        }
        result.map_err(SessionError::Cancel)
    }

    pub fn ack_cancel(
        &mut self,
        command: &str,
        target: &Playback,
    ) -> Result<(ClearReceipt, bool), SessionError> {
        self.voice
            .ack_cancel(self.guild, command, target)
            .map_err(SessionError::Cancel)
    }

    /// Somente o terminal do executor original habilita uma prova nova.
    /// A confirmação é idempotente mesmo após perder a resposta e reconectar.
    pub fn confirm_cancel(
        &mut self,
        command: &str,
        target: &Playback,
    ) -> Result<(ClearReceipt, bool), SessionError> {
        if self.receipt(target).and_then(|r| r.terminal) != Some(Terminal::Cancelled) {
            return Err(SessionError::Cancel(CancelError::CancelPending));
        }
        self.voice
            .confirm_cancel(self.guild, command, target, Terminal::Cancelled)
            .map_err(SessionError::Cancel)
    }
}
