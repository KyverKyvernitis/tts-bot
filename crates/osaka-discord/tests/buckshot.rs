//! Mesmas condições de tests/test_games_buckshot.py, sem cliente de voz.
use osaka_discord::*;

const CHANNEL: u64 = 40;
const ID: Identity = Identity {
    bot_id: 10,
    guild_id: 123456789012345678,
    channel_id: 20,
    actor_id: 30,
    event_id: 100,
};
const FIRST: SpinAttempt = SpinAttempt {
    bot_id: ID.bot_id,
    guild_id: ID.guild_id,
    channel_id: CHANNEL,
    generation: 7,
    opening_id: ID.event_id,
    attempt_id: 1,
};

fn lobby(id: Identity, call: Call, attempt_id: u64) -> Authorization<'static> {
    Authorization {
        identity: id,
        dashboard_revision: 7,
        deadline_ms: 1000,
        prefix: "_",
        permissions: Permissions {
            open_lobby: true,
            ..Permissions::default()
        },
        voice_channel_id: Some(CHANNEL),
        evidence: Evidence::Lobby { call, attempt_id },
    }
}

fn idle(generation: u64) -> Call {
    Call::Idle {
        channel_id: CHANNEL,
        generation,
    }
}

fn open(
    d: &mut Dispatcher<'static>,
    event_id: u64,
    attempt_id: u64,
    call: Call,
) -> Result<Destination<'static>, Refusal> {
    let id = Identity { event_id, ..ID };
    d.dispatch(id, Input::BuckshotOpening, lobby(id, call, attempt_id), 0)
        .map(|result| {
            assert_eq!(result.identity, id);
            result.destination
        })
}

fn expected(opening_id: u64, attempt_id: u64, opening: Opening) -> Destination<'static> {
    Destination::Voice {
        channel_id: CHANNEL,
        intent: VoiceIntent::Buckshot {
            opening_id,
            attempt_id,
            opening,
        },
    }
}

#[test]
fn no_call_and_idle_call_have_different_constraints() {
    let mut d = Dispatcher::default();
    assert_eq!(
        open(&mut d, 100, 1, Call::Disconnected),
        Ok(expected(100, 1, Opening::SpinIfDisconnected))
    );
    assert_eq!(
        open(&mut d, 101, 2, idle(7)),
        Ok(expected(101, 2, Opening::Spin { generation: 7 }))
    );
}

#[test]
fn occupied_paused_remote_or_stale_voice_never_receives_an_intent() {
    for call in [
        Call::Playing,
        Call::Paused,
        Call::MusicOwned,
        Call::Remote,
        Call::Stale,
        Call::Idle {
            channel_id: 41,
            generation: 7,
        },
    ] {
        let result = open(&mut Dispatcher::default(), 100, 1, call);
        assert_eq!(result, Err(Refusal::VoiceUnavailable), "{call:?}");
    }
    let mut auth = lobby(ID, idle(7), 1);
    auth.voice_channel_id = None;
    assert_eq!(
        Dispatcher::default().dispatch(ID, Input::BuckshotOpening, auth, 0),
        Err(Refusal::VoiceUnavailable)
    );
    auth.permissions.open_lobby = false;
    assert_eq!(
        Dispatcher::default().dispatch(ID, Input::BuckshotOpening, auth, 0),
        Err(Refusal::Denied)
    );
}

#[test]
fn freeing_the_call_does_not_resurrect_a_refused_opening() {
    let mut d = Dispatcher::default();
    assert_eq!(
        open(&mut d, 100, 1, Call::Playing),
        Err(Refusal::VoiceUnavailable)
    );
    assert_eq!(open(&mut d, 100, 2, idle(7)), Err(Refusal::Duplicate));
}

