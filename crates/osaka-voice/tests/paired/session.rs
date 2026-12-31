//! #57. Reutiliza o mixer e o verificador estéreo da #50. O transporte de
//! controle é local. A barreira de dados separa o tempo de leitura do tick.
#![forbid(unsafe_code)]

#[rustfmt::skip]
#[path = "../../../../src/replay.rs"]
pub mod replay;
#[rustfmt::skip]
#[path = "../../../../src/source.rs"]
pub mod source;
#[rustfmt::skip]
#[path = "../pcm/native.rs"]
mod native;
#[rustfmt::skip]
#[path = "../../../osaka-music/tests/mixer/support.rs"]
mod support;

use osaka_music::{
    mixer::{Mixer, FRAME_MS},
    playback::Decision,
    protocol::{Action, Command, Outcome},
    worker_mixer::{Audio, MusicFrame, WorkerMixer},
};
use osaka_voice::{pcm::PcmEvent, session::VoiceSession, Play, Playback, Session, Terminal};
use serde_json::json;
use std::time::{Duration, Instant};
use support::{music, overlay, setup, verify, BACK, FRAMES, ON, RESERVATION, SCOPE};
use tts_policy::pending::Entry;

const TIMEOUT: Duration = Duration::from_secs(5);

#[test]
fn session_keeps_one_music_output_across_cuts_reconnect_and_eof() {
    let mut times = Vec::new();
    for stop in [0, 600, 1500, 1700, FRAMES] {
        trace(stop, &mut times);
    }
    times.sort_unstable();
    eprintln!(
        "{} ticks, p50 {:?}, p95 {:?}",
        times.len(),
        times[times.len() / 2],
        times[times.len() * 95 / 100]
    );
}

fn trace(stop: u64, times: &mut Vec<Duration>) {
    let (mut state, play, token) = setup();
    let mut mixer =
        WorkerMixer::attach(&mut state, SCOPE, &play.origin, Mixer::new(1.0, 1.0)).unwrap();
    let cancel = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    let id = SCOPE.guild_id.to_string().parse().unwrap();
    let s = Session {
        bot_id: SCOPE.bot_id,
        worker_id: play.origin.worker_id.clone(),
        generation: play.origin.generation,
    };
    let p = Playback {
        guild_id: id,
        session: s.clone(),
        play: Play {
            token: RESERVATION,
            command_id: play.command_id.clone(),
            tts_request_id: play.tts_request_id.clone(),
        },
    };
    let record = |rev, cut| {
        json!({
            "type":"guild", "guild_id":id, "dashboard_revision":rev,
            "dashboard_section_revisions":{"tts":rev}, "dashboard_changed_sections":["tts"],
            "tts_enabled":true, "tts_last_disabled_revision":cut
        })
    };
    let mut voice = VoiceSession::new(id, s.clone(), 4).unwrap();
    voice
        .observe_records(&s, [record(ON.revision, ON.last_disabled)])
        .unwrap();
    let entry = Entry {
        token: RESERVATION,
        group: "f".into(),
        signature: "sample".into(),
    };
    assert!(voice.admit(&s, vec![entry]).unwrap().accepted);
    let expected = Some(FRAMES as usize);
    let reader = native::source(FRAMES as usize);
    let (receipt, new) = voice
        .prepare(p.clone(), expected, || reader.clone())
        .unwrap();
    assert!(new && receipt.frames == 0 && receipt.terminal.is_none());
    let mut delivered = 0;
    for i in 0..FRAMES {
        let now = i * FRAME_MS;
        if i <= stop {
            assert!(voice.wait_ready(&p, TIMEOUT).unwrap());
        }
        if i == 300 && i < stop {
            // Restauração do controle na mesma geração entre dois quadros.
            voice.rebind(s.clone()).unwrap();
            let (r, fresh) = voice
                .prepare(p.clone(), expected, || panic!("segundo leitor"))
                .unwrap();
            assert!(!fresh && r.frames == 300);
        }
        if i == stop {
            if i == 0 {
                voice
                    .observe_records(&s, [record(BACK.revision, BACK.last_disabled)])
                    .unwrap();
                assert_eq!(
                    mixer.playback().observe_queue(SCOPE, BACK).unwrap(),
                    Some(play.command_id.clone())
                );
            } else {
                let (cut, fresh) = voice.clear(&s, "cut").unwrap();
                assert!(fresh && !cut.confirmed);
                assert_eq!(voice.clear(&s, "cut").unwrap(), (cut, false));
                assert_eq!(
                    mixer.playback().submit(&cancel, now),
                    Ok(Decision::Accepted)
                );
                let (ack, _) = voice.ack_cancel("cut", &p).unwrap();
                assert!(ack.acknowledged && !ack.confirmed);
                mixer.playback().acknowledge_cancel(&cancel).unwrap();
                assert!(voice.confirm_cancel("cut", &p).is_err());
            }
        }
        let track = music(i as i16);
        let frame = Some(MusicFrame::pcm(token, &track));
        let start = Instant::now();
        let result = voice
            .consume(&p, |pcm| {
                assert!(i < stop);
                let out = mixer
                    .render(frame, Some(overlay(&play, ON, delivered, pcm)), now)
                    .unwrap();
                times.push(start.elapsed());
                assert_eq!(out.speech, Ok(true));
                verify(out.audio, i as i16, true);
                delivered += 1;
            })
            .unwrap();
        if i < stop {
            assert_eq!(result, PcmEvent::Frame(i as usize));
        } else {
            assert_eq!(result, PcmEvent::Ended(Terminal::Cancelled));
            let out = mixer.render(frame, None, now).unwrap();
            times.push(start.elapsed());
            verify(out.audio, i as i16, false);
            if i == stop && i > 0 {
                if i == 1500 {
                    drop(voice.confirm_cancel("cut", &p).unwrap());
                    assert!(voice.cancellation(&s, "cut").unwrap().confirmed);
                }
                let (proof, changed) = voice.confirm_cancel("cut", &p).unwrap();
                assert!(proof.confirmed && changed == (i != 1500));
                mixer.playback().confirm_cancel(&cancel).unwrap();
            }
        }
    }
    let (terminal, outcome) = if stop == FRAMES {
        assert!(voice.wait_ready(&p, TIMEOUT).unwrap());
        assert_eq!(
            voice.consume(&p, |_| panic!("quadro extra")).unwrap(),
            PcmEvent::Ended(Terminal::Completed)
        );
        let eof = mixer
            .render(
                None,
                Some(overlay(&play, ON, FRAMES, &[])),
                FRAMES * FRAME_MS,
            )
            .unwrap();
        assert_eq!(eof.audio, Audio::Idle);
        (Terminal::Completed, Outcome::Completed)
    } else {
        (Terminal::Cancelled, Outcome::Cancelled)
    };
    let observed = voice.receipt(&p).unwrap();
    assert_eq!(observed.terminal, Some(terminal));
    assert_eq!(observed.frames as u64, stop);
    assert_eq!(delivered, stop);
    assert_eq!(state.receipt(&play).unwrap().outcome, outcome);
    assert_eq!(state.starts(&play), u32::from(stop > 0));
    assert_eq!(state.music(SCOPE).unwrap().position_ms(), FRAMES * FRAME_MS);
    assert!(reader.snapshot().reaped);
    eprintln!("corte/EOF {stop}, TTS {delivered}, música {FRAMES}, {terminal:?}");
}
