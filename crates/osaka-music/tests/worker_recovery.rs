//! Local worker fault injection. Only the control messages cross the channel.
//! Each PCM read stays on the original worker, including during a disconnect.
use osaka_music::{
    admission::QueueState,
    history::Track,
    mixer::{Mixer, PcmFrame, FRAME_BYTES, FRAME_MS},
    playback::Reject,
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
    worker::{
        control::{Error, Operation, Request},
        Worker, Workers,
    },
    worker_mixer::{Audio, MusicFrame, SpeechFrame},
};
use serde_json::Value;

const HOME: Scope = Scope {
    bot_id: 41,
    guild_id: 42,
};
const OTHER: Scope = Scope {
    guild_id: 43,
    ..HOME
};
const ON: QueueState = QueueState {
    revision: 7,
    last_disabled: 0,
    enabled: true,
    generation: 0,
};

fn owner() -> Origin {
    Origin {
        worker_id: "w1".into(),
        generation: 7,
    }
}

fn request(scope: Scope, id: &str, action: Operation) -> Request {
    Request {
        scope,
        origin: owner(),
        command_id: id.into(),
        deadline_ms: 90_000,
        action,
    }
}

fn play(scope: Scope) -> Command {
    Command {
        scope,
        origin: owner(),
        command_id: "speak".into(),
        tts_request_id: "f".into(),
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "group".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

fn speak(play: &Command) -> Request {
    Request {
        deadline_ms: play.deadline_ms,
        origin: play.origin.clone(),
        ..request(play.scope, &play.command_id, Operation::Tts(play.clone()))
    }
}

fn query(play: &Command, id: &str) -> Request {
    let command = Command {
        command_id: id.into(),
        deadline_ms: 180_000,
        action: Action::Query {
            target_command_id: play.command_id.clone(),
        },
        ..play.clone()
    };
    Request {
        deadline_ms: command.deadline_ms,
        origin: command.origin.clone(),
        ..request(play.scope, id, Operation::Query(command))
    }
}

fn track(scope: Scope, name: &str) -> Request {
    request(
        scope,
        name,
        Operation::Enqueue {
            track: Track::new(name, "synthetic", 1),
            voice_channel_id: 12,
        },
    )
}

fn exchange(w: &mut Worker, req: &Request, now: u64) -> Result<Value, Error> {
    req.send_at(&mut |bytes: &[u8]| w.serve(bytes, now), now)
}

fn send(w: &mut Worker, req: &Request, now: u64) -> Value {
    let value = exchange(w, req, now).unwrap();
    assert_eq!(value["ok"], true, "{} {value}", req.command_id);
    value
}

// Lose the bytes only after successful delivery, then discard the channel.
// No transport retry should happen inside this call.
fn lose_reply(w: &mut Worker, req: &Request, now: u64) {
    let mut calls = 0;
    let lost = req.send_at(
        &mut |bytes: &[u8]| {
            let response = w.serve(bytes, now)?;
            calls += 1;
            let value: Value = serde_json::from_slice(&response).unwrap();
            assert_eq!(value["ok"], true, "{value}");
            Err(Error::LostReply)
        },
        now,
    );
    assert_eq!(calls, 1);
    assert_eq!(lost, Err(Error::LostReply));
}

fn prepare(w: &mut Worker, cmd: &Command) -> u64 {
    let token = send(w, &track(cmd.scope, "song"), 0)["token"]
        .as_u64()
        .unwrap();
    send(w, &speak(cmd), 0);
    assert!(w
        .prepare(cmd, ON.admission(Some(2)), ON, "test", 0)
        .unwrap());
    token
}

fn check_receipt(reply: &Value, play: &Command, frames: u64, outcome: Outcome) {
    assert_eq!(reply["frames"], frames);
    let proof: Receipt = serde_json::from_value(reply["receipt"].clone()).unwrap();
    assert!(proof.matches(play));
    assert_eq!(
        (proof.outcome, proof.first_frame_observed),
        (outcome, Some(frames != 0))
    );
}

fn stereo(left: i16, right: i16) -> PcmFrame {
    let [l, h] = left.to_le_bytes();
    let [r, s] = right.to_le_bytes();
    let mut pcm = [0; FRAME_BYTES];
    for pair in pcm.as_chunks_mut::<4>().0 {
        *pair = [l, h, r, s];
    }
    pcm
}

fn speech<'a>(play: &'a Command, index: u64, pcm: &'a [u8]) -> SpeechFrame<'a> {
    SpeechFrame {
        play,
        admission: ON.admission(Some(2)),
        snapshot: ON,
        index,
        pcm,
        volume: 1.0,
    }
}

#[test]
fn reconnect_queries_the_original_attempt_before_redelivery() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    let cmd = play(HOME);
    let token = prepare(&mut w, &cmd);
    for i in 0..1_800 {
        let now = i * FRAME_MS;
        if i == 1 {
            lose_reply(&mut w, &query(&cmd, "dropped"), now);
            w.lose_response(&cmd).unwrap();
            w.set_available(false);
            assert_eq!(
                exchange(&mut w, &query(&cmd, "lost"), now),
                Err(Error::Offline)
            );
        }
        if i == 300 {
            w.set_available(true);
            let pending = send(&mut w, &query(&cmd, "origin"), now);
            check_receipt(&pending, &cmd, i, Outcome::Unknown);
            assert!(!w.playback().can_retry(&cmd, now));
            let replay = send(&mut w, &speak(&cmd), now);
            check_receipt(&replay, &cmd, i, Outcome::Unknown);
            assert_eq!(replay["fresh"], false);
            assert_eq!(
                w.prepare(&cmd, ON.admission(Some(2)), ON, "test", now),
                Ok(false)
            );
            assert_eq!(
                w.prepare(&cmd, ON.admission(Some(3)), ON, "test", now),
                Err(Reject::Conflict)
            );
            let retry = Command {
                command_id: "retry".into(),
                ..cmd.clone()
            };
            assert_eq!(exchange(&mut w, &speak(&retry), now).unwrap()["ok"], false);
        }
        // Independent frame tags on each source catch a rewind even if
        // the music playhead and the speech receipt both look correct.
        let n = i as i16;
        let music = stereo(1_000 + n, -1_000 - 2 * n);
        let voice = stereo(101 + 3 * n, -91 - n);
        let frame = w
            .render(
                Some(MusicFrame::pcm(token, &music)),
                Some(speech(&cmd, i, &voice)),
                now,
            )
            .unwrap();
        assert_eq!(frame.speech, Ok(true), "frame {i}");
        assert!(
            frame.audio == Audio::Pcm(&stereo(1_101 + 4 * n, -1_091 - 3 * n)),
            "frame {i}"
        );
    }
    let end = w
        .render(None, Some(speech(&cmd, 1_800, &[])), 36_000)
        .unwrap();
    assert_eq!((end.speech, end.audio), (Ok(false), Audio::Idle));
    let done = send(&mut w, &query(&cmd, "final"), 36_000);
    check_receipt(&done, &cmd, 1_800, Outcome::Completed);
    check_receipt(
        &send(&mut w, &speak(&cmd), 36_000),
        &cmd,
        1_800,
        Outcome::Completed,
    );
    let repeat = w
        .render(None, Some(speech(&cmd, 0, &stereo(101, -91))), 36_020)
        .unwrap();
    assert_eq!(
        (repeat.speech, repeat.audio),
        (Err(Reject::Stale), Audio::Idle)
    );
    assert_eq!(w.playback().starts(&cmd), 1);
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 36_000);
}

