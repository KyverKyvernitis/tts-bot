//! Exercise the worker boundary, independently of the pure DSP comparison.
use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    history::Track,
    mixer::{Mixer, PcmFrame, FRAME_BYTES},
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Scope},
    worker_mixer::{Audio, MusicFrame, SpeechFrame, WorkerMixer},
};

const SCOPE: Scope = Scope {
    bot_id: 11,
    guild_id: 22,
};
const SILENCE: PcmFrame = [0; FRAME_BYTES];
const SIGNAL: PcmFrame = [3; FRAME_BYTES];
const PACKET: &[u8] = &[0xf8, 0xff, 0xfe];

fn origin() -> Origin {
    Origin {
        worker_id: "worker".into(),
        generation: 4,
    }
}

fn session() -> (Playback, u64) {
    let mut state = Playback::default();
    assert!(state.claim(SCOPE, origin()));
    let history = state.music_mut(SCOPE, &origin()).unwrap();
    assert!(history.enqueue(Track::new("first", "synthetic", 1)));
    let token = history.playback_token();
    (state, token)
}

fn attach(state: &mut Playback) -> WorkerMixer<'_> {
    WorkerMixer::attach(state, SCOPE, &origin(), Mixer::new(1.0, 0.25)).unwrap()
}

fn reserve(state: &mut Playback) -> Command {
    let play = Command {
        scope: SCOPE,
        origin: origin(),
        command_id: "play".into(),
        tts_request_id: "request".into(),
        action: Action::Play {
            text: "synthetic".into(),
            engine: "test".into(),
            voice: "pt".into(),
            format: "pcm".into(),
            group: "g".into(),
            part: 1,
        },
        deadline_ms: 5000,
    };
    let queue = QueueState::default();
    state.observe_queue(SCOPE, queue).unwrap();
    assert_eq!(
        state.submit_via(&play, Wire::Current, Some(queue.admission(Some(3))), 0),
        Ok(Decision::Accepted)
    );
    state.synthesized(&play, "test", 0).unwrap();
    play
}

fn speech<'a>(play: &'a Command, index: u64, pcm: &'a [u8]) -> SpeechFrame<'a> {
    let snapshot = QueueState::default();
    SpeechFrame {
        play,
        index,
        pcm,
        admission: snapshot.admission(Some(3)),
        snapshot,
        volume: 1.0,
    }
}

fn packet(token: u64) -> MusicFrame<'static> {
    MusicFrame::pcm(token, &SILENCE).with_opus(PACKET, 64)
}

#[test]
fn never_opens_a_session_or_emits_from_a_retired_owner() {
    let mut state = Playback::default();
    assert!(matches!(
        WorkerMixer::attach(&mut state, SCOPE, &origin(), Mixer::new(1.0, 1.0)),
        Err(Reject::WrongOwner)
    ));
    assert!(state.music(SCOPE).is_none());
    let (mut state, token) = session();
    let mut worker = attach(&mut state);
    assert!(worker.playback().release(SCOPE, &origin()));
    assert!(worker.playback().claim(
        SCOPE,
        Origin {
            generation: 5,
            ..origin()
        }
    ));
    assert_eq!(
        worker.render(Some(packet(token)), None, 0).unwrap_err(),
        Reject::WrongOwner
    );
    assert_eq!(state.music(SCOPE).unwrap().position_ms(), 0);
}

