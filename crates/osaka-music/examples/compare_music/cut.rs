//! Regression cases for the v1 reader. All assertions use the real replay path.
use super::*;

const MARK: &str = "tts_last_disabled_revision";

fn suite() -> Suite {
    serde_json::from_str(include_str!(
        "../../../../tests/fixtures/rust-migration/v1/voice.json"
    ))
    .unwrap()
}

fn run(initial: Value, events: Vec<Value>) -> Value {
    let suite = suite();
    let mut case = Case {
        id: "cut".into(),
        initial_overrides: initial.as_object().unwrap().clone(),
        events,
        expect: Map::new(),
    };
    let result = replay(&suite, &case);
    case.events.reverse();
    assert_eq!(result, replay(&suite, &case));
    assert_eq!(result["music"], "playing");
    result
}

fn read(revision: u64, mark: Option<Value>) -> Value {
    let mut event = json!({
        "seq":1, "at_ms":102, "event":"observe", "dashboard_revision":revision,
        "tts_enabled":true, "dashboard_section_revisions":{"tts":revision}
    });
    if let Some(value) = mark {
        event[MARK] = value;
    }
    event
}

fn attempt(mut events: Vec<Value>) -> Vec<Value> {
    events.extend([
        json!({"seq":2,"at_ms":35999,"event":"prepared","token":2}),
        json!({"seq":3,"at_ms":36000,"event":"finished","id":"A"}),
        json!({"seq":5,"at_ms":36000,"event":"try_first_frame","id":"B"}),
    ]);
    events
}

fn repair(seq: u64, cut: u64) -> Value {
    let mut event = read(9, Some(json!(cut)));
    event["at_ms"] = json!(36000);
    event["seq"] = json!(seq);
    event
}

// Órion, #42. No writer history. A repair is ordered by seq relative to the
// first frame at 36000 ms, even if it appears last in the input file.
fn check_marker(marker: Option<Value>, fix: Option<(u64, u64)>) {
    let mut events = attempt(vec![read(9, marker)]);
    if let Some((seq, cut)) = fix {
        events.push(repair(seq, cut));
    }
    let result = run(json!({}), events);
    assert_eq!(result["starts_A"], 1);
    assert_eq!(result["finished_once"], json!(["A"]));
    match fix {
        None => {
            assert_eq!(result["starts_B"], 0);
            assert_eq!(result["suspended"], true);
            assert_eq!(result["next"], "B");
            assert_eq!(result["revision"], 7);
            assert_eq!(result["discarded_once"], json!([]));
            assert_eq!(result["section_effects"], json!({}));
        }
        Some((_, 8)) => {
            assert_eq!(result["starts_B"], 0);
            assert_eq!(result["discarded_once"], json!(["B", "C"]));
            assert_eq!(result["next"], Value::Null);
            assert_eq!(result["cut"], 8);
        }
        Some((4, 0)) => {
            assert_eq!(result["starts_B"], 1);
            assert_eq!(result["cut"], 0);
            assert_eq!(result["playing"], "B");
            assert_eq!(result["next"], "C");
            assert_eq!(result["discarded_once"], json!([]));
        }
        _ => unreachable!(),
    }
    if fix.is_some() {
        assert_eq!(result["suspended"], false);
        assert_eq!(result["revision"], 9);
        assert_eq!(result["section_effects"], json!({"tts":1}));
    }
}

macro_rules! matrix {
    ($name:ident, $marker:expr, $repair:expr) => {
        #[test]
        fn $name() {
            check_marker($marker, $repair);
        }
    };
}

matrix!(missing_waits, None, None);
matrix!(missing_cut_before, None, Some((4, 8)));
matrix!(missing_zero_before, None, Some((4, 0)));
matrix!(missing_cut_after, None, Some((6, 8)));
matrix!(null_waits, Some(Value::Null), None);
matrix!(null_cut_before, Some(Value::Null), Some((4, 8)));
matrix!(null_zero_before, Some(Value::Null), Some((4, 0)));
matrix!(null_cut_after, Some(Value::Null), Some((6, 8)));
matrix!(text_waits, Some(json!("8")), None);
matrix!(text_cut_before, Some(json!("8")), Some((4, 8)));
matrix!(text_zero_before, Some(json!("8")), Some((4, 0)));
matrix!(text_cut_after, Some(json!("8")), Some((6, 8)));

