//! Synthetic PCM at the 04B/04C boundary. Verify the audio, including the
//! first frame after each interruption, independently of playback counters.
#[path = "mixer/support.rs"]
mod support;
use osaka_music::{
    compatibility::Wire,
    mixer::{Mixer, PcmFrame, FRAME_BYTES, FRAME_MS, SAMPLES_PER_CHANNEL, SAMPLE_RATE},
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome},
    worker_mixer::{Audio, MusicFrame, WorkerMixer},
};
use support::{music, overlay, pcm, setup, verify, BACK, FRAMES, ON, RESERVATION, SCOPE};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Event {
    Clear(u64),
    CutBeforeStart,
    Rebind,
    LostReply,
}

// 04B's signal stays below its 30,000 modulus for all 1,800 frames.
fn speech(i: i16) -> PcmFrame {
    pcm(|j| (1 + i + j, -(18 + 3 * i + 7 * j)))
}

fn at_thirty_seconds(state: &mut Playback, play: &Command, event: Event) {
    let mut retry = Command {
        command_id: "again".into(),
        ..play.clone()
    };
    match event {
        Event::Rebind => {
            assert!(state.bind(SCOPE, "w2".into()));
            let other = Origin {
                worker_id: "w2".into(),
                generation: 8,
            };
            assert!(!state.claim(SCOPE, other.clone()));
            retry.origin = other;
            assert_eq!(state.submit(&retry, 30_000), Err(Reject::WrongOwner));
            assert_eq!(state.preferred_worker(SCOPE), Some("w2"));
            assert_eq!(state.receipt(play), None);
        }
        Event::LostReply => {
            state.lose_response(play).unwrap();
            let pending = state.receipt(play).unwrap();
            assert_eq!(pending.outcome, Outcome::Unknown);
            assert_eq!(pending.first_frame_observed, Some(true));
            assert_eq!(state.submit(&retry, 30_000), Err(Reject::Conflict));
        }
        _ => return,
    }
    let saved = state.receipt(play).cloned();
    assert_eq!(
        state.submit_via(
            play,
            Wire::Current,
            Some(ON.admission(Some(RESERVATION))),
            30_000
        ),
        Ok(Decision::Replay(saved))
    );
    assert!(!state.can_retry(play, 30_000));
    assert_eq!(state.owner(SCOPE), Some(&play.origin));
    assert_eq!(state.active(SCOPE), Some(play.tts_request_id.as_str()));
    assert_eq!(state.starts(play), 1);
}

fn run(event: Event, expected: u64) {
    assert_eq!(
        (SAMPLE_RATE, SAMPLES_PER_CHANNEL, FRAME_BYTES, FRAME_MS),
        (48_000, 960, 3_840, 20)
    );
    let (mut state, play, token) = setup();
    let cancel = Command {
        command_id: "clear".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    let snapshot = if event == Event::CutBeforeStart {
        BACK
    } else {
        ON
    };
    let mut worker =
        WorkerMixer::attach(&mut state, SCOPE, &play.origin, Mixer::new(1.0, 1.0)).unwrap();
    let mut speech_frames = 0;
    for i in 0..FRAMES {
        let now = i * FRAME_MS;
        if event == Event::Clear(now) {
            assert_eq!(
                worker.playback().submit(&cancel, now),
                Ok(Decision::Accepted)
            );
        }
        if now == 30_000 {
            at_thirty_seconds(worker.playback(), &play, event);
        }
        let music = music(i as i16);
        // Attempt the pending frame at the barrier, then replay index zero.
        // A stale callback must leave the music sample-exact on every tick.
        let index = if i > expected { 0 } else { i };
        let voice = speech(index as i16);
        let result = worker
            .render(
                Some(MusicFrame::pcm(token, &music)),
                Some(overlay(&play, snapshot, index, &voice)),
                now,
            )
            .unwrap();
        verify(result.audio, i as i16, i < expected);
        if i < expected {
            assert_eq!(result.speech, Ok(true), "frame {i}");
            speech_frames += 1;
        } else {
            assert_eq!(result.speech, Err(Reject::Stale), "frame {i}");
        }
        let track = worker.playback().music(SCOPE).unwrap();
        assert_eq!(track.position_ms(), now + FRAME_MS);
        assert_eq!(track.playback_token(), token);
        if event == Event::Clear(now) {
            worker.playback().confirm_cancel(&cancel).unwrap();
        }
    }
    assert_eq!(speech_frames, expected);

    let end = FRAMES * FRAME_MS;
    if expected == FRAMES {
        let eof = worker
            .render(None, Some(overlay(&play, snapshot, FRAMES, &[])), end)
            .unwrap();
        assert_eq!(eof.speech, Ok(false));
        assert!(matches!(eof.audio, Audio::Idle));
    }
    let receipt = worker.playback().receipt(&play).unwrap().clone();
    assert_eq!(
        receipt.outcome,
        if expected == FRAMES {
            Outcome::Completed
        } else {
            Outcome::Cancelled
        }
    );
    assert_eq!(receipt.first_frame_observed, Some(expected != 0));
    assert_eq!(
        worker.playback().submit_via(
            &play,
            Wire::Current,
            Some(ON.admission(Some(RESERVATION))),
            end
        ),
        Ok(Decision::Replay(Some(receipt)))
    );
    let first = speech(0);
    let replay = worker
        .render(
            None,
            Some(overlay(&play, snapshot, 0, &first)),
            end + FRAME_MS,
        )
        .unwrap();
    assert_eq!(replay.speech, Err(Reject::Stale));
    assert!(matches!(replay.audio, Audio::Idle));
    assert_eq!(state.active(SCOPE), None);
    assert_eq!(state.owner(SCOPE), Some(&play.origin));
    assert_eq!(state.starts(&play), u32::from(expected != 0));
    assert!(!state.can_retry(&play, end));
    let music = state.music(SCOPE).unwrap();
    assert_eq!(music.playback_token(), token);
    assert_eq!(music.position_ms(), 36_000);
    assert_eq!(music.current().unwrap().queue_item_id, "track");
}

#[test]
fn clear_at_12_seconds_keeps_the_remaining_1200_music_frames() {
    run(Event::Clear(12_000), 600);
}

#[test]
fn clear_at_34_seconds_keeps_the_remaining_100_music_frames() {
    run(Event::Clear(34_000), 1_700);
}

#[test]
fn panel_cut_before_first_frame_keeps_all_music_and_suppresses_speech() {
    run(Event::CutBeforeStart, 0);
}

#[test]
fn rebind_does_not_transfer_or_restart_the_active_stream() {
    run(Event::Rebind, FRAMES);
}

#[test]
fn lost_reply_at_30_seconds_does_not_repeat_or_truncate_speech() {
    run(Event::LostReply, FRAMES);
}
