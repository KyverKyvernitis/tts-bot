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

// Órion #33. A higher global revision alone cannot settle a rejected read.
fn check_partial_recovery(source: &Value, reads: &[Value], short: Value, full: Value, cut: u64) {
    let mut incomplete = reads.to_vec();
    incomplete.push(short);
    let mut blocked = incomplete.clone();
    blocked.extend([prepared(), finish_a(), frame()]);
    check(
        source,
        &blocked,
        json!({"revision":7,"cut":0,"starts_A":1,"finished_once":["A"],"starts_B":0,
            "suspended":true,"next":"B","playing":null,"discarded_once":[],
            "section_effects":{"tts":0}}),
    );

    let discarded: &[&str] = if cut == 0 { &[] } else { &["B", "C"] };
    let repaired = json!({"revision":full["dashboard_revision"],
        "tts_revision":full["dashboard_section_revisions"]["tts"],
        "starts_A":1,"finished_once":["A"],"starts_B":0,
        "cut":cut,"suspended":false,"discarded_once":discarded,"section_effects":{"tts":1},
        "playing":null,"next":(cut==0).then_some("B")});
    let mut after_frame = repaired.clone();
    if cut == 0 {
        after_frame["starts_B"] = json!(1);
        after_frame["playing"] = json!("B");
        after_frame["next"] = json!("C");
    }
    // A complete read can follow the partial directly or repair the same global revision.
    for mut events in [reads.to_vec(), incomplete] {
        events.extend([full.clone(), prepared(), finish_a(), frame()]);
        check(source, &events, after_frame.clone());
    }

    // Duplicate repairs neither replay the blocked frame nor discard the queue twice.
    blocked.extend([full.clone(), full]);
    check(source, &blocked, repaired);
    blocked.extend([frame(), frame()]);
    check(source, &blocked, after_frame);
}

fn check_cut_evidence(first: Value) {
    let zero = read(10, Some(json!(0)));
    let cut = read(10, Some(json!(8)));
    check_partial_recovery(&initial(), &[first], zero, cut, 8);
}

fn announced_off(revision: u64) -> Value {
    json!({"event":"observe","dashboard_revision":revision,"dashboard_changed_sections":["tts"],
        "tts_enabled":false,"tts_last_disabled_revision":revision})
}

#[test]
fn announced_off_still_requires_the_cut_with_a_missing_or_invalid_stamp() {
    check_cut_evidence(announced_off(8));
    for stamps in [json!({}), json!({"tts":"8"}), json!({"tts":90})] {
        let mut partial = announced_off(8);
        partial["dashboard_section_revisions"] = stamps;
        check_cut_evidence(partial);
    }
}

#[test]
fn a_valid_tts_stamp_retains_the_cut_despite_other_invalid_fields() {
    let mut partial = read(9, Some(json!(8)));
    partial["tts_enabled"] = Value::Null;
    check_cut_evidence(partial.clone());
    partial.as_object_mut().unwrap().remove("tts_enabled");
    check_cut_evidence(partial);
    for (revision, enabled, bad_stamp) in [
        (9, true, json!(10)),
        (8, false, json!(9)),
        (8, false, Value::Null),
    ] {
        let mut partial = read(revision, Some(json!(8)));
        partial["tts_enabled"] = json!(enabled);
        partial["dashboard_section_revisions"]["birthday"] = bad_stamp;
        check_cut_evidence(partial);
    }
}

#[test]
fn an_unsubstantiated_cut_cannot_block_a_later_zero() {
    // Neither an unannounced, unstamped "off" nor an impossible on/off at 9
    // supplies a credible cut.
    let off = |stamps: Value| {
        let mut event = read(8, Some(json!(8)));
        event["tts_enabled"] = json!(false);
        event["dashboard_section_revisions"] = stamps;
        event
    };
    for partial in [
        off(json!({})),
        off(json!({"tts":"8"})),
        read(9, Some(json!(9))),
    ] {
        let events = [
            partial,
            read(10, Some(json!(0))),
            prepared(),
            finish_a(),
            frame(),
        ];
        check(
            &initial(),
            &events,
            json!({"starts_A":1,"finished_once":["A"],"starts_B":1,"playing":"B",
                   "next":"C","suspended":false,"discarded_once":[],"cut":0}),
        );
    }
}

