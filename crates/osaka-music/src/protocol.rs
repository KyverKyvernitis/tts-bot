//! Normalized v1 data for offline comparison. A query looks up a receipt
//! on the original executor. A legacy agent's status is not proof of playback.

use crate::compatibility::Wire;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

const COMMAND_LIMIT: usize = 96;
const REQUEST_LIMIT: usize = 80;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RouteError {
    Invalid,
    Expired,
    Unsupported,
}

#[derive(Clone, Copy, Debug, Hash, PartialEq, Eq, Serialize, Deserialize)]
pub struct Scope {
    pub bot_id: u64,
    pub guild_id: u64,
}

#[derive(Clone, Debug, Hash, PartialEq, Eq, Serialize, Deserialize)]
pub struct Origin {
    pub worker_id: String,
    /// Voice session generation, independent of queue cuts and job attempts.
    pub generation: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "action")]
pub enum Action {
    #[serde(rename = "tts")]
    Play {
        text: String,
        engine: String,
        voice: String,
        #[serde(rename = "audio_format")]
        format: String,
        group: String,
        part: u32,
    },
    #[serde(rename = "cancel_tts")]
    Cancel,
    #[serde(rename = "query")]
    Query { target_command_id: String },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Command {
    #[serde(flatten)]
    pub scope: Scope,
    #[serde(flatten)]
    pub origin: Origin,
    pub command_id: String,
    pub tts_request_id: String,
    #[serde(flatten)]
    pub action: Action,
    /// Absolute deadline on the scenario clock, preserved on every hop.
    pub deadline_ms: u64,
}

// Python strips the command ID and slices IDs by Unicode code point.
// Reject lossy input before two different IDs can share a receipt.
pub(crate) fn valid_id(id: &str) -> bool {
    !id.is_empty() && !id.chars().any(|c| c.is_whitespace() || c.is_control())
}

fn validate_ids(
    scope: Scope,
    command: &str,
    request: &str,
    worker: &str,
) -> Result<(), &'static str> {
    if scope.bot_id == 0 || scope.guild_id == 0 {
        return Err("invalid bot_id or guild_id");
    }
    if !valid_id(command) || command.chars().count() > COMMAND_LIMIT {
        return Err("invalid command_id");
    }
    if !valid_id(request) || request.chars().count() > REQUEST_LIMIT {
        return Err("invalid tts_request_id");
    }
    if !valid_id(worker) {
        return Err("invalid worker_id");
    }
    Ok(())
}

