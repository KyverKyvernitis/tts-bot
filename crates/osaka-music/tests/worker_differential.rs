//! One 36 s session per rounding mode. Compare the worker's output, including
//! the music between utterances, with the phone's AgentMixedAudioSource.

use osaka_music::{
    admission::QueueState,
    history::Track,
    mixer::{Mixer, Rounding, FRAME_BYTES, FRAME_MS, SAMPLES_PER_CHANNEL},
    protocol::{Action, Command, Origin, Outcome, Scope},
    worker::{
        control::{Operation, Request},
        Worker,
    },
    worker_mixer::{Audio, MusicFrame, SpeechFrame},
};
use serde_json::{json, Value};
use std::{collections::HashSet, path::Path, process};

const FRAMES: usize = 1_800;
const DUCK: f64 = 0.25;
const VOLUMES: [(usize, u8); 2] = [(1, 75), (80, 100)];
// Start, exclusive end, cancellation (as opposed to normal EOF), speech gain.
const SPEECH: [(usize, usize, bool, f64); 5] = [
    (5, 5, true, 1.0),
    (20, 40, false, 0.5),
    (560, 600, true, 1.0),
    (1460, 1500, true, 2.0),
    (1660, 1700, true, 0.75),
];
const SCOPE: Scope = Scope {
    bot_id: 41,
    guild_id: 42,
};
const DEADLINE: u64 = 90_000;

fn dispatch(worker: &mut Worker, origin: &Origin, id: &str, action: Operation, now: u64) -> Value {
    let request = Request {
        scope: SCOPE,
        origin: origin.clone(),
        command_id: id.into(),
        deadline_ms: DEADLINE,
        action,
    };
    let mut link = |bytes: &[u8]| worker.serve(bytes, now);
    let reply = request.send_at(&mut link, now).unwrap();
    assert_eq!(reply["ok"], true, "{id}: {reply}");
    reply
}

fn play(origin: &Origin, start: usize) -> Command {
    Command {
        scope: SCOPE,
        origin: origin.clone(),
        command_id: format!("play-{start}"),
        tts_request_id: format!("request-{start}"),
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: format!("group-{start}"),
            part: 1,
        },
        deadline_ms: DEADLINE,
    }
}

