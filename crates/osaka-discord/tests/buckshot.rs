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

fn lobby(call: Call) -> Authorization<'static> {
    Authorization {
        identity: ID,
        dashboard_revision: 7,
        deadline_ms: 1000,
        prefix: "_",
        permissions: Permissions {
            open_lobby: true,
            ..Permissions::default()
        },
        voice_channel_id: Some(CHANNEL),
        evidence: Evidence::Lobby(call),
    }
}

fn idle(spin: Spin) -> Call {
    Call::Idle {
        channel_id: CHANNEL,
        generation: 7,
        spin,
    }
}

fn expected(opening: Opening) -> Destination<'static> {
    Destination::Voice {
        channel_id: CHANNEL,
        intent: VoiceIntent::Buckshot(opening),
    }
}

#[test]
fn no_call_and_idle_call_have_different_constraints() {
    for (call, opening) in [
        (Call::Disconnected, Opening::SpinIfDisconnected),
        (idle(Spin::New), Opening::Spin { generation: 7 }),
        (
            idle(Spin::FirstPacketRead),
            Opening::Reload { generation: 7 },
        ),
    ] {
        let dispatch = Dispatcher::default()
            .dispatch(ID, Input::BuckshotOpening, lobby(call), 0)
            .unwrap();
        assert_eq!(dispatch.identity, ID);
        assert_eq!(dispatch.destination, expected(opening));
    }
}

#[test]
fn occupied_paused_remote_or_stale_voice_never_receives_an_intent() {
    for call in [
        Call::Playing,
        Call::Paused,
        Call::MusicOwned,
        Call::Remote,
        Call::Stale,
        idle(Spin::Unknown),
        Call::Idle {
            channel_id: 41,
            generation: 7,
            spin: Spin::New,
        },
    ] {
        let result = Dispatcher::default().dispatch(ID, Input::BuckshotOpening, lobby(call), 0);
        assert_eq!(result, Err(Refusal::VoiceUnavailable), "{call:?}");
    }
    let mut auth = lobby(idle(Spin::New));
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
    let input = Input::BuckshotOpening;
    assert_eq!(
        d.dispatch(ID, input, lobby(Call::Playing), 0),
        Err(Refusal::VoiceUnavailable)
    );
    assert_eq!(
        d.dispatch(ID, input, lobby(idle(Spin::New)), 1),
        Err(Refusal::Duplicate)
    );
}

#[test]
fn retry_before_first_packet_requires_a_new_opening_not_a_duplicate_delivery() {
    let mut d = Dispatcher::default();
    for (offset, spin, opening) in [
        (0, Spin::New, Opening::Spin { generation: 7 }),
        (1, Spin::FailedBeforePacket, Opening::Spin { generation: 7 }),
        (2, Spin::FirstPacketRead, Opening::Reload { generation: 7 }),
    ] {
        let id = Identity {
            event_id: ID.event_id + offset,
            actor_id: ID.actor_id + offset,
            ..ID
        };
        let auth = Authorization {
            identity: id,
            ..lobby(idle(spin))
        };
        assert_eq!(
            d.dispatch(id, Input::BuckshotOpening, auth, offset)
                .unwrap()
                .destination,
            expected(opening)
        );
        assert_eq!(
            d.dispatch(id, Input::BuckshotOpening, auth, offset),
            Err(Refusal::Duplicate)
        );
    }
}
