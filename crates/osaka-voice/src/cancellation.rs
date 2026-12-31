//! Recibos do ensaio em memória. A fila existente decide quais tokens
//! descartar e quando a fala atual pode ceder a vez à próxima.
use super::{snapshot, Play, Reservation, Session, VoiceConsumer};
use osaka_store::{Error, GuildId};
use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Playback {
    pub guild_id: GuildId,
    pub session: Session,
    pub play: Play,
}

/// Somente resultados finais da reprodução podem liberar a fila.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Terminal {
    Cancelled,
    Completed,
    Partial,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ClearReceipt {
    pub command_id: String,
    pub target: Option<Playback>,
    /// Geração da fila logo após a limpeza, independente da sessão de voz.
    pub generation: u64,
    pub discarded: Vec<u64>,
    pub acknowledged: bool,
    pub confirmed: bool,
    pub outcome: Option<Terminal>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CancelError {
    InvalidId,
    Conflict,
    CancelPending,
    UnknownCancel,
    TargetMismatch,
}

impl CancelError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::InvalidId => "invalid_id",
            Self::Conflict => "conflict",
            Self::CancelPending => "cancel_pending",
            Self::UnknownCancel => "unknown_cancel",
            Self::TargetMismatch => "target_mismatch",
        }
    }
}

enum Command {
    Played,
    RejectedDuringCancel,
    Clear(Box<ClearReceipt>),
}

/// Os IDs valem por guilda ao longo do ensaio, inclusive se uma fila nova
/// reutilizar o token ou a geração de uma fila que já foi liberada.
#[derive(Default)]
pub(super) struct History {
    commands: BTreeMap<String, Command>,
    requests: BTreeSet<String>,
    pending: Option<String>,
}

// Mesmos limites de osaka-tts. Não truncar nem normalizar uma identidade.
pub(super) fn valid_id(value: &str, limit: usize) -> bool {
    !value.is_empty()
        && !value.chars().any(|c| c.is_whitespace() || c.is_control())
        && value.chars().count() <= limit
}

impl Playback {
    pub(super) fn valid_ids(&self) -> bool {
        self.session.bot_id != 0
            && valid_id(&self.session.worker_id, usize::MAX)
            && valid_id(&self.play.command_id, 96)
            && valid_id(&self.play.tts_request_id, 80)
    }
}

impl History {
    pub(super) fn remember_request(&mut self, playback: &Playback) {
        self.requests.insert(playback.play.tts_request_id.clone());
    }

    pub(super) fn accepts(&self, playback: &Playback, previous: Option<&Playback>) -> bool {
        !self.commands.contains_key(&playback.play.command_id)
            && match previous {
                Some(prior) => {
                    prior.play.tts_request_id == playback.play.tts_request_id
                        && prior.session == playback.session
                }
                None => !self.requests.contains(&playback.play.tts_request_id),
            }
    }

    pub(super) fn cancellation(&self, command_id: &str) -> Option<&ClearReceipt> {
        match self.commands.get(command_id)? {
            Command::Clear(receipt) => Some(receipt),
            _ => None,
        }
    }

    fn local_playback(&self, r: &Reservation, previous: Option<&Playback>) -> Playback {
        // Um ID fornecido por um ensaio misto pode coincidir com o próximo
        // ID automático. Somente a mesma ocorrência compartilha o pedido.
        let mut n = self.commands.len();
        loop {
            let command_id = format!("legacy-play-{}-{n}", r.guild);
            let tts_request_id = previous
                .map(|p| p.play.tts_request_id.clone())
                .unwrap_or_else(|| format!("legacy-request-{}-{n}", r.guild));
            if !self.commands.contains_key(&command_id)
                && (previous.is_some() || !self.requests.contains(&tts_request_id))
            {
                return Playback {
                    guild_id: r.guild,
                    session: previous
                        .map(|p| p.session.clone())
                        .unwrap_or_else(|| Session {
                            bot_id: 1,
                            worker_id: "replay".into(),
                            generation: 0,
                        }),
                    play: Play {
                        token: r.token,
                        tts_request_id,
                        command_id,
                    },
                };
            }
            n += 1;
        }
    }
}

impl super::ActiveQueue {
    // A continuação de uma ocorrência pertence ao mesmo pedido e executor.
    pub(super) fn previous_part(&self, token: u64) -> Option<&Playback> {
        self.last_playback
            .as_ref()
            .filter(|p| self.queue.same_group(p.play.token, token))
    }
}

impl VoiceConsumer {
    /// Atribui o primeiro quadro ao executor que o consumiu. Uma mudança
    /// posterior de roteamento não altera o alvo de uma limpeza.
    pub fn try_start_on(&mut self, r: &Reservation, playback: Playback) -> Result<bool, Error> {
        self.start(r, Some(playback), None)
    }

