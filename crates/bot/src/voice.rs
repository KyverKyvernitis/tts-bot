use crate::{commands::Command, Replay};
use osaka_store::{Error, GuildId, ReceiptKey};
use osaka_voice::{CancelError, ClearReceipt, Play, Playback, Session, Terminal};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::BTreeSet;
use tts_policy::pending::Entry;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Operation {
    Observe {
        records: Vec<Value>,
    },
    Refresh {
        records: Vec<Value>,
    },
    Command {
        command: Command,
    },
    Admit {
        entries: Vec<Entry>,
    },
    Reserve {},
    Prepared {
        token: u64,
    },
    FirstFrame {
        token: u64,
        #[serde(default, deserialize_with = "explicit_play")]
        play: Option<PlayInput>,
    },
    Finish {
        token: u64,
    },
    Abort {
        token: u64,
    },
    Deliver {
        revision: u64,
    },
    Confirm {
        revision: u64,
    },
    #[serde(alias = "_clear")]
    Clear {
        command_id: String,
    },
    AckCancel {
        command_id: String,
        target: Option<Target>,
    },
    ConfirmCancel {
        command_id: String,
        target: Option<Target>,
        outcome: Option<String>,
    },
    Status {},
}

// A identidade é fixada no primeiro quadro. O comando de limpeza não pode
// substituir o executor pelo vínculo vigente quando a resposta chegar.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct PlayInput {
    tts_request_id: String,
    command_id: String,
    session: SessionInput,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SessionInput {
    bot_id: GuildId,
    worker_id: String,
    generation: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Target {
    guild_id: GuildId,
    token: u64,
    play: PlayInput,
}

// O contrato anterior omitia play. Se presente, mesmo null deve ser validado.
fn explicit_play<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<PlayInput>, D::Error> {
    PlayInput::deserialize(d).map(Some)
}

impl Target {
    fn playback(self) -> Playback {
        let session = self.play.session;
        Playback {
            guild_id: self.guild_id,
            play: Play {
                token: self.token,
                tts_request_id: self.play.tts_request_id,
                command_id: self.play.command_id,
            },
            session: Session {
                bot_id: session.bot_id.get(),
                worker_id: session.worker_id,
                generation: session.generation,
            },
        }
    }
}

fn cancellation(result: Result<(ClearReceipt, bool), CancelError>) -> Result<Value, &'static str> {
    let (receipt, changed) = result.map_err(|e| e.code())?;
    let target = receipt.target.map(|p| {
        json!({
            "guild_id": p.guild_id.to_string(),
            "token": p.play.token,
            "play": {
                "tts_request_id": p.play.tts_request_id,
                "command_id": p.play.command_id,
                "session": {
                    "bot_id": p.session.bot_id.to_string(),
                    "worker_id": p.session.worker_id,
                    "generation": p.session.generation,
                },
            },
        })
    });
    let outcome = receipt.outcome.map(|outcome| match outcome {
        Terminal::Cancelled => "cancelled",
        Terminal::Completed => "completed",
        Terminal::Partial => "partial",
    });
    Ok(json!({
        "command_id": receipt.command_id, "changed": changed,
        "generation": receipt.generation, "discarded": receipt.discarded,
        "target": target, "acknowledged": receipt.acknowledged,
        "confirmed": receipt.confirmed, "outcome": outcome,
    }))
}

fn code(err: Error) -> &'static str {
    match err {
        Error::InvalidGuildId => "invalid_guild_id",
        Error::NotGuild => "not_guild",
        Error::InvalidDocument => "invalid_document",
        Error::InvalidRevision => "invalid_revision",
        Error::Conflict => "conflict",
        Error::InvalidUpdate => "invalid_update",
        Error::UnknownReceipt => "unknown_receipt",
        Error::NotApplied => "not_applied",
        Error::Unavailable => "unavailable",
        Error::Unauthorized => "unauthorized",
        Error::Suspended => "suspended",
    }
}