// Órion, #33. All five events tie on time. Only seq places the doubtful
// observation before or after B's sole attempt. run also reverses the input.
fn ordered_attempt(after: bool) -> Vec<Value> {
    let mut events = vec![
        json!({"event":"prepared","token":2}),
        json!({"event":"finished","id":"A"}),
        json!({"event":"try_first_frame","id":"B"}),
        read(9, Some(json!(if after { 8 } else { 0 }))),
    ];
    events.insert(if after { 3 } else { 0 }, read(9, None));
    for (index, event) in events.iter_mut().enumerate() {
        event["seq"] = json!(index + 1);
        event["at_ms"] = json!(36000);
    }
    events
}

#[test]
fn pre() {
    let result = run(json!({}), ordered_attempt(false));
    assert_eq!(result["starts_B"], 0);
    assert_eq!(result["finished_once"], json!(["A"]));
    assert_eq!(result["discarded_once"], json!([]));
    assert_eq!(result["suspended"], false);
    assert_eq!(result["next"], "B");
    assert_eq!(result["playing"], Value::Null);
}

#[test]
fn post() {
    let mut events = ordered_attempt(true);
    let waiting = run(json!({}), events[..4].to_vec());
    assert_eq!(waiting["suspended"], true);
    assert_eq!(waiting["playing"], "B");
    assert_eq!(waiting["discarded_once"], json!([]));
    let repaired = run(json!({}), events.clone());
    assert_eq!(repaired["suspended"], false);
    assert_eq!(repaired["playing"], "B");
    assert_eq!(repaired["discarded_once"], json!(["C"]));
    events.push(json!({"seq":6,"at_ms":38000,"event":"finished","id":"B"}));
    let result = run(json!({}), events);
    assert_eq!(result["starts_B"], 1);
    assert_eq!(result["finished_once"], json!(["A", "B"]));
    assert_eq!(result["discarded_once"], json!(["C"]));
    assert_eq!(result["playing"], Value::Null);
    assert_eq!(result["next"], Value::Null);
}

#[test]
fn valid_zero_after_a_blocked_attempt_needs_a_new_attempt() {
    let mut late = read(8, Some(json!(0)));
    late["seq"] = json!(2);
    let mut other = read(9, Some(json!(8)));
    other["seq"] = json!(3);
    other["guild_id"] = json!(suite().control_guild_id);
    let mut events = attempt(vec![read(9, None), late, other]);
    let blocked = run(json!({}), events.clone());
    assert_eq!(blocked["suspended"], true);
    assert_eq!(blocked["next"], "B");
    assert_eq!(blocked["starts_B"], 0);
    events.extend([repair(6, 0), repair(7, 0)]);
    let ready = run(json!({}), events.clone());
    assert_eq!(ready["suspended"], false);
    assert_eq!(ready["starts_B"], 0);
    assert_eq!(ready["next"], "B");
    for seq in [8, 9] {
        events.push(json!({"seq":seq,"at_ms":54000,"event":"try_first_frame","id":"B"}));
    }
    let started = run(json!({}), events);
    assert_eq!(started["starts_B"], 1);
    assert_eq!(started["section_effects"], json!({"tts":1}));
    assert_eq!(started["discarded_once"], json!([]));
}

#[test]
fn superseded_or_foreign_damage_cannot_suspend_the_current_guild() {
    let mut old = read(9, Some(Value::Null));
    old["seq"] = json!(2);
    let mut foreign = read(11, None);
    foreign["guild_id"] = json!(suite().control_guild_id);
    foreign["seq"] = json!(3);
    let result = run(
        json!({}),
        attempt(vec![read(10, Some(json!(0))), old, foreign]),
    );
    assert_eq!(result["suspended"], false);
    assert_eq!(result["revision"], 10);
    assert_eq!(result["starts_B"], 1);
}

#[test]
fn a_birthday_cannot_erase_an_explicit_zero_or_hide_a_pending_cut() {
    let mut incomplete = read(10, None);
    incomplete["dashboard_section_revisions"] = json!({"tts":9,"birthday":10});
    incomplete["seq"] = json!(2);
    let lost = run(
        json!({}),
        attempt(vec![read(9, Some(json!(0))), incomplete]),
    );
    assert_eq!(lost["suspended"], true);
    assert_eq!(lost["revision"], 9);
    assert_eq!(lost["starts_B"], 0);
    let birthday = json!({"event":"write","section":"birthday","revision":10,"at_ms":104,"seq":2});
    let mut events = attempt(vec![read(9, None), birthday]);
    assert_eq!(run(json!({}), events.clone())["suspended"], true);
    events.extend([repair(6, 8), repair(7, 8)]);
    let result = run(json!({}), events);
    assert_eq!(result["revision"], 10);
    assert_eq!(result["cut"], 8);
    assert_eq!(result["starts_B"], 0);
    assert_eq!(result["discarded_once"], json!(["B", "C"]));
}

