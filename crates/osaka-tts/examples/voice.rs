//! Replay the external v1 voice cases from #26. This is a test driver, not a
//! wire decoder. Unknown events/expectations must fail instead of being skipped.
use osaka_tts::{queue::Snapshot, Cancel, Comparator, Outcome, Play, Session};
use serde_json::{json, Value};
use std::collections::HashMap;
use tts_policy::pending::Entry;

fn text(value: &Value) -> &str {
    value.as_str().expect("string field")
}

fn number(value: &Value) -> u64 {
    value.as_u64().expect("integer field")
}

fn main() {
    let path = std::env::args_os().nth(1).expect("path to v1/voice.json");
    let data: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    assert_eq!(data["version"], 1);
    let guild = text(&data["guild_id"]).parse().unwrap();
    let cases = data["cases"].as_array().unwrap();
    assert!(!cases.is_empty());
    for case in cases {
        let mut initial = data["initial"].clone();
        if let Some(overrides) = case["initial_overrides"].as_object() {
            initial.as_object_mut().unwrap().extend(overrides.clone());
        }
        run(guild, &initial, case);
        println!("{} ok", text(&case["id"]));
    }
}

fn run(guild_id: u64, initial: &Value, case: &Value) {
    let session = &initial["session"];
    let origin = Session {
        bot_id: text(&session["bot_id"]).parse().unwrap(),
        worker_id: text(&session["worker_id"]).into(),
        generation: number(&session["generation"]),
    };
    let mut model = Comparator::new(guild_id, origin.clone(), 20).unwrap();
    let revision = number(&initial["dashboard_revision"]);
    let mut latest = Snapshot {
        revision,
        tts_revision: revision,
        last_disabled: 0,
        enabled: initial["tts_enabled"].as_bool().unwrap(),
    };
    model.observe(latest).unwrap();
    assert_eq!(model.queue().generation(), initial["queue_generation"]);

    // The initial playing item and delayed play have no queue token in v1.
    let mut names = HashMap::new();
    let mut starts_a = 0;
    let mut starts_b = 0;
    let mut finished = vec![];
    let mut cancel = None;
    let mut music = text(&initial["music"]["state"]);
    let mut play_a = Play {
        token: 1,
        command_id: String::new(),
        tts_request_id: String::new(),
    };
    let mut start_a = |model: &mut Comparator, item: &Value, state: Snapshot| {
        play_a.command_id = text(&item["command_id"]).into();
        play_a.tts_request_id = text(&item["tts_request_id"]).into();
        let entry = Entry {
            token: 1,
            group: "a".into(),
            signature: "a".into(),
        };
        assert!(model.admit(state, vec![entry]).unwrap().accepted);
        assert_eq!(model.reserve(), Some(1));
        assert!(model.prepared(1));
        model.try_start(state, play_a.clone()).unwrap()
    };
    if !initial["playing"].is_null() {
        let playing = &initial["playing"];
        assert_eq!(playing["first_frame_observed"], true);
        names.insert(1, text(&playing["id"]).to_owned());
        assert!(start_a(&mut model, playing, latest));
        starts_a += 1;
    }
    let mut enqueue = |model: &mut Comparator, item: &Value, state: Snapshot| {
        let entry: Entry = serde_json::from_value(item.clone()).unwrap();
        assert_eq!(item["admission_revision"], state.revision);
        names.insert(entry.token, text(&item["id"]).to_owned());
        assert!(model.admit(state, vec![entry]).unwrap().accepted);
    };
    if !initial["reserved"].is_null() {
        enqueue(&mut model, &initial["reserved"], latest);
        assert_eq!(model.reserve(), initial["reserved"]["token"].as_u64());
    }
    for item in initial["pending"].as_array().unwrap() {
        enqueue(&mut model, item, latest);
    }

    let mut events = case["events"].as_array().unwrap().clone();
    events.sort_by_key(|e| (number(&e["at_ms"]), number(&e["seq"])));
    let mut lost = None;
    let mut target = None;
    for e in &events {
        match text(&e["event"]) {
            "write" => {
                latest.revision = number(&e["revision"]);
                if e["section"] == "tts" {
                    latest.tts_revision = latest.revision;
                    let enabled = e["enabled"].as_bool().unwrap();
                    if latest.enabled && !enabled {
                        latest.last_disabled = latest.revision;
                    }
                    latest.enabled = enabled;
                }
            }
            "observe" => {
                let revision = number(&e["dashboard_revision"]);
                model
                    .observe(Snapshot {
                        revision,
                        tts_revision: e["dashboard_section_revisions"]["tts"]
                            .as_u64()
                            .unwrap_or(revision),
                        last_disabled: e["tts_last_disabled_revision"].as_u64().unwrap_or_default(),
                        enabled: e["tts_enabled"].as_bool().unwrap(),
                    })
                    .unwrap();
            }
            "admit" => enqueue(&mut model, e, latest),
            "prepared" => {
                model.prepared(number(&e["token"]));
            }
            "try_first_frame" => {
                assert_eq!(e["id"], "B");
                let b = Play {
                    token: number(&initial["reserved"]["token"]),
                    command_id: "cb".into(),
                    tts_request_id: "fb".into(),
                };
                starts_b += usize::from(model.try_start(latest, b).unwrap());
            }
            "finished" => {
                let id = text(&e["id"]);
                let (cmd, request) = match id {
                    "A" => (
                        text(&initial["playing"]["command_id"]),
                        text(&initial["playing"]["tts_request_id"]),
                    ),
                    "B" => ("cb", "fb"),
                    _ => panic!("unexpected completion {id}"),
                };
                assert!(model.resolve(&origin, cmd, request, Outcome::Completed));
                finished.push(id);
            }
            "lost_receipt" => {
                assert_eq!(e["section"], "tts");
                lost = Some(
                    model
                        .queue()
                        .receipt(number(&e["revision"]))
                        .unwrap()
                        .clone(),
                );
            }
            "redeliver" => {
                assert_eq!(e["revision"], latest.tts_revision);
                assert_eq!(model.observe(latest).unwrap(), lost.take().unwrap());
            }
            "bind_worker" => model.bind(Session {
                worker_id: text(&e["worker_id"]).into(),
                ..origin.clone()
            }),
            "clear" => {
                let intent = model.clear(text(&e["command_id"])).unwrap().unwrap();
                assert_eq!(intent.tts_request_id, e["tts_request_id"]);
                assert_eq!(intent.session, origin);
                target = Some(intent.session.worker_id.clone());
                cancel = Some(intent);
            }
            "cancel_confirmed" => {
                let intent = cancel.take().unwrap();
                assert_eq!(intent.command_id, e["command_id"]);
                assert!(model.confirm_cancel(&intent));
            }
            "lost_response" => assert_eq!(
                model.lost_response(text(&e["command_id"])),
                Some(origin.clone())
            ),
            "music_finished" => {
                assert_eq!(e["queue_item_id"], initial["music"]["queue_item_id"]);
                music = "idle";
            }
            "receipt_unavailable" => assert_eq!(e["worker_id"], origin.worker_id),
            "cancel_tts" => model
                .cancelled_before_play(Cancel {
                    command_id: text(&e["command_id"]).into(),
                    tts_request_id: text(&e["tts_request_id"]).into(),
                    guild_id,
                    session: origin.clone(),
                })
                .unwrap(),
            // Only the executor restarts. The caller keeps its cancellation.
            "restart_executor" => model.bind(origin.clone()),
            "delayed_play" => {
                assert!(number(&e["at_ms"]) < number(&e["deadline_ms"]));
                starts_a += usize::from(start_a(&mut model, e, latest));
            }
            event => panic!("unexpected event {event}"),
        }
    }

    // Final poll observes a write that happened after the last first frame.
    model.observe(latest).unwrap();
    let queue = model.queue();
    let state = queue.snapshot().unwrap();
    for (key, expected) in case["expect"].as_object().unwrap() {
        let result = match key.as_str() {
            "revision" => json!(state.revision),
            "cut" => json!(state.last_disabled),
            "next" => json!(queue.next().map(|t| &names[&t])),
            "playing" => json!(queue.current().map(|t| &names[&t])),
            "starts_A" => json!(starts_a),
            "starts_B" => json!(starts_b),
            "finished_once" => json!(finished),
            "discarded_once" => json!(queue
                .discarded()
                .iter()
                .map(|t| &names[t])
                .collect::<Vec<_>>()),
            "queue_generation" => json!(queue.generation()),
            "cancel_target" => json!(target),
            "retry" => json!(model.retry_allowed(&play_a.command_id)),
            "outcome_A" => match model.outcome(&play_a.command_id).unwrap() {
                Outcome::Cancelled => json!("cancelled"),
                Outcome::Unknown => json!("unknown"),
                other => panic!("unexpected A outcome {other:?}"),
            },
            "music" => json!(music),
            "section_effects" => {
                // Only TTS belongs to 03B. Birthday belongs to 03A.
                assert_eq!(expected["tts"], 1);
                assert!(queue.receipt(state.tts_revision).is_some());
                assert!(lost.is_none());
                continue;
            }
            _ => panic!("unexpected expectation {key}"),
        };
        assert_eq!(result, *expected, "{} {key}", case["id"]);
    }
}
