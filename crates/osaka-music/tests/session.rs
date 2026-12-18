use osaka_music::{
    playback::Playback,
    protocol::{Origin, Scope},
    session::{
        Admission, Attempt, AuthorizedOpening, Lobby,
        LobbySound::{Reload, Spin},
        LocalVoice::{self, *},
        Opening, Snapshot,
    },
};

// Same synthetic Identity and distinct text/voice channels as 03A's
// buckshot.rs. All events originate from an authorized Discord dispatch.
const SCOPE: Scope = Scope {
    bot_id: 10,
    guild_id: 123_456_789_012_345_678,
};
const SPIN: Opening = Opening::Spin { generation: 7 };
const RELOAD: Opening = Opening::Reload { generation: 7 };

fn intent(event_id: u64, opening: Opening) -> AuthorizedOpening {
    AuthorizedOpening {
        scope: SCOPE,
        event_id,
        actor_id: 30,
        channel_id: 20,
        voice_channel_id: 40,
        deadline_ms: 1_000,
        opening_id: event_id,
        attempt_id: event_id - 99,
        opening,
    }
}

fn call(generation: u64) -> Snapshot {
    Snapshot {
        admitting: true,
        host_id: 30,
        host_channel: Some(40),
        voice: Idle {
            channel_id: 40,
            generation,
        },
    }
}

#[test]
fn only_a_fresh_refusal_proves_failure_to_the_dispatcher() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    let busy = Snapshot {
        voice: Busy,
        ..call(7)
    };
    let first = intent(100, SPIN);
    let expected = Attempt {
        scope: SCOPE,
        event_id: 100,
        channel_id: 40,
        generation: 7,
        attempt_id: 1,
        sound: Spin,
    };
    assert_eq!(
        lobby.admit(&playback, first, &busy, 0),
        Admission::RefusedBeforePacket(expected)
    );
    assert!(!lobby.first_packet(expected));
    assert_eq!(
        lobby.admit(&playback, first, &call(7), 1),
        Admission::Ignored
    );
    let next = AuthorizedOpening {
        attempt_id: 57,
        ..intent(101, SPIN)
    };
    let Admission::Play(pending) = lobby.admit(&playback, next, &call(7), 2) else {
        panic!("expected a new spin");
    };
    assert_eq!(pending.attempt_id, 57);
    assert_eq!(pending.event_id, 101);
    assert_eq!(lobby.admit(&playback, next, &busy, 3), Admission::Ignored);
    assert!(!lobby.failed_before_packet(expected));
    assert!(lobby.first_packet(pending));
}

#[test]
fn invalid_dispatch_identity_does_not_install_a_pending_source() {
    let playback = Playback::default();
    let first = intent(100, SPIN);
    for invalid in [
        AuthorizedOpening {
            opening_id: 101,
            ..first
        },
        AuthorizedOpening {
            attempt_id: 0,
            ..first
        },
        AuthorizedOpening {
            actor_id: 0,
            ..first
        },
        AuthorizedOpening {
            channel_id: 0,
            ..first
        },
        AuthorizedOpening {
            opening: Opening::Spin { generation: 0 },
            ..first
        },
    ] {
        let mut lobby = Lobby::default();
        assert_eq!(
            lobby.admit(&playback, invalid, &call(7), 0),
            Admission::Ignored
        );
        assert_eq!(
            lobby.admit(&playback, first, &call(7), 1),
            Admission::Ignored
        );
        assert!(lobby
            .decide(&playback, intent(101, SPIN), &call(7), 2)
            .is_some());
    }
}

#[test]
fn each_opening_emits_once_and_pending_effects_do_not_queue() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    let idle = call(7);
    let first = intent(100, SPIN);
    let spin = lobby.decide(&playback, first, &idle, 0).unwrap();
    assert_eq!(spin.sound, Spin);
    assert_eq!(spin.event_id, first.event_id);
    assert_eq!(spin.attempt_id, first.attempt_id);
    assert_eq!(spin.channel_id, first.voice_channel_id);
    assert_eq!(spin.generation, 7);

    // Neither a redelivery nor another opening can race the pending spin.
    assert_eq!(lobby.decide(&playback, first, &idle, 1), None);
    let changed_attempt = AuthorizedOpening {
        attempt_id: 2,
        ..first
    };
    assert_eq!(lobby.decide(&playback, changed_attempt, &idle, 1), None);
    assert_eq!(lobby.decide(&playback, intent(101, SPIN), &idle, 2), None);
    assert_eq!(lobby.decide(&playback, intent(102, RELOAD), &idle, 3), None);
    assert!(lobby.first_packet(spin));
    assert!(!lobby.first_packet(spin));
    assert!(!lobby.failed_before_packet(spin));
    assert_eq!(lobby.decide(&playback, intent(102, RELOAD), &idle, 4), None);
    assert_eq!(lobby.decide(&playback, intent(100, RELOAD), &idle, 4), None);
    assert_eq!(lobby.decide(&playback, intent(103, SPIN), &idle, 5), None);

    let next = intent(104, RELOAD);
    let reload = lobby.decide(&playback, next, &idle, 6).unwrap();
    assert_eq!(reload.sound, Reload);
    assert_eq!(lobby.decide(&playback, next, &idle, 7), None);
    assert_eq!(lobby.decide(&playback, intent(105, RELOAD), &idle, 8), None);
    assert!(lobby.first_packet(reload));
    assert_eq!(lobby.decide(&playback, next, &idle, 9), None);
    let changed_attempt = AuthorizedOpening {
        attempt_id: 99,
        ..next
    };
    assert_eq!(lobby.decide(&playback, changed_attempt, &idle, 9), None);
    assert_eq!(
        lobby.decide(&playback, intent(105, RELOAD), &idle, 10),
        None
    );
    let again = lobby
        .decide(&playback, intent(106, RELOAD), &idle, 11)
        .unwrap();
    assert_eq!(again.sound, Reload);
    assert!(!lobby.failed_before_packet(reload));
    assert!(lobby.failed_before_packet(again));
    // The original spin packet is still evidence after a failed reload.
    assert_eq!(lobby.decide(&playback, intent(107, SPIN), &idle, 12), None);
    assert_eq!(
        lobby
            .decide(&playback, intent(108, RELOAD), &idle, 13)
            .unwrap()
            .sound,
        Reload
    );
}