#[test]
fn pending_spin_and_repeated_reload_never_emit_twice() {
    let mut d = Dispatcher::default();
    assert_eq!(
        open(&mut d, 100, 1, idle(7)),
        Ok(expected(100, 1, Opening::Spin { generation: 7 }))
    );
    assert_eq!(open(&mut d, 100, 1, idle(7)), Err(Refusal::Duplicate));
    assert_eq!(
        open(&mut d, 101, 2, idle(7)),
        Err(Refusal::VoiceUnavailable)
    );
    assert!(d.observe_spin(FIRST, Spin::FirstPacketRead));
    assert!(!d.observe_spin(FIRST, Spin::FirstPacketRead));
    assert!(!d.observe_spin(FIRST, Spin::FailedBeforePacket));
    assert_eq!(open(&mut d, 101, 2, idle(7)), Err(Refusal::Duplicate));
    assert_eq!(
        open(&mut d, 102, 3, idle(7)),
        Ok(expected(102, 3, Opening::Reload { generation: 7 }))
    );
    assert_eq!(open(&mut d, 102, 3, idle(7)), Err(Refusal::Duplicate));
    assert_eq!(open(&mut d, 102, 4, idle(7)), Err(Refusal::Duplicate));
}

#[test]
fn retry_after_failure_only_accepts_its_own_packet() {
    let mut d = Dispatcher::default();
    assert!(open(&mut d, 100, 1, idle(7)).is_ok());
    assert!(d.observe_spin(FIRST, Spin::FailedBeforePacket));
    assert!(!d.observe_spin(FIRST, Spin::FirstPacketRead));
    assert_eq!(open(&mut d, 100, 2, idle(7)), Err(Refusal::Duplicate));
    assert_eq!(
        open(&mut d, 101, 2, idle(7)),
        Ok(expected(101, 2, Opening::Spin { generation: 7 }))
    );
    let second = SpinAttempt {
        opening_id: 101,
        attempt_id: 2,
        ..FIRST
    };
    for stale in [
        FIRST,
        SpinAttempt {
            opening_id: 100,
            ..second
        },
        SpinAttempt {
            attempt_id: 1,
            ..second
        },
        SpinAttempt {
            channel_id: 41,
            ..second
        },
        SpinAttempt {
            generation: 6,
            ..second
        },
        SpinAttempt {
            guild_id: ID.guild_id + 1,
            ..second
        },
        SpinAttempt {
            bot_id: ID.bot_id + 1,
            ..second
        },
    ] {
        assert!(!d.observe_spin(stale, Spin::FirstPacketRead));
    }
    assert!(d.observe_spin(second, Spin::FirstPacketRead));
    assert_eq!(
        open(&mut d, 102, 3, idle(7)),
        Ok(expected(102, 3, Opening::Reload { generation: 7 }))
    );
}

#[test]
fn reconnecting_in_the_same_channel_invalidates_the_old_packet_and_generation() {
    let mut d = Dispatcher::default();
    assert!(open(&mut d, 100, 1, idle(7)).is_ok());
    assert_eq!(
        open(&mut d, 101, 1, idle(8)),
        Ok(expected(101, 1, Opening::Spin { generation: 8 }))
    );
    assert!(!d.observe_spin(FIRST, Spin::FirstPacketRead));
    assert_eq!(
        open(&mut d, 102, 1, idle(7)),
        Err(Refusal::VoiceUnavailable)
    );
    assert!(d.observe_spin(
        SpinAttempt {
            generation: 8,
            opening_id: 101,
            ..FIRST
        },
        Spin::FirstPacketRead
    ));
    assert_eq!(
        open(&mut d, 103, 2, idle(8)),
        Ok(expected(103, 2, Opening::Reload { generation: 8 }))
    );
}

#[test]
fn after_disconnect_only_a_new_connection_can_issue_a_spin() {
    let mut d = Dispatcher::default();
    assert!(open(&mut d, 100, 1, idle(7)).is_ok());
    assert!(open(&mut d, 101, 1, Call::Disconnected).is_ok());
    assert!(!d.observe_spin(FIRST, Spin::FirstPacketRead));
    assert_eq!(
        open(&mut d, 102, 1, idle(7)),
        Err(Refusal::VoiceUnavailable)
    );
    assert_eq!(
        open(&mut d, 103, 1, idle(8)),
        Ok(expected(103, 1, Opening::Spin { generation: 8 }))
    );
}
