//! Ponte do núcleo para #58. Compilar no ponto de composição que já conhece
//! osaka_voice e osaka_music, como em tests/control/paired.rs. Cada cliente
//! dura tanto quanto a sessão, mesmo que o transporte seja substituído.
//! Não há fila, leitor, mixer ou autoridade de reprodução no cliente.
mod pipe;
mod session;

pub use pipe::Pipe;
pub use session::{accept_cancel, authorization, prove_cancel, snapshot};

use osaka_music::{
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
    worker::control::{Error, Operation, Request, Transport},
};
use osaka_voice::{session::SessionError, Playback};
use serde_json::Value;
use std::collections::{HashMap, HashSet};

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ControlError {
    Conflict,
    Busy,
    Stale,
    Refused(String),
    Transport(Error),
    Session(SessionError),
}

impl From<Error> for ControlError {
    fn from(error: Error) -> Self {
        Self::Transport(error)
    }
}

impl From<SessionError> for ControlError {
    fn from(error: SessionError) -> Self {
        Self::Session(error)
    }
}

/// Última evidência recebida. O token de música do JSON nunca substitui a
/// reserva de voz. O ACK de cancelamento não constitui um resultado final.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Progress {
    pub playback: Playback,
    pub frames: u64,
    pub outcome: Option<Outcome>,
    pub cancel_acknowledged: bool,
}

impl Progress {
    pub fn is_terminal(&self) -> bool {
        !matches!(self.outcome, None | Some(Outcome::Unknown))
    }
}

struct Attempt {
    play: Command,
    progress: Progress,
    cut: Option<(String, u64)>,
    last_sent: u64,
}

impl Attempt {
    /// A consulta e o corte conservam o pedido e a origem. Têm comando e
    /// prazo próprios, inclusive quando o prazo da síntese já venceu.
    fn command(&self, id: &str, deadline_ms: u64, action: Action) -> Command {
        Command {
            scope: self.play.scope,
            origin: self.play.origin.clone(),
            command_id: id.into(),
            tts_request_id: self.play.tts_request_id.clone(),
            deadline_ms,
            action,
        }
    }

    fn observe(&mut self, reply: &Value) -> Result<(), ControlError> {
        // send_at já validou os IDs locais e de transporte, o hash do JSON
        // efetivamente enviado e o recibo em relação ao comando consultado.
        let frames = reply["frames"].as_u64().ok_or(Error::Uncorrelated)?;
        if frames < self.progress.frames {
            return Err(ControlError::Stale);
        }
        let status = reply["status"].as_str();
        let outcome = if reply["receipt"].is_null() {
            if status != Some(if frames == 0 { "pending" } else { "playing" }) {
                return Err(Error::Uncorrelated.into());
            }
            // Voltar a enxergar o cursor não desfaz uma incerteza anterior.
            self.progress.outcome
        } else {
            let receipt: Receipt = serde_json::from_value(reply["receipt"].clone())
                .map_err(|_| Error::Uncorrelated)?;
            let unknown = receipt.outcome == Outcome::Unknown;
            // A barreira anterior à partida pode registrar "cancelled"
            // sem saber se o primeiro quadro foi observado.
            let consistent = match receipt.first_frame_observed {
                Some(observed) => observed == (frames > 0),
                None => unknown || frames == 0,
            };
            if !consistent
                || !receipt.matches(&self.play)
                || status != Some(if unknown { "unknown" } else { "ended" })
            {
                return Err(Error::Uncorrelated.into());
            }
            Some(receipt.outcome)
        };
        self.progress.frames = frames;
        self.progress.outcome = outcome;
        Ok(())
    }