#[test]
fn writes_cannot_replace_a_missing_marker_or_confirm_a_conflicting_zero() {
    let mut events = suite()
        .cases
        .into_iter()
        .find(|c| c.id == "skip-8")
        .unwrap()
        .events;
    events.sort_by_key(|e| (number(e, "at_ms"), number(e, "seq")));
    events.truncate(3);
    assert_eq!(
        events[2].as_object_mut().unwrap().remove(MARK),
        Some(json!(8))
    );
    for fix in [None, Some(0), Some(8)] {
        let mut trace = attempt(events.clone());
        if let Some(cut) = fix {
            trace.push(repair(4, cut));
        }
        let result = run(json!({}), trace);
        assert_eq!(result["starts_B"], 0);
        assert_eq!(result["suspended"], fix != Some(8));
        assert_eq!(
            result["discarded_once"],
            if fix == Some(8) {
                json!(["B", "C"])
            } else {
                json!([])
            }
        );
    }
}

#[test]
fn out_of_order_writes_must_close_the_gap_before_starting() {
    let off =
        json!({"event":"write","section":"tts","revision":9,"enabled":false,"at_ms":1,"seq":1});
    let backfill = json!({"event":"write","section":"birthday","revision":8,"at_ms":2,"seq":2});
    let gap = run(json!({}), attempt(vec![off.clone()]));
    assert_eq!(gap["starts_B"], 0);
    assert_eq!(gap["suspended"], true);
    let result = run(json!({}), attempt(vec![off, backfill]));
    assert_eq!(result["starts_B"], 0);
    assert_eq!(result["cut"], 9);
    assert_eq!(result["discarded_once"], json!(["B", "C"]));
}

#[test]
fn a_read_across_a_gap_must_account_for_a_known_disable() {
    let off =
        json!({"event":"write","section":"tts","revision":9,"enabled":false,"at_ms":1,"seq":1});
    let birthday = json!({"event":"observe","dashboard_revision":10,"tts_enabled":true,
        "dashboard_section_revisions":{"birthday":10},"at_ms":2,"seq":2});
    let masked = run(json!({}), attempt(vec![off.clone(), birthday]));
    assert_eq!(masked["suspended"], true);
    assert_eq!(masked["starts_B"], 0);
    let mut events = attempt(vec![off, read(9, None), repair(4, 0)]);
    let blocked = run(json!({}), events.clone());
    assert_eq!(blocked["suspended"], true);
    assert_eq!(blocked["starts_B"], 0);
    assert_eq!(blocked["section_effects"], json!({}));
    let mut fixed = read(10, Some(json!(9)));
    fixed["at_ms"] = json!(36001);
    events.push(fixed);
    let recovered = run(json!({}), events);
    assert_eq!(recovered["suspended"], false);
    assert_eq!(recovered["discarded_once"], json!(["B", "C"]));
}

#[test]
fn stale_generation_is_pruned_even_during_suspension() {
    let initial = json!({"queue_generation":1,
        "reserved":{"id":"B","token":2,"admission_revision":7,"queue_generation":0}});
    let result = run(initial, attempt(vec![read(9, None)]));
    assert_eq!(result["starts_B"], 0);
    assert_eq!(result["discarded_once"], json!(["B"]));
    assert_eq!(result["next"], "C");
}

#[test]
fn an_initial_unknown_cut_is_not_a_zero_and_blocks_delayed_play() {
    let initial = json!({"playing":null,"reserved":null,"pending":[],
        "dashboard_section_revisions":{"tts":7}});
    let play = json!({"seq":1,"at_ms":200,"event":"delayed_play","id":"A"});
    let result = run(initial, vec![play]);
    assert_eq!(result["suspended"], true);
    assert_eq!(result["starts_A"], 0);
    assert_eq!(result["cut"], Value::Null);
}

#[test]
fn official_expectations_hold_with_reversed_lists() {
    let mut suite = suite();
    assert_eq!(suite.cases.len(), 8);
    for _ in 0..2 {
        for case in &suite.cases {
            let got = replay(&suite, case);
            for (field, expected) in &case.expect {
                assert_eq!(got.get(field), Some(expected), "{} / {field}", case.id);
            }
        }
        suite.cases.reverse();
        for case in &mut suite.cases {
            case.events.reverse();
        }
    }
}
