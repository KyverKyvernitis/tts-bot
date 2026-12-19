//! Read the coordination team's synthetic v1 voice.json on stdin. Writes
//! and reservations are stimuli for the voice boundary. This is neither
//! a persistent store nor a second implementation of the production queue.

use osaka_music::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    history::Track,
    playback::{Decision, Playback},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use std::{
    collections::{HashMap, HashSet},
    io,
};

#[derive(Deserialize)]
struct Suite {
    version: u32,
    guild_id: String,
    control_guild_id: String,
    initial: Map<String, Value>,
    cases: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    id: String,
    #[serde(default)]
    initial_overrides: Map<String, Value>,
    events: Vec<Value>,
    expect: Map<String, Value>,
}

fn string<'a>(obj: &'a Value, key: &str) -> &'a str {
    obj[key]
        .as_str()
        .unwrap_or_else(|| panic!("expected string {key} in {obj}"))
}

fn number(obj: &Value, key: &str) -> u64 {
    obj[key]
        .as_u64()
        .unwrap_or_else(|| panic!("expected number {key} in {obj}"))
}

fn speech(scope: Scope, origin: &Origin, item: &Value) -> Command {
    let id = string(item, "id");
    Command {
        scope,
        origin: origin.clone(),
        command_id: item["command_id"]
            .as_str()
            .map(String::from)
            .unwrap_or_else(|| format!("play-{id}")),
        tts_request_id: item["tts_request_id"]
            .as_str()
            .map(String::from)
            .unwrap_or_else(|| format!("request-{id}")),
        deadline_ms: item["deadline_ms"].as_u64().unwrap_or(90_000),
        action: Action::Play {
            text: id.into(),
            engine: "test".into(),
            voice: "test".into(),
            format: "pcm".into(),
            group: item["group"].as_str().unwrap_or(id).into(),
            part: 1,
        },
    }
}

fn completed(cmd: &Command) -> Receipt {
    Receipt {
        scope: cmd.scope,
        command_id: cmd.command_id.clone(),
        tts_request_id: cmd.tts_request_id.clone(),
        worker_id: cmd.origin.worker_id.clone(),
        generation: cmd.origin.generation,
        first_frame_observed: Some(true),
        partial_playback: false,
        outcome: Outcome::Completed,
        ok: true,
    }
}

fn admission(item: &Value, queue: QueueState) -> Admission {
    Admission {
        token: Some(number(item, "token")),
        revision: number(item, "admission_revision"),
        generation: item["queue_generation"]
            .as_u64()
            .unwrap_or(queue.generation),
    }
}