#[test]
fn duplicate_queue_controls_do_not_repeat_skip_previous_or_stop() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    for name in ["a", "b", "c"] {
        let enqueue = track(HOME, name);
        lose_reply(&mut w, &enqueue, 0);
        send(&mut w, &enqueue, 0);
    }
    let current = |w: &Worker| w.playback().music(HOME).unwrap().clone();
    assert_eq!(current(&w).queue().len(), 2);
    let skip = request(HOME, "skip", Operation::Skip);
    lose_reply(&mut w, &skip, 10);
    let b = current(&w);
    assert_eq!(b.current().unwrap().queue_item_id, "b");
    send(&mut w, &skip, 11);
    assert_eq!(current(&w), b);
    let back = request(HOME, "back", Operation::Previous);
    lose_reply(&mut w, &back, 12);
    let a = current(&w);
    assert_eq!(a.current().unwrap().queue_item_id, "a");
    assert_eq!(a.queue().len(), 2);
    send(&mut w, &back, 13);
    send(&mut w, &skip, 14);
    assert_eq!(current(&w), a);
    let collision = request(HOME, "skip", Operation::Stop);
    assert_eq!(exchange(&mut w, &collision, 15).unwrap()["ok"], false);
    assert_eq!(current(&w), a);

    let stop = request(HOME, "stop", Operation::Stop);
    lose_reply(&mut w, &stop, 16);
    assert_eq!(current(&w).current(), None);
    send(&mut w, &track(HOME, "d"), 17);
    send(&mut w, &stop, 18);
    assert_eq!(current(&w).current().unwrap().queue_item_id, "d");
}

