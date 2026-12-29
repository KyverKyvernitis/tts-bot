use serde_json::{json, Value};
use std::io::Write;
use std::process::{Command, Stdio};

enum Expect {
    Pass,
    Fail,
    State(Value),
}
use Expect::{Fail, Pass, State};

fn replay(steps: &[(Value, Expect)]) {
    let mut child = Command::new(env!("CARGO_BIN_EXE_bot"))
        .arg("--replay")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let output = std::thread::scope(|scope| {
        scope.spawn(move || {
            for (request, _) in steps {
                writeln!(stdin, "{request}").unwrap();
            }
        });
        child.wait_with_output().unwrap()
    });
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    assert_eq!(stdout.lines().count(), steps.len(), "{stdout}");
    for ((request, expected), line) in steps.iter().zip(stdout.lines()) {
        let reply: Value = serde_json::from_str(line).expect("resposta NDJSON");
        assert_eq!(reply["guild_id"], request["guild_id"], "{request} => {line}");
        assert_eq!(reply["ok"], !matches!(expected, Fail), "{request} => {line}");
        if matches!(expected, Fail) {
            assert!(
                reply["error"].is_string() && reply.get("result").is_none(),
                "{line}"
            );
        } else {
            assert!(reply["result"].is_object(), "{line}");
        }
        if let State(fields) = expected {
            for (key, value) in fields.as_object().unwrap() {
                assert_eq!(reply["state"].get(key), Some(value), "{request} => {line}");
            }
        }
    }
}

fn tts(guild: &str, rev: u64, cut: u64) -> Value {
    json!({
        "guild_id": guild, "type": "guild", "dashboard_revision": rev,
        "dashboard_changed_sections": ["tts"], "dashboard_section_revisions": {"tts": rev},
        "tts_enabled": true, "tts_last_disabled_revision": cut
    })
}

fn observe(doc: Value) -> Value {
    json!({"guild_id": doc["guild_id"], "op": "observe", "records": [doc]})
}

fn admit(guild: &str, tokens: &[u64]) -> Value {
    let entries: Vec<_> = tokens
        .iter()
        .map(|t| json!({"token": t, "group": t.to_string(), "signature": t.to_string()}))
        .collect();
    json!({"guild_id": guild, "op": "admit", "entries": entries})
}

fn reserve(guild: &str) -> Value {
    json!({"guild_id": guild, "op": "reserve"})
}

fn action(guild: &str, op: &str, token: u64) -> Value {
    json!({"guild_id": guild, "op": op, "token": token})
}

fn status() -> Value {
    json!({"guild_id": "1", "op": "status"})
}

#[test]
fn requires_explicit_replay_mode() {
    let output = Command::new(env!("CARGO_BIN_EXE_bot")).output().unwrap();
    assert!(!output.status.success());
    assert!(output.stdout.is_empty());
}

fn playing_with_next_prepared() -> Vec<(Value, Expect)> {
    vec![
        (observe(tts("1", 7, 0)), Pass),
        (admit("1", &[1, 2, 3]), Pass),
        (reserve("1"), Pass),
        (action("1", "prepared", 1), Pass),
        (action("1", "first_frame", 1), State(json!({"playing": 1}))),
        (reserve("1"), Pass),
        (action("1", "prepared", 2), State(json!({"reserved": 2}))),
    ]
}

#[test]
fn skipped_disable_cuts_only_unstarted_audio_once_in_its_own_guild() {
    let cut = observe(tts("1", 9, 8));
    let after = json!({
        "revision": 9, "voice_ready": true, "playing": 1,
        "reserved": null, "next": null, "discarded": [2, 3]
    });
    let mut steps = playing_with_next_prepared();
    steps.extend([
        (observe(tts("2", 7, 0)), Pass),
        (admit("2", &[2]), Pass),
        (reserve("2"), Pass),
        (action("2", "prepared", 2), Pass),
        (cut.clone(), State(after.clone())),
        (cut, State(after)),
        (action("1", "finish", 1), Pass),
        (action("1", "first_frame", 2), Fail),
        (reserve("1"), Fail),
        (
            status(),
            State(json!({"playing": null, "discarded": [2, 3]})),
        ),
        (
            action("2", "first_frame", 2),
            State(json!({"playing": 2, "discarded": []})),
        ),
        (action("2", "finish", 2), Pass),
    ]);
    replay(&steps);
}