    pub(super) fn start(
        &mut self,
        r: &Reservation,
        supplied: Option<Playback>,
        reader: Option<&super::pcm::Stream>,
    ) -> Result<bool, Error> {
        let state = snapshot(self.store.voice(r.guild)?);
        let Some(slot) = self
            .active
            .get_mut(&r.guild.get())
            .filter(|s| r.belongs_to(s))
        else {
            return Ok(false);
        };
        slot.reap_abandoned();
        // Uma reserva entregue a PCM só pode começar no consumo daquele leitor.
        match (slot.reserved_pcm.as_deref(), reader) {
            (None, None) => {}
            (Some(owner), Some(actual)) if std::ptr::eq(owner, actual) => {}
            _ => return Ok(false),
        }
        if supplied.as_ref().is_some_and(|p| {
            p.guild_id != r.guild || !p.valid_ids() || p.play.token == 0 || p.play.token != r.token
        }) {
            return Err(Error::InvalidUpdate);
        }

        let previous = slot.previous_part(r.token);
        let history = self.history.entry(r.guild.get()).or_default();
        let playback = supplied.unwrap_or_else(|| history.local_playback(r, previous));
        let play = &playback.play;
        if !history.accepts(&playback, previous) {
            return Err(Error::Conflict);
        }
        if !slot
            .queue
            .try_start(state, r.token)
            .map_err(|_| Error::InvalidRevision)?
        {
            slot.stop_revoked();
            return Ok(false);
        }
        history
            .commands
            .insert(play.command_id.clone(), Command::Played);
        history.remember_request(&playback);
        slot.last_playback = Some(playback);
        slot.playing_pcm = slot.reserved_pcm.take();
        Ok(true)
    }

    /// Limpa a fila mesmo quando a fonte suspendeu a voz. O segundo valor
    /// distingue um efeito novo da consulta ao recibo de um comando anterior.
    pub fn clear(
        &mut self,
        id: GuildId,
        command_id: &str,
    ) -> Result<(ClearReceipt, bool), CancelError> {
        if !valid_id(command_id, 96) {
            return Err(CancelError::InvalidId);
        }
        let history = self.history.entry(id.get()).or_default();
        if let Some(command) = history.commands.get(command_id) {
            return match command {
                Command::Clear(receipt) => Ok((receipt.as_ref().clone(), false)),
                Command::Played => Err(CancelError::Conflict),
                Command::RejectedDuringCancel => Err(CancelError::CancelPending),
            };
        }
        if history.pending.is_some() {
            // Uma repetição tardia desta recusa não pode atingir outra fala.
            history
                .commands
                .insert(command_id.into(), Command::RejectedDuringCancel);
            return Err(CancelError::CancelPending);
        }

        let mut receipt = ClearReceipt {
            command_id: command_id.into(),
            target: None,
            generation: 0,
            discarded: Vec::new(),
            acknowledged: true,
            confirmed: true,
            outcome: None,
        };
        if let Some(slot) = self.active.get_mut(&id.get()) {
            // Uma fala abandonada antes deste comando já não tem executor
            // a quem solicitar uma confirmação nova.
            slot.reap_abandoned();
            let queue = &mut slot.queue;
            let before = queue.discarded().len();
            if let Some(token) = queue.clear() {
                let target = slot
                    .last_playback
                    .as_ref()
                    .expect("primeiro quadro registrado");
                debug_assert_eq!(target.play.token, token);
                receipt.target = Some(target.clone());
                receipt.acknowledged = false;
                receipt.confirmed = false;
                history.pending = Some(command_id.into());
            }
            receipt.generation = queue.generation();
            receipt.discarded = queue.discarded()[before..].to_vec();
            slot.stop_revoked();
            if let Some(reader) = &slot.playing_pcm {
                reader.stop();
            }
        }
        history
            .commands
            .insert(command_id.into(), Command::Clear(Box::new(receipt.clone())));
        Ok((receipt, true))
    }

    /// A aceitação do pedido não comprova o término da fonte de áudio.
    pub fn ack_cancel(
        &mut self,
        id: GuildId,
        command_id: &str,
        target: &Playback,
    ) -> Result<(ClearReceipt, bool), CancelError> {
        self.receive(id, command_id, target, None, None)
    }

    /// Uma prova terminal do executor original também confirma a aceitação.
    pub fn confirm_cancel(
        &mut self,
        id: GuildId,
        command_id: &str,
        target: &Playback,
        outcome: Terminal,
    ) -> Result<(ClearReceipt, bool), CancelError> {
        self.receive(id, command_id, target, Some(outcome), None)
    }

    pub(super) fn receive(
        &mut self,
        id: GuildId,
        command_id: &str,
        target: &Playback,
        outcome: Option<Terminal>,
        origin: Option<&Reservation>,
    ) -> Result<(ClearReceipt, bool), CancelError> {
        if !valid_id(command_id, 96) || !target.valid_ids() {
            return Err(CancelError::InvalidId);
        }
        let history = self
            .history
            .get_mut(&id.get())
            .ok_or(CancelError::UnknownCancel)?;
        let Some(Command::Clear(receipt)) = history.commands.get_mut(command_id) else {
            return Err(CancelError::UnknownCancel);
        };
        if target.guild_id != id || receipt.target.as_ref() != Some(target) {
            return Err(CancelError::TargetMismatch);
        }
        let mut changed = !receipt.acknowledged;
        if let Some(result) = outcome {
            if let Some(previous) = receipt.outcome {
                if previous != result {
                    return Err(CancelError::Conflict);
                }
            } else {
                if history.pending.as_deref() != Some(command_id)
                    || !self.active.get_mut(&id.get()).is_some_and(|slot| {
                        if origin.is_some_and(|r| !r.belongs_to(slot))
                            || slot.last_playback.as_ref() != Some(target)
                            || slot.playing_pcm.as_ref().is_some_and(|s| !s.proves(result))
                            || !slot.queue.confirm_cancel(target.play.token)
                        {
                            return false;
                        }
                        slot.playing_pcm = None;
                        true
                    })
                {
                    return Err(CancelError::TargetMismatch);
                }
                history.pending = None;
                receipt.confirmed = true;
                receipt.outcome = Some(result);
                changed = true;
            }
        }
        receipt.acknowledged = true;
        Ok((receipt.as_ref().clone(), changed))
    }
}
