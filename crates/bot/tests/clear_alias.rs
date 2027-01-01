use bot::Replay;
use serde_json::{json, Value};

fn try_clear(prefix: &str, content: &str, can_clear: bool) -> Value {
    let mut core = Replay::default();
    let mut state = Value::Null;
    for (i, line) in include_str!("cancellation/clear.ndjson")
        .lines()
        .take(7)
        .enumerate()
    {
        let mut event: Value = serde_json::from_str(line).unwrap();
        if i == 0 {
            event["records"][0]["bot_prefix"] = json!(prefix);
        }
        state = core.step(event).unwrap()["state"].take();
    }
    assert_eq!(state["playing"], 1);
    assert_eq!(state["reserved"], 2);
    let reply = core
        .step(json!({
            "guild_id":"1","op":"command","command":{
                "bot_id":"10","channel_id":"11","actor_id":"12","event_id":"9007199254740993",
                "utility":false,"can_clear":can_clear,"now_ms":34000,"deadline_ms":35000,
                "input":{"kind":"message","content":content}
            }
        }))
        .unwrap();
    if reply["ok"] != true {
        assert_eq!(reply["state"], state);
    }
    reply
}

#[test]
fn clear_requires_both_python_prefix_and_full_alias_matches() {
    for content in ["οςclear", "οσclear", "ΟΣclear", "ΟΣCLEAR"] {
        assert_eq!(try_clear("ΟΣ", content, true)["ok"], false, "{content}");
    }
    for content in ["_CLEAR extra", "clear", "_clear!", "_CL EAR"] {
        assert_eq!(try_clear("_", content, true)["ok"], false, "{content}");
    }
    assert_eq!(try_clear("_", "_clear", false)["ok"], false);
    for (prefix, content) in [
        ("_", "\u{1c}_cLeAr\u{1f}"),
        ("Ω", "ωCLEAR"),
        ("!", " !clear "),
    ] {
        let reply = try_clear(prefix, content, true);
        assert_eq!(reply["result"]["route"], "clear", "{content}");
        assert_eq!(reply["state"]["discarded"], json!([2, 3]));
        assert_eq!(reply["state"]["generation"], 1);
    }
}