impl Command {
    /// Check identity and payload before admission. Time and session
    /// ownership are checked separately by the executor.
    pub fn validate(&self) -> Result<(), &'static str> {
        validate_ids(
            self.scope,
            &self.command_id,
            &self.tts_request_id,
            &self.origin.worker_id,
        )?;
        match &self.action {
            Action::Play {
                text,
                engine,
                format,
                group,
                part,
                ..
            } => {
                if text.trim().is_empty() || engine.trim().is_empty() || format.trim().is_empty() {
                    return Err("play requires text, engine and format");
                }
                if !valid_id(group) || *part == 0 {
                    return Err("play requires a group and a one-based part");
                }
            }
            Action::Query { target_command_id } => {
                if !valid_id(target_command_id)
                    || target_command_id.chars().count() > COMMAND_LIMIT
                    || target_command_id == &self.command_id
                {
                    return Err("invalid target_command_id");
                }
            }
            Action::Cancel => {}
        }
        Ok(())
    }

    pub fn remaining_ms(&self, now_ms: u64) -> u64 {
        self.deadline_ms.saturating_sub(now_ms)
    }

    /// The overlay bridge accepts 1–90 seconds. Do not round up a shorter
    /// remainder or turn an expired request into a new one.
    pub fn transport_timeout_ms(&self, now_ms: u64) -> Option<u64> {
        let remaining = self.remaining_ms(now_ms);
        (remaining >= 1_000).then_some(remaining.min(90_000))
    }

    // The legacy cache keys only on command_id. Use distinct namespaces for
    // commands and speech. The worker's UTF-8 byte length separates it from
    // the final, opaque ID even if either contains the delimiter.
    fn scoped_id(&self, kind: &str, id: &str, limit: usize) -> Result<String, &'static str> {
        self.validate()?;
        let worker = &self.origin.worker_id;
        let prefix = format!(
            "{kind}:{:x}:{:x}:{:x}:{}:",
            self.scope.bot_id,
            self.scope.guild_id,
            self.origin.generation,
            worker.len()
        );
        if prefix.len() + worker.chars().count() + 1 + id.chars().count() <= limit {
            return Ok(format!("{prefix}{worker}:{id}"));
        }

        // Compact only the overflowing field. Hash the versioned binary
        // identity, with byte lengths, independently of the readable format.
        let mut digest = Sha256::new();
        digest.update(b"osaka:wire:v1\0");
        digest.update(kind.as_bytes());
        digest.update(self.scope.bot_id.to_be_bytes());
        digest.update(self.scope.guild_id.to_be_bytes());
        digest.update(self.origin.generation.to_be_bytes());
        for field in [worker.as_str(), id] {
            let len = u32::try_from(field.len()).map_err(|_| "wire field exceeds u32 bytes")?;
            digest.update(len.to_be_bytes());
            digest.update(field.as_bytes());
        }
        Ok(format!("{kind}1-{:x}", digest.finalize()))
    }

    pub fn transport_id(&self) -> Result<String, &'static str> {
        self.scoped_id("c", &self.command_id, COMMAND_LIMIT)
    }

    /// Stable across play and cancellation of the same speech at its origin.
    pub fn transport_request_id(&self) -> Result<String, &'static str> {
        self.scoped_id("r", &self.tts_request_id, REQUEST_LIMIT)
    }

    fn current_projection(&self, now_ms: u64) -> Result<(String, String, u64), RouteError> {
        if matches!(self.action, Action::Query { .. }) {
            return Err(RouteError::Unsupported);
        }
        Ok((
            self.transport_id().map_err(|_| RouteError::Invalid)?,
            self.transport_request_id()
                .map_err(|_| RouteError::Invalid)?,
            self.transport_timeout_ms(now_ms)
                .ok_or(RouteError::Expired)?,
        ))
    }

    /// Validate before reserving a source. V1 carries scope and origin in
    /// separate fields, so its local IDs need no legacy expansion.
    pub fn validate_route(&self, wire: Wire, now_ms: u64) -> Result<u64, RouteError> {
        if wire == Wire::Current {
            return self
                .current_projection(now_ms)
                .map(|(_, _, timeout)| timeout);
        }
        self.validate().map_err(|_| RouteError::Invalid)?;
        self.transport_timeout_ms(now_ms).ok_or(RouteError::Expired)
    }

    /// Compare the overlapping fields of protocolo.py::montar_comando.
    /// This projection omits routing and channel details. It is not a request
    /// to send. Keep the original Command to correlate replies and retries.
    pub fn current_fields(&self, now_ms: u64) -> Result<serde_json::Value, &'static str> {
        let (command_id, request_id, timeout_ms) =
            self.current_projection(now_ms).map_err(|e| match e {
                RouteError::Expired => "insufficient transport budget",
                RouteError::Invalid => "invalid legacy command",
                RouteError::Unsupported => "legacy receipt lookup unavailable",
            })?;
        let mut fields = match &self.action {
            Action::Play {
                text,
                engine,
                voice,
                format,
                ..
            } => serde_json::json!({
                "action": "tts", "text": text, "engine": engine,
                "voice": voice, "audio_format": format,
            }),
            Action::Cancel => serde_json::json!({"action": "cancel_tts"}),
            Action::Query { .. } => return Err("legacy receipt lookup unavailable"),
        };
        fields["task"] = "music_agent_command".into();
        fields["command_id"] = command_id.into();
        fields["tts_request_id"] = request_id.into();
        fields["guild_id"] = self.scope.guild_id.into();
        fields["timeout_seconds"] = (timeout_ms as f64 / 1_000.0).into();
        Ok(fields)
    }
}

/// Simulated transport envelope. The IDs must come from the completed
/// exchange itself. A bare legacy body may omit them and cannot establish
/// this correlation by itself. Never stamp a response with the waiter's IDs.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct CurrentReply {
    pub command_id: String,
    pub tts_request_id: String,
    pub ok: bool,
    pub first_frame_observed: Option<bool>,
    #[serde(default)]
    pub partial_playback: bool,
}

