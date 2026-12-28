//! Replay through the same queue and expectation checks as the v1 example.
use super::*;

const CUT: &str = "tts_last_disabled_revision";

fn initial() -> Value {
    let mut suite: Value = serde_json::from_str(include_str!(
        "../../../../tests/fixtures/rust-migration/v1/voice.json"
    ))
    .unwrap();
    suite["initial"].take()
}

fn incomplete() -> [Option<Value>; 3] {
    [None, Some(Value::Null), Some(json!("8"))]
}

fn read(revision: u64, marker: Option<Value>) -> Value {
    let mut event = json!({"event":"observe", "dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":revision}, "tts_enabled":true});
    if let Some(mark) = marker {
        event[CUT] = mark;
    }
    event
}

fn prepared() -> Value {
    json!({"event":"prepared","token":2})
}

fn finish_a() -> Value {
    json!({"event":"finished","id":"A"})
}

fn frame() -> Value {
    json!({"event":"try_first_frame","id":"B"})
}

// Tie events at A's completion. Reversing the input must not change their order.
fn check(initial: &Value, events: &[Value], mut expected: Value) {
    let mut events = events.to_vec();
    for (index, event) in events.iter_mut().enumerate() {
        event["seq"] = json!(index + 1);
        if event["at_ms"].is_null() {
            event["at_ms"] = json!(36_000);
        }
    }
    expected["music"] = json!("playing");
    let mut case = json!({"id":"cut","events":events,"expect":expected});
    run(411, initial, &case);
    case["events"].as_array_mut().unwrap().reverse();
    run(411, initial, &case);
}

#[test]
fn positive_initial_revision_needs_evidence_but_keeps_a_playing() {
    for marker in incomplete() {
        let mut source = initial();
        source["dashboard_section_revisions"] = json!({"tts":7});
        if let Some(value) = marker {
            source[CUT] = value;
        }
        check(
            &source,
            &[],
            json!({"cut":null,"suspended":true,"starts_A":1,
            "playing":"A","next":"B","starts_B":0,"discarded_once":[]}),
        );
        let blocked = [prepared(), finish_a(), frame()];
        check(
            &source,
            &blocked,
            json!({"suspended":true,"starts_A":1,
            "finished_once":["A"],"starts_B":0,"next":"B","discarded_once":[]}),
        );
        // A cut before B's admission is as safe as an explicitly confirmed zero.
        for cut in [0, 3] {
            let mut events = blocked.to_vec();
            events.push(read(7, Some(json!(cut))));
            check(
                &source,
                &events,
                json!({"revision":7,"cut":cut,"suspended":false,"section_effects":{"tts":0},
                "starts_B":0,"next":"B","discarded_once":[]}),
            );
            events.push(frame());
            check(
                &source,
                &events,
                json!({"starts_A":1,"finished_once":["A"],
                "starts_B":1,"playing":"B","next":"C","discarded_once":[]}),
            );
        }
    }
}

#[test]
fn unstamped_legacy_and_confirmed_zero_both_allow_b() {
    let legacy = initial();
    let mut zero = legacy.clone();
    zero["dashboard_section_revisions"] = json!({"tts":7});
    zero[CUT] = json!(0);
    for source in [legacy, zero] {
        check(
            &source,
            &[prepared(), finish_a(), frame()],
            json!({"suspended":false,
            "starts_A":1,"finished_once":["A"],"starts_B":1,
            "playing":"B","next":"C","discarded_once":[]}),
        );
    }
}

#[test]
fn losing_a_confirmed_zero_blocks_even_if_only_birthday_advanced() {
    for revision in [9, 10] {
        for marker in incomplete() {
            let mut partial = read(revision, marker);
            if revision == 10 {
                partial["dashboard_section_revisions"] = json!({"tts":9,"birthday":10});
            }
            let mut repair = partial.clone();
            repair[CUT] = json!(0);
            let mut events = vec![
                read(9, Some(json!(0))),
                partial,
                prepared(),
                finish_a(),
                frame(),
            ];
            check(
                &initial(),
                &events,
                json!({"revision":9,"tts_revision":9,"cut":0,
                "suspended":true,"starts_A":1,"finished_once":["A"],"starts_B":0,
                "next":"B","discarded_once":[],"section_effects":{"tts":1}}),
            );
            events.extend([repair.clone(), repair]);
            check(
                &initial(),
                &events,
                json!({"revision":revision,"tts_revision":9,
                "suspended":false,"starts_B":0,"next":"B","section_effects":{"tts":1}}),
            );
            events.extend([frame(), frame()]);
            check(
                &initial(),
                &events,
                json!({"starts_B":1,"playing":"B","next":"C",
                "discarded_once":[],"section_effects":{"tts":1}}),
            );
        }
    }
}