fn replay(suite: &Suite, case: &Case) -> Value {
    let mut initial = suite.initial.clone();
    initial.extend(case.initial_overrides.clone());
    let session = &initial["session"];
    let origin: Origin = serde_json::from_value(session.clone()).unwrap();
    let scope = Scope {
        bot_id: string(session, "bot_id").parse().unwrap(),
        guild_id: suite.guild_id.parse().unwrap(),
    };
    let mut state = Playback::default();
    assert!(state.claim(scope, origin.clone()));
    let music = state.music_mut(scope, &origin).unwrap();
    assert_eq!(initial["music"]["state"], "playing");
    assert!(music.enqueue(Track::new(
        string(&initial["music"], "queue_item_id"),
        "test",
        1
    )));

    // Use identical command and request IDs in the control guild.
    let control_scope = Scope {
        guild_id: suite.control_guild_id.parse().unwrap(),
        ..scope
    };
    assert_ne!(scope, control_scope);
    // A worker restart affects every session on that worker. Use a separate
    // phone only for that case so the control is genuinely out of scope.
    let mut control_owner = origin.clone();
    if case.events.iter().any(|e| e["event"] == "restart_executor") {
        control_owner.worker_id = "control".into();
    }
    let control = speech(control_scope, &control_owner, &suite.initial["playing"]);
    assert!(state.claim(control_scope, control_owner));
    assert_eq!(state.submit(&control, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&control, 0), Ok(true));

    let mut queue = QueueState {
        revision: initial["dashboard_revision"].as_u64().unwrap(),
        enabled: initial["tts_enabled"].as_bool().unwrap(),
        last_disabled: initial
            .get("tts_last_disabled_revision")
            .and_then(Value::as_u64)
            .unwrap_or(0),
        generation: initial["queue_generation"].as_u64().unwrap(),
    };
    state.observe_queue(scope, queue).unwrap();
    let baseline = queue.revision;
    let mut plays = HashMap::new();
    let mut pending = Vec::new();
    for item in std::iter::once(&initial["reserved"])
        .filter(|p| !p.is_null())
        .chain(initial["pending"].as_array().unwrap())
    {
        pending.push((item, admission(item, queue)));
    }
    let mut prepared = HashSet::new();
    let mut discarded = vec![];
    let mut finished = vec![];
    let mut cancel: Option<Command> = None;
    let mut writes = HashSet::new();
    let mut effects = HashMap::new();
    let mut observed = HashSet::new();
    let initial_play = &initial["playing"];
    if !initial_play.is_null() {
        let play = speech(scope, &origin, initial_play);
        assert_eq!(state.submit(&play, 0), Ok(Decision::Accepted));
        if initial_play["first_frame_observed"] == true {
            assert_eq!(state.first_frame(&play, 0), Ok(true));
        }
        plays.insert(string(initial_play, "id"), play);
    }
    let mut events: Vec<_> = case.events.iter().collect();
    events.sort_by_key(|e| (number(e, "at_ms"), number(e, "seq")));
    let mut now = 0;
    for e in events {
        now = number(e, "at_ms");
        let event = string(e, "event");
        match event {
            "write" => {
                let section = string(e, "section");
                let rev = number(e, "revision");
                if rev > queue.revision && writes.insert((section, rev)) {
                    queue.revision = rev;
                    if section == "tts" {
                        let next = e["enabled"].as_bool().unwrap();
                        if queue.enabled && !next {
                            queue.last_disabled = rev;
                        }
                        queue.enabled = next;
                    }
                }
            }
            "redeliver" | "lost_receipt" => {
                // Replaying an observed section receipt never repeats its effect.
                assert!(observed.contains(&(string(e, "section"), number(e, "revision"))));
            }
            "observe" => {
                let rev = number(e, "dashboard_revision");
                if rev >= queue.revision {
                    queue.revision = rev;
                    queue.enabled = e["tts_enabled"].as_bool().unwrap();
                    if let Some(mark) = e["tts_last_disabled_revision"].as_u64() {
                        assert!(mark >= queue.last_disabled, "disabled revision regressed");
                        queue.last_disabled = mark;
                    }
                    if let Some(sections) = e["dashboard_section_revisions"].as_object() {
                        for (name, value) in sections {
                            let version = value.as_u64().unwrap();
                            assert!(version <= rev);
                            if version > baseline && observed.insert((name.as_str(), version)) {
                                *effects.entry(name).or_insert(0u32) += 1;
                            }
                        }
                    }
                }
            }
            "admit" => {
                let stamp = admission(e, queue);
                assert!(queue.permits(stamp));
                pending.push((e, stamp));
            }
            "prepared" => {
                let token = number(e, "token");
                if pending.iter().any(|(_, a)| a.token == Some(token)) {
                    prepared.insert(token);
                }
            }
            "try_first_frame" => {
                let id = string(e, "id");
                if let Some(index) = pending.iter().position(|(p, _)| {
                    string(p, "id") == id && prepared.contains(&number(p, "token"))
                }) {
                    let (item, stamp) = pending.remove(index);
                    let play = speech(scope, &origin, item);
                    assert_eq!(
                        state.submit_via(&play, Wire::Current, Some(stamp), now),
                        Ok(Decision::Accepted)
                    );
                    state.synthesized(&play, "test", now).unwrap();
                    assert_eq!(state.consume_reserved(&play, stamp, queue, now), Ok(true));
                    plays.insert(id, play);
                }
            }
            "finished" => {
                let id = string(e, "id");
                let play = &plays[id];
                assert_eq!(state.active(scope), Some(play.tts_request_id.as_str()));
                assert_eq!(state.starts(play), 1);
                if initial_play["id"] == id {
                    assert_eq!(now, number(initial_play, "duration_ms"));
                }
                state.report(play, completed(play)).unwrap();
                finished.push(id);
            }
            "bind_worker" => assert!(state.bind(scope, string(e, "worker_id").into())),
            "clear" | "cancel_tts" => {
                if event == "clear" {
                    queue.generation += 1;
                }
                let cmd = Command {
                    scope,
                    origin: state.owner(scope).unwrap().clone(),
                    command_id: string(e, "command_id").into(),
                    tts_request_id: string(e, "tts_request_id").into(),
                    action: Action::Cancel,
                    deadline_ms: 90_000,
                };
                assert_eq!(state.submit(&cmd, now), Ok(Decision::Accepted));
                cancel = Some(cmd);
            }
            "cancel_confirmed" => {
                let cmd = cancel.as_ref().unwrap();
                assert_eq!(cmd.command_id, string(e, "command_id"));
                state.confirm_cancel(cmd).unwrap();
            }
            "lost_response" => {
                let play = &plays["A"];
                assert_eq!(play.command_id, string(e, "command_id"));
                state.lose_response(play).unwrap();
            }
            "music_finished" => {
                let music = state.music_mut(scope, &origin).unwrap();
                assert_eq!(
                    music.current().unwrap().queue_item_id,
                    string(e, "queue_item_id")
                );
                assert!(music.finish(music.playback_token()));
            }
            "receipt_unavailable" => {
                let play = &plays["A"];
                assert_eq!(play.origin.worker_id, string(e, "worker_id"));
                let query = Command {
                    action: Action::Query {
                        target_command_id: play.command_id.clone(),
                    },
                    command_id: "q1".into(),
                    ..play.clone()
                };
                let reply = state.submit(&query, now).unwrap();
                assert!(matches!(reply,Decision::Replay(Some(r)) if r.outcome==Outcome::Unknown));
            }
            "restart_executor" => state.restart_worker(&origin.worker_id).unwrap(),
            "delayed_play" => {
                let play = speech(scope, &origin, e);
                match state.submit(&play, now).unwrap() {
                    Decision::Accepted => assert_eq!(state.first_frame(&play, now), Ok(true)),
                    Decision::Cancelled => assert!(state.first_frame(&play, now).is_err()),
                    other => panic!("unexpected {other:?}"),
                }
                plays.insert(string(e, "id"), play);
            }
            other => panic!("unhandled event {other}"),
        }
        // A panel cut never revokes a source already consumed by the mixer.
        state.observe_queue(scope, queue).unwrap();
        pending.retain(|(p, stamp)| {
            if stamp.revision < queue.last_disabled || stamp.generation != queue.generation {
                discarded.push(string(p, "id"));
                false
            } else {
                true
            }
        });
        assert_eq!(
            state.active(control_scope),
            Some(control.tts_request_id.as_str())
        );
        assert_eq!(state.receipt(&control), None);
        assert_eq!(state.starts(&control), 1);
    }
    let a = &plays["A"];
    let playing = plays
        .iter()
        .find(|(_, p)| {
            state.active(scope) == Some(p.tts_request_id.as_str()) && state.receipt(p).is_none()
        })
        .map(|(id, _)| *id);
    let music = state.music(scope).unwrap().current();
    json!({
        "revision":queue.revision,"cut":queue.last_disabled,"section_effects":effects,"writes":writes.len(),
        "next":pending.first().map(|(p,_)|string(p,"id")),
        "discarded_once":discarded,"finished_once":finished,
        "queue_generation":queue.generation,"playing":playing,
        "music":if music.is_some() {"playing"} else {"idle"},
        "starts_A":state.starts(a),"starts_B":plays.get("B").map_or(0,|b|state.starts(b)),
        "cancel_target":cancel.map(|c|c.origin.worker_id),
        "outcome_A":state.receipt(a).map(|r|r.outcome),"retry":state.can_retry(a,now),
    })
}