#[test]
fn stale_generation_and_offline_requests_never_get_queued_for_later() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    w.set_available(false);
    assert_eq!(
        exchange(&mut w, &track(HOME, "late"), 0),
        Err(Error::Offline)
    );
    assert_eq!(
        exchange(&mut w, &speak(&play(HOME)), 0),
        Err(Error::Offline)
    );
    w.set_available(true);
    let mut stale = track(HOME, "stale");
    stale.origin.generation -= 1;
    assert_eq!(exchange(&mut w, &stale, 0).unwrap()["ok"], false);
    assert_eq!(w.playback().active(HOME), None);
    assert_eq!(w.playback().pending_music(HOME), 0);
    assert_eq!(w.playback().music(HOME).unwrap().current(), None);

    let cmd = play(HOME);
    let token = prepare(&mut w, &cmd);
    let mut old = cmd.clone();
    old.origin.generation -= 1;
    let stale_query = query(&old, "q");
    let denied = exchange(&mut w, &stale_query, 0).unwrap();
    assert_eq!(denied["ok"], false);
    assert!(denied["receipt"].is_null());
    let samples = stereo(123, -456);
    let frame = w
        .render(
            Some(MusicFrame::pcm(token, &samples)),
            Some(speech(&old, 0, &samples)),
            20,
        )
        .unwrap();
    assert_eq!(frame.speech, Err(Reject::WrongOwner));
    assert!(frame.audio == Audio::Pcm(&samples));
    assert_eq!(w.playback().starts(&cmd), 0);
    assert!(w.playback().music(HOME).unwrap().queue().is_empty());
    let frame = w.render(None, Some(speech(&cmd, 0, &samples)), 40).unwrap();
    assert_eq!(frame.speech, Ok(true));
    assert!(frame.audio == Audio::Pcm(&samples));
}