#[test]
fn repaired_cut_discards_b_and_c_once_before_or_after_a_blocked_attempt() {
    for marker in incomplete() {
        for attempted in [false, true] {
            let mut events = vec![read(9, marker.clone()), prepared(), finish_a()];
            if attempted {
                events.push(frame());
            }
            let cut = read(9, Some(json!(8)));
            events.extend([cut.clone(), cut, frame()]);
            check(
                &initial(),
                &events,
                json!({"revision":9,"cut":8,"suspended":false,
                "starts_A":1,"finished_once":["A"],"starts_B":0,
                "discarded_once":["B","C"],"playing":null,"next":null,
                "section_effects":{"tts":1}}),
            );
        }
    }
}

// Órion #33. Stop before a retry can hide a premature start.
#[test]
fn pre() {
    check(
        &initial(),
        &[
            read(9, None),
            prepared(),
            finish_a(),
            frame(),
            read(9, Some(json!(0))),
        ],
        json!({"suspended":false,"starts_A":1,"finished_once":["A"],"starts_B":0,
            "next":"B","playing":null,"discarded_once":[]}),
    );
}

#[test]
fn post() {
    let mut events = vec![prepared(), finish_a(), frame(), read(9, None)];
    check(
        &initial(),
        &events,
        json!({"suspended":true,"starts_B":1,
        "playing":"B","next":"C","discarded_once":[]}),
    );
    events.push(read(9, Some(json!(8))));
    check(
        &initial(),
        &events,
        json!({"suspended":false,"playing":"B",
        "starts_B":1,"discarded_once":["C"],"next":null}),
    );
    events.push(json!({"event":"finished","id":"B","at_ms":38_000}));
    check(
        &initial(),
        &events,
        json!({"starts_A":1,"starts_B":1,"playing":null,
        "finished_once":["A","B"],"discarded_once":["C"],"next":null}),
    );
}

#[test]
fn only_this_guild_can_revoke_or_repair_its_reservation() {
    let other_off =
        json!({"event":"write","guild_id":"412","section":"tts","revision":8,"enabled":false});
    let mut other_read = read(9, Some(json!(0)));
    other_read["guild_id"] = json!(412);
    let mut events = vec![other_off.clone(), prepared(), finish_a(), frame()];
    check(
        &initial(),
        &events,
        json!({"starts_B":1,"next":"C","discarded_once":[]}),
    );

    events = vec![read(9, None), other_read, prepared(), finish_a(), frame()];
    check(
        &initial(),
        &events,
        json!({"starts_B":0,"suspended":true,"next":"B"}),
    );
    events.extend([other_off, read(9, Some(json!(0))), frame()]);
    check(
        &initial(),
        &events,
        json!({"starts_B":1,"suspended":false,"next":"C"}),
    );
}

#[test]
fn a_birthday_write_cannot_skip_a_possible_cut() {
    let birthday = json!({"event":"write","section":"birthday","revision":9});
    let events = vec![birthday, prepared(), finish_a(), frame()];
    check(
        &initial(),
        &events,
        json!({"starts_B":0,"suspended":true,"next":"B","discarded_once":[]}),
    );
    for on in [false, true] {
        let mut repaired = events.clone();
        let missing = json!({"event":"write","section":"tts","revision":8,"enabled":on});
        repaired.extend([missing.clone(), missing, frame()]);
        check(
            &initial(),
            &repaired,
            json!({"starts_B":u8::from(on),"suspended":false,
            "revision":9,"discarded_once":if on {json!([])} else {json!(["B","C"])}}),
        );
    }
}

