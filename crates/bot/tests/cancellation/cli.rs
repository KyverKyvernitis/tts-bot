use super::{action, admit, observe, start, step};
use bot::Replay;
use serde_json::{json, Value};
use std::io::Write;
use std::process::{Command, Stdio};

#[test]
fn replay_example_separates_ack_from_proof_and_routes_a_text_clear() {
    let input = include_bytes!("clear.ndjson");
    let mut child = Command::new(env!("CARGO_BIN_EXE_bot"))
        .arg("--replay")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    child.stdin.take().unwrap().write_all(input).unwrap();
    let output = child.wait_with_output().unwrap();
    assert!(output.status.success());
    let rows: Vec<Value> = std::str::from_utf8(&output.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect();
    assert_eq!(rows.len(), 20);
    for (index, reply) in rows.iter().enumerate() {
        assert_eq!(reply["guild_id"], "1");
        assert_eq!(reply["ok"], index != 9, "linha {}: {reply}", index + 1);
    }

    let cut = &rows[7]["result"];
    assert_eq!(cut["discarded"], json!([2, 3]));
    assert_eq!(cut["target"]["play"]["session"]["worker_id"], "w1");
    assert_eq!(cut["acknowledged"], false);
    assert_eq!(rows[8]["result"]["acknowledged"], true);
    assert_eq!(rows[9]["error"], "invalid_transition");
    assert_eq!(rows[10]["result"]["changed"], false);
    for row in &rows[7..11] {
        assert_eq!(row["state"]["playing"], 1);
        assert_eq!(row["state"]["voice_ready"], false);
    }
    assert_eq!(rows[11]["result"]["confirmed"], true);
    assert_eq!(rows[16]["result"]["outcome"], "cancelled");
    assert_eq!(rows[16]["state"]["playing"], 4);
    let message = &rows[17]["result"];
    assert_eq!(message["route"], "clear");
    let next = &message["cancellation"];
    assert_eq!(next["command_id"], "discord:10:9007199254740993");
    assert_eq!(next["target"]["play"]["session"]["worker_id"], "w2");
    assert_eq!(next["generation"], 2);
    assert_eq!(rows[18]["result"]["outcome"], "completed");
    assert_eq!(rows[19]["state"]["playing"], Value::Null);
    assert_eq!(rows[19]["state"]["discarded"], json!([2, 3]));
    assert_eq!(rows[19]["state"]["voice_ready"], true);
}

fn message(event: u64, content: &str, allowed: bool) -> Value {
    json!({"op":"command","command":{
        "bot_id":"10","channel_id":"11","actor_id":"12","event_id":event,
        "utility":true,"can_clear":allowed,"now_ms":12,"deadline_ms":20,
        "input":{"kind":"message","content":content}
    }})
}

#[test]
fn prefix_permission_deadline_and_delivery_identity_precede_any_cut() {
    let lab = &mut Replay::default();
    let play = json!({"command_id":"c1","tts_request_id":"f1",
        "session":{"bot_id":"10","worker_id":"w1","generation":7}});
    let initial = start(lab, "1", &play);
    let mut send = |event| step(lab, "1", event);
    let mut expired = message(3, "_clear", true);
    expired["command"]["now_ms"] = json!(20);
    for (event, error) in [
        (message(1, "_clear", false), "denied"),
        (message(1, "_clear", true), "duplicate"),
        (message(2, "!clear", true), "unsupported"),
        (expired, "expired"),
        (message(3, "_clear", true), "duplicate"),
        (message(4, "_clear extra", true), "unsupported"),
    ] {
        let reply = send(event);
        assert_eq!(reply["error"], error);
        assert_eq!(reply["state"], initial["state"]);
    }
    let mut settings = observe("1", 8, true, 0);
    settings["records"][0]["bot_prefix"] = json!("!");
    assert_eq!(send(settings)["ok"], true);
    assert_eq!(send(message(5, "_clear", true))["error"], "unsupported");
    let clear = message(6, " !CLEAR ", true);
    let answer = send(clear.clone());
    let receipt = &answer["result"]["cancellation"];
    assert_eq!(receipt["target"]["play"], play);
    assert_eq!(receipt["discarded"], json!([2, 3]));
    assert_eq!(
        send(clear.clone())["result"]["cancellation"]["changed"],
        false
    );
    let mut conflict = clear.clone();
    conflict["command"]["actor_id"] = json!("14");
    assert_eq!(send(conflict)["error"], "conflict");
    let done = send(
        json!({"op":"confirm_cancel","command_id":receipt["command_id"],
        "target":receipt["target"],"outcome":"cancelled"}),
    );
    assert_eq!(done["result"]["changed"], true);

    // Leitura de outro prefixo e nova fala após perda da resposta original.
    assert_eq!(send(observe("1", 9, true, 0))["ok"], true);
    for input in [
        admit(&[4]),
        json!({"op":"reserve"}),
        action("prepared", 4),
        action("first_frame", 4),
    ] {
        assert_eq!(send(input)["ok"], true);
    }
    let retry = send(clear);
    assert_eq!(retry["result"]["revision"], 8);
    assert_eq!(retry["result"]["cancellation"]["changed"], false);
    assert_eq!(retry["result"]["cancellation"]["confirmed"], true);
    assert_eq!(retry["state"]["generation"], 1);
    assert_eq!(retry["state"]["playing"], 4);
}
