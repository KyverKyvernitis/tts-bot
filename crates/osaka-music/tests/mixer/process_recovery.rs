//! Exercise framing, progress and restart boundaries through the actual child.
#![forbid(unsafe_code)]
#[path = "process_recovery/child.rs"]
pub mod child;
#[allow(dead_code)]
mod support;

use child::Session;
use osaka_music::{
    history::Track,
    mixer::FRAME_BYTES,
    protocol::{Action, Command, Outcome, Receipt},
    worker::control::{Error, Operation, Request, MAX_CONTROL_BYTES},
};
use serde_json::Value;
use std::{
    fs,
    path::PathBuf,
    process,
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::TryRecvError,
    },
    time::{Duration, Instant},
};

struct Lab(PathBuf);

impl Lab {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "mixer-recovery-{}-{}",
            process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn worker(&self, generation: u64) -> process::Command {
        let mut cmd = process::Command::new(env!("MIXER_WORKER"));
        cmd.arg("--state")
            .arg(self.0.join("state"))
            .arg("--generation")
            .arg(generation.to_string());
        cmd
    }

    fn start(&self, generation: u64, flags: &[&str]) -> Session {
        Session::spawn(
            self.worker(generation)
                .args(flags)
                .arg("--capture")
                .arg(self.0.join(generation.to_string())),
        )
    }

    fn counts(&self, generation: u64, guild: u64) -> (usize, usize) {
        let path = self.0.join(format!("{generation}/41-{guild}"));
        let log = fs::read_to_string(path.with_extension("jsonl")).unwrap();
        let frames = log.lines().count();
        let speech = log
            .lines()
            .filter(|line| {
                let row: Value = serde_json::from_str(line).unwrap();
                row["speech"].as_bool().unwrap()
            })
            .count();
        assert_eq!(
            fs::metadata(path.with_extension("pcm")).unwrap().len(),
            (frames * FRAME_BYTES) as u64
        );
        (frames, speech)
    }

    // Observe the output file directly. Sending status to elicit audio would
    // hide a stalled mixer. No assumptions about exact wall-clock scheduling.
    fn wait_for_progress(&self, speech: bool) {
        let path = self.0.join("7/41-42.jsonl");
        // A final line may still be in the middle of a write.
        let frames = || {
            fs::read_to_string(&path)
                .unwrap()
                .split_terminator('\n')
                .filter_map(|line| serde_json::from_str::<Value>(line).ok())
                .filter(|row| !speech || row["speech"] == true)
                .count()
        };
        let target = frames() + 4;
        let deadline = Instant::now() + Duration::from_secs(5);
        while frames() < target {
            assert!(
                Instant::now() < deadline,
                "stalled audio while pipe was idle or blocked"
            );
            std::thread::park_timeout(Duration::from_millis(2));
        }
    }
}