fn main() {
    let suite: Suite = serde_json::from_reader(io::stdin().lock()).expect("v1 voice.json on stdin");
    assert_eq!(suite.version, 1);
    let mut seen = HashSet::new();
    for case in &suite.cases {
        assert!(seen.insert(case.id.as_str()));
        let result = replay(&suite, case);
        for (field, expected) in &case.expect {
            assert_eq!(result.get(field), Some(expected), "{} / {field}", case.id);
        }
        println!("{} {result}", case.id);
    }
    for id in [
        "skip-8",
        "birthday-after-cut",
        "cut-before-frame",
        "frame-before-cut",
        "clear-12",
        "clear-34-after-rebind",
        "lost-result",
        "cancel-before-play",
    ] {
        assert!(seen.contains(id), "missing {id}");
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Minimal case independent of the external v1 file. This exercises the
    // JSON reader, including revision zero, rather than the mixer in isolation.
    fn trace(revision: u64, events: Value) -> Value {
        let suite: Suite = serde_json::from_value(json!({
            "version":1,"guild_id":"21","control_guild_id":"22",
            "initial":{
                "dashboard_revision":revision,"tts_enabled":true,"queue_generation":0,
                "session":{"bot_id":"5","worker_id":"w1","generation":7},
                "music":{"state":"playing","queue_item_id":"one"},
                "playing":{"id":"A","first_frame_observed":true,"duration_ms":500},
                "reserved":{"id":"B","token":2,"admission_revision":revision},
                "pending":[{"id":"C","token":3,"admission_revision":revision}]
            },
            "cases":[{"id":"reader","events":events,"expect":{}}]
        }))
        .unwrap();
        replay(&suite, &suite.cases[0])
    }

    #[test]
    fn zero_is_a_valid_admission_until_an_actual_cut() {
        let result = trace(
            0,
            json!([
                {"event":"prepared","token":2,"at_ms":1,"seq":1},
                {"event":"try_first_frame","id":"B","at_ms":500,"seq":3},
                {"event":"finished","id":"A","at_ms":500,"seq":2}
            ]),
        );
        assert_eq!(result["discarded_once"], json!([]));
        assert_eq!(result["starts_B"], 1);
        assert_eq!(result["next"], "C");
    }

    #[test]
    fn saving_disabled_twice_does_not_move_the_cut_or_duplicate_an_effect() {
        for enabled in [false, true] {
            let result = trace(
                7,
                json!([
                    {"event":"write","section":"tts","revision":8,"enabled":false,"at_ms":1,"seq":1},
                    {"event":"write","section":"tts","revision":9,"enabled":enabled,"at_ms":1,"seq":2},
                    {"event":"observe","dashboard_revision":9,"tts_enabled":enabled,"tts_last_disabled_revision":8,
                        "dashboard_section_revisions":{"tts":9},"at_ms":2,"seq":3},
                    {"event":"redeliver","revision":9,"section":"tts","at_ms":3,"seq":4}
                ]),
            );
            assert_eq!(result["cut"], 8);
            assert_eq!(result["writes"], 2);
            assert_eq!(result["section_effects"], json!({"tts":1}));
            assert_eq!(result["discarded_once"], json!(["B", "C"]));
            assert_eq!(result["playing"], "A");
            assert_eq!(result["music"], "playing");
        }
    }
}
