//! Consultas da ponte de controle ao único executor. Não espelhar a fila
//! no cliente nem permitir que ele forneça a revisão ou a geração do painel.
use super::{SessionError, VoiceSession};
use crate::{CancelError, ClearReceipt, Playback, Terminal};
use osaka_tts::queue::{Snapshot, Stamp};

impl VoiceSession {
    /// Revisão efetivamente aplicada à fila. Uma leitura contraditória ou
    /// um corte em curso não permite reutilizar a última imagem coerente.
    pub fn control_snapshot(&self) -> Result<(Snapshot, u64), SessionError> {
        let queue = self.queue().ok_or(SessionError::UnknownPlayback)?;
        if queue.suspended() {
            return Err(SessionError::Busy);
        }
        Ok((
            queue.snapshot().ok_or(SessionError::Busy)?,
            queue.generation(),
        ))
    }

    /// O carimbo pertence à admissão original, inclusive após outra revisão
    /// do painel. A autorização do primeiro quadro continua em consume.
    pub fn reservation_stamp(
        &self,
        target: &Playback,
        group: &str,
        part: u32,
    ) -> Result<Stamp, SessionError> {
        self.active(&target.session)?;
        let receipt = self.receipt(target).ok_or(SessionError::UnknownPlayback)?;
        let queue = self.queue().ok_or(SessionError::UnknownPlayback)?;
        let token = target.play.token;
        if receipt.terminal.is_some()
            || receipt.frames != 0
            || queue.reserved() != Some(token)
            || !queue
                .part(token)
                .is_some_and(|p| p.group == group && p.index == part)
        {
            return Err(SessionError::Conflict);
        }
        if queue.current().is_some() || queue.suspended() {
            return Err(SessionError::Busy);
        }
        queue.stamp(token).ok_or(SessionError::UnknownPlayback)
    }

    /// O alvo é validado antes de limpar. Uma solicitação atrasada para A
    /// nunca pode alcançar B. Uma repetição só lê o recibo de A.
    pub fn accept_cut(
        &mut self,
        target: &Playback,
        command: &str,
    ) -> Result<ClearReceipt, SessionError> {
        let fresh = self.cancellation(&target.session, command).is_none();
        if fresh {
            self.active(&target.session)?;
            let speech = self.receipt(target).ok_or(SessionError::UnknownPlayback)?;
            let queue = self.queue().ok_or(SessionError::UnknownPlayback)?;
            if speech.terminal.is_some()
                || queue.current().or(queue.reserved()) != Some(target.play.token)
            {
                return Err(SessionError::Cancel(CancelError::TargetMismatch));
            }
            self.clear(&target.session, command)?;
        }
        let mut cut = self.checked_cut(target, command)?;
        if cut.target.is_some() {
            return self.ack_cancel(command, target).map(|(r, _)| r);
        }
        // O leitor pode já ter saído em clear. O primeiro retorno de
        // aceitação continua sendo somente ACK, inclusive nesse caso.
        if fresh {
            cut.confirmed = false;
            cut.outcome = None;
        }
        Ok(cut)
    }

    /// A fila confirma imediatamente o descarte de uma reserva sem fala
    /// atual. A ponte só confirma o fim do leitor após observar o terminal.
    fn checked_cut(&self, target: &Playback, command: &str) -> Result<ClearReceipt, SessionError> {
        let mut cut = self
            .cancellation(&target.session, command)
            .ok_or(SessionError::Cancel(CancelError::UnknownCancel))?
            .clone();
        let speech = self.receipt(target).ok_or(SessionError::UnknownPlayback)?;
        if cut.target.is_none() && cut.discarded.first() == Some(&target.play.token) {
            cut.confirmed = speech.terminal == Some(Terminal::Cancelled);
            cut.outcome = cut.confirmed.then_some(Terminal::Cancelled);
        } else if cut.target.as_ref() != Some(target) {
            return Err(SessionError::Cancel(CancelError::TargetMismatch));
        }
        Ok(cut)
    }

    /// Consultável mesmo após a perda da resposta ou troca de geração.
    pub fn prove_cut(
        &mut self,
        target: &Playback,
        command: &str,
    ) -> Result<ClearReceipt, SessionError> {
        let cut = self.checked_cut(target, command)?;
        if cut.target.is_some() {
            return self.confirm_cancel(command, target).map(|(r, _)| r);
        }
        if !cut.confirmed {
            return Err(SessionError::Cancel(CancelError::CancelPending));
        }
        Ok(cut)
    }
}