#[test]
fn a_cut_waits_for_every_announced_section() {
    let mut partial = read(9, Some(json!(8)));
    partial["dashboard_changed_sections"] = json!(["tts", "birthday"]);
    let reads = [partial];
    let mut full = read(10, Some(json!(8)));
    full["dashboard_section_revisions"]["birthday"] = json!(9);
    for cut in [8, 0] {
        let short = read(10, Some(json!(cut)));
        check_partial_recovery(&initial(), &reads, short, full.clone(), 8);
    }
}

#[test]
fn a_birthday_update_must_cover_the_newest_observed_tts_stamp() {
    let mut source = initial();
    source["dashboard_section_revisions"] = json!({"tts":7});
    source[CUT] = json!(0);
    let birthday = |tts: u64, cut: u64| {
        let mut event = read(10, Some(json!(cut)));
        event["dashboard_changed_sections"] = json!(["birthday"]);
        event["dashboard_section_revisions"] = json!({"tts":tts,"birthday":10});
        event
    };
    for marker in incomplete() {
        for stale in [7, 8] {
            for cut in [0, 8] {
                check_partial_recovery(
                    &source,
                    &[read(9, marker.clone())],
                    birthday(stale, 0),
                    birthday(9, cut),
                    cut,
                );
            }
        }
    }
}

#[test]
fn a_late_read_can_still_reveal_a_required_section() {
    let mut late = read(10, Some(json!(0)));
    late["dashboard_section_revisions"] = json!({"tts":9,"birthday":10});
    let short = read(13, Some(json!(0)));
    let mut full = short.clone();
    full["dashboard_section_revisions"]["birthday"] = json!(10);
    check_partial_recovery(&initial(), &[read(12, None), late], short, full, 0);
}

fn stamped_read(revision: u64, stamps: Value) -> Value {
    let mut event = read(revision, Some(json!(0)));
    event["dashboard_changed_sections"] = json!(["tts"]);
    event["dashboard_section_revisions"] = stamps;
    event
}

// Órion, #33: "zero-ausente-na-9". A key with no recorded change may
// disappear on a later revision without fencing an unrelated reservation.
#[test]
fn zero_ausente_na_9() {
    let eight = stamped_read(8, json!({"tts":8,"birthday":0}));
    let nine = stamped_read(9, json!({"tts":9}));
    check(
        &initial(),
        &[eight.clone(), nine, prepared(), finish_a(), frame()],
        json!({"revision":9,"suspended":false,"starts_B":1,"playing":"B",
               "next":"C","finished_once":["A"],"discarded_once":[]}),
    );
    let ten = read(10, Some(json!(9)));
    check(
        &initial(),
        &[eight, ten.clone(), ten, prepared(), finish_a(), frame()],
        json!({"revision":10,"cut":9,"suspended":false,"starts_B":0,
               "playing":null,"next":null,"discarded_once":["B","C"]}),
    );
}

#[test]
fn same_revision_still_needs_the_exact_zero_key() {
    let eight = stamped_read(8, json!({"tts":8,"birthday":0}));
    for stamps in [json!({"tts":8}), json!({"tts":8,"music":0})] {
        let mut events = vec![
            eight.clone(),
            stamped_read(8, stamps),
            prepared(),
            finish_a(),
            frame(),
        ];
        check(
            &initial(),
            &events,
            json!({"revision":8,"suspended":true,"starts_B":0,"next":"B","discarded_once":[]}),
        );
        events.extend([eight.clone(), frame()]);
        check(
            &initial(),
            &events,
            json!({"suspended":false,"starts_B":1,"playing":"B","next":"C"}),
        );
    }
}

