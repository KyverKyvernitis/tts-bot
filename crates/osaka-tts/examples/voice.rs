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

// Keep absence distinct from a recorded zero. A legacy document without a
// per-section revision can be hydrated, but a newer TTS write needs its marker.
fn decode(doc: &Value, previous: Option<Snapshot>) -> Option<Snapshot> {
    let revision = match doc.get("dashboard_revision") {
        None if previous.is_none() => 0,
        _ => doc["dashboard_revision"].as_u64()?,
    };
    // A legacy image establishes a baseline only. The latest list of changed
    // sections cannot distinguish an intervening off/on from two saves of on.
    let sections = match doc.get("dashboard_section_revisions") {
        Some(value) => Some(value.as_object()?),
        None => None,
    };
    let advancing = previous.is_some_and(|p| revision > p.revision);
    let mut changed_tts = false;
    if let Some(stamps) = sections.filter(|map| !map.is_empty()) {
        let mut current = false;
        for (name, stamp) in stamps {
            let stamp = stamp.as_u64()?;
            if name.trim().is_empty() || stamp > revision {
                return None;
            }
            current |= stamp == revision;
        }
        if !current {
            return None;
        }
        if let Some(changed) = doc.get("dashboard_changed_sections") {
            for value in changed.as_array()? {
                let section = value.as_str()?;
                if stamps.get(section)?.as_u64()? != revision {
                    return None;
                }
                changed_tts |= section == "tts";
            }
        }
    } else if advancing {
        return None;
    }
    let tts_revision = sections
        .and_then(|s| s.get("tts"))
        .map_or(Some(0), Value::as_u64)?;
    let needs_marker = (changed_tts && tts_revision > 0)
        || previous.is_some_and(|p| p.last_disabled != 0 || tts_revision != p.tts_revision);
    let last_disabled = match doc.get("tts_last_disabled_revision") {
        Some(marker) => marker.as_u64()?,
        None if needs_marker => return None,
        None => 0,
    };
    Some(Snapshot {
        revision,
        tts_revision,
        enabled: doc["tts_enabled"].as_bool()?,
        last_disabled,
    })
}