impl Replay {
    pub(super) fn apply(&mut self, id: GuildId, op: Operation) -> Result<Value, &'static str> {
        use Operation::*;
        let receipt = |revision| ReceiptKey {
            guild_id: id,
            section: "tts".to_owned(),
            revision,
        };
        let voice = &mut self.consumer;
        match op {
            Observe { records } => {
                // Mesmo um documento inválido no lote pode revelar um corte.
                let keys = voice.observe_records(id, records).map_err(code)?;
                Ok(json!({"new_receipts": keys.len()}))
            }
            Refresh { records } => {
                let reply = voice.read_bot_records(id, |_| Ok(records)).map_err(code)?;
                voice.finish_bot_read(reply).map_err(code)?;
                Ok(json!({}))
            }
            Command { command } => {
                let mut route = self
                    .commands
                    .dispatch(id, voice.store().get(id), &command)?;
                if route["route"] == "clear" {
                    route["cancellation"] = cancellation(voice.clear(id, &command.clear_id()))?;
                }
                Ok(route)
            }
            Admit { entries } => {
                let mut tokens = BTreeSet::new();
                if entries.is_empty()
                    || entries.iter().any(|e| {
                        e.token == 0
                            || !tokens.insert(e.token)
                            || e.group.trim().is_empty()
                            || e.signature.trim().is_empty()
                    })
                {
                    return Err("invalid_entries");
                }
                let report = voice.admit(id, entries).map_err(code)?;
                if !report.accepted {
                    return Err(if report.deduplicated {
                        "duplicate"
                    } else {
                        "not_admitted"
                    });
                }
                Ok(json!({"evicted": report.evicted, "dropped_count": report.dropped_count}))
            }
            Reserve {} => {
                let handle = voice.reserve(id).ok_or("no_reservation")?;
                let token = handle.token();
                self.handles.insert((id.get(), token), handle);
                Ok(json!({"token": token}))
            }
            Prepared { token } | FirstFrame { token, .. } | Finish { token } | Abort { token } => {
                let handle = self.handles.get(&(id.get(), token)).ok_or("stale_token")?;
                let changed = match op {
                    Prepared { .. } => voice.prepared(handle),
                    FirstFrame {
                        play: Some(play), ..
                    } => voice
                        .try_start_on(
                            handle,
                            Target {
                                guild_id: id,
                                token,
                                play,
                            }
                            .playback(),
                        )
                        .map_err(code)?,
                    FirstFrame { play: None, .. } => voice.try_start(handle).map_err(code)?,
                    Finish { .. } => voice.finish(handle),
                    Abort { .. } => voice.abort(handle),
                    _ => unreachable!(),
                };
                if !changed {
                    return Err("invalid_transition");
                }
                Ok(json!({"token": token}))
            }
            Deliver { revision } => {
                let count = voice.deliver(&receipt(revision)).map_err(code)?;
                Ok(json!({"discarded_count": count}))
            }
            Confirm { revision } => {
                voice.confirm(&receipt(revision)).map_err(code)?;
                Ok(json!({}))
            }
            Clear { command_id } => cancellation(voice.clear(id, &command_id)),
            AckCancel { command_id, target } => {
                let target = target.ok_or("missing_target")?.playback();
                cancellation(voice.ack_cancel(id, &command_id, &target))
            }
            ConfirmCancel {
                command_id,
                target,
                outcome,
            } => {
                let target = target.ok_or("missing_target")?.playback();
                let terminal = match outcome.as_deref() {
                    Some("cancelled") => Terminal::Cancelled,
                    Some("completed") => Terminal::Completed,
                    Some("partial") => Terminal::Partial,
                    _ => return Err("terminal_required"),
                };
                cancellation(voice.confirm_cancel(id, &command_id, &target, terminal))
            }
            Status {} => Ok(json!({})),
        }
    }
}