#[test]
fn missing_positive_regressed_or_malformed_stamps_wait_for_repair() {
    for (previous, stamps) in [
        (8, json!({"tts":9})),
        (8, json!({"tts":9,"birthday":7})),
        (8, json!({"tts":9,"birthday":0})),
        (0, json!({"tts":9,"birthday":null})),
        (0, json!({"tts":9,"birthday":"0"})),
    ] {
        let mut events = vec![
            stamped_read(8, json!({"tts":8,"birthday":previous})),
            stamped_read(9, stamps),
            prepared(),
            finish_a(),
            frame(),
        ];
        check(
            &initial(),
            &events,
            json!({"revision":8,"suspended":true,"starts_B":0,"next":"B","discarded_once":[]}),
        );
        let valid = if previous == 0 {
            json!({"tts":9})
        } else {
            json!({"tts":9,"birthday":previous})
        };
        events.extend([stamped_read(9, valid), frame()]);
        check(
            &initial(),
            &events,
            json!({"revision":9,"suspended":false,"starts_B":1,"playing":"B","next":"C"}),
        );
    }
}

#[test]
fn a_new_section_cannot_be_backdated_into_a_confirmed_revision() {
    for cut in [0, 9] {
        let full = read(15, Some(json!(cut)));
        let mut backdated = full.clone();
        backdated["dashboard_section_revisions"]["birthday"] = json!(8);
        let mut events = vec![
            read(8, Some(json!(0))),
            read(14, Some(Value::Null)),
            backdated,
            prepared(),
            finish_a(),
            frame(),
        ];
        check(
            &initial(),
            &events,
            json!({"revision":8,"cut":0,"suspended":true,"starts_B":0,"next":"B",
                   "discarded_once":[],"section_effects":{"tts":1}}),
        );
        events.extend([full, frame()]);
        check(
            &initial(),
            &events,
            json!({"revision":15,"cut":cut,"suspended":false,"starts_B":u8::from(cut==0),
                   "next":(cut==0).then_some("C"),"section_effects":{"tts":2},
                   "discarded_once":if cut==0 {json!([])} else {json!(["B","C"])}}),
        );
    }
}

#[test]
fn a_contiguous_birthday_write_must_be_present_in_the_repair() {
    let write = json!({"event":"write","section":"birthday","revision":8});
    let missing = read(9, None);
    for reads in [[write.clone(), missing.clone()], [missing, write]] {
        for cut in [0, 9] {
            let short = read(10, Some(json!(cut)));
            let mut full = short.clone();
            full["dashboard_section_revisions"]["birthday"] = json!(8);
            check_partial_recovery(&initial(), &reads, short, full, cut);
        }
    }
}

#[test]
fn pending_cuts_need_a_revision_to_reenable_between_them() {
    for (reads, wrong, right) in [
        (vec![announced_off(9), announced_off(8)], 9, 8),
        (
            vec![announced_off(9), announced_off(10), announced_off(8)],
            8,
            10,
        ),
    ] {
        check_partial_recovery(
            &initial(),
            &reads,
            read(11, Some(json!(wrong))),
            read(11, Some(json!(right))),
            right,
        );
    }
}

#[test]
fn a_confirmed_write_rejects_a_foreign_section_without_requiring_it_on_repair() {
    let on = json!({"event":"write","section":"tts","revision":8,"enabled":true});
    let mut good = read(8, Some(json!(0)));
    good["dashboard_changed_sections"] = json!(["tts"]);
    let wait = json!({"starts_B":0,"suspended":true,"next":"B","discarded_once":[]});
    let play = json!({"starts_B":1,"suspended":false,"next":"C","discarded_once":[]});
    for prior in [on, good.clone()] {
        for marker in [None, Some(json!(0))] {
            for birthday in [0, 8] {
                let mut wrong = read(8, marker.clone());
                wrong["dashboard_section_revisions"]["birthday"] = json!(birthday);
                let mut trace = vec![prior.clone(), wrong, prepared(), finish_a(), frame()];
                check(&initial(), &trace, wait.clone());
                for repair in [good.clone(), read(9, Some(json!(0)))] {
                    trace.extend([repair, frame(), frame()]);
                    check(&initial(), &trace, play.clone());
                    trace.truncate(5);
                }
            }
        }
    }

    // Without a write, an unconfirmed 8 can still require birthday.
    let mut partial = read(8, None);
    partial["dashboard_section_revisions"]["birthday"] = json!(8);
    let mut trace = vec![partial, good.clone(), prepared(), finish_a(), frame()];
    check(&initial(), &trace, wait);
    good["dashboard_section_revisions"]["birthday"] = json!(8);
    trace.extend([good, frame()]);
    check(&initial(), &trace, play);
}

