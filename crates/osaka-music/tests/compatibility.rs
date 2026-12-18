use osaka_music::{
    compatibility::{check_task, Peer, Refusal, Transport, VoicePath, Wire},
    history::{History, Track},
    jobs::{Job, ReserveError},
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Scope},
};

const CURRENT: Peer = Peer::Current;
const NEW: Peer = Peer::Candidate {
    receipt_lookup: true,
};
const VERIFIED: VoicePath = VoicePath {
    controller: NEW,
    bridge: NEW,
    agent: NEW,
    online: true,
    audio_verified: true,
};

// Synthetic identity and absolute clock from the independent 03C cases.
fn commands() -> (Command, Command) {
    let play = Command {
        scope: Scope {
            bot_id: 123_456_789_012_345_680,
            guild_id: 123_456_789_012_345_678,
        },
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: "c1".into(),
        tts_request_id: "f1".into(),
        action: Action::Play {
            text: "A".into(),
            engine: "piper".into(),
            voice: "test".into(),
            format: "pcm".into(),
            group: "a".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    };
    let cancel = Command {
        command_id: "c2".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    (play, cancel)
}

#[test]
fn five_advertised_tts_jobs_have_only_a_direct_handler() {
    for name in [
        "tts_agent_status",
        "tts_agent_synthesize",
        "tts_synthesize_benchmark",
        "tts_cache_lookup",
        "tts_cache_store",
    ] {
        assert_eq!(check_task(Transport::Direct, name), Ok(()), "{name}");
        assert_eq!(
            Job::new("J", name, 240, 2),
            Err(ReserveError::Unsupported(Refusal::MissingJobHandler)),
            "{name}"
        );
    }
}

#[test]
fn transport_requires_both_advertisement_and_dispatch() {
    for transport in [Transport::Direct, Transport::Queue] {
        assert_eq!(check_task(transport, "ping"), Ok(()));
        assert_eq!(check_task(transport, " media-probe "), Ok(()));
        for task in [
            "unknown",
            "tts_synthesize_piper",
            "tts_android_voices",
            "tts_atts_voices",
            "android_tts_voices",
        ] {
            assert_eq!(check_task(transport, task), Err(Refusal::UnadvertisedTask));
        }
    }
    // An existing-voice request must never fall through to a generic command.
    for task in [
        "music_agent_status",
        "music_agent_command",
        "voice_agent_play_tts_existing",
        "voice_agent_cancel_tts_existing",
    ] {
        assert_eq!(check_task(Transport::Direct, task), Ok(()));
        assert_eq!(check_task(Transport::Queue, task), Err(Refusal::DirectOnly));
    }
}

#[test]
fn eight_controller_bridge_agent_versions_keep_common_operations() {
    let (play, cancel) = commands();
    let query = Action::Query {
        target_command_id: play.command_id.clone(),
    };
    for (controller, bridge, agent, wire) in [
        (CURRENT, CURRENT, CURRENT, Wire::Current),
        (NEW, CURRENT, CURRENT, Wire::Current),
        (CURRENT, NEW, CURRENT, Wire::Current),
        (CURRENT, CURRENT, NEW, Wire::Current),
        (NEW, NEW, CURRENT, Wire::Current),
        (NEW, CURRENT, NEW, Wire::Current),
        (CURRENT, NEW, NEW, Wire::Current),
        (NEW, NEW, NEW, Wire::V1),
    ] {
        let path = VoicePath {
            controller,
            bridge,
            agent,
            ..VERIFIED
        };
        for action in [&play.action, &cancel.action] {
            assert_eq!(
                path.check_command(Transport::Direct, action),
                Ok(wire),
                "{path:?}"
            );
        }
        let expected = match wire {
            Wire::Current => Err(Refusal::UnsupportedExtension),
            Wire::V1 => Ok(Wire::V1),
        };
        assert_eq!(
            path.check_command(Transport::Direct, &query),
            expected,
            "{path:?}"
        );
        assert_eq!(
            path.check_command(Transport::Queue, &query),
            Err(Refusal::DirectOnly)
        );
    }
}

#[test]
fn candidate_versions_alone_cannot_authorize_an_extension() {
    let unverified = Peer::Candidate {
        receipt_lookup: false,
    };
    let query = Action::Query {
        target_command_id: "c1".into(),
    };
    for path in [
        VoicePath {
            controller: unverified,
            ..VERIFIED
        },
        VoicePath {
            bridge: unverified,
            ..VERIFIED
        },
        VoicePath {
            agent: unverified,
            ..VERIFIED
        },
        VoicePath {
            audio_verified: false,
            ..VERIFIED
        },
    ] {
        assert_eq!(
            path.check_command(Transport::Direct, &query),
            Err(Refusal::UnsupportedExtension)
        );
    }
}

#[test]
fn cancel_before_play_survives_restart_and_the_old_sixty_second_window() {
    let (play, cancel) = commands();
    let mut state = Playback::default();
    assert!(state.claim(play.scope, play.origin.clone()));
    assert_eq!(state.submit(&cancel, 0), Ok(Decision::Accepted));
    state.confirm_cancel(&cancel).unwrap();
    state.restart().unwrap(); // 20_000 ms, journal retained

    // At 61 s the request is still valid for 29 s, but c2 has cancelled f1.
    assert_eq!(play.transport_timeout_ms(61_000), Some(29_000));
    assert_eq!(state.submit(&play, 61_000), Ok(Decision::Cancelled));
    assert_eq!(state.first_frame(&play, 61_001), Err(Reject::Stale));
    let receipt = state.receipt(&play).unwrap();
    assert_eq!(receipt.outcome, Outcome::Cancelled);
    assert_eq!(receipt.first_frame_observed, Some(false));
    assert_eq!(state.starts(&play), 0);
    assert_eq!(state.active(play.scope), None);
    assert!(!state.can_retry(&play, 61_002));
}

#[test]
fn clear_at_34s_targets_the_original_worker_despite_rebinding() {
    let (play, cancel) = commands();
    let mut state = Playback::default();
    assert!(state.claim(play.scope, play.origin.clone()));
    assert_eq!(state.submit(&play, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&play, 0), Ok(true));
    state.bind(play.scope, "w2".into()); // 33_000 ms, preference only
    assert_eq!(state.preferred_worker(play.scope), Some("w2"));
    assert_eq!(state.owner(play.scope), Some(&play.origin));

    let wrong = Command {
        origin: Origin {
            worker_id: "w2".into(),
            generation: 7,
        },
        ..cancel.clone()
    };
    let offline = VoicePath {
        online: false,
        ..VERIFIED
    };
    assert_eq!(
        offline.check_command(Transport::Direct, &cancel.action),
        Err(Refusal::Offline)
    );
    assert!(!state.claim(play.scope, wrong.origin.clone()));
    assert_eq!(state.submit(&wrong, 34_000), Err(Reject::WrongOwner));
    assert_eq!(state.active(play.scope), Some("f1"));
    assert_eq!(state.submit(&cancel, 34_000), Ok(Decision::Accepted));
    assert_eq!(state.confirm_cancel(&wrong), Err(Reject::Stale));
    assert_eq!(state.active(play.scope), Some("f1"));
    state.confirm_cancel(&cancel).unwrap(); // 34_001 ms
    let receipt = state.receipt(&play).unwrap();
    assert_eq!(receipt.worker_id, "w1");
    assert_eq!(receipt.generation, 7);
    assert_eq!(receipt.outcome, Outcome::Cancelled);
    assert_eq!(state.active(play.scope), None);
    assert_eq!(state.owner(play.scope), Some(&play.origin));
    assert_eq!(state.starts(&play), 1);
}

#[test]
fn confirmed_empty_remote_history_overrides_a_nonempty_local_mirror() {
    let mut history = History::default();
    let a = Track::new("occ-a", "https://example.test/track", 11);
    let b = Track::new("occ-b", "https://example.test/track", 22);
    let c = Track::new("occ-c", "https://example.test/other", 33);
    assert!(history.enqueue(a));
    assert!(history.enqueue(b.clone()));
    assert!(history.enqueue(c.clone()));
    assert!(history.skip());
    let token = history.playback_token();
    assert!(history.update_playback(token, 9_000, true));
    assert!(history.observe_remote_size(token, None));
    assert!(history.previous_available());
    assert_eq!(history.history_size(), 1);

    assert!(history.observe_remote_size(token, Some(0)));
    assert!(!history.previous_available());
    assert!(!history.previous());
    assert_eq!(history.history_size(), 0);
    assert_eq!(history.current(), Some(&b));
    assert_eq!(history.queue().front(), Some(&c));
    assert_eq!(history.playback_token(), token);
    assert_eq!(history.position_ms(), 9_000);
    assert!(history.paused());
}
