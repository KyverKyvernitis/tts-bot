//! Isolated render cost, including the local playback checks. No audio device.
use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    history::Track,
    mixer::{Mixer, PcmFrame, FRAME_BYTES, FRAME_MS},
    playback::Playback,
    protocol::{Action, Command, Origin, Scope},
    worker_mixer::{Audio, MusicFrame, SpeechFrame, WorkerMixer},
};
use std::{hint::black_box, time::Instant};

const WARMUP: u64 = 500;
const FRAMES: u64 = 1800;

fn signal(left: i16, right: i16) -> PcmFrame {
    let mut frame = [0; FRAME_BYTES];
    for pair in frame.as_chunks_mut::<4>().0 {
        pair[..2].copy_from_slice(&left.to_le_bytes());
        pair[2..].copy_from_slice(&right.to_le_bytes());
    }
    frame
}

fn measure(name: &str, voice_level: Option<f64>) {
    let play = Command {
        scope: Scope {
            bot_id: 1,
            guild_id: 2,
        },
        origin: Origin {
            worker_id: "local".into(),
            generation: 1,
        },
        command_id: "play".into(),
        tts_request_id: "speech".into(),
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "group".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    };
    let mut playback = Playback::default();
    assert!(playback.claim(play.scope, play.origin.clone()));
    let history = playback.music_mut(play.scope, &play.origin).unwrap();
    assert!(history.enqueue(Track::new("track", "synthetic", 1)));
    let token = history.playback_token();
    let snapshot = QueueState::default();
    let admission = snapshot.admission(Some(1));
    if voice_level.is_some() {
        playback.observe_queue(play.scope, snapshot).unwrap();
        playback
            .submit_via(&play, Wire::Current, Some(admission), 0)
            .unwrap();
        playback.synthesized(&play, "test", 0).unwrap();
    }
    let mut worker = WorkerMixer::attach(
        &mut playback,
        play.scope,
        &play.origin,
        Mixer::new(0.8, 0.25),
    )
    .unwrap();
    let music = signal(12345, -23456);
    let voice = signal(-18901, 20879);
    let mut costs = Vec::with_capacity(FRAMES as usize);
    for index in 0..WARMUP + FRAMES {
        let track = MusicFrame::pcm(token, black_box(&music));
        let speech = voice_level.map(|volume| SpeechFrame {
            play: &play,
            admission,
            snapshot,
            index,
            pcm: black_box(&voice),
            volume,
        });
        let start = Instant::now();
        let out = worker
            .render(Some(track), speech, index * FRAME_MS)
            .unwrap();
        black_box(&out.audio);
        let us = start.elapsed().as_secs_f64() * 1e6;
        assert_eq!(out.speech, Ok(voice_level.is_some()));
        assert!(matches!(out.audio, Audio::Pcm(_)));
        if index >= WARMUP {
            costs.push(us);
        }
    }
    costs.sort_unstable_by(f64::total_cmp);
    let percentile = |p: usize| costs[(p * costs.len()).div_ceil(100) - 1];
    println!(
        "{name}: mean {:.3} us, p50 {:.3}, p95 {:.3}, p99 {:.3}",
        costs.iter().sum::<f64>() / costs.len() as f64,
        percentile(50),
        percentile(95),
        percentile(99)
    );
}

fn main() {
    println!("WorkerMixer::render | {WARMUP} warmup + {FRAMES} measured frames per case");
    measure("music", None);
    measure("music + speech", Some(1.0));
    measure("music + speech, limited", Some(2.0));
}
