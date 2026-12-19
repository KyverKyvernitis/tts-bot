use osaka_music::{
    history::Track,
    playback::{Playback, Reject},
    protocol::{Action, Command, Origin, Scope},
};

const SCOPE: Scope = Scope {
    bot_id: 123456789012345680,
    guild_id: 123456789012345678,
};

fn phone() -> Origin {
    Origin {
        worker_id: "w1".into(),
        generation: 7,
    }
}
fn tracks() -> [Track; 2] {
    [Track::new("A", "same", 11), Track::new("B", "same", 22)]
}

#[test]
fn a_zero_from_before_skip_or_before_transfer_is_stale() {
    let mut model = Playback::default();
    assert!(model.claim(SCOPE, phone()));
    for track in tracks() {
        model.request_track(SCOPE, track).unwrap();
    }
    assert_eq!(model.deliver_music(SCOPE, &phone()), Ok(2));
    let before = model.history_cursor(SCOPE).unwrap();
    assert!(model.music_mut(SCOPE, &phone()).unwrap().skip());
    assert!(!model.receive_history(&before, Some(0)));
    let after = model.history_cursor(SCOPE).unwrap();
    assert!(model.receive_history(&after, None));
    assert!(model.music(SCOPE).unwrap().previous_available());
    let next = Origin {
        worker_id: "w2".into(),
        generation: 8,
    };
    assert!(model.release(SCOPE, &phone()));
    assert!(model.claim(SCOPE, next));
    assert!(!model.receive_history(&after, Some(0)));
    assert!(model.music(SCOPE).unwrap().previous_available());
    let current = model.history_cursor(SCOPE).unwrap();
    assert!(model.receive_history(&current, Some(0)));
    let music = model.music(SCOPE).unwrap();
    assert!(!music.previous_available());
    assert_eq!(music.current(), Some(&tracks()[1]));
}

#[test]
fn offline_occurrences_do_not_play_locally_and_stop_survives_reconnection() {
    for stop in [false, true] {
        let mut model = Playback::default();
        let [a, b] = tracks();
        assert_eq!(model.request_track(SCOPE, a.clone()), Ok(true));
        assert_eq!(model.request_track(SCOPE, b.clone()), Ok(true));
        assert_eq!(model.request_track(SCOPE, a.clone()), Ok(false));
        assert_eq!(
            model.request_track(SCOPE, Track::new("A", "same", 33)),
            Err(Reject::Conflict)
        );
        assert_eq!(model.pending_music(SCOPE), 2);
        assert_eq!(
            model.deliver_music(SCOPE, &phone()),
            Err(Reject::WrongOwner)
        );
        assert_eq!(model.owner(SCOPE), None);
        assert_eq!(model.music(SCOPE).unwrap().current(), None);
        if stop {
            model.stop_music(SCOPE);
        }
        model.restart().unwrap();
        assert_eq!(model.request_track(SCOPE, a.clone()), Ok(false));
        assert!(model.claim(SCOPE, phone()));
        assert_eq!(
            model.deliver_music(SCOPE, &phone()),
            Ok(if stop { 0 } else { 2 })
        );
        assert_eq!(model.deliver_music(SCOPE, &phone()), Ok(0));
        let music = model.music(SCOPE).unwrap();
        if stop {
            assert!(music.current().is_none() && music.queue().is_empty());
        } else {
            assert_eq!(music.current(), Some(&a));
            assert_eq!(music.queue().front(), Some(&b));
        }
    }
}

#[test]
fn unreachable_phone_cannot_run_an_existing_voice_request_or_revive_stopped_work() {
    let mut model = Playback::default();
    assert!(model.claim(SCOPE, phone()));
    model.lose_owner(SCOPE);
    for track in tracks() {
        model.request_track(SCOPE, track).unwrap();
    }
    assert_eq!(
        model.deliver_music(SCOPE, &phone()),
        Err(Reject::WrongOwner)
    );
    assert_eq!(model.pending_music(SCOPE), 2);
    model.stop_music(SCOPE);
    assert!(model.release(SCOPE, &phone()));
    let next = Origin {
        worker_id: "w2".into(),
        generation: 8,
    };
    assert!(model.claim(SCOPE, next.clone()));
    assert_eq!(model.deliver_music(SCOPE, &next), Ok(0));
    assert_eq!(model.music(SCOPE).unwrap().current(), None);
}

#[test]
fn cancelling_speech_preserves_the_track_position_pause_queue_and_previous() {
    let mut model = Playback::default();
    assert!(model.claim(SCOPE, phone()));
    let music = model.music_mut(SCOPE, &phone()).unwrap();
    for track in tracks() {
        assert!(music.enqueue(track));
    }
    assert!(music.enqueue(Track::new("C", "same", 33)));
    assert!(music.skip());
    assert!(music.update_playback(music.playback_token(), 12_000, true));
    let before = music.clone();
    let play = Command {
        scope: SCOPE,
        origin: phone(),
        command_id: "c1".into(),
        tts_request_id: "f1".into(),
        deadline_ms: 90_000,
        action: Action::Play {
            text: "A".into(),
            engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
            group: "a".into(),
            part: 1,
        },
    };
    model.submit(&play, 0).unwrap();
    assert_eq!(model.first_frame(&play, 1), Ok(true));
    let cancel = Command {
        action: Action::Cancel,
        command_id: "c2".into(),
        ..play
    };
    model.bind(SCOPE, "w2".into());
    model.submit(&cancel, 34_000).unwrap();
    model.acknowledge_cancel(&cancel).unwrap();
    assert_eq!(model.music(SCOPE), Some(&before));
    model.confirm_cancel(&cancel).unwrap();
    assert_eq!(model.music(SCOPE), Some(&before));
    assert!(model.music_mut(SCOPE, &phone()).unwrap().previous());
    assert_eq!(model.music(SCOPE).unwrap().current(), Some(&tracks()[0]));
}
