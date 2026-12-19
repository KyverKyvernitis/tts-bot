//! Both directions of the offline controller -> bridge -> agent comparison.

use osaka_music::{
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, CurrentReply, Origin, Outcome, Receipt, RouteError, Scope},
};
use serde_json::{from_value, json, to_value, Value};
use std::collections::HashMap;

const BOT: u64 = 123_456_789_012_345_680;
const GUILD: u64 = 123_456_789_012_345_678;

fn play(bot_id: u64, guild_id: u64, text: &str) -> Command {
    Command {
        scope: Scope { bot_id, guild_id },
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: "c1".into(),
        tts_request_id: "f1".into(),
        action: Action::Play {
            text: text.into(),
            engine: "gtts".into(),
            voice: String::new(),
            format: "mp3".into(),
            group: "a".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

#[derive(Default)]
struct LegacyAgent {
    cache: HashMap<String, CurrentReply>,
    starts: Vec<String>,
}

impl LegacyAgent {
    // As in MusicAgent.dispatch, only the stripped, truncated command ID
    // indexes the cache. Retain the first exchange's metadata on a cache hit.
    fn dispatch(&mut self, fields: &Value) -> CurrentReply {
        let id: String = fields["command_id"]
            .as_str()
            .unwrap()
            .trim()
            .chars()
            .take(96)
            .collect();
        self.cache
            .entry(id.clone())
            .or_insert_with(|| {
                self.starts.push(fields["text"].as_str().unwrap().into());
                CurrentReply {
                    command_id: id,
                    tts_request_id: fields["tts_request_id"]
                        .as_str()
                        .unwrap()
                        .chars()
                        .take(80)
                        .collect(),
                    ok: true,
                    first_frame_observed: Some(true),
                    partial_playback: false,
                }
            })
            .clone()
    }
}

#[test]
fn one_cache_two_bots_two_guilds_and_four_distinct_plays() {
    let mut agent = LegacyAgent::default();
    let mut state = Playback::default();
    let commands = [
        play(BOT, GUILD, "A"),
        play(BOT, GUILD + 1, "B"),
        play(BOT + 1, GUILD, "C"),
        play(BOT + 1, GUILD + 1, "D"),
    ];
    for cmd in &commands {
        assert!(state.claim(cmd.scope, cmd.origin.clone()));
        assert_eq!(state.submit(cmd, 0), Ok(Decision::Accepted));
    }
    let a = &commands[0];
    let reply = agent.dispatch(&a.current_fields(0).unwrap());
    let received: CurrentReply = from_value(to_value(&reply).unwrap()).unwrap();
    let receipt = received.normalize(a).unwrap();
    let wire = to_value(&receipt).unwrap();
    assert_eq!(wire["bot_id"].as_u64(), Some(BOT));
    assert_eq!(wire["guild_id"].as_u64(), Some(GUILD));
    let original: Receipt = from_value(wire).unwrap();
    assert!(original.matches(a));
    assert_eq!(state.first_frame(a, 1), Ok(true));
    state.report(a, original.clone()).unwrap();

    for other in &commands[1..] {
        // Reject the wrong exchange both before and after normalization.
        assert_ne!(other.transport_id().unwrap(), reply.command_id);
        assert_ne!(other.transport_request_id().unwrap(), reply.tts_request_id);
        assert!(received.normalize(other).is_err());
        assert!(!original.matches(other));
        assert_eq!(state.report(other, original.clone()), Err(Reject::Stale));
        assert_eq!(state.active(other.scope), Some("f1"));
        assert_eq!(state.starts(other), 0);
        assert_eq!(state.receipt(other), None);
    }
    assert_eq!(agent.starts, ["A"]);
    for cmd in &commands {
        let result = agent.dispatch(&cmd.current_fields(2).unwrap());
        let cached = agent.dispatch(&cmd.current_fields(3).unwrap());
        assert_eq!(result, cached);
        let own = cached.normalize(cmd).unwrap();
        assert!(own.matches(cmd));
        state.report(cmd, own.clone()).unwrap();
        assert_eq!(state.receipt(cmd), Some(&own));
        assert_eq!(state.starts(cmd), 1);
    }
    assert_eq!(agent.starts, ["A", "B", "C", "D"]);
}

#[test]
fn legacy_collision_reproduces_without_scoping_and_cannot_be_relabelled() {
    let a = play(BOT, GUILD, "A");
    let b = play(BOT, GUILD + 1, "B");
    let mut agent = LegacyAgent::default();
    let first = agent.dispatch(&to_value(&a).unwrap());
    assert_eq!(agent.dispatch(&to_value(&b).unwrap()), first);
    assert_eq!(agent.starts, ["A"]);
    assert!(first.normalize(&b).is_err());
    assert!(from_value::<CurrentReply>(json!({"ok": true, "first_frame_observed": true})).is_err());

    let mut reply = agent.dispatch(&a.current_fields(0).unwrap());
    reply.command_id = b.transport_id().unwrap();
    assert!(reply.normalize(&b).is_err());
    assert!(reply.normalize(&a).is_err());
    reply.command_id = a.transport_id().unwrap();
    reply.first_frame_observed = None;
    assert_eq!(reply.normalize(&a).unwrap().outcome, Outcome::Unknown);
}

#[test]
fn worker_generation_command_and_request_have_unambiguous_boundaries() {
    let mut a = play(BOT, GUILD, "A");
    a.origin.worker_id = "w:x".into();
    let mut b = a.clone();
    b.origin.worker_id = "w".into();
    b.command_id = "x:c1".into();
    b.tts_request_id = "x:f1".into();
    let mut next = a.clone();
    next.origin.generation += 1;
    for other in [b, next] {
        assert_ne!(a.transport_id().unwrap(), other.transport_id().unwrap());
        assert_ne!(
            a.transport_request_id().unwrap(),
            other.transport_request_id().unwrap()
        );
    }
    let cancel = Command {
        action: Action::Cancel,
        command_id: "c2".into(),
        ..a.clone()
    };
    let sent = a.current_fields(5).unwrap();
    let stopped = cancel.current_fields(12_000).unwrap();
    assert_eq!(sent["tts_request_id"], stopped["tts_request_id"]);
    assert_ne!(sent["command_id"], stopped["command_id"]);
    let reply = LegacyAgent::default().dispatch(&sent);
    assert!(reply.normalize(&cancel).is_err());
}

#[test]
fn current_compacts_only_the_overflowing_key_after_validating_local_ids() {
    let mut exact = play(BOT, GUILD, "A");
    let command_room = 96 - exact.transport_id().unwrap().chars().count();
    let request_room = 80 - exact.transport_request_id().unwrap().chars().count();
    exact.command_id.push_str(&"é".repeat(command_room));
    exact.tts_request_id.push_str(&"ã".repeat(request_room));
    let wire = exact.current_fields(0).unwrap();
    assert_eq!(wire["command_id"].as_str().unwrap().chars().count(), 96);
    assert_eq!(wire["tts_request_id"].as_str().unwrap().chars().count(), 80);
    let reply = LegacyAgent::default().dispatch(&wire);
    assert!(reply.normalize(&exact).unwrap().matches(&exact));
    for (compact, unchanged, prefix) in [
        ("command_id", "tts_request_id", "c1-"),
        ("tts_request_id", "command_id", "r1-"),
    ] {
        let mut over = exact.clone();
        if compact == "command_id" {
            over.command_id.push('x');
        } else {
            over.tts_request_id.push('x');
        }
        let fields = over.current_fields(0).unwrap();
        assert!(fields[compact].as_str().unwrap().starts_with(prefix));
        assert_eq!(fields[unchanged], wire[unchanged]);
        let reply = LegacyAgent::default().dispatch(&fields);
        assert!(reply.normalize(&over).unwrap().matches(&over));
        assert!(reply.normalize(&exact).is_err());
        assert_eq!(over.validate_route(Wire::Current, 0), Ok(90_000));
        assert_eq!(over.validate_route(Wire::V1, 0), Ok(90_000));
    }
    let local_max = Command {
        command_id: "c".repeat(96),
        tts_request_id: "r".repeat(80),
        ..exact
    };
    let mut too_many_command_chars = local_max.clone();
    too_many_command_chars.command_id.push('x');
    let mut too_many_request_chars = local_max.clone();
    too_many_request_chars.tts_request_id.push('x');
    for wire in [Wire::Current, Wire::V1] {
        let mut state = Playback::default();
        assert!(state.claim(local_max.scope, local_max.origin.clone()));
        for invalid in [&too_many_command_chars, &too_many_request_chars] {
            assert!(invalid.current_fields(0).is_err());
            assert_eq!(
                state.submit_via(invalid, wire, None, 0),
                Err(Reject::Invalid)
            );
            assert_eq!(state.progress(invalid), None);
            assert_eq!(state.active(invalid.scope), None);
        }
        assert_eq!(
            state.submit_via(&local_max, wire, None, 0),
            Ok(Decision::Accepted)
        );
    }
}

#[test]
fn reject_ambiguous_ids_and_invalid_parts_before_reservation() {
    let a = play(BOT, GUILD, "A");
    let mut state = Playback::default();
    assert!(state.claim(a.scope, a.origin.clone()));
    let mut zero_part = to_value(&a).unwrap();
    zero_part["part"] = json!(0);
    let zero_part: Command = from_value(zero_part).unwrap();
    assert_eq!(state.submit(&zero_part, 0), Err(Reject::Invalid));
    for key in ["command_id", "tts_request_id", "worker_id", "group"] {
        for id in ["", "a b", "c\u{0000}1", "a\u{00a0}b"] {
            let mut wire = to_value(&a).unwrap();
            wire[key] = json!(id);
            let invalid: Command = from_value(wire).unwrap();
            for route in [Wire::Current, Wire::V1] {
                assert_eq!(invalid.validate_route(route, 0), Err(RouteError::Invalid));
            }
            assert_eq!(state.submit(&invalid, 0), Err(Reject::Invalid));
            assert_eq!(state.active(a.scope), None);
        }
    }
    assert_eq!(state.submit(&a, 0), Ok(Decision::Accepted));
}

#[test]
fn a_v1_receipt_requires_its_own_complete_valid_identity() {
    let a = play(BOT, GUILD, "A");
    let reply = LegacyAgent::default().dispatch(&a.current_fields(0).unwrap());
    let original = to_value(reply.normalize(&a).unwrap()).unwrap();
    for key in ["bot_id", "guild_id"] {
        let mut missing = original.clone();
        missing.as_object_mut().unwrap().remove(key);
        assert!(from_value::<Receipt>(missing).is_err());
    }
    for (key, value) in [
        ("bot_id", json!(0)),
        ("guild_id", json!(0)),
        ("worker_id", json!("w1 ")),
        ("command_id", json!("c\t1")),
        ("tts_request_id", json!("f\n1")),
    ] {
        let mut malformed = original.clone();
        malformed[key] = value;
        let invalid: Receipt = from_value(malformed).unwrap();
        assert!(invalid.validate().is_err());
        assert!(!invalid.matches(&a));
    }
}

#[test]
fn routes_share_budget_limits_and_only_v1_supports_receipt_queries() {
    let a = play(BOT, GUILD, "A");
    for route in [Wire::Current, Wire::V1] {
        assert_eq!(a.validate_route(route, 0), Ok(90_000));
        assert_eq!(a.validate_route(route, 89_000), Ok(1_000));
        assert_eq!(a.validate_route(route, 89_001), Err(RouteError::Expired));
        assert_eq!(a.validate_route(route, 90_000), Err(RouteError::Expired));
    }
    let query = Command {
        command_id: "q1".into(),
        action: Action::Query {
            target_command_id: "c1".into(),
        },
        ..a
    };
    assert_eq!(query.validate_route(Wire::V1, 30_000), Ok(60_000));
    assert_eq!(
        query.validate_route(Wire::Current, 30_000),
        Err(RouteError::Unsupported)
    );
}