#[test]
fn a_birthday_write_does_not_confirm_a_spurious_tts_section() {
    let birthday = json!({"event":"write","section":"birthday","revision":8});
    let valid = json!({"event":"observe","dashboard_revision":8,
        "dashboard_section_revisions":{"birthday":8},"dashboard_changed_sections":["birthday"],
        "tts_enabled":true,"tts_last_disabled_revision":0});
    for marker in [None, Some(json!(0))] {
        let mut invalid = read(8, marker);
        invalid["dashboard_section_revisions"]["birthday"] = json!(8);
        let mut trace = vec![birthday.clone(), invalid, prepared(), finish_a(), frame()];
        check(&initial(), &trace, json!({"starts_B":0,"suspended":true}));
        trace.extend([valid.clone(), frame()]);
        check(
            &initial(),
            &trace,
            json!({"starts_B":1,"suspended":false,"next":"C","discarded_once":[]}),
        );
    }
}

#[test]
fn invalid_read_cannot_undo_a_write_and_let_a_late_read_start_b() {
    for section in ["birthday", "tts"] {
        let write = json!({"event":"write","section":section,"revision":8,"enabled":true});
        let late = json!({"event":"observe","dashboard_revision":7,"tts_enabled":true});
        let repair = json!({"event":"observe","dashboard_revision":8,
            "dashboard_section_revisions":{(section):8},"tts_enabled":true,"tts_last_disabled_revision":0});
        for invalid in [
            json!({"event":"observe","type":"user","dashboard_revision":8}),
            json!({"event":"observe","type":"guild","user_id":"42","dashboard_revision":99,
                "dashboard_section_revisions":{"tts":99},"tts_enabled":false,"tts_last_disabled_revision":99}),
            json!({"event":"observe","tts_enabled":true}),
        ] {
            let mut trace = vec![
                write.clone(),
                invalid,
                late.clone(),
                prepared(),
                finish_a(),
                frame(),
            ];
            check(
                &initial(),
                &trace,
                json!({"starts_B":0,"suspended":true,"next":"B","discarded_once":[]}),
            );
            trace.extend([repair.clone(), frame()]);
            check(
                &initial(),
                &trace,
                json!({"starts_B":1,"suspended":false,"next":"C","discarded_once":[]}),
            );
        }
    }
}

#[test]
fn a_profile_cannot_repair_a_read_or_supply_a_cut_or_section() {
    for meta in [
        json!({"type":"user"}),
        json!({"user_id":"42"}),
        json!({"type":"guild","user_id":42}),
        json!({"type":null,"user_id":"42"}),
    ] {
        for (cut, extra) in [(0, false), (8, false), (0, true)] {
            let mut row = read(9, Some(json!(cut)));
            row.as_object_mut()
                .unwrap()
                .extend(meta.as_object().unwrap().clone());
            if extra {
                row["dashboard_section_revisions"]["birthday"] = json!(9);
            }
            let mut trace = vec![read(9, None), row, prepared(), finish_a(), frame()];
            check(
                &initial(),
                &trace,
                json!({"starts_B":0,"suspended":true,"next":"B","discarded_once":[]}),
            );
            trace.extend([read(9, Some(json!(0))), frame()]);
            check(
                &initial(),
                &trace,
                json!({"starts_B":1,"suspended":false,"next":"C","discarded_once":[]}),
            );
        }
    }
}
