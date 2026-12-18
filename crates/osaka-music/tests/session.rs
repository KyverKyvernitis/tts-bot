use osaka_music::{
    playback::Playback,
    protocol::{Origin, Scope},
    session::{
        Lobby,
        LobbySound::{Reload, Spin},
        LocalVoice::*,
        Opening, Snapshot,
    },
};

const SCOPE: Scope = Scope {
    bot_id: 5,
    guild_id: 7,
};
const SPIN: Opening = Opening::Spin { generation: 7 };
const RELOAD: Opening = Opening::Reload { generation: 7 };

fn call(generation: u64) -> Snapshot {
    Snapshot {
        admitting: true,
        host_channel: Some(8),
        voice: Idle {
            channel_id: 8,
            generation,
        },
    }
}

#[test]
fn buckshot_reloads_only_after_the_first_spin_packet_on_this_connection() {
    let state = Playback::default();
    let mut lobby = Lobby::default();
    let voice = call(7);
    assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &voice), Some(Spin));
    // Failed before the first packet. A second call must retry the spin.
    assert_eq!(lobby.decide(&state, SCOPE, 8, RELOAD, &voice), None);
    assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &voice), Some(Spin));
    assert!(lobby.spin_packet(SCOPE, 8, 7));
    assert_eq!(lobby.decide(&state, SCOPE, 8, RELOAD, &voice), Some(Reload));
    lobby.disconnect(SCOPE);
    assert_eq!(lobby.decide(&state, SCOPE, 8, RELOAD, &call(9)), None);
    let new_spin = Opening::Spin { generation: 9 };
    assert_eq!(
        lobby.decide(&state, SCOPE, 8, new_spin, &call(9)),
        Some(Spin)
    );
    assert!(!lobby.spin_packet(SCOPE, 8, 7));
    assert_eq!(
        lobby.decide(&state, SCOPE, 8, new_spin, &call(9)),
        Some(Spin)
    );
}

#[test]
fn authorized_intent_can_expire_before_the_effect() {
    let state = Playback::default();
    let mut lobby = Lobby::default();
    for voice in [
        Absent,
        Busy,
        Paused,
        MusicOwned,
        Uncertain,
        Idle {
            channel_id: 9,
            generation: 7,
        },
    ] {
        let snapshot = Snapshot { voice, ..call(7) };
        assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &snapshot), None);
    }
    for current in [
        Snapshot {
            admitting: false,
            ..call(7)
        },
        Snapshot {
            host_channel: Some(9),
            ..call(7)
        },
        call(8),
    ] {
        assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &current), None);
    }
    assert_eq!(
        lobby.decide(
            &state,
            SCOPE,
            8,
            Opening::SpinIfDisconnected,
            &Snapshot {
                voice: Absent,
                ..call(7)
            }
        ),
        None
    );
    assert!(!lobby.spin_packet(SCOPE, 8, 7));
}

#[test]
fn buckshot_cannot_take_the_session_from_a_remote_or_uncertain_owner() {
    let mut state = Playback::default();
    let mut lobby = Lobby::default();
    let owner = Origin {
        worker_id: "w1".into(),
        generation: 7,
    };
    assert!(state.claim(SCOPE, owner.clone()));
    assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &call(7)), None);
    state.lose_owner(SCOPE);
    assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &call(7)), None);
    assert_eq!(state.owner(SCOPE), Some(&owner));
    assert!(state.release(SCOPE, &owner));
    assert!(!state.claim(SCOPE, owner));
    assert_eq!(lobby.decide(&state, SCOPE, 8, SPIN, &call(7)), Some(Spin));
}
