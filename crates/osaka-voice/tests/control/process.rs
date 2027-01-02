//! Cruzamento opcional com o executável de laboratório da #58. O núcleo
//! recebe somente controle. A verificação da captura ocorre após fechar o filho.
use crate::{
    control::{ControlError, VoiceControl},
    playback,
    support::{command, verify, FRAMES, RESERVATION},
    with_child, Link,
};
use osaka_music::{
    history::Track,
    mixer::{FRAME_BYTES, FRAME_MS},
    protocol::{Action, Outcome},
    worker::control::{Error, Operation, Request, Transport},
    worker_mixer::Audio,
};
use serde_json::Value;
use std::{env, fs, path::PathBuf, process::Command};

fn dir(name: &str) -> PathBuf {
    PathBuf::from(env::var_os("VOICE_CONTROL_LAB").unwrap()).join(name)
}

fn worker(name: &str, generation: u64) -> Command {
    let mut cmd = Command::new(env::var_os("MIXER_WORKER").unwrap());
    cmd.args([
        "--manual", "--bot", "41", "--guild", "42", "--worker", "w1", "--state",
    ])
    .arg(dir(name))
    .arg("--generation")
    .arg(generation.to_string());
    cmd
}

#[test]
fn five_lines_with_a_stop_before_the_first_callback() {
    let requests = include_bytes!("fixtures/requests.jsonl");
    let replies = include_bytes!("fixtures/replies.jsonl");
    with_child(worker("lines", 7).args(["--start-ms", "80"]), |pipe| {
        let mut count = 0;
        for (packet, expected) in requests
            .split_inclusive(|b| *b == 10)
            .zip(replies.split_inclusive(|b| *b == 10))
        {
            let response = pipe.exchange(packet.strip_suffix(b"\n").unwrap()).unwrap();
            let expected = expected.strip_suffix(b"\n").unwrap();
            if count < 3 {
                assert_eq!(response, expected);
            } else {
                // O processo já recolheu o leitor na consulta de 60 ms.
                // O par de referência posterga a confirmação até 80 ms.
                let mut proof: Value = serde_json::from_slice(expected).unwrap();
                proof["status"] = "ended".into();
                proof["receipt"]["outcome"] = "cancelled".into();
                proof["receipt"]["first_frame_observed"] = false.into();
                assert_eq!(response, serde_json::to_vec(&proof).unwrap());
            }
            count += 1;
        }
        assert_eq!(count, 5);
    });
}

fn trace(pipe: &mut Link, stop: u64) {
    let c = command();
    let p = playback(&c, RESERVATION);
    let mut core = VoiceControl::new(c.scope, c.origin.clone());
    let music = |id: &str, action| Request {
        scope: c.scope,
        origin: c.origin.clone(),
        command_id: id.into(),
        deadline_ms: c.deadline_ms,
        action,
    };
    let enqueue = Operation::Enqueue {
        track: Track::new("track", "synthetic", 12),
        voice_channel_id: 11,
    };
    assert_eq!(music("track", enqueue).send(pipe).unwrap()["ok"], true);
    core.intent(&p, &c, 0, pipe).unwrap();
    let now = stop * FRAME_MS;
    let mut lose_reply = |b: &[u8]| {
        pipe.exchange(b)?;
        Err(Error::LostReply)
    };
    let lost = if stop == FRAMES {
        core.query(&p, "q", c.deadline_ms, now, &mut lose_reply)
    } else {
        core.cancel(&p, "cut", c.deadline_ms, now, &mut lose_reply)
    };
    assert_eq!(lost, Err(ControlError::Transport(Error::LostReply)));
    assert!(core.blocked());
    if stop < FRAMES {
        let repeat = core
            .cancel(&p, "cut", c.deadline_ms, now, &mut |_: &[u8]| {
                panic!("segundo corte")
            })
            .unwrap();
        assert_eq!(repeat.outcome, Some(Outcome::Unknown));
    }
    let proof = core.query(&p, "q", c.deadline_ms, now + 1, pipe).unwrap();
    let expected = if stop == FRAMES {
        Outcome::Completed
    } else {
        Outcome::Cancelled
    };
    assert_eq!((proof.frames, proof.outcome), (stop, Some(expected)));
    assert!(!core.blocked());
    let status = music("status", Operation::Status)
        .send_at(pipe, FRAMES * FRAME_MS + 1)
        .unwrap();
    assert_eq!(status["position_ms"], FRAMES * FRAME_MS);
}

#[test]
fn receipts_match_every_captured_stereo_pair_after_lost_responses() {
    for stop in [0, 600, 1500, FRAMES] {
        let name = format!("trace-{stop}");
        let capture = dir(&name).join("capture");
        with_child(worker(&name, 7).arg("--capture").arg(&capture), |pipe| {
            trace(pipe, stop)
        });
        let pcm = fs::read(capture.join("41-42.pcm")).unwrap();
        assert_eq!(pcm.len(), FRAMES as usize * FRAME_BYTES);
        for (i, frame) in pcm.as_chunks::<FRAME_BYTES>().0.iter().enumerate() {
            verify(Audio::Pcm(frame), i as i16, (i as u64) < stop);
        }
        eprintln!("corte {stop}, {} bytes PCM conferidos", pcm.len());
    }
}

#[test]
fn refusal_before_admission_and_uncertainty_after_restart_are_distinct() {
    let mut play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    with_child(&mut worker("restart", 7), |pipe| {
        let mut bad = play.clone();
        if let Action::Play { engine, .. } = &mut bad.action {
            *engine = "other".into();
        }
        assert_eq!(
            core.intent(&p, &bad, 0, pipe),
            Err(ControlError::Refused("unsupported_source".into()))
        );
        assert!(!core.blocked());
        core.intent(&p, &play, 1, pipe).unwrap();
    });
    play.origin.generation += 1;
    assert_eq!(core.rebind(play.origin.clone()), Err(ControlError::Busy));
    with_child(&mut worker("restart", 8), |pipe| {
        let target = playback(&play, RESERVATION);
        let mut next = VoiceControl::new(play.scope, play.origin.clone());
        assert_eq!(
            next.intent(&target, &play, 0, pipe),
            Err(ControlError::Uncertain)
        );
        assert!(next.blocked());
        assert_eq!(next.state(&target).unwrap().outcome, Some(Outcome::Unknown));
    });
}