#[test]
fn a_later_write_cannot_repair_an_incomplete_read() {
    let mut events = vec![
        read(9, None),
        json!({"event":"write","section":"birthday","revision":10}),
        prepared(),
        finish_a(),
        frame(),
    ];
    check(
        &initial(),
        &events,
        json!({"starts_B":0,"next":"B","suspended":true}),
    );
    events.push(read(9, Some(json!(0))));
    check(
        &initial(),
        &events,
        json!({"starts_B":0,"next":"B","suspended":false,"revision":10}),
    );
    events.push(frame());
    check(
        &initial(),
        &events,
        json!({"starts_B":1,"next":"C","suspended":false}),
    );
}

#[test]
fn replaying_the_cache_cannot_settle_two_explicit_cuts() {
    let zero = read(9, Some(json!(0)));
    let conflict = read(9, Some(json!(8)));
    for latest_stamp in [9, 10] {
        let mut current = read(10, Some(json!(0)));
        current["dashboard_section_revisions"] = json!({"tts":latest_stamp,"birthday":10});
        let events = [
            zero.clone(),
            current.clone(),
            conflict.clone(),
            current,
            prepared(),
            finish_a(),
            frame(),
        ];
        check(
            &initial(),
            &events,
            json!({"starts_B":u8::from(latest_stamp==10),
            "suspended":latest_stamp==9,"discarded_once":[]}),
        );
    }
    check(
        &initial(),
        &[
            zero.clone(),
            conflict,
            zero,
            prepared(),
            finish_a(),
            frame(),
        ],
        json!({"starts_B":0,"next":"B","suspended":true,"discarded_once":[]}),
    );
}

#[test]
fn a_delayed_play_needs_another_attempt_after_a_complete_read() {
    let mut source = initial();
    source["playing"] = Value::Null;
    source["reserved"] = Value::Null;
    source["pending"] = json!([]);
    source["dashboard_section_revisions"] = json!({"tts":7});
    let play = json!({"event":"delayed_play","id":"A","command_id":"c1",
                      "tts_request_id":"f1","deadline_ms":90000});
    let mut events = vec![play.clone(), read(7, Some(json!(3)))];
    check(
        &source,
        &events,
        json!({"starts_A":0,"playing":null,"suspended":false,"cut":3}),
    );
    events.push(play);
    check(
        &source,
        &events,
        json!({"starts_A":1,"playing":"A","suspended":false,"cut":3}),
    );
}

#[test]
fn a_read_during_clear_can_confirm_a_cut_but_an_old_receipt_cannot() {
    let mut source = initial();
    source["dashboard_section_revisions"] = json!({"tts":7});
    let clear = json!({"event":"clear","command_id":"c2","tts_request_id":"f1"});
    let ack = json!({"event":"cancel_confirmed","command_id":"c2"});
    for cut in [0, 3] {
        let mut events = vec![clear.clone(), read(7, Some(json!(cut))), ack.clone()];
        check(
            &source,
            &events,
            json!({"cut":cut,"suspended":false,
            "queue_generation":1,"starts_B":0,"discarded_once":["B","C"]}),
        );
        events.insert(0, read(9, None));
        check(
            &source,
            &events,
            json!({"cut":null,"suspended":true,
            "queue_generation":1,"starts_B":0,"discarded_once":["B","C"]}),
        );
    }
}

#[test]
fn a_contiguous_write_supersedes_only_the_matching_section() {
    let zero = read(9, Some(json!(0)));
    let conflict = read(9, Some(json!(8)));
    let on = |r: u64| json!({"event":"write","section":"tts","enabled":true,"revision":r});
    let birthday = json!({"event":"write","section":"birthday","revision":10});
    for (write, late, allow) in [
        (on(10), conflict.clone(), true),
        (birthday.clone(), conflict.clone(), false),
        (birthday, read(9, None), true),
    ] {
        check(
            &initial(),
            &[zero.clone(), write, late, prepared(), finish_a(), frame()],
            json!({"starts_B":u8::from(allow),"suspended":!allow}),
        );
    }
    check(
        &initial(),
        &[
            on(8),
            on(9),
            conflict,
            zero,
            prepared(),
            finish_a(),
            frame(),
        ],
        json!({"starts_B":0,"next":"B","suspended":true}),
    );
}