impl Drop for Lab {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn request(cmd: &Command, id: &str, action: Operation) -> Request {
    Request {
        scope: cmd.scope,
        origin: cmd.origin.clone(),
        command_id: id.into(),
        deadline_ms: cmd.deadline_ms,
        action,
    }
}

fn track(c: &Command) -> Request {
    request(
        c,
        "song",
        Operation::Enqueue {
            track: Track::new("song", "synthetic", 1),
            voice_channel_id: 12,
        },
    )
}

fn speak(c: &Command) -> Request {
    request(c, &c.command_id, Operation::Tts(c.clone()))
}

fn query(c: &Command) -> Request {
    let q = Command {
        command_id: "lookup".into(),
        action: Action::Query {
            target_command_id: c.command_id.clone(),
        },
        ..c.clone()
    };
    request(&q, &q.command_id, Operation::Query(q.clone()))
}

fn send(child: &Session, request: &Request, now: u64) -> Value {
    let value = child.exchange(request, now);
    assert_eq!(value["ok"], true, "{value}");
    value
}

fn lose_reply(child: &Session, request: &Request, now: u64) {
    let mut delivered = 0;
    let lost = request.send_at(
        &mut |packet: &[u8]| {
            let reply: Value = serde_json::from_slice(&child.round_trip(packet)).unwrap();
            assert_eq!(reply["ok"], true, "{reply}");
            delivered += 1;
            Err(Error::LostReply)
        },
        now,
    );
    assert_eq!(lost, Err(Error::LostReply));
    assert_eq!(delivered, 1);
}

fn terminal(reply: &Value, play: &Command, frames: u64, outcome: Outcome) {
    let proof: Receipt = serde_json::from_value(reply["receipt"].clone()).unwrap();
    assert!(proof.matches(play));
    assert_eq!(proof.outcome, outcome);
    assert_eq!(proof.first_frame_observed, Some(frames > 0));
    assert_eq!(reply["frames"], frames);
}

fn framing_error(bytes: &[u8], status: &str) {
    let value: Value = serde_json::from_slice(bytes).unwrap();
    assert_eq!(value["ok"], false, "{value}");
    assert_eq!(value["status"], status, "{value}");
}

#[test]
fn oversized_lines_are_drained_and_an_unterminated_command_is_not_executed() {
    let lab = Lab::new();
    let mut child = lab.start(7, &["--manual"]);
    let cmd = support::command();
    let mut exact = track(&cmd).encode_at(0).unwrap();
    exact.resize(MAX_CONTROL_BYTES, b' ');
    let accepted: Value = serde_json::from_slice(&child.round_trip(&exact)).unwrap();
    assert_eq!(accepted["ok"], true, "{accepted}");

    let stop = request(&cmd, "stop", Operation::Stop).encode_at(0).unwrap();
    framing_error(&child.round_trip(&stop[..stop.len() - 1]), "invalid");
    let mut oversized = stop.clone();
    oversized.resize(MAX_CONTROL_BYTES + 1, b' ');
    framing_error(&child.round_trip(&oversized), "too_large");
    // If the reader resets at a chunk boundary instead of LF, a complete
    // command at the tail of the oversized line could have a real effect.
    let mut huge = vec![b' '; MAX_CONTROL_BYTES * 16];
    huge.extend(&stop);
    framing_error(&child.round_trip(&huge), "too_large");
    let live = send(&child, &request(&cmd, "check", Operation::Status), 20);
    assert_eq!(live["queue_item_id"], "song");
    assert_eq!(live["position_ms"], 20);
    assert_eq!(live["controls"], 1);

    child.write(&speak(&cmd).encode_at(20).unwrap());
    child.close_input();
    framing_error(&child.read(), "invalid");
    child.shutdown();
    // EOF must not even persist a speech claim.
    let mut successor = lab.start(8, &["--manual"]);
    let mut valid = cmd;
    valid.origin.generation = 8;
    assert_eq!(send(&successor, &speak(&valid), 0)["fresh"], true);
    successor.shutdown();
}

#[test]
fn silence_and_a_delayed_lf_do_not_hold_up_audio_or_renew_deadlines() {
    let lab = Lab::new();
    let before_spawn = Instant::now();
    let mut child = lab.start(7, &[]);
    let cmd = support::command();
    send(&child, &track(&cmd), 0);
    let start_uncertainty = before_spawn.elapsed();
    lose_reply(&child, &speak(&cmd), 0);
    lab.wait_for_progress(true);
    let before = send(&child, &query(&cmd), 0)["frames"].as_u64().unwrap();
    assert!(before > 0);

    // Even a complete JSON object must wait for LF. Keep the line open
    // past the absolute deadline while the mixer produces further output.
    let mut stop = request(&cmd, "late", Operation::Stop);
    stop.deadline_ms = before_spawn.elapsed().as_millis() as u64 + 250;
    let packet = stop.encode_at(0).unwrap();
    child.write(&packet[..packet.len() / 2]);
    lab.wait_for_progress(true);
    child.write(&packet[packet.len() / 2..]);
    child.silence(start_uncertainty + Duration::from_millis(260));
    lab.wait_for_progress(true);
    child.write(b"\n");
    framing_error(&child.read(), "expired");
    let after = send(&child, &query(&cmd), 0)["frames"].as_u64().unwrap();
    assert!(after > before);
    let status = send(&child, &request(&cmd, "status", Operation::Status), 0);
    assert_eq!(status["queue_item_id"], "song");
    assert!(status["position_ms"].as_u64().unwrap() >= after * 20);
    child.shutdown();
    let (_, speech) = lab.counts(7, 42);
    assert!(speech as u64 >= after);
}

// Use a real, valid reply to a different request. A generic success for the
// right guild must never be accepted as evidence about an individual play.
fn status_is_not_a_receipt(child: &Session, cmd: &Command, now: u64) {
    let status = request(cmd, "status", Operation::Status);
    let bytes = child.round_trip(&status.encode_at(now).unwrap());
    let data: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(data["ok"], true);
    assert!(data["receipt"].is_null());
    assert_eq!(
        query(cmd).send_at(&mut |_: &[u8]| Ok(bytes.clone()), now),
        Err(Error::Uncorrelated)
    );
}

fn reject_replay(child: &Session, cmd: &Command) {
    for id in [cmd.command_id.as_str(), "another-command"] {
        let attempt = Command {
            command_id: id.into(),
            ..cmd.clone()
        };
        let reply = child.exchange(&speak(&attempt), 0);
        assert_eq!(reply["ok"], false, "{reply}");
        assert_eq!(reply["status"], "uncertain", "{reply}");
        assert!(reply["receipt"].is_null());
    }
}

#[test]
fn lost_responses_are_reconciled_at_the_live_origin_without_a_second_play() {
    let lab = Lab::new();
    let mut child = lab.start(7, &["--manual"]);
    let mut cmd = support::command();
    send(&child, &track(&cmd), 0);
    lose_reply(&child, &speak(&cmd), 0);
    status_is_not_a_receipt(&child, &cmd, 6_000);
    let active = send(&child, &query(&cmd), 6_000);
    assert_eq!(active["frames"], 300);
    assert!(active["receipt"].is_null() || active["receipt"]["outcome"] == "unknown");

    let same = send(&child, &speak(&cmd), 6_000);
    assert_eq!(same["fresh"], false);
    assert_eq!(same["frames"], 300);
    let retry = Command {
        command_id: "again".into(),
        ..cmd.clone()
    };
    assert_eq!(child.exchange(&speak(&retry), 6_000)["ok"], false);
    lose_reply(&child, &query(&cmd), 36_000);
    let page = send(&child, &query(&cmd), 36_000);
    terminal(&page, &cmd, support::FRAMES, Outcome::Completed);
    let cached = send(&child, &speak(&cmd), 36_000);
    assert_eq!(cached["fresh"], false);
    assert_eq!(cached["receipt"], page["receipt"]);
    assert_eq!(child.exchange(&speak(&retry), 36_000)["ok"], false);
    // #57: a lost conflict cannot transfer a terminal to different content.
    // A query carries the old IDs, not the text. The client must retain the
    // original intent across a change of transport to interpret the reply.
    let mut changed = cmd.clone();
    let Action::Play { text, .. } = &mut changed.action else {
        unreachable!()
    };
    *text = "changed".into();
    let denial = child.exchange(&speak(&changed), 36_000);
    assert_eq!(denial["ok"], false);
    assert_eq!(denial["status"], "conflict");
    drop(denial);
    assert_eq!(query(&changed), query(&cmd));
    let after = send(&child, &query(&cmd), 36_100);
    assert_eq!(after["frames"], support::FRAMES);
    assert_eq!(after["receipt"], page["receipt"]);
    child.shutdown();
    assert_eq!(lab.counts(7, 42), (1_805, 1_800));

    // A durable claim prevents replay across a clean restart. It does not
    // let a successor fabricate a terminal receipt from the old generation.
    let mut next = lab.start(8, &["--manual"]);
    cmd.origin.generation = 8;
    reject_replay(&next, &cmd);
    status_is_not_a_receipt(&next, &cmd, 100);
    next.shutdown();
    assert_eq!(lab.counts(8, 42), (0, 0));
}

#[test]
fn killing_the_mixer_requires_a_new_generation_and_a_new_speech_identity() {
    let lab = Lab::new();
    let cmd = support::command();
    let mut origin = lab.start(7, &["--manual"]);
    send(&origin, &track(&cmd), 0);
    lose_reply(&origin, &speak(&cmd), 0);
    let observed = send(&origin, &query(&cmd), 300);
    assert_eq!(observed["frames"], 15);
    assert!(observed["receipt"].is_null() || observed["receipt"]["outcome"] == "unknown");
    // No capture option on the contender. A pre-existing output file must
    // not be the reason it failed to acquire this still-live session.
    Session::spawn(&mut lab.worker(8)).expect_rejection();
    assert_eq!(send(&origin, &query(&cmd), 320)["frames"], 16);
    origin.kill();
    assert_eq!(lab.counts(7, 42), (16, 16));
    for stale in [6, 7] {
        Session::spawn(&mut lab.worker(stale)).expect_rejection();
    }

    let mut next = lab.start(8, &["--manual"]);
    for stale in [query(&cmd), speak(&cmd), track(&cmd)] {
        let reply = next.exchange(&stale, 0);
        assert_eq!(reply["ok"], false, "{reply}");
        assert!(reply["receipt"].is_null());
    }
    let mut candidate = cmd;
    candidate.origin.generation = 8;
    status_is_not_a_receipt(&next, &candidate, 0);
    reject_replay(&next, &candidate);
    let lookup = next.exchange(&query(&candidate), 80);
    assert_eq!(lookup["ok"], false);
    assert!(lookup["receipt"].is_null());
    let state = send(&next, &request(&candidate, "idle", Operation::Status), 100);
    assert!(state["queue_item_id"].is_null());
    assert_eq!(state["position_ms"], 0);

    candidate.command_id = "new-command".into();
    candidate.tts_request_id = "new-request".into();
    assert_eq!(send(&next, &speak(&candidate), 100)["fresh"], true);
    assert_eq!(send(&next, &query(&candidate), 120)["frames"], 1);
    next.shutdown();
    assert_eq!(lab.counts(8, 42), (1, 1));
}

#[test]
fn a_lost_ack_before_the_first_tick_fences_only_its_own_guild() {
    let lab = Lab::new();
    let mut cmd = support::command();
    let mut origin = lab.start(7, &["--manual"]);
    lose_reply(&origin, &speak(&cmd), 0);
    origin.kill();
    assert_eq!(lab.counts(7, 42), (0, 0));

    let mut next = lab.start(8, &["--manual", "--guild", "42", "--guild", "43"]);
    cmd.origin.generation = 8;
    status_is_not_a_receipt(&next, &cmd, 0);
    reject_replay(&next, &cmd);
    cmd.scope.guild_id = 43;
    assert_eq!(send(&next, &speak(&cmd), 0)["fresh"], true);
    assert_eq!(send(&next, &query(&cmd), 20)["frames"], 1);
    next.shutdown();
    assert_eq!(lab.counts(8, 42), (0, 0));
    assert_eq!(lab.counts(8, 43), (1, 1));
}

#[test]
fn identical_ids_are_isolated_and_a_lost_cancel_reply_does_not_stop_music() {
    let lab = Lab::new();
    let mut child = lab.start(7, &["--manual", "--guild", "42", "--guild", "43"]);
    let a = support::command();
    let mut b = a.clone();
    b.scope.guild_id = 43;
    for cmd in [&a, &b] {
        send(&child, &track(cmd), 0);
        send(&child, &speak(cmd), 0);
    }
    let cancel = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..a.clone()
    };
    let cut = request(&a, "cut", Operation::Cancel(cancel));
    lose_reply(&child, &cut, 200);
    let stopped = send(&child, &query(&a), 220);
    terminal(&stopped, &a, 10, Outcome::Cancelled);
    assert_eq!(send(&child, &cut, 220)["fresh"], false);
    let bytes = child.round_trip(&query(&a).encode_at(220).unwrap());
    assert_eq!(
        query(&b).send_at(&mut |_: &[u8]| Ok(bytes.clone()), 220),
        Err(Error::Uncorrelated)
    );
    assert_eq!(send(&child, &query(&b), 300)["frames"], 15);
    for cmd in [&a, &b] {
        let status = send(&child, &request(cmd, "status", Operation::Status), 300);
        assert_eq!(status["position_ms"], 300);
    }
    child.shutdown();
    assert_eq!(lab.counts(7, 42), (15, 10));
    assert_eq!(lab.counts(7, 43), (15, 15));
}