    fn send(
        &mut self,
        request: Request,
        now: u64,
        transport: &mut impl Transport,
    ) -> Result<Progress, ControlError> {
        if now < self.last_sent {
            return Err(ControlError::Stale);
        }
        self.last_sent = now;
        let result = request
            .send_at(transport, now)
            .map_err(ControlError::from)
            .and_then(|reply| {
                let fresh = reply["fresh"].as_bool().ok_or(Error::Uncorrelated)?;
                if reply["ok"] != true {
                    // Só uma recusa explícita do dispatcher prova que a
                    // intenção não foi aceita. Uma resposta ambígua bloqueia.
                    let status = reply["status"].as_str().ok_or(Error::Uncorrelated)?;
                    if !fresh
                        && reply["receipt"].is_null()
                        && matches!(
                            status,
                            "wrong_owner"
                                | "busy"
                                | "conflict"
                                | "stale"
                                | "invalid"
                                | "expired"
                                | "offline"
                        )
                    {
                        return Err(ControlError::Refused(status.into()));
                    }
                    return Err(Error::Uncorrelated.into());
                }
                match request.action {
                    Operation::Cancel(_) => {
                        // Um pedido pode abranger várias partes. O cancelamento
                        // não pode anexar como evidência o comando de outra.
                        if !reply["receipt"].is_null()
                            && reply["receipt"]["command_id"] != self.play.command_id
                        {
                            return Err(Error::Uncorrelated.into());
                        }
                        self.progress.cancel_acknowledged = true;
                        self.progress.outcome = Some(Outcome::Unknown);
                        Ok(())
                    }
                    Operation::Tts(_)
                        if fresh
                            && (reply["status"] != "pending"
                                || reply["frames"] != 0
                                || !reply["receipt"].is_null()) =>
                    {
                        Err(Error::Uncorrelated.into())
                    }
                    Operation::Query(_) if fresh => Err(Error::Uncorrelated.into()),
                    _ => self.observe(&reply),
                }
            });
        if let Err(error) = result {
            self.progress.outcome = Some(Outcome::Unknown);
            return Err(error);
        }
        Ok(self.progress.clone())
    }
}

fn request(command: Command) -> Request {
    Request {
        scope: command.scope,
        origin: command.origin.clone(),
        command_id: command.command_id.clone(),
        deadline_ms: command.deadline_ms,
        action: match command.action {
            Action::Play { .. } => Operation::Tts(command),
            Action::Cancel => Operation::Cancel(command),
            Action::Query { .. } => Operation::Query(command),
        },
    }
}

fn matches_play(p: &Playback, c: &Command) -> bool {
    p.play.token != 0
        && p.guild_id.get() == c.scope.guild_id
        && p.session.bot_id == c.scope.bot_id
        && p.session.worker_id == c.origin.worker_id
        && p.session.generation == c.origin.generation
        && p.play.command_id == c.command_id
        && p.play.tts_request_id == c.tts_request_id
        && matches!(c.action, Action::Play { .. })
}

/// Um registro de controle por bot e guilda. Só as mutações entram no
/// histórico em memória deste laboratório. Consultas não acumulam entradas.
pub struct VoiceControl {
    scope: Scope,
    origin: Origin,
    active: Option<String>,
    plays: HashMap<String, Attempt>,
    cuts: HashSet<String>,
    tokens: HashSet<u64>,
    latest: HashMap<String, String>,
}

impl VoiceControl {
    /// Criar uma vez, para uma origem nova. Reconectar trocando somente
    /// o transporte. Após perder o histórico, não reutilizar a identidade
    /// anterior. Uma consulta por IDs não identifica o texto original.
    pub fn new(scope: Scope, origin: Origin) -> Self {
        Self {
            scope,
            origin,
            active: None,
            plays: HashMap::new(),
            cuts: HashSet::new(),
            tokens: HashSet::new(),
            latest: HashMap::new(),
        }
    }

    pub fn blocked(&self) -> bool {
        self.active.is_some()
    }

    pub fn state(&self, target: &Playback) -> Option<&Progress> {
        let progress = &self.plays.get(&target.play.command_id)?.progress;
        (&progress.playback == target).then_some(progress)
    }

    pub fn rebind(&mut self, next: Origin) -> Result<(), ControlError> {
        if next == self.origin {
            return Ok(());
        }
        if next.generation <= self.origin.generation
            || next.worker_id.is_empty()
            || next
                .worker_id
                .chars()
                .any(|c| c.is_whitespace() || c.is_control())
        {
            return Err(ControlError::Stale);
        }
        if self.blocked() {
            return Err(ControlError::Busy);
        }
        self.origin = next;
        Ok(())
    }

    fn next_part(&self, c: &Command) -> bool {
        let Action::Play {
            group,
            part,
            engine,
            voice,
            format,
            ..
        } = &c.action
        else {
            return false;
        };
        let Some(id) = self.latest.get(&c.tts_request_id) else {
            return *part == 1;
        };
        let last = &self.plays[id];
        last.progress.outcome == Some(Outcome::Completed)
            && last.cut.is_none()
            && last.play.origin == c.origin
            && matches!(&last.play.action,
                Action::Play {group:g, part:i, engine:e, voice:v, format:f, ..}
                if i.checked_add(1) == Some(*part) && (g, e, v, f) == (group, engine, voice, format))
    }

