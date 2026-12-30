//! Optional combined lab. Build with the 04B sources as described in README.md.
//! Keep the workspace's dependency graph and both packages' manifests intact.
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
mod support;

use osaka_music::{
    mixer::{Mixer, FRAME_MS},
    playback::Decision,
    protocol::{Action, Command, Outcome},
    worker_mixer::{Audio, MusicFrame, WorkerMixer},
};
use osaka_voice::{pcm::PcmEvent, Play, Playback, Session, Terminal, VoiceConsumer};
use serde_json::json;
use support::{music, overlay, setup, verify, BACK, FRAMES, ON, RESERVATION, SCOPE};
use tts_policy::pending::Entry;

fn run(stop: u64) {
    let (mut state, play, token) = setup();
    let mut worker =
        WorkerMixer::attach(&mut state, SCOPE, &play.origin, Mixer::new(1.0, 1.0)).unwrap();
    let cancel = Command {
        command_id: "clear".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    let mut voice = VoiceConsumer::new(4).unwrap();
    let guild = SCOPE.guild_id.to_string().parse().unwrap();
    let record = |rev, cut| {
        json!({
            "guild_id": guild, "type":"guild", "dashboard_revision":rev,
            "dashboard_section_revisions":{"tts":rev}, "dashboard_changed_sections":["tts"],
            "tts_enabled":true, "tts_last_disabled_revision":cut
        })
    };
    voice
        .observe_records(guild, [record(ON.revision, ON.last_disabled)])
        .unwrap();
    let entry = Entry {
        token: RESERVATION,
        group: "f".into(),
        signature: "test".into(),
    };
    assert!(voice.admit(guild, vec![entry]).unwrap().accepted);
    let r = voice.reserve(guild).unwrap();
    let stamp = voice.queue(guild).unwrap().stamp(r.token()).unwrap();
    assert_eq!(
        (stamp.admission_revision, stamp.queue_generation),
        (ON.revision, ON.generation)
    );
    let origin = Playback {
        guild_id: guild,
        session: Session {
            bot_id: SCOPE.bot_id,
            worker_id: play.origin.worker_id.clone(),
            generation: play.origin.generation,
        },
        play: Play {
            token: r.token(),
            command_id: play.command_id.clone(),
            tts_request_id: play.tts_request_id.clone(),
        },
    };
    let reader = native::source(FRAMES as usize);
    let mut exec = voice
        .prepare_pcm(r, origin.clone(), reader.clone(), Some(FRAMES as usize))
        .unwrap();
    assert_eq!(
        exec.consume(&mut voice, |_| panic!("delivery before read")),
        PcmEvent::Pending
    );
    for i in 0..FRAMES {
        let now = i * FRAME_MS;
        // Force a prefetched frame at the barrier. Only consume can deliver it.
        exec.read();
        if i == stop {
            if i == 0 {
                voice
                    .observe_records(guild, [record(BACK.revision, BACK.last_disabled)])
                    .unwrap();
                assert_eq!(
                    worker.playback().observe_queue(SCOPE, BACK).unwrap(),
                    Some(play.command_id.clone())
                );
            } else {
                let (cut, changed) = voice.clear(guild, &cancel.command_id).unwrap();
                assert!(changed && !cut.confirmed);
                assert_eq!(cut.target.as_ref(), Some(&origin));
                assert_eq!(
                    worker.playback().submit(&cancel, now),
                    Ok(Decision::Accepted)
                );
                voice
                    .ack_cancel(guild, &cancel.command_id, &origin)
                    .unwrap();
                worker.playback().acknowledge_cancel(&cancel).unwrap();
            }
        }

        let track = music(i as i16);
        let frame = Some(MusicFrame::pcm(token, &track));
        let index = exec.frames() as u64;
        let mut delivered = false;
        let event = exec.consume(&mut voice, |pcm| {
            assert!(i < stop);
            let out = worker
                .render(frame, Some(overlay(&play, ON, index, pcm)), now)
                .unwrap();
            assert_eq!(out.speech, Ok(true));
            verify(out.audio, i as i16, true);
            delivered = true;
        });
        assert_eq!(delivered, i < stop);
        if delivered {
            assert_eq!(event, PcmEvent::Frame(i as usize));
        } else {
            assert_eq!(event, PcmEvent::Ended(Terminal::Cancelled));
            let out = worker.render(frame, None, now).unwrap();
            verify(out.audio, i as i16, false);
            if i == stop && i > 0 {
                if now == 30_000 {
                    // Delivery of the first confirmation is lost. Reconcile
                    // by querying the original executor, never replaying PCM.
                    drop(exec.confirm(&mut voice, &cancel.command_id).unwrap());
                }
                let (proof, changed) = exec.confirm(&mut voice, &cancel.command_id).unwrap();
                assert_eq!(changed, now != 30_000);
                assert!(proof.confirmed && proof.outcome == Some(Terminal::Cancelled));
                worker.playback().confirm_cancel(&cancel).unwrap();
            }
        }
    }
    if stop == FRAMES {
        exec.read();
        assert_eq!(
            exec.consume(&mut voice, |_| panic!("extra frame")),
            PcmEvent::Ended(Terminal::Completed)
        );
        let eof = worker
            .render(
                None,
                Some(overlay(&play, ON, FRAMES, &[])),
                FRAMES * FRAME_MS,
            )
            .unwrap();
        assert_eq!(eof.audio, Audio::Idle);
    }
    let result = if stop == FRAMES {
        Outcome::Completed
    } else {
        Outcome::Cancelled
    };
    assert_eq!(state.receipt(&play).unwrap().outcome, result);
    assert_eq!(state.starts(&play), u32::from(stop > 0));
    assert_eq!(state.music(SCOPE).unwrap().position_ms(), FRAMES * FRAME_MS);
    assert_eq!(exec.frames() as u64, stop);
    assert!(reader.snapshot().reaped);
}

#[test]
fn paired_prefetched_panel_cut() {
    run(0);
}

#[test]
fn paired_clear_at_12s() {
    run(600);
}

#[test]
fn paired_clear_and_lost_confirmation_at_30s() {
    run(1500);
}

#[test]
fn paired_clear_at_34s() {
    run(1700);
}

#[test]
fn paired_normal_eof() {
    run(FRAMES);
}
