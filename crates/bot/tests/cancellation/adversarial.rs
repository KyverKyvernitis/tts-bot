use super::{start, step};
use bot::Replay;
use serde_json::{json, Value};

fn play(token: u64, worker: &str) -> Value {
    json!({
        "tts_request_id":format!("f{token}"), "command_id":format!("p{token}"),
        "session":{"bot_id":"10", "worker_id":worker, "generation":7}
    })
}

fn clear(command: &str) -> Value {
    json!({"op":"clear", "command_id":command})
}

fn ack(command: &str, target: &Value) -> Value {
    json!({"op":"ack_cancel", "command_id":command, "target":target})
}

fn proof(command: &str, target: &Value, outcome: &str) -> Value {
    json!({"op":"confirm_cancel", "command_id":command, "target":target, "outcome":outcome})
}

fn admit(token: u64) -> Value {
    json!({"op":"admit","entries":[{"token":token,"group":"next","signature":"same"}]})
}

fn accept(lab: &mut Replay, guild: &str, event: Value) -> Value {
    let reply = step(lab, guild, event.clone());
    assert_eq!(reply["ok"], true, "{event} => {reply}");
    reply
}

fn refuse(lab: &mut Replay, guild: &str, event: Value, state: &Value) {
    let reply = step(lab, guild, event.clone());
    assert_eq!(reply["ok"], false, "{event} => {reply}");
    assert_eq!(&reply["state"], state, "{event}");
}

fn redeliver(lab: &mut Replay, event: Value, receipt: &Value, state: &Value) {
    let reply = accept(lab, "1", event);
    let mut expected = receipt.clone();
    expected["changed"] = json!(false);
    assert_eq!(reply["result"], expected);
    assert_eq!(&reply["state"], state);
}

fn begin(lab: &mut Replay, guild: &str, token: u64) -> Value {
    accept(lab, guild, admit(token));
    let reservation = accept(lab, guild, json!({"op":"reserve"}));
    assert_eq!(reservation["result"]["token"], token);
    accept(lab, guild, json!({"op":"prepared","token":token}));
    let frame = json!({"op":"first_frame","token":token,"play":play(token,"w1")});
    let state = accept(lab, guild, frame.clone())["state"].clone();
    assert_eq!(state["playing"], token);
    refuse(lab, guild, frame, &state);
    state
}

#[test]
fn a_lost_reply_cannot_repeat_a_cut_or_complete_the_next_cancellation() {
    let lab = &mut Replay::default();
    start(lab, "1", &play(1, "w1"));
    let before = accept(lab, "1", json!({"op":"prepared","token":2}));
    for token in [1, 2] {
        let replay = json!({"op":"first_frame","token":token,"play":play(token,"other")});
        refuse(lab, "1", replay, &before["state"]);
    }
    let cut = accept(lab, "1", clear("c2"));
    let target = &cut["result"]["target"];
    assert_eq!(
        target,
        &json!({"guild_id":"1","token":1,"play":play(1,"w1")})
    );
    assert_eq!(cut["result"]["discarded"], json!([2, 3]));
    assert_eq!(cut["result"]["changed"], true);
    assert_eq!(cut["result"]["confirmed"], false);
    assert_eq!(cut["state"]["generation"], 1);
    redeliver(lab, clear("c2"), &cut["result"], &cut["state"]);
    let acknowledged = accept(lab, "1", ack("c2", target));
    let alias = json!({"op":"_clear","command_id":"c2"});
    redeliver(lab, alias, &acknowledged["result"], &cut["state"]);
    redeliver(
        lab,
        ack("c2", target),
        &acknowledged["result"],
        &cut["state"],
    );

    let terminal = proof("c2", target, "cancelled");
    let done = accept(lab, "1", terminal.clone());
    let receipt = &done["result"];
    assert_eq!(receipt["confirmed"], true);
    assert_eq!(receipt["outcome"], "cancelled");
    redeliver(lab, terminal.clone(), receipt, &done["state"]);
    let playing = begin(lab, "1", 4);
    redeliver(lab, clear("c2"), receipt, &playing);
    refuse(lab, "1", proof("c2", target, "completed"), &playing);
    accept(lab, "1", admit(5));
    let next = accept(lab, "1", clear("c3"));
    let current = &next["result"]["target"];
    assert_eq!(
        current,
        &json!({"guild_id":"1","token":4,"play":play(4,"w1")})
    );
    assert_eq!(next["result"]["discarded"], json!([5]));
    let waiting = &next["state"];
    assert_eq!(waiting["generation"], 2);
    assert_eq!(waiting["playing"], 4);
    assert_eq!(waiting["discarded"], json!([2, 3, 5]));
    for retry in [clear("c2"), ack("c2", target), terminal] {
        redeliver(lab, retry, receipt, waiting);
    }
    refuse(lab, "1", proof("c3", target, "cancelled"), waiting);
    refuse(lab, "1", proof("c2", current, "cancelled"), waiting);
    accept(lab, "1", proof("c3", current, "partial"));
    begin(lab, "1", 6);
    let finished = accept(lab, "1", json!({"op":"finish","token":6}));
    assert!(finished["state"]["playing"].is_null());
    assert_eq!(finished["state"]["discarded"], json!([2, 3, 5]));
}

