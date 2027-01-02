//! Exact control fixture published for #57 on the 9ad1bd7b base.
#![forbid(unsafe_code)]

#[path = "process_recovery/child.rs"]
pub mod child;
pub mod support;

use osaka_music::{
    protocol::Action,
    worker::control::{Operation, Request, MAX_CONTROL_BYTES},
};
use serde_json::Value;
use std::fs;
use std::process::Command;

const REQUEST: &[u8] = br#"{"action":"tts","audio_format":"pcm","bot_id":41,"command_id":"c:29:2a:7:2:w1:play","deadline_ms":90000,"engine":"test","generation":7,"group":"f","guild_id":42,"local_command_id":"play","local_tts_request_id":"speech","part":1,"sent_ms":0,"task":"music_agent_command","text":"synthetic","timeout_seconds":90.0,"tts_request_id":"r:29:2a:7:2:w1:speech","voice":"pt","worker_id":"w1"}"#;
const RESPONSE: &[u8] = br#"{"action":"tts","bot_id":41,"command_id":"c:29:2a:7:2:w1:play","controls":0,"frames":0,"fresh":true,"generation":7,"guild_id":42,"history_size":0,"local_command_id":"play","local_tts_request_id":"speech","ok":true,"paused":false,"position_ms":0,"queue_item_id":null,"queue_size":0,"request_hash":"ac86de441adcbfd91430c52dced1639e5312344e9ef1ff896e1ad89e440a31b7","status":"pending","token":0,"tts_request_id":"r:29:2a:7:2:w1:speech","voice_channel_id":null,"worker_id":"w1"}"#;

fn run(input: &[u8], count: usize, start: &str) -> Vec<Vec<u8>> {
    let dir = std::env::temp_dir().join(format!(
        "mixer-pipe-{}-{}",
        std::process::id(),
        std::thread::current().name().unwrap()
    ));
    fs::create_dir(&dir).unwrap();
    let mut child = child::Session::spawn(
        Command::new(env!("MIXER_WORKER"))
            .arg("--state")
            .arg(&dir)
            .args(["--generation", "7", "--manual", "--start-ms", start]),
    );
    child.write(input);
    child.close_input();
    let replies = (0..count).map(|_| child.read()).collect();
    child.shutdown();
    fs::remove_dir_all(dir).unwrap();
    replies
}

#[test]
fn base_intent_and_reply_match_the_published_bytes() {
    let cmd = support::command();
    let req = Request {
        scope: cmd.scope,
        origin: cmd.origin.clone(),
        command_id: cmd.command_id.clone(),
        deadline_ms: cmd.deadline_ms,
        action: Operation::Tts(cmd),
    };
    assert_eq!(req.encode_at(0).unwrap(), REQUEST);
    let reply = req
        .send_at(
            &mut |json: &[u8]| {
                let replies = run(&[json, b"\n"].concat(), 1, "20");
                assert_eq!(replies, [RESPONSE]);
                Ok(replies.into_iter().next().unwrap())
            },
            0,
        )
        .unwrap();
    assert_eq!(reply["frames"], 0);
    assert_eq!(reply["fresh"], true);
}

#[test]
fn oversized_line_cannot_hide_a_command_or_swallow_the_next_one() {
    let mut bytes = vec![b' '; MAX_CONTROL_BYTES + 1];
    bytes.extend_from_slice(REQUEST);
    bytes.push(b'\n');
    let start = bytes.len();
    bytes.extend_from_slice(REQUEST);
    bytes.resize(start + MAX_CONTROL_BYTES, b' ');
    bytes.push(b'\n');
    bytes.extend_from_slice(REQUEST);
    let replies = run(&bytes, 3, "20");
    assert_eq!(replies[0], br#"{"ok":false,"status":"too_large"}"#);
    let exact: Value = serde_json::from_slice(&replies[1]).unwrap();
    assert_eq!(exact["fresh"], true);
    assert_eq!(exact["status"], "pending");
    assert_eq!(replies[2], br#"{"ok":false,"status":"invalid"}"#);
}

#[test]
fn voice_adapter_vectors_bind_repeated_queries_to_their_actual_tick() {
    // #58 issuecomment-8291510407. The origin here has its own consumer.
    // A proven terminal can arrive earlier than a simulated confirmation.
    let hashes = [
        "ac86de441adcbfd91430c52dced1639e5312344e9ef1ff896e1ad89e440a31b7",
        "98ca8c8403a0b2097ed597e9bab68ad9a27a03b7f1bedbeaaa28c9273bf654cf",
        "0dbaf97e9f44e2146f644881c1ac4ed5b4068132fb0e622d961e263203a13d6b",
        "2adc2d5d5bf47493b394d94e356c08e13602250491fbb5f47b58a06b642a33fb",
        "c7173b03fc1fcc5bead1db60362f54ccd73adec004c4b5c62cf4ef7c385d39f6",
    ];
    let play = support::command();
    let mut query = play.clone();
    query.command_id = "query".into();
    query.action = Action::Query {
        target_command_id: play.command_id.clone(),
    };
    let mut cut = play.clone();
    cut.command_id = "cut".into();
    cut.action = Action::Cancel;
    let mut input = Vec::new();
    let mut requests = Vec::new();
    for (time, cmd) in [
        (0, &play),
        (20, &query),
        (40, &cut),
        (60, &query),
        (80, &query),
    ] {
        let action = match cmd.action {
            Action::Play { .. } => Operation::Tts(cmd.clone()),
            Action::Cancel => Operation::Cancel(cmd.clone()),
            Action::Query { .. } => Operation::Query(cmd.clone()),
        };
        let r = Request {
            scope: cmd.scope,
            origin: cmd.origin.clone(),
            deadline_ms: cmd.deadline_ms,
            command_id: cmd.command_id.clone(),
            action,
        };
        input.extend(r.encode_at(time).unwrap());
        input.push(b'\n');
        requests.push((time, r));
    }
    for (start, frames) in [("80", 0), ("20", 2)] {
        let replies = run(&input, 5, start);
        assert_eq!(replies[0], RESPONSE);
        for (i, (now, req)) in requests.iter().enumerate() {
            let r = req
                .send_at(&mut |_: &[u8]| Ok(replies[i].clone()), *now)
                .unwrap();
            assert_eq!(r["request_hash"], hashes[i]);
            assert_eq!(r["ok"], true);
            if i == 1 {
                assert_eq!(r["frames"], frames / 2);
            }
            if i >= 3 {
                assert_eq!(r["frames"], frames);
                assert_eq!(r["receipt"]["outcome"], "cancelled");
                assert_eq!(r["receipt"]["first_frame_observed"], frames != 0);
            }
        }
    }
}