    /// Enviar uma vez. Repetições idênticas leem o estado local, mesmo se
    /// a resposta original se perdeu. Só query consulta o executor de novo.
    pub fn intent(
        &mut self,
        target: &Playback,
        play: &Command,
        now: u64,
        transport: &mut impl Transport,
    ) -> Result<Progress, ControlError> {
        if play.scope != self.scope || play.origin != self.origin {
            return Err(ControlError::Stale);
        }
        if !matches_play(target, play) || self.cuts.contains(&play.command_id) {
            return Err(ControlError::Conflict);
        }
        if let Some(old) = self.plays.get(&play.command_id) {
            if old.play != *play || &old.progress.playback != target {
                return Err(ControlError::Conflict);
            }
            return Ok(old.progress.clone());
        }
        if self.blocked() {
            return Err(ControlError::Busy);
        }
        if self.tokens.contains(&target.play.token) || !self.next_part(play) {
            return Err(ControlError::Conflict);
        }
        let req = request(play.clone());
        // Erros locais (incluindo prazo e tamanho) não ocupam o executor.
        req.encode_at(now)?;
        let mut attempt = Attempt {
            play: play.clone(),
            progress: Progress {
                playback: target.clone(),
                frames: 0,
                outcome: None,
                cancel_acknowledged: false,
            },
            cut: None,
            last_sent: now,
        };
        let result = attempt.send(req, now, transport);
        // Uma negativa explícita de TTS não cria vínculo. Em particular,
        // consultar um ID em conflito poderia recuperar a fala de outro texto.
        if matches!(result, Err(ControlError::Refused(_))) {
            return result;
        }
        if !attempt.progress.is_terminal() {
            self.active = Some(play.command_id.clone());
        }
        self.tokens.insert(target.play.token);
        self.latest
            .insert(play.tts_request_id.clone(), play.command_id.clone());
        self.plays.insert(play.command_id.clone(), attempt);
        result
    }

    fn target(&mut self, target: &Playback) -> Result<&mut Attempt, ControlError> {
        let attempt = self
            .plays
            .get_mut(&target.play.command_id)
            .ok_or(ControlError::Stale)?;
        if &attempt.progress.playback != target || attempt.play.origin != self.origin {
            return Err(ControlError::Conflict);
        }
        Ok(attempt)
    }

    /// Consultar o comando original. Um prazo novo para a leitura não
    /// prolonga a fala. Não aceitar redução do cursor nem resposta antiga.
    pub fn query(
        &mut self,
        target: &Playback,
        id: &str,
        deadline_ms: u64,
        now: u64,
        transport: &mut impl Transport,
    ) -> Result<Progress, ControlError> {
        if self.plays.contains_key(id) || self.cuts.contains(id) {
            return Err(ControlError::Conflict);
        }
        let attempt = self.target(target)?;
        if attempt.progress.is_terminal() {
            return Ok(attempt.progress.clone());
        }
        let action = Action::Query {
            target_command_id: target.play.command_id.clone(),
        };
        let req = request(attempt.command(id, deadline_ms, action));
        req.encode_at(now)?;
        let result = attempt.send(req, now, transport)?;
        if result.is_terminal() {
            self.active = None;
        }
        Ok(result)
    }

    /// A primeira solicitação de corte fixa seu ID e prazo. Uma resposta
    /// perdida requer consulta ao play, inclusive se o ACK nunca chegou.
    pub fn cancel(
        &mut self,
        target: &Playback,
        id: &str,
        deadline_ms: u64,
        now: u64,
        transport: &mut impl Transport,
    ) -> Result<Progress, ControlError> {
        let used = self.plays.contains_key(id) || self.cuts.contains(id);
        let attempt = self.target(target)?;
        if let Some((prior, deadline)) = &attempt.cut {
            if prior == id && *deadline == deadline_ms {
                return Ok(attempt.progress.clone());
            }
            return Err(ControlError::Conflict);
        }
        if used || attempt.progress.is_terminal() {
            return Err(ControlError::Conflict);
        }
        if now < attempt.last_sent {
            return Err(ControlError::Stale);
        }
        let req = request(attempt.command(id, deadline_ms, Action::Cancel));
        req.encode_at(now)?;
        let result = attempt.send(req, now, transport);
        if !matches!(result, Err(ControlError::Refused(_))) {
            attempt.cut = Some((id.into(), deadline_ms));
        }
        self.cuts.insert(id.into());
        result
    }
}