// Deliberately beyond the sequential client contract. Leave most replies
// unread until both pipes exert backpressure. Music must still advance.
#[test]
fn a_blocked_control_reader_cannot_block_the_music_clock() {
    const COUNT: usize = 2_048;
    let lab = Lab::new();
    let mut child = lab.start(7, &[]);
    let cmd = support::command();
    send(&child, &track(&cmd), 0);
    let mut burst = Vec::with_capacity(COUNT * 1024);
    for i in 0..COUNT {
        let packet = request(&cmd, &format!("s{i}"), Operation::Status)
            .encode_at(0)
            .unwrap();
        burst.extend(packet);
        burst.resize((i + 1) * 1024 - 1, b' ');
        burst.push(b'\n');
    }
    let written = child.start_write(burst);
    let first: Value = serde_json::from_slice(&child.read()).unwrap();
    assert_eq!(first["local_command_id"], "s0");
    lab.wait_for_progress(false);
    assert!(matches!(written.try_recv(), Err(TryRecvError::Empty)));
    let deadline = Instant::now() + Duration::from_secs(30);
    for i in 1..COUNT {
        assert!(Instant::now() < deadline, "control backlog at {i}");
        let reply: Value = serde_json::from_slice(&child.read()).unwrap();
        assert_eq!(reply["local_command_id"], format!("s{i}"));
    }
    written
        .recv_timeout(Duration::from_secs(5))
        .unwrap()
        .unwrap();
    let last = send(&child, &request(&cmd, "last", Operation::Status), 0);
    assert_eq!(last["controls"], 1);
    assert!(last["position_ms"].as_u64().unwrap() > first["position_ms"].as_u64().unwrap());
    child.shutdown();
}

#[test]
fn eof_behind_a_saturated_reply_queue_cannot_strand_the_child() {
    let lab = Lab::new();
    let mut child = lab.start(7, &["--manual"]);
    // Four KiB of empty lines generate 128 KiB of error replies. On a
    // 64 KiB pipe the input thread can stall before it ever observes EOF.
    child.write(&[b'\n'; 4096]);
    child.close_input();
    // Wait without consuming stdout. If the platform fits the entire burst
    // in the pipe, a clean exit is valid only with all replies delivered.
    let status = child.wait();
    if status.success() {
        for _ in 0..4096 {
            framing_error(&child.read(), "invalid");
        }
        child.shutdown();
    } else {
        assert!(
            status.code().is_some(),
            "unexpected signal instead of timeout"
        );
    }
}