#[test]
fn only_the_original_executor_can_prove_the_target_ended() {
    let lab = &mut Replay::default();
    start(lab, "1", &play(1, "w1"));
    let cut = accept(lab, "1", clear("c2"));
    let target = &cut["result"]["target"];
    let waiting = &cut["state"];
    assert_eq!(waiting["voice_ready"], false);
    assert_eq!(waiting["playing"], 1);
    for (pointer, other) in [
        ("/guild_id", json!("2")),
        ("/token", json!(2)),
        ("/play/command_id", json!("p2")),
        ("/play/tts_request_id", json!("f2")),
        ("/play/session/bot_id", json!("11")),
        ("/play/session/worker_id", json!("w2")),
        ("/play/session/generation", json!(1)),
    ] {
        let mut forged = target.clone();
        *forged.pointer_mut(pointer).unwrap() = other;
        refuse(lab, "1", ack("c2", &forged), waiting);
        refuse(lab, "1", proof("c2", &forged, "cancelled"), waiting);
    }
    assert_eq!(cut["result"]["acknowledged"], false);
    redeliver(lab, clear("c2"), &cut["result"], waiting);
    let acked = accept(lab, "1", ack("c2", target));
    assert_eq!(acked["result"]["acknowledged"], true);
    assert_eq!(acked["result"]["confirmed"], false);
    assert_eq!(&acked["state"], waiting);
    for invalid in [
        clear("blocked"),
        json!({"op":"ack_cancel","command_id":"c2"}),
        json!({"op":"confirm_cancel","command_id":"c2","outcome":"cancelled"}),
        json!({"op":"confirm_cancel","command_id":"c2","target":target}),
        proof("c2", target, "accepted"),
        proof("unknown", target, "completed"),
        json!({"op":"finish","token":1}),
        json!({"op":"first_frame","token":2}),
        admit(4),
    ] {
        refuse(lab, "1", invalid, waiting);
    }
    let done = accept(lab, "1", proof("c2", target, "completed"));
    assert_eq!(done["result"]["confirmed"], true);
    assert_eq!(done["state"]["voice_ready"], true);
    let resumed = begin(lab, "1", 4);
    refuse(lab, "1", clear("blocked"), &resumed);
    accept(lab, "1", json!({"op":"finish","token":4}));
}

#[test]
fn identical_command_and_token_in_another_guild_do_not_share_receipts() {
    let lab = &mut Replay::default();
    start(lab, "1", &play(1, "w1"));
    start(lab, "2", &play(1, "w1"));
    let first = accept(lab, "1", clear("c2"));
    let second = accept(lab, "2", clear("c2"));
    let t1 = &first["result"]["target"];
    let t2 = &second["result"]["target"];
    let mut expected = t1.clone();
    assert_eq!(expected["guild_id"], "1");
    expected["guild_id"] = json!("2");
    assert_eq!(t2, &expected);
    refuse(lab, "2", proof("c2", t1, "cancelled"), &second["state"]);
    refuse(lab, "1", ack("c2", t2), &first["state"]);
    let done = accept(lab, "1", proof("c2", t1, "partial"));
    assert_eq!(done["result"]["acknowledged"], true);
    assert_eq!(done["result"]["confirmed"], true);
    let playing = begin(lab, "1", 4);
    refuse(lab, "2", admit(4), &second["state"]);
    accept(lab, "2", proof("c2", t2, "completed"));
    redeliver(lab, proof("c2", t1, "partial"), &done["result"], &playing);
    accept(lab, "1", json!({"op":"finish","token":4}));
}

#[test]
fn an_idle_cleanup_receipt_cannot_consume_a_later_reservation() {
    let lab = &mut Replay::default();
    let idle = accept(lab, "1", clear("empty"));
    assert_eq!(idle["state"].get("generation"), Some(&Value::Null));
    assert_eq!(idle["result"]["generation"], 0);
    assert_eq!(idle["result"]["confirmed"], true);
    assert_eq!(idle["result"].get("target"), Some(&Value::Null));
    let started = start(lab, "1", &play(1, "w1"));
    redeliver(lab, clear("empty"), &idle["result"], &started["state"]);
    accept(lab, "1", json!({"op":"finish","token":1}));
    let cleared = accept(lab, "1", clear("reserved"));
    assert_eq!(cleared["result"]["confirmed"], true);
    assert_eq!(cleared["result"].get("target"), Some(&Value::Null));
    assert_eq!(cleared["result"]["discarded"], json!([2, 3]));
    let playing = begin(lab, "1", 4);
    redeliver(lab, clear("reserved"), &cleared["result"], &playing);
    redeliver(lab, clear("empty"), &idle["result"], &playing);
    accept(lab, "1", json!({"op":"finish","token":4}));
}
