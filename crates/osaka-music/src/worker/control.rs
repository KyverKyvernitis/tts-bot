//! One synchronous JSON exchange per control command. The link owns no
//! session or media queue. Disconnecting it cannot stop or replay a source.
//! The phone's fields stay flat. Local fields preserve full session identity
//! and the original deadline, even when a phone ID had to be compacted.

use crate::{
    history::Track,
    protocol::{valid_id, Action, Command, Origin, Receipt, Scope},
};
use serde::de::{self, DeserializeSeed, Deserializer, MapAccess, Visitor};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::fmt;

pub const MAX_CONTROL_BYTES: usize = 64 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Error {
    Invalid,
    Expired,
    TooLarge,
    Offline,
    LostReply,
    Uncorrelated,
}

/// A failed exchange is never retried here. In particular, a lost reply
/// requires consulting the receipt at the original executor.
pub trait Transport {
    fn exchange(&mut self, request: &[u8]) -> Result<Vec<u8>, Error>;
}

impl<F> Transport for F
where
    F: FnMut(&[u8]) -> Result<Vec<u8>, Error>,
{
    fn exchange(&mut self, request: &[u8]) -> Result<Vec<u8>, Error> {
        self(request)
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Operation {
    Enqueue {
        track: Track,
        voice_channel_id: u64,
    },
    Skip,
    Previous,
    Pause,
    Resume,
    Volume(u8),
    Stop,
    Disconnect,
    Status,
    Tts(Command),
    Cancel(Command),
    /// Local v1 extension. A legacy guild status is not a play receipt.
    Query(Command),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Request {
    pub scope: Scope,
    pub origin: Origin,
    pub command_id: String,
    pub deadline_ms: u64,
    pub action: Operation,
}

fn bounded(bytes: &[u8]) -> Result<(), Error> {
    if bytes.len() > MAX_CONTROL_BYTES {
        return Err(Error::TooLarge);
    }
    Ok(())
}

fn encode_json(value: &Value) -> Result<Vec<u8>, Error> {
    let bytes = serde_json::to_vec(value).map_err(|_| Error::Invalid)?;
    bounded(&bytes)?;
    Ok(bytes)
}

// serde_json::Value normally keeps the last occurrence of a duplicate key.
// Never route a packet whose action or identity could depend on the parser.
struct Object;

impl<'de> DeserializeSeed<'de> for Object {
    type Value = Value;

    fn deserialize<D: Deserializer<'de>>(self, decoder: D) -> Result<Value, D::Error> {
        decoder.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Object {
    type Value = Value;

    fn expecting(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        out.write_str("a control object")
    }

    fn visit_unit<E: de::Error>(self) -> Result<Value, E> {
        // An accepted play may not have a terminal receipt yet.
        Ok(Value::Null)
    }

    fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Value, M::Error> {
        let mut fields = Map::new();
        while let Some(name) = map.next_key::<String>()? {
            let value = match name.as_str() {
                "receipt" | "track" => map.next_value_seed(Object)?,
                _ => map.next_value::<Value>()?,
            };
            if fields.insert(name, value).is_some() {
                return Err(de::Error::custom("duplicate control field"));
            }
        }
        Ok(Value::Object(fields))
    }
}

fn read_object(bytes: &[u8]) -> Result<Value, Error> {
    bounded(bytes)?;
    let mut decoder = serde_json::Deserializer::from_slice(bytes);
    let value = (&mut decoder)
        .deserialize_map(Object)
        .map_err(|_| Error::Invalid)?;
    decoder.end().map_err(|_| Error::Invalid)?;
    Ok(value)
}

impl Request {
    fn speech(&self) -> Option<&Command> {
        match &self.action {
            Operation::Tts(c) | Operation::Cancel(c) | Operation::Query(c) => Some(c),
            _ => None,
        }
    }

    fn packet(&self, sent_ms: u64) -> Result<Value, Error> {
        if self.scope.guild_id == 0
            || self.scope.bot_id == 0
            || self.origin.generation == 0
            || !valid_id(&self.origin.worker_id)
            || !valid_id(&self.command_id)
            || self.command_id.chars().count() > 96
        {
            return Err(Error::Invalid);
        }
        if sent_ms >= self.deadline_ms {
            return Err(Error::Expired);
        }
        let mut packet = match &self.action {
            Operation::Enqueue {
                track,
                voice_channel_id,
            } => {
                // This direct queue accepts metadata, never a media payload.
                if !track.valid()
                    || track.url.trim().is_empty()
                    || *voice_channel_id == 0
                    || !track.metadata.iter().all(|(key, value)| {
                        matches!(
                            key.as_str(),
                            "title"
                                | "artist"
                                | "author"
                                | "requester_name"
                                | "duration"
                                | "duration_seconds"
                                | "start_offset_seconds"
                                | "source"
                        ) && !value.is_array()
                            && !value.is_object()
                    })
                {
                    return Err(Error::Invalid);
                }
                json!({"action":"enqueue","voice_channel_id":voice_channel_id,
                       "query":track.url,"track":track})
            }
            Operation::Skip => json!({"action":"skip"}),
            Operation::Previous => json!({"action":"previous"}),
            Operation::Pause => json!({"action":"pause"}),
            Operation::Resume => json!({"action":"resume"}),
            Operation::Volume(volume) if *volume <= 150 => {
                json!({"action":"volume","volume":volume})
            }
            Operation::Volume(_) => return Err(Error::Invalid),
            Operation::Stop => json!({"action":"stop"}),
            Operation::Disconnect => json!({"action":"disconnect"}),
            Operation::Status => json!({"action":"status"}),
            Operation::Tts(c) | Operation::Cancel(c) | Operation::Query(c) => {
                if c.scope != self.scope
                    || c.origin != self.origin
                    || c.command_id != self.command_id
                    || c.deadline_ms != self.deadline_ms
                    || !matches!(
                        (&self.action, &c.action),
                        (Operation::Tts(_), Action::Play { .. })
                            | (Operation::Cancel(_), Action::Cancel)
                            | (Operation::Query(_), Action::Query { .. })
                    )
                {
                    return Err(Error::Invalid);
                }
                c.validate().map_err(|_| Error::Invalid)?;
                let timeout = c.transport_timeout_ms(sent_ms).ok_or(Error::Expired)?;
                let mut fields = serde_json::to_value(&c.action).map_err(|_| Error::Invalid)?;
                fields["command_id"] = c.transport_id().map_err(|_| Error::Invalid)?.into();
                fields["tts_request_id"] =
                    c.transport_request_id().map_err(|_| Error::Invalid)?.into();
                fields["local_tts_request_id"] = c.tts_request_id.clone().into();
                fields["timeout_seconds"] = (timeout as f64 / 1000.0).into();
                fields
            }
        };
        if self.speech().is_none() {
            // The phone deduplicates by command_id alone. Scope music
            // commands separately from TTS, within the 96-character limit.
            let key = serde_json::to_vec(&(self.scope, &self.origin, &self.command_id))
                .map_err(|_| Error::Invalid)?;
            packet["command_id"] = format!("m1-{:x}", Sha256::digest(key)).into();
        }
        packet["task"] = "music_agent_command".into();
        packet["bot_id"] = self.scope.bot_id.into();
        packet["guild_id"] = self.scope.guild_id.into();
        packet["worker_id"] = self.origin.worker_id.clone().into();
        packet["generation"] = self.origin.generation.into();
        packet["local_command_id"] = self.command_id.clone().into();
        packet["deadline_ms"] = self.deadline_ms.into();
        packet["sent_ms"] = sent_ms.into();
        Ok(packet)
    }

    /// Encode at the scenario origin. For subsequent hops use encode_at.
    pub fn encode(&self) -> Result<Vec<u8>, Error> {
        self.encode_at(0)
    }

    pub fn encode_at(&self, now_ms: u64) -> Result<Vec<u8>, Error> {
        encode_json(&self.packet(now_ms)?)
    }

    /// Preflight a framed request before routing it to a session. The
    /// executor still receives the original bytes for response correlation.
    pub fn decode_at(bytes: &[u8], now_ms: u64) -> Result<Self, Error> {
        Self::decode(&read_object(bytes)?, now_ms)
    }

    fn decode(packet: &Value, now_ms: u64) -> Result<Self, Error> {
        let num = |key: &str| packet[key].as_u64().ok_or(Error::Invalid);
        let text = |key: &str| packet[key].as_str().ok_or(Error::Invalid);
        let sent_ms = num("sent_ms")?;
        let deadline_ms = num("deadline_ms")?;
        if sent_ms > now_ms {
            return Err(Error::Invalid);
        }
        if deadline_ms <= now_ms {
            return Err(Error::Expired);
        }
        let scope = Scope {
            bot_id: num("bot_id")?,
            guild_id: num("guild_id")?,
        };
        let origin = Origin {
            worker_id: text("worker_id")?.to_owned(),
            generation: num("generation")?,
        };
        let command_id = text("local_command_id")?.to_owned();
        let action = match text("action")? {
            "enqueue" => Operation::Enqueue {
                track: serde_json::from_value(packet["track"].clone())
                    .map_err(|_| Error::Invalid)?,
                voice_channel_id: num("voice_channel_id")?,
            },
            "skip" => Operation::Skip,
            "previous" => Operation::Previous,
            "pause" => Operation::Pause,
            "resume" => Operation::Resume,
            "volume" => Operation::Volume(num("volume")?.try_into().map_err(|_| Error::Invalid)?),
            "stop" => Operation::Stop,
            "disconnect" => Operation::Disconnect,
            "status" => Operation::Status,
            "tts" | "cancel_tts" | "query" => {
                let command = Command {
                    scope,
                    origin: origin.clone(),
                    command_id: command_id.clone(),
                    deadline_ms,
                    tts_request_id: text("local_tts_request_id")?.to_owned(),
                    action: serde_json::from_value(packet.clone()).map_err(|_| Error::Invalid)?,
                };
                command.transport_timeout_ms(now_ms).ok_or(Error::Expired)?;
                match command.action {
                    Action::Play { .. } => Operation::Tts(command),
                    Action::Cancel => Operation::Cancel(command),
                    Action::Query { .. } => Operation::Query(command),
                }
            }
            _ => return Err(Error::Invalid),
        };
        let request = Self {
            scope,
            origin,
            command_id,
            deadline_ms,
            action,
        };
        // Verify every projected field, including the scoped phone IDs, and
        // reject extraneous fields instead of silently dropping a payload.
        if request.packet(sent_ms)? != *packet {
            return Err(Error::Invalid);
        }
        Ok(request)
    }

    pub fn send(&self, transport: &mut impl Transport) -> Result<Value, Error> {
        self.send_at(transport, 0)
    }

    pub fn send_at(&self, transport: &mut impl Transport, now_ms: u64) -> Result<Value, Error> {
        let packet = self.packet(now_ms)?;
        let bytes = encode_json(&packet)?;
        let reply = read_object(&transport.exchange(&bytes)?)?;
        if !valid_reply(&reply)
            || correlation(&packet, &bytes)
                .iter()
                .any(|(k, v)| reply.get(k) != Some(v))
        {
            return Err(Error::Uncorrelated);
        }
        if !reply["receipt"].is_null() {
            let cmd = self.speech().ok_or(Error::Uncorrelated)?;
            let receipt: Receipt = serde_json::from_value(reply["receipt"].clone())
                .map_err(|_| Error::Uncorrelated)?;
            receipt.validate().map_err(|_| Error::Uncorrelated)?;
            let target = match &cmd.action {
                Action::Play { .. } => receipt.command_id == cmd.command_id,
                Action::Query { target_command_id } => receipt.command_id == *target_command_id,
                Action::Cancel => receipt.command_id != cmd.command_id,
            };
            if !target
                || receipt.scope != cmd.scope
                || receipt.worker_id != cmd.origin.worker_id
                || receipt.generation != cmd.origin.generation
                || receipt.tts_request_id != cmd.tts_request_id
            {
                return Err(Error::Uncorrelated);
            }
        }
        Ok(reply)
    }
}

fn valid_reply(reply: &Value) -> bool {
    fn metadata_only(value: &Value) -> bool {
        match value {
            Value::Array(items) => items.iter().all(metadata_only),
            Value::Object(fields) => fields.iter().all(|(name, value)| {
                !matches!(
                    name.as_str(),
                    "pcm"
                        | "pcm_bytes"
                        | "audio_b64"
                        | "audioBase64"
                        | "audio_bytes"
                        | "opus_packet"
                ) && metadata_only(value)
            }),
            _ => true,
        }
    }
    reply["ok"].is_boolean() && reply["status"].is_string() && metadata_only(reply)
}

fn correlation(packet: &Value, bytes: &[u8]) -> Map<String, Value> {
    let mut fields = Map::new();
    for key in [
        "bot_id",
        "guild_id",
        "worker_id",
        "generation",
        "action",
        "command_id",
        "local_command_id",
        "tts_request_id",
        "local_tts_request_id",
        "target_command_id",
    ] {
        if let Some(value) = packet.get(key) {
            fields.insert(key.to_owned(), value.clone());
        }
    }
    fields.insert(
        "request_hash".into(),
        format!("{:x}", Sha256::digest(bytes)).into(),
    );
    fields
}

/// Serve exactly one bounded packet. Correlation keys come from the actual
/// inbound exchange, never from the command waiting for the response.
pub fn serve(
    bytes: &[u8],
    now_ms: u64,
    handler: impl FnOnce(Request) -> Value,
) -> Result<Vec<u8>, Error> {
    let packet = read_object(bytes)?;
    let request = Request::decode(&packet, now_ms)?;
    let mut result = handler(request);
    if !valid_reply(&result) {
        return Err(Error::Invalid);
    }
    for (key, value) in correlation(&packet, bytes) {
        if result.get(&key).is_some_and(|v| *v != value) {
            return Err(Error::Uncorrelated);
        }
        result[key] = value;
    }
    encode_json(&result)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn request(action: Operation) -> Request {
        Request {
            scope: Scope {
                bot_id: 41,
                guild_id: 42,
            },
            origin: Origin {
                worker_id: "lab".into(),
                generation: 7,
            },
            command_id: "c".into(),
            deadline_ms: 90_000,
            action,
        }
    }

    #[test]
    fn preflight_checks_the_same_identity_and_clock_as_serve() {
        let req = request(Operation::Status);
        let bytes = req.encode_at(1).unwrap();
        assert_eq!(Request::decode_at(&bytes, 1), Ok(req.clone()));
        assert_eq!(Request::decode_at(&bytes, 0), Err(Error::Invalid));
        assert_eq!(
            Request::decode_at(&bytes, req.deadline_ms),
            Err(Error::Expired)
        );
        let mut forged = req.packet(1).unwrap();
        forged["guild_id"] = 12.into();
        assert_eq!(
            Request::decode_at(&encode_json(&forged).unwrap(), 1),
            Err(Error::Invalid)
        );
    }

    fn speech(action: Action) -> Request {
        let mut req = request(Operation::Status);
        req.command_id = "é".repeat(96);
        let cmd = Command {
            scope: req.scope,
            origin: req.origin.clone(),
            command_id: req.command_id.clone(),
            tts_request_id: "🎧".repeat(80),
            action,
            deadline_ms: req.deadline_ms,
        };
        req.action = match cmd.action {
            Action::Play { .. } => Operation::Tts(cmd),
            Action::Cancel => Operation::Cancel(cmd),
            Action::Query { .. } => Operation::Query(cmd),
        };
        req
    }

    fn play() -> Request {
        speech(Action::Play {
            text: "Olá".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "g".into(),
            part: 1,
        })
    }

    fn ok(_: Request) -> Value {
        json!({"ok":true,"status":"accepted"})
    }

    #[test]
    fn music_controls_round_trip_and_keep_the_phone_shape() {
        let track = Track::new("track-1", "synthetic", 7);
        for (name, op) in [
            (
                "enqueue",
                Operation::Enqueue {
                    track,
                    voice_channel_id: 123,
                },
            ),
            ("previous", Operation::Previous),
            ("skip", Operation::Skip),
            ("pause", Operation::Pause),
            ("resume", Operation::Resume),
            ("volume", Operation::Volume(150)),
            ("stop", Operation::Stop),
            ("disconnect", Operation::Disconnect),
            ("status", Operation::Status),
        ] {
            let req = request(op);
            let reply = req
                .send(&mut |bytes: &[u8]| {
                    let packet = read_object(bytes).unwrap();
                    assert_eq!(packet["task"], "music_agent_command");
                    assert_eq!(packet["action"], name);
                    assert_eq!(packet["guild_id"], 42);
                    if name == "enqueue" {
                        assert_eq!(packet["voice_channel_id"], 123);
                        assert_eq!(packet["query"], "synthetic");
                        assert_eq!(packet["track"]["webpage_url"], "synthetic");
                    }
                    if name == "volume" {
                        assert_eq!(packet["volume"], 150);
                    }
                    serve(bytes, 10, |decoded| {
                        assert_eq!(decoded, req);
                        json!({"ok":false,"status":"refused","error":"busy"})
                    })
                })
                .unwrap();
            assert_eq!(reply["status"], "refused");
            assert_eq!(reply["ok"], false);
            assert_eq!(reply["error"], "busy");
        }
    }

    #[test]
    fn compact_phone_ids_preserve_local_identity_and_timeout() {
        for req in [play(), speech(Action::Cancel)] {
            let cmd = req.speech().unwrap();
            let sent = req.encode_at(1234).unwrap();
            let packet = read_object(&sent).unwrap();
            for (key, expected) in cmd.current_fields(1234).unwrap().as_object().unwrap() {
                assert_eq!(packet[key], *expected, "{key}");
            }
            assert!(packet["command_id"].as_str().unwrap().starts_with("c1-"));
            assert!(packet["tts_request_id"]
                .as_str()
                .unwrap()
                .starts_with("r1-"));
            serve(&sent, 2000, |received| {
                assert_eq!(received, req);
                ok(received)
            })
            .unwrap();
        }
        let req = request(Operation::Skip);
        let mut other = req.clone();
        other.scope.guild_id += 1;
        assert_ne!(
            req.packet(0).unwrap()["command_id"],
            other.packet(0).unwrap()["command_id"]
        );
    }

    #[test]
    fn malformed_or_oversized_control_never_reaches_the_handler() {
        let req = play();
        let reject = |bytes: &[u8]| serve(bytes, 0, |_| panic!("unexpected effect"));
        for (key, wrong) in [
            ("task", json!("status")),
            ("generation", json!(8)),
            ("command_id", json!("replacement")),
            ("tts_request_id", json!("replacement")),
            ("timeout_seconds", json!(91)),
            ("pcm", json!([0, 1])),
        ] {
            let mut value = req.packet(0).unwrap();
            value[key] = wrong;
            assert_eq!(
                reject(&serde_json::to_vec(&value).unwrap()),
                Err(Error::Invalid)
            );
        }
        for invalid in [
            b"{".as_slice(),
            br#"{"action":"skip","action":"previous"}"#,
            br#"{"track":{"queue_item_id":"a","queue_item_id":"b"}}"#,
            b"{}{}",
        ] {
            assert_eq!(reject(invalid), Err(Error::Invalid));
        }
        let mut bytes = req.encode().unwrap();
        bytes.resize(MAX_CONTROL_BYTES, b' ');
        assert!(serve(&bytes, 0, ok).is_ok());
        bytes.push(b' ');
        assert_eq!(reject(&bytes), Err(Error::TooLarge));
        assert_eq!(
            request(Operation::Volume(151)).encode(),
            Err(Error::Invalid)
        );
        let mut track = Track::new("item", "synthetic", 1);
        track.metadata.insert("audio_b64".into(), "unwanted".into());
        assert_eq!(
            request(Operation::Enqueue {
                track,
                voice_channel_id: 11
            })
            .encode(),
            Err(Error::Invalid)
        );
    }

    #[test]
    fn deadlines_are_absolute_and_not_renewed_by_the_link() {
        for req in [
            play(),
            speech(Action::Cancel),
            speech(Action::Query {
                target_command_id: "play".into(),
            }),
        ] {
            let bytes = req.encode_at(89_000).unwrap();
            assert!(serve(&bytes, 89_000, ok).is_ok());
            assert_eq!(serve(&bytes, 89_001, |_| panic!()), Err(Error::Expired));
            assert_eq!(serve(&bytes, 88_999, |_| panic!()), Err(Error::Invalid));
            assert_eq!(req.encode_at(89_001), Err(Error::Expired));
        }
        let status = request(Operation::Status).encode().unwrap();
        assert!(serve(&status, 89_999, ok).is_ok());
        assert_eq!(serve(&status, 90_000, |_| panic!()), Err(Error::Expired));
    }

    #[test]
    fn response_loss_does_not_retry_or_accept_an_unrelated_response() {
        let req = request(Operation::Pause);
        let mut calls = 0;
        assert_eq!(
            req.send(&mut |bytes: &[u8]| {
                serve(bytes, 0, |request| {
                    calls += 1;
                    ok(request)
                })?;
                Err(Error::LostReply)
            }),
            Err(Error::LostReply)
        );
        assert_eq!(calls, 1);
        let other = request(Operation::Resume);
        assert_eq!(
            req.send(&mut |_: &[u8]| serve(&other.encode()?, 0, ok)),
            Err(Error::Uncorrelated)
        );
        assert_eq!(
            req.send(&mut |_: &[u8]| Ok(vec![0; MAX_CONTROL_BYTES + 1])),
            Err(Error::TooLarge)
        );
        assert_eq!(
            req.send(&mut |bytes: &[u8]| serve(bytes, 0, |_| json!({
                "ok":true,"status":"done","state":{"pcm":[1,2]}
            }))),
            Err(Error::Invalid)
        );
    }

    #[test]
    fn a_query_checks_the_original_receipt_and_a_cancel_ack_cannot_replace_it() {
        let req = speech(Action::Query {
            target_command_id: "play".into(),
        });
        let receipt = json!({
            "bot_id":41, "guild_id":42, "worker_id":"lab", "generation":7,
            "command_id":"play", "tts_request_id":req.speech().unwrap().tts_request_id,
            "first_frame_observed":true, "partial_playback":false,
            "outcome":"cancelled", "ok":false
        });
        let lookup = |req: &Request, proof: &Value| {
            req.send(&mut |bytes: &[u8]| {
                serve(
                    bytes,
                    100,
                    |_| json!({"ok":true,"status":"found","receipt":proof}),
                )
            })
        };
        assert_eq!(lookup(&req, &receipt).unwrap()["receipt"], receipt);
        let cancel = speech(Action::Cancel);
        assert!(lookup(&cancel, &receipt).is_ok());
        for (key, wrong) in [
            ("bot_id", json!(1)),
            ("guild_id", json!(1)),
            ("generation", json!(8)),
            ("worker_id", json!("other")),
            ("tts_request_id", json!("other")),
            ("ok", json!(true)),
            ("command_id", json!(cancel.command_id)),
        ] {
            let mut bad = receipt.clone();
            bad[key] = wrong;
            assert_eq!(lookup(&req, &bad), Err(Error::Uncorrelated));
            assert_eq!(lookup(&cancel, &bad), Err(Error::Uncorrelated));
        }
    }
}