#[test]
fn proven_failure_permits_a_new_event_but_never_revives_the_old_one() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    let first = intent(100, SPIN);
    let old = lobby.decide(&playback, first, &call(7), 0).unwrap();
    assert!(lobby.failed_before_packet(old));
    assert!(!lobby.failed_before_packet(old));
    assert_eq!(lobby.decide(&playback, first, &call(7), 1), None);

    // 03A's next authorized opening may have a different host.
    let second = AuthorizedOpening {
        actor_id: 31,
        ..intent(101, SPIN)
    };
    let idle = Snapshot {
        host_id: 31,
        ..call(7)
    };
    let retry = lobby.decide(&playback, second, &idle, 2).unwrap();
    assert_eq!(retry.sound, Spin);
    assert_ne!(retry.attempt_id, old.attempt_id);
    assert!(!lobby.first_packet(old));
    assert!(!lobby.failed_before_packet(old));
    assert_eq!(
        lobby.decide(&playback, intent(110, RELOAD), &call(7), 3),
        None
    );
    assert!(lobby.first_packet(retry));
    let third = AuthorizedOpening {
        actor_id: 32,
        ..intent(102, RELOAD)
    };
    let idle = Snapshot {
        host_id: 32,
        ..call(7)
    };
    assert_eq!(
        lobby.decide(&playback, third, &idle, 4).unwrap().sound,
        Reload
    );
}

#[test]
fn callbacks_match_scope_event_attempt_channel_generation_and_sound() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    let valid = lobby
        .decide(&playback, intent(100, SPIN), &call(7), 0)
        .unwrap();
    for wrong in [
        Attempt {
            scope: Scope {
                guild_id: 1,
                ..SCOPE
            },
            ..valid
        },
        Attempt {
            scope: Scope { bot_id: 1, ..SCOPE },
            ..valid
        },
        Attempt {
            event_id: 101,
            ..valid
        },
        Attempt {
            attempt_id: valid.attempt_id + 1,
            ..valid
        },
        Attempt {
            channel_id: 41,
            ..valid
        },
        Attempt {
            generation: 8,
            ..valid
        },
        Attempt {
            sound: Reload,
            ..valid
        },
    ] {
        assert!(!lobby.first_packet(wrong));
        assert!(!lobby.failed_before_packet(wrong));
    }
    assert!(lobby.first_packet(valid));
}

#[test]
fn a_reconnection_retires_the_original_attempt_even_in_the_same_channel() {
    let playback = Playback::default();
    for disconnect in [false, true] {
        let mut lobby = Lobby::default();
        let old = lobby
            .decide(&playback, intent(100, SPIN), &call(7), 0)
            .unwrap();
        if disconnect {
            assert!(lobby.disconnect(SCOPE, 7));
            assert!(!lobby.disconnect(SCOPE, 7));
            assert_eq!(
                lobby.decide(&playback, intent(101, SPIN), &call(7), 1),
                None
            );
        }
        // A fresh observation of generation 8 invalidates 7, even if the
        // authorized intent itself refers to the older connection.
        assert_eq!(
            lobby.decide(&playback, intent(102, SPIN), &call(8), 2),
            None
        );
        assert!(!lobby.first_packet(old));
        assert!(!lobby.failed_before_packet(old));
        let new_spin = Opening::Spin { generation: 8 };
        assert_eq!(
            lobby.decide(&playback, intent(100, new_spin), &call(8), 3),
            None
        );
        // 03A may reuse an attempt number after a reconnect.
        let fresh = AuthorizedOpening {
            attempt_id: old.attempt_id,
            ..intent(103, new_spin)
        };
        let new = lobby.decide(&playback, fresh, &call(8), 4).unwrap();
        assert_eq!(new.sound, Spin);
        assert!(!lobby.disconnect(SCOPE, 7));
        assert_eq!(
            lobby.decide(&playback, intent(104, SPIN), &call(7), 5),
            None
        );
        assert!(!lobby.first_packet(old));
        assert!(!lobby.failed_before_packet(old));
        assert!(lobby.first_packet(new));
        assert!(lobby.disconnect(SCOPE, 8));
        assert_eq!(
            lobby.decide(
                &playback,
                intent(105, Opening::Reload { generation: 9 }),
                &call(9),
                6
            ),
            None
        );
    }
}