#[test]
fn same_ids_in_two_guilds_keep_receipts_and_music_separate() {
    let mut sessions = Workers::default();
    let a = play(HOME);
    let b = play(OTHER);
    let mut tokens = Vec::new();
    for cmd in [&a, &b] {
        let w = sessions
            .open(cmd.scope, owner(), Mixer::new(1.0, 1.0), 32)
            .unwrap();
        tokens.push(prepare(w, cmd));
    }
    let local = stereo(1_100, -1_100);
    let foreign = stereo(2_200, -2_200);
    for (i, cmd, track) in [(0, &a, &local), (1, &b, &foreign)] {
        let w = sessions.get_mut(cmd.scope).unwrap();
        let frame = w
            .render(
                Some(MusicFrame::pcm(tokens[i], track)),
                Some(speech(cmd, 0, &local)),
                0,
            )
            .unwrap();
        assert_eq!(frame.speech, Ok(true));
        let level = if i == 0 { 2_200 } else { 3_300 };
        assert!(frame.audio == Audio::Pcm(&stereo(level, -level)));
    }
    let home = sessions.get_mut(HOME).unwrap();
    let cut = Command {
        command_id: "clear".into(),
        action: Action::Cancel,
        ..a.clone()
    };
    let cancel = request(HOME, "clear", Operation::Cancel(cut.clone()));
    lose_reply(home, &cancel, 20);
    home.acknowledge_cancel(&cut).unwrap();
    check_receipt(&send(home, &query(&a, "q1"), 20), &a, 1, Outcome::Unknown);
    assert!(!home.playback().can_retry(&a, 20));
    let frame = home
        .render(
            Some(MusicFrame::pcm(tokens[0], &local)),
            Some(speech(&a, 1, &local)),
            20,
        )
        .unwrap();
    assert_eq!(frame.speech, Err(Reject::Stale));
    assert!(frame.audio == Audio::Pcm(&local));
    home.confirm_cancel(&cut).unwrap();
    let done = send(home, &query(&a, "q2"), 40);
    check_receipt(&done, &a, 1, Outcome::Cancelled);
    send(home, &cancel, 40);
    home.confirm_cancel(&cut).unwrap();
    check_receipt(&send(home, &query(&a, "q3"), 40), &a, 1, Outcome::Cancelled);
    assert_eq!(home.playback().music(HOME).unwrap().position_ms(), 40);
    assert_eq!(home.playback().active(HOME), None);
    assert_eq!(home.playback().starts(&a), 1);

    let other = sessions.get_mut(OTHER).unwrap();
    let misrouted = exchange(other, &query(&a, "q2"), 20).unwrap();
    assert_eq!(misrouted["ok"], false);
    assert!(misrouted["receipt"].is_null());
    let live = send(other, &query(&b, "q2"), 20);
    assert_eq!(live["frames"], 1);
    assert!(live["receipt"].is_null());
    assert_eq!(other.playback().active(OTHER), Some("f"));
    let frame = other
        .render(
            Some(MusicFrame::pcm(tokens[1], &foreign)),
            Some(speech(&b, 1, &local)),
            20,
        )
        .unwrap();
    assert_eq!(frame.speech, Ok(true));
    assert!(frame.audio == Audio::Pcm(&stereo(3_300, -3_300)));
    let eof = other.render(None, Some(speech(&b, 2, &[])), 40).unwrap();
    assert_eq!(eof.speech, Ok(false));
    check_receipt(
        &send(other, &query(&b, "q3"), 40),
        &b,
        2,
        Outcome::Completed,
    );
    assert_eq!(other.playback().music(OTHER).unwrap().position_ms(), 40);
    assert_eq!(other.playback().starts(&b), 1);
}

// A full frame of digital silence is still a speech frame. Read the last
// sample after each 20 ms gain transition to distinguish it from EOF.
#[test]
fn only_the_end_of_the_overlay_releases_the_ducked_track() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 0.25), 32).unwrap();
    let cmd = play(HOME);
    let token = prepare(&mut w, &cmd);
    let tone = stereo(12_288, -12_288);
    let silence = [0; FRAME_BYTES];
    let sample = |w: &mut Worker, i, input| {
        let frame = w
            .render(Some(MusicFrame::pcm(token, &tone)), input, i * FRAME_MS)
            .unwrap();
        let Audio::Pcm(pcm) = frame.audio else {
            panic!("music interrupted at tick {i}")
        };
        let left = i16::from_le_bytes(pcm[FRAME_BYTES - 4..FRAME_BYTES - 2].try_into().unwrap());
        (frame.speech, left)
    };
    assert_eq!(sample(&mut w, 0, None), (Ok(false), 12_288));
    assert_eq!(
        sample(&mut w, 1, Some(speech(&cmd, 0, &silence))),
        (Ok(true), 7_680)
    );
    w.set_available(false);
    // A pending read after the first speech frame must stay ducked.
    assert_eq!(sample(&mut w, 2, None), (Ok(false), 5_376));
    assert_eq!(
        sample(&mut w, 3, Some(speech(&cmd, 1, &silence))),
        (Ok(true), 4_224)
    );
    w.set_available(true);
    send(&mut w, &query(&cmd, "gain"), 80);
    assert_eq!(
        sample(&mut w, 4, Some(speech(&cmd, 2, &[]))),
        (Ok(false), 3_648)
    );
    assert_eq!(sample(&mut w, 5, None), (Ok(false), 5_088));
    let mut last = 5_088;
    for i in 6..50 {
        let (status, value) = sample(&mut w, i, None);
        assert_eq!(status, Ok(false));
        assert!((last..=12_288).contains(&value));
        last = value;
    }
    assert_eq!(last, 12_288);
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 1_000);
    check_receipt(
        &send(&mut w, &query(&cmd, "restored"), 1_000),
        &cmd,
        2,
        Outcome::Completed,
    );
}