#[test]
fn only_an_entire_reserved_frame_can_start_and_only_the_next_index_can_continue() {
    let (mut state, _) = session();
    let play = reserve(&mut state);
    let mut worker = attach(&mut state);
    for bytes in [&SIGNAL[..1920], &[0; FRAME_BYTES + 1][..]] {
        let out = worker
            .render(None, Some(speech(&play, 0, bytes)), 0)
            .unwrap();
        assert_eq!(out.speech, Err(Reject::Invalid));
        assert_eq!(out.audio, Audio::Idle);
    }
    assert_eq!(worker.playback().starts(&play), 0);
    assert_eq!(
        worker
            .render(None, Some(speech(&play, 0, &[])), 0)
            .unwrap()
            .speech,
        Err(Reject::Stale)
    );
    let first = worker
        .render(None, Some(speech(&play, 0, &SILENCE)), 20)
        .unwrap();
    assert_eq!(first.speech, Ok(true));
    assert_eq!(first.audio, Audio::Pcm(&SILENCE));

    let mut swapped = speech(&play, 1, &SIGNAL);
    swapped.admission.token = Some(4);
    for late in [
        swapped,
        speech(&play, 0, &SIGNAL),
        speech(&play, 2, &SIGNAL),
    ] {
        let out = worker.render(None, Some(late), 40).unwrap();
        assert_eq!(out.speech, Err(Reject::Stale));
        assert_eq!(out.audio, Audio::Idle);
    }
    assert_eq!(worker.render(None, None, 60).unwrap().audio, Audio::Idle);
    assert!(worker.playback().receipt(&play).is_none());
    let second = worker
        .render(None, Some(speech(&play, 1, &SIGNAL)), 80)
        .unwrap();
    assert_eq!(second.audio, Audio::Pcm(&SIGNAL));
    let end = worker
        .render(None, Some(speech(&play, 2, &[])), 100)
        .unwrap();
    assert_eq!(end.speech, Ok(false));
    assert_eq!(end.audio, Audio::Idle);
    assert_eq!(state.receipt(&play).unwrap().outcome, Outcome::Completed);
}

#[test]
fn an_expired_frame_cannot_be_relabelled_as_successful_eof() {
    let (mut state, token) = session();
    let play = reserve(&mut state);
    let mut worker = attach(&mut state);
    assert_eq!(
        worker
            .render(None, Some(speech(&play, 0, &SIGNAL)), 0)
            .unwrap()
            .speech,
        Ok(true)
    );
    for (at, pcm) in [(5000, &SIGNAL[..]), (5020, &[][..])] {
        let out = worker
            .render(Some(packet(token)), Some(speech(&play, 1, pcm)), at)
            .unwrap();
        assert_eq!(out.speech, Err(Reject::Expired));
        assert_eq!(out.audio, Audio::Pcm(&SILENCE));
    }
    assert!(state.receipt(&play).is_none());
    assert!(!state.can_retry(&play, 5020));
}

#[test]
fn restart_invalidates_the_live_reader_and_does_not_grant_a_new_start() {
    let (mut state, token) = session();
    let play = reserve(&mut state);
    let mut worker = attach(&mut state);
    worker.playback().restart_worker("unrelated").unwrap();
    assert_eq!(
        worker
            .render(None, Some(speech(&play, 0, &SIGNAL)), 0)
            .unwrap()
            .speech,
        Ok(true)
    );
    worker.playback().restart_worker("worker").unwrap();
    assert_eq!(
        worker
            .render(Some(packet(token)), Some(speech(&play, 1, &SIGNAL)), 20)
            .unwrap_err(),
        Reject::Stale
    );
    let mut fresh = attach(&mut state);
    for index in [0, 1] {
        assert_eq!(
            fresh
                .render(None, Some(speech(&play, index, &SIGNAL)), 40)
                .unwrap()
                .speech,
            Err(Reject::Stale)
        );
    }
    assert_eq!(state.receipt(&play).unwrap().outcome, Outcome::Unknown);
    assert_eq!(state.music(SCOPE).unwrap().position_ms(), 0);
}