#[test]
fn refused_and_expired_events_are_consumed_even_if_conditions_improve() {
    let playback = Playback::default();
    let idle = call(7);
    let blocked = |voice: LocalVoice| Snapshot { voice, ..idle };
    for (current, now_ms) in [
        (blocked(Absent), 0),
        (blocked(Busy), 0),
        (blocked(Paused), 0),
        (blocked(MusicOwned), 0),
        (blocked(Remote), 0),
        (blocked(Uncertain), 0),
        (
            blocked(Idle {
                channel_id: 41,
                generation: 7,
            }),
            0,
        ),
        (
            Snapshot {
                admitting: false,
                ..idle
            },
            0,
        ),
        (
            Snapshot {
                host_id: 31,
                ..idle
            },
            0,
        ),
        (
            Snapshot {
                host_channel: None,
                ..idle
            },
            0,
        ),
        (
            Snapshot {
                host_channel: Some(41),
                ..idle
            },
            0,
        ),
        (idle, 1_000),
        (idle, 1_001),
    ] {
        let mut lobby = Lobby::default();
        assert_eq!(
            lobby.decide(&playback, intent(100, SPIN), &current, now_ms),
            None
        );
        let replay = AuthorizedOpening {
            deadline_ms: 2_000,
            ..intent(100, SPIN)
        };
        assert_eq!(lobby.decide(&playback, replay, &idle, 1_002), None);
        let next = AuthorizedOpening {
            deadline_ms: 2_000,
            ..intent(101, SPIN)
        };
        assert_eq!(
            lobby.decide(&playback, next, &idle, 1_003).unwrap().sound,
            Spin
        );
    }
}

#[test]
fn no_connection_is_created_and_timeout_does_not_prove_a_failed_spin() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    let disconnected = intent(100, Opening::SpinIfDisconnected);
    assert_eq!(
        lobby.decide(
            &playback,
            disconnected,
            &Snapshot {
                voice: Absent,
                ..call(7)
            },
            0
        ),
        None
    );
    assert_eq!(
        lobby.decide(&playback, intent(100, SPIN), &call(7), 1),
        None
    );
    assert_eq!(
        lobby.decide(
            &playback,
            intent(101, Opening::SpinIfDisconnected),
            &call(7),
            2
        ),
        None
    );
    let pending = lobby
        .decide(&playback, intent(102, SPIN), &call(7), 999)
        .unwrap();
    let later = AuthorizedOpening {
        deadline_ms: 4_000,
        ..intent(103, SPIN)
    };
    assert_eq!(lobby.decide(&playback, later, &call(7), 2_000), None);
    assert!(lobby.failed_before_packet(pending));
    assert_eq!(lobby.decide(&playback, later, &call(7), 2_001), None);
}

#[test]
fn revalidating_the_remote_owner_never_takes_the_session() {
    let mut playback = Playback::default();
    let mut lobby = Lobby::default();
    let owner = Origin {
        worker_id: "w1".into(),
        generation: 7,
    };
    assert!(playback.claim(SCOPE, owner.clone()));
    assert_eq!(
        lobby.decide(&playback, intent(100, SPIN), &call(7), 0),
        None
    );
    playback.lose_owner(SCOPE);
    assert_eq!(
        lobby.decide(&playback, intent(101, SPIN), &call(7), 1),
        None
    );
    assert_eq!(playback.owner(SCOPE), Some(&owner));
    assert!(playback.release(SCOPE, &owner));
    for event_id in [100, 101] {
        assert_eq!(
            lobby.decide(&playback, intent(event_id, SPIN), &call(7), 2),
            None
        );
    }
    assert!(lobby
        .decide(&playback, intent(102, SPIN), &call(7), 3)
        .is_some());
}

#[test]
fn same_event_id_is_independent_across_bots_and_guilds() {
    let playback = Playback::default();
    let mut lobby = Lobby::default();
    for scope in [
        SCOPE,
        Scope {
            guild_id: 1,
            ..SCOPE
        },
        Scope { bot_id: 1, ..SCOPE },
    ] {
        let opening = AuthorizedOpening {
            scope,
            ..intent(100, SPIN)
        };
        let attempt = lobby.decide(&playback, opening, &call(7), 0).unwrap();
        assert_eq!(attempt.scope, scope);
        assert!(lobby.first_packet(attempt));
        assert_eq!(lobby.decide(&playback, opening, &call(7), 1), None);
    }
}