// An intent without a reader must not hold the slot after a definitive
// refusal. Confirm the successor actually starts on the same worker.
fn next_utterance(w: &mut Worker, snapshot: QueueState, now: u64) {
    let next = Command {
        command_id: "next".into(),
        tts_request_id: "second".into(),
        deadline_ms: 180_000,
        ..play(HOME)
    };
    send(w, &speak(&next), now);
    let admission = snapshot.admission(Some(4));
    assert_eq!(w.prepare(&next, admission, snapshot, "test", now), Ok(true));
    let tone = stereo(523, -711);
    let start = SpeechFrame {
        admission,
        snapshot,
        ..speech(&next, 0, &tone)
    };
    let frame = w.render(None, Some(start), now).unwrap();
    assert_eq!(frame.speech, Ok(true));
    assert!(frame.audio == Audio::Pcm(&tone));
    assert_eq!(w.playback().starts(&next), 1);
}

#[test]
fn cancellation_confirmed_before_preparation_frees_the_slot() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    let cmd = play(HOME);
    send(&mut w, &speak(&cmd), 0);
    let cut = Command {
        command_id: "clear".into(),
        action: Action::Cancel,
        ..cmd.clone()
    };
    send(
        &mut w,
        &request(HOME, "clear", Operation::Cancel(cut.clone())),
        1,
    );
    w.confirm_cancel(&cut).unwrap();
    check_receipt(
        &send(&mut w, &query(&cmd, "q"), 2),
        &cmd,
        0,
        Outcome::Cancelled,
    );
    next_utterance(&mut w, ON, 3);
}

#[test]
fn expired_preparation_does_not_leave_an_unfulfillable_intent() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    let cmd = play(HOME);
    send(&mut w, &speak(&cmd), 0);
    assert_eq!(
        w.prepare(&cmd, ON.admission(Some(2)), ON, "test", 90_000),
        Err(Reject::Expired)
    );
    check_receipt(
        &send(&mut w, &query(&cmd, "q"), 90_001),
        &cmd,
        0,
        Outcome::FailedBeforeStart,
    );
    next_utterance(&mut w, ON, 90_002);
}

#[test]
fn cut_before_preparation_rejects_the_old_reservation_only() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    let cmd = play(HOME);
    let back = QueueState {
        revision: 9,
        last_disabled: 8,
        ..ON
    };
    send(&mut w, &speak(&cmd), 0);
    assert_eq!(
        w.prepare(&cmd, ON.admission(Some(2)), back, "test", 1),
        Err(Reject::Stale)
    );
    check_receipt(
        &send(&mut w, &query(&cmd, "q"), 2),
        &cmd,
        0,
        Outcome::FailedBeforeStart,
    );
    next_utterance(&mut w, back, 3);
}

#[test]
fn conflicting_attempt_preserves_the_first_receipt_and_allows_other_requests() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 32).unwrap();
    let cmd = play(HOME);
    prepare(&mut w, &cmd);
    let tone = stereo(50, -60);
    assert_eq!(
        w.render(None, Some(speech(&cmd, 0, &tone)), 0)
            .unwrap()
            .speech,
        Ok(true)
    );
    assert_eq!(
        w.render(None, Some(speech(&cmd, 1, &[])), 20)
            .unwrap()
            .speech,
        Ok(false)
    );
    let original = send(&mut w, &query(&cmd, "first"), 21);
    check_receipt(&original, &cmd, 1, Outcome::Completed);
    let duplicate = Command {
        command_id: "again".into(),
        ..cmd.clone()
    };
    let reply = exchange(&mut w, &speak(&duplicate), 22).unwrap();
    if reply["ok"] == true {
        assert_eq!(
            w.prepare(&duplicate, ON.admission(Some(3)), ON, "test", 22),
            Err(Reject::Conflict)
        );
    }
    let after = send(&mut w, &query(&cmd, "second"), 23);
    assert_eq!(original["receipt"], after["receipt"]);
    assert_eq!(w.playback().starts(&duplicate), 0);
    next_utterance(&mut w, ON, 24);
}