#[test]
fn busy_player_preserves_the_reservation_for_a_retry() {
    let mut steps = playing_with_next_prepared();
    steps.extend([
        (action("1", "first_frame", 2), Fail),
        (status(), State(json!({"playing": 1, "reserved": 2}))),
        (action("1", "finish", 1), Pass),
        (action("1", "first_frame", 2), State(json!({"playing": 2}))),
        (reserve("1"), Pass),
        (action("1", "abort", 3), Pass),
        (action("1", "prepared", 3), Fail),
        (
            status(),
            State(json!({"playing": 2, "reserved": null, "discarded": [3]})),
        ),
        (action("1", "finish", 2), Pass),
    ]);
    replay(&steps);
}

#[test]
fn only_a_complete_tts_revision_unblocks_a_prepared_frame() {
    let mut partial = tts("1", 9, 0);
    partial
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    let mut late = tts("1", 10, 0);
    late["dashboard_changed_sections"] = json!(["birthday"]);
    late["dashboard_section_revisions"] = json!({"birthday": 10, "tts": 7});
    let mut repaired = late.clone();
    repaired["dashboard_section_revisions"]["tts"] = json!(9);
    let blocked = json!({"voice_ready": false, "playing": null, "reserved": 2, "discarded": []});
    replay(&[
        (observe(tts("1", 7, 0)), Pass),
        (admit("1", &[2]), Pass),
        (reserve("1"), Pass),
        (action("1", "prepared", 2), Pass),
        (observe(partial), Fail),
        (action("1", "first_frame", 2), Fail),
        (status(), State(blocked.clone())),
        (observe(tts("1", 7, 0)), Fail),
        (observe(late), Fail),
        (action("1", "first_frame", 2), Fail),
        (status(), State(blocked)),
        (
            observe(repaired),
            State(json!({"revision": 10, "voice_ready": true, "playing": null})),
        ),
        (
            action("1", "first_frame", 2),
            State(json!({"playing": 2, "discarded": []})),
        ),
        (action("1", "first_frame", 2), Fail),
        (action("1", "finish", 2), Pass),
    ]);
}

#[test]
fn mixed_batch_with_unreadable_disable_stays_blocked_after_cache_replay() {
    let user = json!({"type": "user", "user_id": 42, "guild_id": "1"});
    for revision in [Value::Null, json!("13"), json!([13])] {
        let mut off = tts("1", 13, 13);
        off["dashboard_revision"] = revision;
        off["tts_enabled"] = json!(false);
        for records in [json!([user, off]), json!([off, user])] {
            replay(&[
                (observe(tts("1", 12, 9)), Pass),
                (admit("1", &[2]), Pass),
                (reserve("1"), Pass),
                (action("1", "prepared", 2), Pass),
                (
                    json!({"guild_id": "1", "op": "observe", "records": records}),
                    Fail,
                ),
                (action("1", "first_frame", 2), Fail),
                (observe(tts("1", 12, 9)), Fail),
                (action("1", "first_frame", 2), Fail),
                (
                    status(),
                    State(json!({
                        "revision": 12, "voice_ready": false, "reserved": 2,
                        "playing": null, "discarded": []
                    })),
                ),
            ]);
        }
    }
}

#[test]
fn disabled_voice_never_admits_and_does_not_stop_the_current_audio() {
    let mut off = tts("1", 8, 8);
    off["tts_enabled"] = json!(false);
    let mut steps = playing_with_next_prepared();
    steps.extend([
        (
            observe(off),
            State(json!({
                "voice_ready": false, "playing": 1, "reserved": null,
                "next": null, "discarded": [2, 3]
            })),
        ),
        (admit("1", &[4]), Fail),
        (action("1", "first_frame", 2), Fail),
        (action("1", "finish", 1), Pass),
        (reserve("1"), Fail),
        (observe(tts("1", 9, 8)), State(json!({"voice_ready": true}))),
        (reserve("1"), Fail),
        (admit("1", &[4]), State(json!({"next": 4}))),
    ]);
    replay(&steps);
}