fn observe(model: &mut Comparator, event: &Value, latest: Snapshot) {
    let previous = model.queue().snapshot().unwrap();
    let revision = event["dashboard_revision"]
        .as_u64()
        .unwrap_or(latest.revision);
    if revision < previous.revision {
        return;
    }
    // Validate the actual image supplied by the reader. Never replace a
    // missing field with a value inferred from the synthetic writer's log.
    match decode(event, Some(previous)) {
        Some(image) if revision != latest.revision || image == latest => {
            if model.observe(image).is_err() {
                assert!(model.queue().suspended());
            }
        }
        _ => model.invalidate(revision),
    }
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
    let mut latest = decode(initial, None).expect("initial TTS snapshot");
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
        if let Some(deadline) = item.get("deadline_ms") {
            model
                .try_start_until(
                    state,
                    play_a.clone(),
                    number(&item["at_ms"]),
                    number(deadline),
                )
                .unwrap()
        } else {
            model.try_start(state, play_a.clone()).unwrap()
        }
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
        let token = entry.token;
        let result = model.admit(state, vec![entry]);
        if model.queue().suspended() {
            assert!(!result.is_ok_and(|admission| admission.accepted));
        } else {
            assert!(result.unwrap().accepted);
            names.insert(token, text(&item["id"]).to_owned());
        }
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
    let mut redelivered = None;
    let mut tts_effects = 0;
    let mut target = None;
    for e in &events {
        let before = model.queue().snapshot().unwrap().tts_revision;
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
                observe(&mut model, e, latest);
                let applied = model.queue().snapshot().unwrap();
                if applied.revision > latest.revision {
                    latest = applied;
                }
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
                match model.try_start(latest, b) {
                    Ok(started) => starts_b += usize::from(started),
                    Err(_) => assert!(model.queue().suspended()),
                }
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
                // Re-delivery reads a saved result. It is not a fresh snapshot
                // and must never lift a suspension caused by an invalid image.
                assert_eq!(e["section"], "tts");
                let receipt = model.queue().receipt(number(&e["revision"])).unwrap();
                assert_eq!(&lost.take().unwrap(), receipt);
                redelivered = Some(receipt.discarded.len());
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
                starts_a += usize::from(start_a(&mut model, e, latest));
            }
            event => panic!("unexpected event {event}"),
        }
        tts_effects += usize::from(model.queue().snapshot().unwrap().tts_revision != before);
    }

    // Observe a final write, but a rejected read requires an explicit correction.
    if !model.queue().suspended() {
        let before = model.queue().snapshot().unwrap();
        if latest.revision > before.revision {
            model.observe(latest).unwrap();
            tts_effects += usize::from(latest.tts_revision != before.tts_revision);
        }
    }
    let queue = model.queue();
    let state = queue.snapshot().unwrap();
    for (key, expected) in case["expect"].as_object().unwrap() {
        let result = match key.as_str() {
            "revision" => json!(state.revision),
            "tts_revision" => json!(state.tts_revision),
            "suspended" => json!(queue.suspended()),
            "redelivered_count" => json!(redelivered),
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
                assert_eq!(expected.get("tts").map_or(0, number), tts_effects as u64);
                assert!(lost.is_none());
                continue;
            }
            _ => panic!("unexpected expectation {key}"),
        };
        assert_eq!(result, *expected, "{} {key}", case["id"]);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_missing_section_defaults_to_zero_even_after_a_birthday_write() {
        let legacy = decode(&json!({"dashboard_revision":7, "tts_enabled":true}), None).unwrap();
        let birthday = json!({"dashboard_revision":8, "tts_enabled":true,
            "dashboard_section_revisions":{"birthday":8}});
        assert_eq!(legacy.tts_revision, 0);
        assert_eq!(
            decode(&birthday, Some(legacy)),
            Some(Snapshot {
                revision: 8,
                ..legacy
            })
        );
    }

    #[test]
    fn the_last_changed_section_alone_cannot_authorize_a_reserved_frame() {
        let initial = json!({"dashboard_revision":7,"tts_enabled":true,
            "queue_generation":0, "session":{"bot_id":"1","worker_id":"w1","generation":7},
            "music":{"state":"playing"},"pending":[],
            "reserved":{"id":"B","token":2,"group":"b","signature":"b","admission_revision":7}});
        let mut case = json!({"id":"ambiguous-writer","events":[
            {"at_ms":101,"seq":1,"event":"prepared","token":2},
            {"at_ms":102,"seq":2,"event":"observe","dashboard_revision":9,
             "dashboard_changed_sections":["tts"],"tts_enabled":true},
            {"at_ms":103,"seq":3,"event":"try_first_frame","id":"B"}
        ],"expect":{"revision":7,"suspended":true,"starts_B":0,"next":"B"}});
        run(1, &initial, &case);
        for stamps in [json!({}), json!({"birthday":8}), json!({"birthday":9})] {
            case["events"][1]["dashboard_section_revisions"] = stamps;
            run(1, &initial, &case);
        }
        for cut in [0, 8] {
            let mut fixed = case.clone();
            fixed["events"].as_array_mut().unwrap().extend([
                json!({"at_ms":104,"seq":4,"event":"observe","dashboard_revision":9,
                    "dashboard_section_revisions":{"tts":9},"tts_enabled":true,
                    "tts_last_disabled_revision":cut}),
                json!({"at_ms":105,"seq":5,"event":"try_first_frame","id":"B"}),
            ]);
            fixed["expect"] = json!({"revision":9,"suspended":false,"cut":cut,
                "starts_B":u64::from(cut==0),"discarded_once":if cut==0 {vec![]} else {vec!["B"]}});
            run(1, &initial, &fixed);
        }
    }

    #[test]
    fn an_invalid_observation_cannot_be_repaired_by_the_writers_log() {
        let mut initial = json!({"dashboard_revision":7, "tts_enabled":true,
            "queue_generation":0, "session":{"bot_id":"1", "worker_id":"w1", "generation":7},
            "music":{"state":"playing"}, "pending":[]});
        let mut case = json!({"id":"missing-marker", "events":[
            {"at_ms":1, "seq":1, "event":"write", "section":"tts", "revision":8, "enabled":false},
            {"at_ms":2, "seq":2, "event":"write", "section":"tts", "revision":9, "enabled":true},
            {"at_ms":3, "seq":3, "event":"observe", "dashboard_revision":9,
                "dashboard_section_revisions":{"tts":9}, "tts_enabled":true}
        ], "expect":{"revision":7,"suspended":true,"section_effects":{"tts":0}}});
        run(1, &initial, &case);
        initial["dashboard_section_revisions"] = json!({"tts":7});
        run(1, &initial, &case);
        let mut corrected = case["events"][2].clone();
        corrected["seq"] = json!(4);
        corrected["tts_last_disabled_revision"] = json!(8);
        case["events"].as_array_mut().unwrap().push(corrected);
        case["expect"] =
            json!({"revision":9,"cut":8,"suspended":false,"section_effects":{"tts":1}});
        run(1, &initial, &case);
    }
}