#[test]
fn control_rebind_keeps_the_position_and_handoff_fences_the_old_token() {
    let mut pool = Workers::default();
    let w = pool.open(HOME, owner(), Mixer::new(1.0, 1.0), 2).unwrap();
    let token = send(w, &track(HOME, "a"), 0)["token"].as_u64().unwrap();
    let frame = stereo(10, -10);
    let read = Some(MusicFrame::pcm(token, &frame));
    assert_eq!(w.render(read, None, 0).unwrap().audio, Audio::Pcm(&frame));
    let next = Origin {
        worker_id: "w2".into(),
        generation: 8,
    };
    assert!(matches!(
        pool.open(HOME, next.clone(), Mixer::new(1.0, 1.0), 2),
        Err(Reject::WrongOwner)
    ));
    let w = pool.open(HOME, owner(), Mixer::new(0.0, 0.0), 2).unwrap();
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 20);
    send(w, &request(HOME, "pause", Operation::Pause), 20);
    assert_eq!(w.render(read, None, 20).unwrap().audio, Audio::Idle);
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 20);
    send(w, &request(HOME, "resume", Operation::Resume), 40);
    assert_eq!(w.render(read, None, 40).unwrap().audio, Audio::Pcm(&frame));
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 40);
    let end = request(HOME, "end", Operation::Disconnect);
    lose_reply(w, &end, 60);
    assert_eq!(send(w, &end, 61)["fresh"], false);
    assert!(w.render(read, None, 80).is_err());
    assert!(matches!(
        pool.open(HOME, owner(), Mixer::new(1.0, 1.0), 2),
        Err(Reject::Stale)
    ));
    let w = pool
        .open(HOME, next.clone(), Mixer::new(1.0, 1.0), 2)
        .unwrap();
    let mut fresh = track(HOME, "b");
    fresh.origin = next;
    let new_token = send(w, &fresh, 100)["token"].as_u64().unwrap();
    assert_ne!(token, new_token);
    assert_eq!(exchange(w, &end, 100).unwrap()["ok"], false);
    assert_eq!(w.render(read, None, 120).unwrap().audio, Audio::Idle);
    assert_eq!(w.playback().music(HOME).unwrap().position_ms(), 0);
    assert_eq!(
        w.render(Some(MusicFrame::pcm(new_token, &frame)), None, 140)
            .unwrap()
            .audio,
        Audio::Pcm(&frame)
    );
}

#[test]
fn control_redelivery_and_status_reads_do_not_grow_the_music_queue() {
    let mut w = Worker::open(HOME, owner(), Mixer::new(1.0, 1.0), 2).unwrap();
    for name in ["a", "b", "c"] {
        send(&mut w, &track(HOME, name), 0);
    }
    let full = track(HOME, "d");
    assert_eq!(exchange(&mut w, &full, 1).unwrap()["status"], "busy");
    let duplicate = track(HOME, "b");
    for i in 1..=1024 {
        assert_eq!(send(&mut w, &duplicate, i)["fresh"], false);
        let status = send(
            &mut w,
            &request(HOME, &format!("status{i}"), Operation::Status),
            i,
        );
        assert_eq!(status["controls"], 3);
        assert_eq!(status["queue_size"], 2);
        assert_eq!(status["queue_item_id"], "a");
    }
    for (i, name) in ["b", "c"].into_iter().enumerate() {
        let skip = request(HOME, &format!("skip{i}"), Operation::Skip);
        assert_eq!(send(&mut w, &skip, 2000 + i as u64)["queue_item_id"], name);
    }
    let h = w.playback().music(HOME).unwrap();
    assert!(h.queue().is_empty());
    assert_eq!(h.history_size(), 2);
    assert_eq!(w.playback().pending_music(HOME), 0);
}
