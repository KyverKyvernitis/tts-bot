use crate::{commands::Command, Replay};
use osaka_store::{Error, GuildId, ReceiptKey};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::BTreeSet;
use tts_policy::pending::Entry;

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub(super) enum Operation {
    Observe { records: Vec<Value> },
    Refresh { records: Vec<Value> },
    Command { command: Command },
    Admit { entries: Vec<Entry> },
    Reserve {},
    Prepared { token: u64 },
    FirstFrame { token: u64 },
    Finish { token: u64 },
    Abort { token: u64 },
    Deliver { revision: u64 },
    Confirm { revision: u64 },
    Status {},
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
            Command { command } => self.commands.dispatch(id, voice.store().get(id), &command),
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
            Prepared { token } | FirstFrame { token } | Finish { token } | Abort { token } => {
                let handle = self.handles.get(&(id.get(), token)).ok_or("stale_token")?;
                let changed = match op {
                    Prepared { .. } => voice.prepared(handle),
                    FirstFrame { .. } => voice.try_start(handle).map_err(code)?,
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
            Status {} => Ok(json!({})),
        }
    }
}