fn compare(mode: Rounding, reference: &[u8]) {
    // Two input stereo pairs and every output sample per row, then a final
    // u64 limiter count. The reference never transmits PCM over control.
    const ROW: usize = 8 + FRAME_BYTES;
    assert_eq!(reference.len(), FRAMES * ROW + 8);
    let (rows, count) = reference.split_at(FRAMES * ROW);
    let origin = Origin {
        worker_id: "lab".into(),
        generation: 7,
    };
    let mixer = Mixer::new(1.0, DUCK).with_rounding(mode);
    let mut worker = Worker::open(SCOPE, origin.clone(), mixer, 32).unwrap();
    let enqueue = Operation::Enqueue {
        track: Track::new("track", "synthetic", 1),
        voice_channel_id: 12,
    };
    let token = dispatch(&mut worker, &origin, "music", enqueue, 0)["token"]
        .as_u64()
        .unwrap();
    let snapshot = QueueState::default();
    let mut spoken = 0;
    let mut seen = HashSet::with_capacity(FRAMES);
    for (tick, row) in rows.as_chunks::<ROW>().0.iter().enumerate() {
        let now = tick as u64 * FRAME_MS;
        for (at, volume) in VOLUMES {
            if tick == at {
                dispatch(
                    &mut worker,
                    &origin,
                    &format!("volume-{at}"),
                    Operation::Volume(volume),
                    now,
                );
            }
        }
        let music = row[..4].repeat(SAMPLES_PER_CHANNEL);
        let speech = row[4..8].repeat(SAMPLES_PER_CHANNEL);
        let command;
        let mut input = None;
        let mut speaking = false;
        if let Some(&(start, stop, cancel, volume)) =
            SPEECH.iter().find(|&&(a, b, ..)| (a..=b).contains(&tick))
        {
            command = play(&origin, start);
            let admission = snapshot.admission(Some(start as u64));
            if tick == start {
                dispatch(
                    &mut worker,
                    &origin,
                    &command.command_id,
                    Operation::Tts(command.clone()),
                    now,
                );
                assert!(worker
                    .prepare(&command, admission, snapshot, "test", now)
                    .unwrap());
            }
            if tick == stop && cancel {
                let cut = Command {
                    command_id: format!("cancel-{start}"),
                    action: Action::Cancel,
                    ..command.clone()
                };
                dispatch(
                    &mut worker,
                    &origin,
                    &cut.command_id,
                    Operation::Cancel(cut.clone()),
                    now,
                );
                worker.confirm_cancel(&cut).unwrap();
            } else {
                speaking = tick < stop;
                input = Some(SpeechFrame {
                    play: &command,
                    admission,
                    snapshot,
                    index: (tick - start) as u64,
                    pcm: if speaking { &speech } else { &[] },
                    volume,
                });
            }
        }
        let mixed = worker
            .render(Some(MusicFrame::pcm(token, &music)), input, now)
            .unwrap();
        assert_eq!(mixed.speech, Ok(speaking), "speech at {tick}");
        spoken += usize::from(speaking);
        let Audio::Pcm(bytes) = mixed.audio else {
            panic!("missing PCM at {tick}")
        };
        // Each reference frame is distinct, so skipping or repeating even
        // one output cannot pass the position-by-position comparison.
        assert!(seen.insert(&row[8..]), "repeated reference frame at {tick}");
        if let Some(i) = bytes.iter().zip(&row[8..]).position(|(a, b)| a != b) {
            panic!(
                "{mode:?} tick {tick}, byte {i}: Rust {} != Python {}",
                bytes[i],
                row[i + 8]
            );
        }
        if matches!(tick, 0 | 120 | 700 | 1600 | 1799) {
            assert_eq!(bytes.as_slice(), music, "music gain at {tick}");
        }
    }
    assert_eq!(spoken, 140);
    assert_eq!(seen.len(), FRAMES);
    let history = worker.playback().music(SCOPE).unwrap();
    assert_eq!(history.position_ms(), FRAMES as u64 * FRAME_MS);
    assert!(history.queue().is_empty());
    for (start, stop, cancel, _) in SPEECH {
        let cmd = play(&origin, start);
        let expected = if cancel {
            Outcome::Cancelled
        } else {
            Outcome::Completed
        };
        assert_eq!(worker.playback().starts(&cmd), u32::from(start < stop));
        assert_eq!(worker.playback().receipt(&cmd).unwrap().outcome, expected);
    }
    let limited = worker.mixer().limited_frames();
    assert_eq!(limited, u64::from_le_bytes(count.try_into().unwrap()));
    assert!(limited > 0);
    let eof = worker
        .render(
            Some(MusicFrame::pcm(token, &[])),
            None,
            FRAMES as u64 * FRAME_MS,
        )
        .unwrap();
    assert_eq!(eof.audio, Audio::Idle);
    assert_eq!(eof.speech, Ok(false));
    println!(
        "{mode:?}: {FRAMES} frames, {spoken} with speech, {limited} limited, {} matching bytes",
        FRAMES * FRAME_BYTES
    );
}

#[test]
fn worker_output_matches_python_across_speech_and_music_controls() {
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/worker_reference.py");
    let plan = json!({"frames":FRAMES, "duck":DUCK, "volumes":VOLUMES, "speech":SPEECH});
    for (name, mode) in [
        ("truncate", Rounding::Truncate),
        ("audioop", Rounding::Audioop),
    ] {
        let result = process::Command::new("python3")
            .args(["-I", "-B"])
            .arg(&script)
            .arg(name)
            .arg(plan.to_string())
            .output()
            .expect("python3 is required for the worker comparison");
        if mode == Rounding::Audioop && result.status.code() == Some(77) {
            eprintln!("Python audioop unavailable, compared the fallback only");
            continue;
        }
        assert!(
            result.status.success(),
            "{}",
            String::from_utf8_lossy(&result.stderr)
        );
        compare(mode, &result.stdout);
    }
}