#[test]
fn copy_checks_every_packet_and_latches_pcm_until_a_new_track() {
    for bad in [
        &[][..],
        &[0xf0],
        &[0xfb],
        &[0xfb, 0],
        &[0xf8; 161],
        &[0xf8; 1276],
    ] {
        let (mut state, token) = session();
        let mut worker = attach(&mut state);
        assert_eq!(
            worker.render(Some(packet(token)), None, 0).unwrap().audio,
            Audio::Opus(PACKET)
        );
        let limit = if bad.len() > 1275 { 600 } else { 64 };
        let rejected = packet(token).with_opus(bad, limit);
        assert_eq!(
            worker.render(Some(rejected), None, 20).unwrap().audio,
            Audio::Pcm(&SILENCE)
        );
        assert_eq!(
            worker.render(Some(packet(token)), None, 40).unwrap().audio,
            Audio::Pcm(&SILENCE)
        );
        let history = worker.playback().music_mut(SCOPE, &origin()).unwrap();
        assert_eq!(history.position_ms(), 60);
        assert!(history.enqueue(Track::new("next", "synthetic", 2)));
        assert!(history.skip());
        let next = history.playback_token();
        assert_eq!(
            worker.render(Some(packet(token)), None, 60).unwrap().audio,
            Audio::Idle
        );
        assert_eq!(
            worker.render(Some(packet(next)), None, 80).unwrap().audio,
            Audio::Opus(PACKET)
        );
        assert_eq!(state.music(SCOPE).unwrap().position_ms(), 20);
    }
}

#[test]
fn changed_gain_or_pause_blocks_copy_even_when_silence_stays_identical() {
    let (mut state, token) = session();
    let mut worker = attach(&mut state);
    worker.mixer().set_music_volume(0.5);
    assert_eq!(
        worker.render(Some(packet(token)), None, 0).unwrap().audio,
        Audio::Pcm(&SILENCE)
    );
    let (mut state, token) = session();
    let mut worker = attach(&mut state);
    for paused in [true, false] {
        let history = worker.playback().music_mut(SCOPE, &origin()).unwrap();
        assert_eq!(history.position_ms(), 0);
        assert!(history.update_playback(token, 0, paused));
        let expected = if paused {
            Audio::Idle
        } else {
            Audio::Pcm(&SILENCE)
        };
        assert_eq!(
            worker.render(Some(packet(token)), None, 20).unwrap().audio,
            expected
        );
    }
}

#[test]
fn reservation_latches_pcm_even_when_the_panel_revokes_it_at_the_first_read() {
    let (mut state, token) = session();
    let mut worker = attach(&mut state);
    assert_eq!(
        worker.render(Some(packet(token)), None, 0).unwrap().audio,
        Audio::Opus(PACKET)
    );
    let play = reserve(worker.playback());
    let mut input = speech(&play, 0, &SIGNAL);
    input.snapshot = QueueState {
        enabled: false,
        revision: 1,
        last_disabled: 1,
        generation: 0,
    };
    let cut = worker.render(Some(packet(token)), Some(input), 20).unwrap();
    assert_eq!(cut.speech, Err(Reject::Stale));
    assert_eq!(cut.audio, Audio::Pcm(&SILENCE));
    assert_eq!(
        worker.render(Some(packet(token)), None, 40).unwrap().audio,
        Audio::Pcm(&SILENCE)
    );
    assert_eq!(state.receipt(&play).unwrap().outcome, Outcome::Cancelled);
}

#[test]
fn music_eof_does_not_end_speech_or_start_a_new_track() {
    let (mut state, token) = session();
    let play = reserve(&mut state);
    let mut worker = attach(&mut state);
    let first = worker
        .render(Some(packet(token)), Some(speech(&play, 0, &SIGNAL)), 0)
        .unwrap();
    assert_eq!(first.audio, Audio::Pcm(&SIGNAL));
    let second = worker
        .render(
            Some(MusicFrame::pcm(token, &[])),
            Some(speech(&play, 1, &SIGNAL)),
            20,
        )
        .unwrap();
    assert_eq!(second.audio, Audio::Pcm(&SIGNAL));
    let end = worker
        .render(None, Some(speech(&play, 2, &[])), 40)
        .unwrap();
    assert_eq!(end.audio, Audio::Idle);
    assert!(state.music(SCOPE).unwrap().current().is_none());
    assert_eq!(state.music(SCOPE).unwrap().history_size(), 1);
    assert_eq!(state.receipt(&play).unwrap().outcome, Outcome::Completed);
}
