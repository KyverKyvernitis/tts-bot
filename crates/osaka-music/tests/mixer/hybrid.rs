//! Cross-check the actual #57 owner and the #58 mixer at the same callback.
#![forbid(unsafe_code)]
#[rustfmt::skip]
#[path = "../../../../src/replay.rs"]
pub mod replay;
#[rustfmt::skip]
#[path = "../../../../src/source.rs"]
pub mod source;
#[rustfmt::skip]
#[path = "../../../osaka-voice/tests/pcm/native.rs"]
mod native;
pub mod support;

use osaka_music::{
    history::Track,
    mixer::{Mixer, FRAME_MS},
    protocol::{Action, Command, Outcome},
    worker::{
        control::{Error, Operation, Request},
        Worker, Workers,
    },
    worker_mixer::{Audio, MusicFrame},
};
use osaka_voice::{pcm::PcmEvent, session::VoiceSession, Play, Playback, Session, Terminal};
use serde_json::{json, Value};
use std::time::{Duration, Instant};
use support::{command, music, overlay, verify, BACK, FRAMES, ON, RESERVATION, SCOPE};
use tts_policy::pending::Entry;

fn request(c: &Command, action: Operation) -> Request {
    Request {
        scope: c.scope,
        origin: c.origin.clone(),
        command_id: c.command_id.clone(),
        deadline_ms: c.deadline_ms,
        action,
    }
}

fn send(w: &mut Worker, r: &Request, now: u64) -> Value {
    let response = r
        .send_at(&mut |packet: &[u8]| w.serve(packet, now), now)
        .unwrap();
    assert_eq!(response["ok"], true, "{response}");
    response
}

fn lookup(w: &mut Worker, play: &Command, now: u64) -> Value {
    let q = Command {
        command_id: "query".into(),
        action: Action::Query {
            target_command_id: play.command_id.clone(),
        },
        ..play.clone()
    };
    let reply = send(w, &request(&q, Operation::Query(q.clone())), now);
    assert_eq!(reply["fresh"], false);
    reply
}

fn rss_kib() -> Option<u64> {
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    status
        .lines()
        .find(|l| l.starts_with("VmRSS:"))?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()
}

const TIMEOUT: Duration = Duration::from_secs(10);

#[test]
fn hybrid_voice_session() {
    let mut timings = Vec::with_capacity(8500);
    let before = rss_kib();
    if std::env::var("OSAKA_PACED").as_deref() == Ok("1") {
        trace(1500, &mut timings, true);
        return;
    }
    for stop in [0, 600, 1500, 1700, FRAMES] {
        trace(stop, &mut timings, false);
    }
    timings.sort_unstable();
    assert_eq!(timings.len(), 8500);
    eprintln!(
        "8500 ticks after warmup, p50={:?} p95={:?}, worker RSS KiB {before:?} -> {:?}",
        timings[4249],
        timings[8074],
        rss_kib()
    );
}

