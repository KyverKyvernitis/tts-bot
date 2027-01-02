//! O operador de laboratório fornece a reserva em canal separado do comando.
//! O token nunca entra no controle do worker. Este registro pertence à tarefa
//! de voz, sobrevive à troca de cogs e não é recriado a cada consulta.
use guild_source::{
    voice_control::{ControlError, VoiceControl},
    worker_transport::WorkerProcess,
};
use osaka_music::{
    protocol::{Action, Command, Scope},
    worker::control::Error,
};
use osaka_voice::{Play, Playback, Session};
use serde::Deserialize;
use serde_json::{json, Value};
use std::{collections::HashMap, time::Instant};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Target {
    bot_id: u64,
    guild_id: u64,
    worker_id: String,
    generation: u64,
    command_id: String,
    tts_request_id: String,
    token: u64,
}

pub(super) fn target(row: Value, c: &Command) -> super::Result<Playback> {
    if !row.is_object() {
        return Err("invalid_target");
    }
    let t: Target = serde_json::from_value(row).map_err(|_| "invalid_target")?;
    let matches_id = match &c.action {
        Action::Play { .. } => t.command_id == c.command_id,
        Action::Query { target_command_id } => &t.command_id == target_command_id,
        Action::Cancel => t.command_id != c.command_id,
    };
    if t.token == 0
        || !matches_id
        || t.bot_id != c.scope.bot_id
        || t.guild_id != c.scope.guild_id
        || t.worker_id != c.origin.worker_id
        || t.generation != c.origin.generation
        || t.generation == 0
        || t.tts_request_id != c.tts_request_id
    {
        return Err("wrong_target");
    }
    Ok(Playback {
        guild_id: t
            .guild_id
            .to_string()
            .parse()
            .map_err(|_| "invalid_target")?,
        session: Session {
            bot_id: t.bot_id,
            worker_id: t.worker_id,
            generation: t.generation,
        },
        play: Play {
            token: t.token,
            command_id: t.command_id,
            tts_request_id: t.tts_request_id,
        },
    })
}

#[derive(Default)]
pub(super) struct Sessions(HashMap<Scope, VoiceControl>);

impl Sessions {
    pub fn send(
        &mut self,
        peer: &mut WorkerProcess,
        target: Playback,
        c: Command,
        now: u64,
        limit: Instant,
    ) -> Value {
        let mut row = json!({"bot_id":c.scope.bot_id,"guild_id":c.scope.guild_id,
            "generation":c.origin.generation,"worker_id":c.origin.worker_id,
            "token":target.play.token,"command_id":target.play.command_id,
            "tts_request_id":target.play.tts_request_id,"local_command_id":c.command_id});
        if !peer.usable() {
            row["error"] = json!("offline");
            return row;
        }
        if Instant::now() >= limit || now >= c.deadline_ms {
            row["error"] = json!("expired");
            return row;
        }
        let new = !self.0.contains_key(&c.scope);
        if new && !matches!(c.action, Action::Play { .. }) {
            row["error"] = json!("stale");
            return row;
        }
        let session = self
            .0
            .entry(c.scope)
            .or_insert_with(|| VoiceControl::new(c.scope, c.origin.clone()));
        // Uma recusa correlacionada continua sendo uma troca bem formada.
        // Não descartar o transporte por conflito local ou origem incorreta.
        let result = peer
            .transact(limit, |io| {
                let state = match c.action {
                    Action::Play { .. } => session.intent(&target, &c, now, io),
                    Action::Cancel => {
                        session.cancel(&target, &c.command_id, c.deadline_ms, now, io)
                    }
                    Action::Query { .. } => {
                        session.query(&target, &c.command_id, c.deadline_ms, now, io)
                    }
                };
                match state {
                    Err(ControlError::Transport(e)) => Err(e),
                    other => Ok(other),
                }
            })
            .unwrap_or_else(|e| Err(ControlError::Transport(e)));
        if new && session.state(&target).is_none() {
            self.0.remove(&c.scope);
        }
        match result {
            Ok(p) if Instant::now() < limit => {
                row["terminal"] = json!(p.is_terminal());
                row["frames"] = json!(p.frames);
                row["outcome"] = json!(p.outcome);
                row["cancel_acknowledged"] = json!(p.cancel_acknowledged);
            }
            Ok(_) => {
                peer.invalidate();
                row["error"] = json!("unknown");
            }
            Err(error) => {
                row["error"] = json!(match error {
                    ControlError::Busy => "busy",
                    ControlError::Conflict => "conflict",
                    ControlError::Stale => "stale",
                    ControlError::Uncertain => "uncertain",
                    ControlError::Refused(ref reason) => reason,
                    ControlError::Transport(_) if !peer.usable() => "unknown",
                    ControlError::Transport(Error::Expired) => "expired",
                    ControlError::Transport(Error::Invalid | Error::TooLarge) => "invalid_command",
                    _ => "unknown",
                });
            }
        }
        row
    }
}