impl CurrentReply {
    /// Check both transport keys before recovering any local identity.
    /// A cancellation acknowledgement cannot serve as a playback receipt.
    pub fn normalize(&self, play: &Command) -> Result<Receipt, &'static str> {
        if !matches!(play.action, Action::Play { .. })
            || self.command_id != play.transport_id()?
            || self.tts_request_id != play.transport_request_id()?
        {
            return Err("uncorrelated playback result");
        }
        let outcome = match (self.ok, self.partial_playback, self.first_frame_observed) {
            (true, false, Some(true)) => Outcome::Completed,
            (false, true, Some(true)) => Outcome::Partial,
            (false, false, Some(false)) => Outcome::FailedBeforeStart,
            (_, false, None) | (false, false, Some(true)) => Outcome::Unknown,
            _ => return Err("contradictory playback evidence"),
        };
        Ok(Receipt {
            scope: play.scope,
            command_id: play.command_id.clone(),
            tts_request_id: play.tts_request_id.clone(),
            worker_id: play.origin.worker_id.clone(),
            generation: play.origin.generation,
            first_frame_observed: self.first_frame_observed,
            partial_playback: self.partial_playback,
            outcome,
            ok: outcome == Outcome::Completed,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Completed,
    Cancelled,
    FailedBeforeStart,
    Partial,
    Unknown,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Receipt {
    #[serde(flatten)]
    pub scope: Scope,
    pub command_id: String,
    pub tts_request_id: String,
    pub worker_id: String,
    pub generation: u64,
    /// Only Some(false) provides explicit evidence of no first frame.
    pub first_frame_observed: Option<bool>,
    pub partial_playback: bool,
    pub outcome: Outcome,
    pub ok: bool,
}

impl Receipt {
    /// Correlate with the original command, independently of outcome.
    pub fn matches(&self, cmd: &Command) -> bool {
        self.scope == cmd.scope
            && self.worker_id == cmd.origin.worker_id
            && self.generation == cmd.origin.generation
            && self.command_id == cmd.command_id
            && self.tts_request_id == cmd.tts_request_id
    }

    /// Validate a normalized playback result. An acknowledgement of the
    /// cancellation command itself is separate from this playback receipt.
    pub fn validate(&self) -> Result<(), &'static str> {
        validate_ids(
            self.scope,
            &self.command_id,
            &self.tts_request_id,
            &self.worker_id,
        )?;
        let frame_matches = match self.outcome {
            Outcome::Completed | Outcome::Partial => self.first_frame_observed == Some(true),
            // Cancellation confirms that playback stopped. It cannot recover
            // missing evidence about whether a frame had already played.
            Outcome::Cancelled => true,
            Outcome::FailedBeforeStart => self.first_frame_observed == Some(false),
            Outcome::Unknown => self.first_frame_observed != Some(false),
        };
        if !frame_matches
            || self.ok != (self.outcome == Outcome::Completed)
            || self.partial_playback != (self.outcome == Outcome::Partial)
        {
            return Err("contradictory playback receipt");
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{from_value, json, to_value, Value};

    fn play() -> Command {
        from_value(json!({
            "bot_id": 123456789012345680_u64, "guild_id": 123456789012345678_u64,
            "worker_id": "w1", "generation": 7,
            "command_id": "c1", "tts_request_id": "f1", "deadline_ms": 90000,
            "action": "tts", "text": "Olá", "engine": "edge", "voice": "v1",
            "audio_format": "mp3", "group": "a", "part": 1
        }))
        .unwrap()
    }

    #[test]
    fn commands_round_trip_with_exact_phone_ids_and_original_executor() {
        let play = play();
        let cancel = Command {
            command_id: "c2".into(),
            action: Action::Cancel,
            ..play.clone()
        };
        let query = Command {
            command_id: "c3".into(),
            action: Action::Query {
                target_command_id: play.command_id.clone(),
            },
            ..play.clone()
        };
        for (command, name) in [(play, "tts"), (cancel, "cancel_tts"), (query, "query")] {
            command.validate().unwrap();
            let wire = to_value(&command).unwrap();
            assert_eq!(wire["action"], name);
            assert_eq!(wire["bot_id"].as_u64(), Some(123456789012345680));
            assert_eq!(wire["guild_id"].as_u64(), Some(123456789012345678));
            assert_eq!(wire["worker_id"], "w1");
            assert_eq!(wire["generation"], 7);
            assert_eq!(wire["tts_request_id"], "f1");
            assert_eq!(from_value::<Command>(wire).unwrap(), command);
        }
    }

    #[test]
    fn lossy_ids_and_ambiguous_targets_are_rejected() {
        let mut command = play();
        command.command_id = "é".repeat(96);
        command.tts_request_id = "ã".repeat(80);
        command.validate().unwrap();
        command.command_id.push('x');
        assert!(command.validate().is_err());
        command.command_id.pop();
        command.tts_request_id.push('x');
        assert!(command.validate().is_err());
        command.tts_request_id.pop();
        for id in ["", " ", " c1", "c1 ", &"x".repeat(97), &command.command_id] {
            let query = Command {
                action: Action::Query {
                    target_command_id: id.to_owned(),
                },
                ..command.clone()
            };
            assert!(query.validate().is_err());
        }
        let mut wire = to_value(command).unwrap();
        for invalid in [
            json!("123456789012345678"),
            json!(1.0),
            json!(-1),
            Value::Null,
        ] {
            wire["guild_id"] = invalid;
            assert!(from_value::<Command>(wire.clone()).is_err());
        }
    }

    #[test]
    fn every_hop_spends_the_same_budget() {
        let command = Command {
            deadline_ms: 120_000,
            ..play()
        };
        assert_eq!(command.remaining_ms(0), 120_000);
        assert_eq!(command.transport_timeout_ms(0), Some(90_000));
        assert_eq!(command.transport_timeout_ms(77_200), Some(42_800));
        assert_eq!(command.transport_timeout_ms(119_000), Some(1_000));
        assert_eq!(command.transport_timeout_ms(119_001), None);
        assert_eq!(command.remaining_ms(120_000), 0);
        assert_eq!(command.remaining_ms(u64::MAX), 0);
        assert_eq!(command.transport_timeout_ms(u64::MAX), None);
    }

    #[test]
    fn current_overlay_fields_use_the_remaining_budget_and_omit_v1_extensions() {
        let mut command = play();
        let request_id = command.transport_request_id().unwrap();
        assert_eq!(
            command.current_fields(47_200).unwrap(),
            json!({
                "task": "music_agent_command", "action": "tts", "guild_id": 123456789012345678_u64,
                "command_id": command.transport_id().unwrap(), "tts_request_id": request_id, "timeout_seconds": 42.8,
                "text": "Olá", "engine": "edge", "voice": "v1", "audio_format": "mp3",
            })
        );
        command.action = Action::Cancel;
        command.command_id = "c2".into();
        assert_eq!(
            command.current_fields(88_000).unwrap(),
            json!({
                "task": "music_agent_command", "action": "cancel_tts", "guild_id": 123456789012345678_u64,
                "command_id": command.transport_id().unwrap(), "tts_request_id": request_id, "timeout_seconds": 2.0,
            })
        );
        assert!(command.current_fields(90_000).is_err());
        command.action = Action::Query {
            target_command_id: "c1".into(),
        };
        command.command_id = "c3".into();
        assert!(command.current_fields(0).is_err());
    }

    #[test]
    fn v1_receipt_requires_explicit_evidence_before_failure_can_be_safe() {
        let mut wire = json!({
            "bot_id": 123456789012345680_u64, "guild_id": 123456789012345678_u64,
            "command_id": "c1", "tts_request_id": "f1", "worker_id": "w1", "generation": 7,
            "first_frame_observed": true, "partial_playback": true, "outcome": "partial", "ok": false
        });
        let partial: Receipt = from_value(wire.clone()).unwrap();
        partial.validate().unwrap();
        assert_eq!(to_value(partial).unwrap(), wire);
        wire.as_object_mut().unwrap().remove("first_frame_observed");
        wire["partial_playback"] = json!(false);
        wire["outcome"] = json!("unknown");
        let mut receipt: Receipt = from_value(wire).unwrap();
        assert_eq!(receipt.first_frame_observed, None);
        receipt.validate().unwrap();
        receipt.outcome = Outcome::Cancelled;
        receipt.validate().unwrap();
        assert_eq!(receipt.first_frame_observed, None);
        receipt.outcome = Outcome::FailedBeforeStart;
        assert!(receipt.validate().is_err());
        receipt.first_frame_observed = Some(false);
        receipt.validate().unwrap();
        receipt.first_frame_observed = Some(true);
        assert!(receipt.validate().is_err());
        receipt.outcome = Outcome::Cancelled;
        receipt.validate().unwrap();
        receipt.ok = true;
        assert!(receipt.validate().is_err());
        receipt.outcome = Outcome::Completed;
        receipt.validate().unwrap();
        receipt.partial_playback = true;
        assert!(receipt.validate().is_err());
    }
}