fn trace(stop: u64, timings: &mut Vec<Duration>, paced: bool) {
    let play = command();
    let mut workers = Workers::default();
    let w = workers
        .open(SCOPE, play.origin.clone(), Mixer::new(1.0, 1.0), 4)
        .unwrap();
    let mut music_request = request(
        &play,
        Operation::Enqueue {
            track: Track::new("track", "synthetic", 12),
            voice_channel_id: 11,
        },
    );
    music_request.command_id = "track".into();
    let token = send(w, &music_request, 0)["token"].as_u64().unwrap();
    let start = request(&play, Operation::Tts(play.clone()));
    assert_eq!(send(w, &start, 0)["fresh"], true);
    let cancel = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    let cut = request(&cancel, Operation::Cancel(cancel.clone()));

    let s = Session {
        bot_id: SCOPE.bot_id,
        worker_id: play.origin.worker_id.clone(),
        generation: play.origin.generation,
    };
    let guild = SCOPE.guild_id.to_string().parse().unwrap();
    let p = Playback {
        guild_id: guild,
        session: s.clone(),
        play: Play {
            token: RESERVATION,
            command_id: play.command_id.clone(),
            tts_request_id: play.tts_request_id.clone(),
        },
    };
    let record = |rev, disabled| {
        json!({
            "type":"guild","guild_id":guild, "dashboard_revision":rev,
            "dashboard_section_revisions":{"tts":rev}, "dashboard_changed_sections":["tts"],
            "tts_enabled":true, "tts_last_disabled_revision":disabled
        })
    };
    let mut voice = VoiceSession::new(guild, s.clone(), 4).unwrap();
    voice.observe_records(&s, [record(7, 0)]).unwrap();
    let entry = Entry {
        token: RESERVATION,
        group: "f".into(),
        signature: "sample".into(),
    };
    assert!(voice.admit(&s, vec![entry]).unwrap().accepted);
    let count = Some(FRAMES as usize);
    let reader = native::source(FRAMES as usize);
    let (_, fresh) = voice.prepare(p.clone(), count, || reader.clone()).unwrap();
    assert!(fresh);
    assert!(w
        .prepare(&play, ON.admission(Some(RESERVATION)), ON, "test", 0)
        .unwrap());

    let mut delivered = 0;
    let mut max_waiting = 0;
    let mut controls = 0;
    let mut status = request(&play, Operation::Status);
    status.command_id = "status".into();
    assert!(voice.wait_ready(&p, TIMEOUT).unwrap());
    let clock = Instant::now();
    let mut late = 0;
    for i in 0..FRAMES {
        let now = i * FRAME_MS;
        // Lab barrier only. Neither a pipe read nor a wait is in render.
        if i <= stop {
            assert!(voice.wait_ready(&p, TIMEOUT).unwrap());
        }
        if paced {
            std::thread::sleep(Duration::from_millis(now).saturating_sub(clock.elapsed()));
        }
        if i == 1 && i < stop {
            w.lose_response(&play).unwrap();
            w.set_available(false);
            assert_eq!(
                start.send_at(&mut |b: &[u8]| w.serve(b, now), now),
                Err(Error::Offline)
            );
        }
        if i == 300 && i < stop {
            w.set_available(true);
            voice.rebind(s.clone()).unwrap();
            let observed = voice.receipt(&p).unwrap();
            assert_eq!(observed.frames, 300);
            assert_eq!(observed.terminal, None);
            let origin = lookup(w, &play, now);
            assert_eq!(origin["frames"], observed.frames);
            assert_eq!(origin["receipt"]["outcome"], "unknown");
            assert_eq!(send(w, &start, now)["fresh"], false);
            let (_, new) = voice
                .prepare(p.clone(), count, || panic!("second reader"))
                .unwrap();
            assert!(!new);
        }
        if i == stop {
            if i == 0 {
                voice.observe_records(&s, [record(9, 8)]).unwrap();
                assert_eq!(
                    w.observe_queue(BACK).unwrap(),
                    Some(play.command_id.clone())
                );
            } else {
                let (barrier, fresh) = voice.clear(&s, "cut").unwrap();
                assert!(fresh && !barrier.confirmed);
                assert_eq!(send(w, &cut, now)["fresh"], true);
                assert_eq!(send(w, &cut, now)["fresh"], false);
                let (ack, _) = voice.ack_cancel("cut", &p).unwrap();
                assert!(ack.acknowledged && !ack.confirmed);
                w.acknowledge_cancel(&cancel).unwrap();
                assert!(voice.confirm_cancel("cut", &p).is_err());
            }
        }

        let signal = music(i as i16);
        let music_frame = Some(MusicFrame::pcm(token, &signal));
        let before = Instant::now();
        let mut pcm = None;
        let event = voice
            .consume(&p, |bytes| {
                let out = w
                    .render(music_frame, Some(overlay(&play, ON, delivered, bytes)), now)
                    .unwrap();
                assert_eq!(out.speech, Ok(true));
                let Audio::Pcm(frame) = out.audio else {
                    panic!("expected mixed PCM")
                };
                pcm = Some(*frame);
                delivered += 1;
            })
            .unwrap();
        if i < stop {
            assert_eq!(event, PcmEvent::Frame(i as usize));
        } else {
            assert!(pcm.is_none());
            assert_eq!(event, PcmEvent::Ended(Terminal::Cancelled));
            let out = w.render(music_frame, None, now).unwrap();
            let Audio::Pcm(frame) = out.audio else {
                panic!("music interrupted")
            };
            pcm = Some(*frame);
        }
        if i >= 100 {
            timings.push(before.elapsed());
        }
        if paced && clock.elapsed() > Duration::from_millis(now + FRAME_MS) {
            late += 1;
        }
        verify(Audio::Pcm(&pcm.unwrap()), i as i16, i < stop);
        if i == stop && i > 0 {
            if i == 1500 {
                drop(voice.confirm_cancel("cut", &p).unwrap());
                assert_eq!(voice.receipt(&p).unwrap().frames, 1500);
                assert!(voice.cancellation(&s, "cut").unwrap().confirmed);
                assert_eq!(lookup(w, &play, now)["receipt"]["outcome"], "unknown");
            }
            let (proof, changed) = voice.confirm_cancel("cut", &p).unwrap();
            assert!(proof.confirmed && changed == (i != 1500));
            assert_eq!(proof.target.as_ref(), Some(&p));
            assert_eq!(proof.outcome, Some(Terminal::Cancelled));
            w.confirm_cancel(&cancel).unwrap();
        }
        let h = w.playback().music(SCOPE).unwrap();
        max_waiting = max_waiting.max(h.queue().len());
        assert_eq!(h.position_ms(), now + FRAME_MS);
        if i.is_multiple_of(100) && (i == 0 || i >= 300) {
            let stats = send(w, &status, now);
            controls = stats["controls"].as_u64().unwrap();
            assert!(controls <= 3);
        }
    }
    if paced {
        std::thread::sleep(
            Duration::from_millis(FRAMES * FRAME_MS).saturating_sub(clock.elapsed()),
        );
        eprintln!(
            "Paced run: {:?}, {late} of {FRAMES} frames past their deadline",
            clock.elapsed()
        );
    }
    let outcome = if stop == FRAMES {
        assert!(voice.wait_ready(&p, TIMEOUT).unwrap());
        assert_eq!(
            voice.consume(&p, |_| panic!("extra frame")).unwrap(),
            PcmEvent::Ended(Terminal::Completed)
        );
        let eof = w
            .render(
                None,
                Some(overlay(&play, ON, delivered, &[])),
                FRAMES * FRAME_MS,
            )
            .unwrap();
        assert_eq!(eof.audio, Audio::Idle);
        Outcome::Completed
    } else {
        Outcome::Cancelled
    };
    let actual = voice.receipt(&p).unwrap();
    assert_eq!(actual.frames as u64, stop);
    assert_eq!(
        actual.terminal,
        Some(if stop == FRAMES {
            Terminal::Completed
        } else {
            Terminal::Cancelled
        })
    );
    let last = lookup(w, &play, FRAMES * FRAME_MS);
    assert_eq!(last["frames"], stop);
    assert_eq!(last["receipt"]["outcome"], json!(outcome));
    assert_eq!(delivered, stop);
    assert_eq!(max_waiting, 0);
    assert!(reader.snapshot().reaped);
    eprintln!("speech {stop}, music {FRAMES}, waiting max={max_waiting}, controls={controls}, RSS KiB {:?}",rss_kib());
}
