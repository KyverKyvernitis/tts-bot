//! Read the coordination team's synthetic v1 voice.json on stdin. Writes
//! and reservations are stimuli for the voice boundary. This is neither
//! a persistent store nor a second implementation of the production queue.

use osaka_music::{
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
    let control_owner = Origin {
        worker_id: "control".into(),
        generation: origin.generation,
    };
    let control = speech(control_scope, &control_owner, &suite.initial["playing"]);
    assert!(state.claim(control_scope, control_owner));
    assert_eq!(state.submit(&control, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&control, 0), Ok(true));

    let mut plays = HashMap::new();
    let mut pending = Vec::new();
    if !initial["reserved"].is_null() {
        pending.push(&initial["reserved"]);
    }
    pending.extend(initial["pending"].as_array().unwrap());
    let mut prepared = HashSet::new();
    let mut discarded = vec![];
    let mut finished = vec![];
    let mut cancel: Option<Command> = None;
    let mut generation = initial["queue_generation"].as_u64().unwrap();
    let mut revision = initial["dashboard_revision"].as_u64().unwrap();
    let mut enabled = initial["tts_enabled"].as_bool().unwrap();
    let mut cut = 0;
    let mut effects = HashMap::new();
    let mut applied = HashSet::new();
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
            "write" | "redeliver" => {
                let section = string(e, "section");
                let rev = number(e, "revision");
                if applied.insert((section, rev)) {
                    *effects.entry(section).or_insert(0u32) += 1;
                    revision = revision.max(rev);
                    if section == "tts" {
                        enabled = e["enabled"].as_bool().unwrap();
                        if !enabled {
                            cut = cut.max(rev);
                        }
                    }
                }
            }
            "lost_receipt" => {
                assert!(applied.contains(&(string(e, "section"), number(e, "revision"))))
            }
            "observe" => {
                let rev = number(e, "dashboard_revision");
                if rev >= revision {
                    revision = rev;
                    enabled = e["tts_enabled"].as_bool().unwrap();
                    cut = cut.max(e["tts_last_disabled_revision"].as_u64().unwrap_or(0));
                }
            }
            "admit" => {
                assert!(enabled && number(e, "admission_revision") > cut);
                pending.push(e);
            }
            "prepared" => {
                let token = number(e, "token");
                if pending.iter().any(|p| number(p, "token") == token) {
                    prepared.insert(token);
                }
            }
            "try_first_frame" => {
                let id = string(e, "id");
                if let Some(index) = pending
                    .iter()
                    .position(|p| string(p, "id") == id && prepared.contains(&number(p, "token")))
                {
                    assert!(enabled);
                    let play = speech(scope, &origin, pending.remove(index));
                    assert_eq!(state.submit(&play, now), Ok(Decision::Accepted));
                    assert_eq!(state.first_frame(&play, now), Ok(true));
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
            "bind_worker" => state.bind(scope, string(e, "worker_id").into()),
            "clear" | "cancel_tts" => {
                if event == "clear" {
                    generation += 1;
                    discarded.extend(pending.drain(..).map(|p| string(p, "id")));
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
        pending.retain(|p| {
            if number(p, "admission_revision") <= cut {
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
        "revision":revision,"cut":cut,"section_effects":effects,
        "next":pending.first().map(|p|string(p,"id")),
        "discarded_once":discarded,"finished_once":finished,
        "queue_generation":generation,"playing":playing,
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
