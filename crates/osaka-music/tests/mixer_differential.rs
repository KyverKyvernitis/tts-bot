//! Compare every byte with the unmodified phone mixer. Run with
//! cargo test --locked -p osaka-music --test mixer_differential -- --nocapture

use osaka_music::mixer::{Mixer, Overlay, PcmFrame, Rounding, FRAME_BYTES, FRAME_MS, SAMPLE_RATE};
use serde::Deserialize;
use std::{path::Path, process::Command};

#[derive(Deserialize)]
struct Reference {
    truncate: Vec<Trace>,
    audioop: Option<Vec<Trace>>,
}

#[derive(Deserialize)]
struct Trace {
    name: String,
    volume: f64,
    duck: f64,
    steps: Vec<Step>,
}

#[derive(Deserialize)]
struct Step {
    music: Vec<u8>,
    speech: Vec<(f64, Vec<u8>)>,
    change: Option<(f64, f64)>,
    expected: Vec<u8>,
    limited: u64,
}

fn check_frame(actual: &PcmFrame, expected: &[u8], context: &str) {
    assert_eq!(expected.len(), FRAME_BYTES, "{context}");
    if let Some(i) = actual.iter().zip(expected).position(|(a, b)| a != b) {
        let offset = i & !1;
        let sample = |pcm: &[u8]| i16::from_le_bytes([pcm[offset], pcm[offset + 1]]);
        panic!(
            "{context}, byte {i}, pair {}, channel {}: Rust {} != Python {}",
            i / 4,
            if i % 4 < 2 { 'L' } else { 'R' },
            sample(actual),
            sample(expected)
        );
    }
}

fn compare(traces: &[Trace], rounding: Rounding) {
    let mut frames = 0;
    for trace in traces {
        let mut mixer = Mixer::new(trace.volume, trace.duck).with_rounding(rounding);
        for (tick, step) in trace.steps.iter().enumerate() {
            if let Some((volume, duck)) = step.change {
                mixer.set_music_volume(volume);
                mixer.set_duck_factor(duck);
            }
            let music = (!step.music.is_empty()).then_some(step.music.as_slice());
            let speech: Vec<_> = step
                .speech
                .iter()
                .map(|(level, pcm)| Overlay::new(pcm, *level))
                .collect();
            let context = format!("{rounding:?} {}, tick {tick}", trace.name);
            let out = mixer.mix(music, &speech);
            assert_eq!(mixer.limited_frames(), step.limited, "{context}");
            if tick + 1 == trace.steps.len() {
                assert!(step.expected.is_empty() && out.is_none(), "{context} EOF");
                continue;
            }
            let frame = out.unwrap_or_else(|| panic!("{context} ended early"));
            check_frame(&frame, &step.expected, &context);
            frames += 1;

            // Explicit anchors from test_mixer_dsp.py, in addition to exact parity.
            if tick == 0 && matches!(trace.name.as_str(), "tts-200" | "sum") {
                for &[a, b, c, d] in frame.as_chunks::<4>().0 {
                    let left = i16::from_le_bytes([a, b]);
                    let right = i16::from_le_bytes([c, d]);
                    if trace.name == "tts-200" {
                        assert_eq!((left, right), (2000, -6000));
                    } else {
                        assert!((31995..=32000).contains(&left));
                        assert!((-32002..=-31995).contains(&right));
                        assert_eq!(mixer.limited_frames(), 1);
                    }
                }
            }
        }
    }
    assert_eq!((traces.len(), frames), (10, 140));
    println!(
        "{rounding:?}: {frames} frames, {} bytes matched",
        frames * FRAME_BYTES
    );
}

#[test]
fn pcm_and_limiter_match_the_phone_per_frame() {
    assert_eq!((SAMPLE_RATE, FRAME_MS, FRAME_BYTES), (48000, 20, 3840));
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/mixer_reference.py");
    let output = Command::new("python3")
        .args(["-I", "-B"])
        .arg(script)
        .output()
        .expect("python3 is required for the phone mixer comparison");
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let reference: Reference = serde_json::from_slice(&output.stdout).unwrap();
    compare(&reference.truncate, Rounding::Truncate);
    if let Some(native) = reference.audioop {
        compare(&native, Rounding::Audioop);
    } else {
        eprintln!("audioop unavailable in python3, compared the Python fallback only");
    }
}
