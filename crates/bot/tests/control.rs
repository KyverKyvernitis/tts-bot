use bot::Replay;
use serde_json::{json, Value};

fn event(id: u64, text: &str) -> Value {
    json!({
        "op": "command", "guild_id": "1",
        "command": {
            "bot_id": "10", "channel_id": "11", "actor_id": "12", "event_id": id,
            "utility": true, "now_ms": 3, "deadline_ms": 10,
            "input": {"kind": "message", "content": text}
        }
    })
}

fn settings(op: &str, prefix: &str, rev: u64, cut: u64) -> Value {
    json!({
        "guild_id": 1, "op": op,
        "records": [{
            "guild_id": "1", "type": "guild", "bot_prefix": prefix,
            "dashboard_revision": rev, "dashboard_changed_sections": ["tts"],
            "dashboard_section_revisions": {"tts": rev},
            "tts_enabled": true, "tts_last_disabled_revision": cut
        }]
    })
}

#[test]
fn prefix_is_read_from_the_same_guild_even_without_a_dashboard_update() {
    let mut lab = Replay::default();
    let mut step = |input| lab.step(input).unwrap();
    assert_eq!(step(event(1, "!ping"))["error"], "unavailable");
    assert_eq!(step(settings("observe", "!", 7, 0))["ok"], true);
    assert_eq!(step(event(1, "!ping"))["error"], "duplicate");
    assert_eq!(step(event(2, "!ping"))["result"]["route"], "ping");
    assert_eq!(step(settings("refresh", "?", 7, 0))["ok"], true);
    assert_eq!(step(event(3, "!ping"))["error"], "unsupported");
    let reply = step(event(4, "?help private"));
    assert_eq!(reply["result"]["route"], "help");
    assert_eq!(reply["state"]["revision"], 7);
    assert!(!reply.to_string().contains("private"));
}

#[test]
fn replaying_a_receipt_cannot_cut_new_speech() {
    let mut lab = Replay::default();
    let mut step = |input| lab.step(input).unwrap();
    let admit = |token| {
        json!({"guild_id": 1, "op": "admit", "entries": [
            {"token": token, "group": "a", "signature": "content"}
        ]})
    };
    let receipt = |guild, op: &str, rev| json!({"guild_id": guild, "op": op, "revision": rev});
    assert_eq!(step(settings("observe", "_", 7, 0))["ok"], true);
    assert_eq!(step(admit(1))["ok"], true);
    let mut next = settings("observe", "_", 9, 8);
    let doc = &mut next["records"][0];
    doc["dashboard_revision"] = json!(10);
    doc["dashboard_changed_sections"] = json!(["birthday"]);
    doc["dashboard_section_revisions"]["birthday"] = json!(10);
    assert_eq!(step(next)["state"]["discarded"], json!([1]));
    assert_eq!(step(admit(2))["ok"], true);
    assert_eq!(step(receipt(1, "deliver", 10))["error"], "unknown_receipt");
    assert_eq!(step(receipt(2, "confirm", 9))["error"], "unknown_receipt");
    for op in ["deliver", "confirm", "deliver", "confirm"] {
        let reply = step(receipt(1, op, 9));
        assert_eq!(reply["ok"], true);
        assert_eq!(reply["state"]["next"], 2);
        assert_eq!(reply["state"]["discarded"], json!([1]));
        if op == "deliver" {
            assert_eq!(reply["result"]["discarded_count"], 1);
        }
    }
}

#[test]
fn rejects_ambiguous_tokens_and_unknown_operations_without_advancing() {
    let mut lab = Replay::default();
    assert!(lab.step(json!({"guild_id": 1, "op": "deploy"})).is_err());
    assert!(lab.step(json!({"guild_id": "01", "op": "status"})).is_err());
    assert!(lab.step(json!({"guild_id": 1, "op": "observe"})).is_err());
    let _ = lab.step(settings("observe", "!", 7, 0)).unwrap();
    let one = json!({"token": 1, "group": "a", "signature": "x"});
    let bad = json!({"guild_id": "1", "op": "admit", "entries": [one, one]});
    assert_eq!(lab.step(bad).unwrap()["error"], "invalid_entries");
    let reserve = json!({"guild_id": 1, "op": "reserve"});
    assert_eq!(lab.step(reserve).unwrap()["error"], "no_reservation");
}
