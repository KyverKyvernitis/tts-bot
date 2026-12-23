//! Current-wire interoperability vectors and offline playback correlation.

use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, CurrentReply, Origin, Outcome, Scope},
};
use std::collections::HashSet;

const BOT: u64 = 123_456_789_012_345_680;
const GUILD: u64 = 123_456_789_012_345_678;
const SHORT: &str = "phone-x-01234567";
const LONG: &str = "phone-core-phone-worker-01234567";
const UNICODE: &str = "fone:🎧-012345678901234567890123456789";

fn play(worker: &str) -> Command {
    Command {
        scope: Scope {
            bot_id: BOT,
            guild_id: GUILD,
        },
        origin: Origin {
            worker_id: worker.into(),
            generation: 7,
        },
        command_id: "1234567812344678a123456789abcdef".into(),
        tts_request_id: "1111111122224333b444555555555555".into(),
        action: Action::Play {
            text: "B".into(),
            engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
            group: "B".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

#[test]
fn atlas_wire_vectors_keep_the_88_character_command_and_compact_each_overflow() {
    let short = play(SHORT).current_fields(100).unwrap();
    assert_eq!(
        short["command_id"],
        "c:1b69b4ba630f350:1b69b4ba630f34e:7:16:phone-x-01234567:1234567812344678a123456789abcdef"
    );
    assert_eq!(
        short["tts_request_id"],
        "r1-909da3d53433e3b0e077b2def621a298c89eee083bbec6809a3eb60aebf7f4e9"
    );

    let long = play(LONG).current_fields(100).unwrap();
    assert_eq!(
        long["command_id"],
        "c1-209fa65968da68d280049b42a5c549d6a39ac4d441a6ea00f7ef4d8d337d098b"
    );
    assert_eq!(
        long["tts_request_id"],
        "r1-f1d588e22714acc669e7c39fa2e9ae4ee1904e5f49859bce4be0a33bff804bf8"
    );

    // Both field lengths count UTF-8 bytes.
    let mut unicode = play(UNICODE);
    unicode.tts_request_id = "á".repeat(32);
    assert_eq!(
        unicode.transport_request_id().unwrap(),
        "r1-bdeac4f3dda144bc587460dea0c91b3ca8a88a18c1e37f69859cb721696ed617"
    );
}

#[test]
fn phone_ids_survive_reservation_redelivery_conflict_and_cancellation() {
    for worker in [SHORT, LONG] {
        let cmd = play(worker);
        let queue = QueueState {
            revision: 7,
            ..QueueState::default()
        };
        let reservation = Some(queue.admission(Some(2)));
        let mut state = Playback::default();
        assert!(state.claim(cmd.scope, cmd.origin.clone()));
        state.observe_queue(cmd.scope, queue).unwrap();
        assert_eq!(
            state.submit_via(&cmd, Wire::Current, reservation, 100),
            Ok(Decision::Accepted)
        );
        assert_eq!(
            state.submit_via(&cmd, Wire::Current, reservation, 101),
            Ok(Decision::Replay(None))
        );

        let mut different = cmd.clone();
        if let Action::Play { text, .. } = &mut different.action {
            text.push('!');
        }
        assert_eq!(
            state.submit_via(&different, Wire::Current, reservation, 102),
            Err(Reject::Conflict)
        );
        assert_eq!(state.active(cmd.scope), Some(cmd.tts_request_id.as_str()));
        let cancel = Command {
            command_id: "1234567812344678a123456789abcde0".into(),
            action: Action::Cancel,
            ..cmd.clone()
        };
        let sent = cmd.current_fields(100).unwrap();
        let stopped = cancel.current_fields(103).unwrap();
        assert_eq!(sent["tts_request_id"], stopped["tts_request_id"]);
        assert_ne!(sent["command_id"], stopped["command_id"]);
        assert_eq!(state.submit(&cancel, 103), Ok(Decision::Accepted));
        let repeated = cancel.current_fields(104).unwrap();
        assert_eq!(repeated["command_id"], stopped["command_id"]);
        assert_eq!(repeated["tts_request_id"], stopped["tts_request_id"]);
        assert_eq!(state.submit(&cancel, 104), Ok(Decision::Replay(None)));
        state.confirm_cancel(&cancel).unwrap();
        let receipt = state.receipt(&cmd).unwrap().clone();
        assert_eq!(receipt.outcome, Outcome::Cancelled);
        assert_eq!(
            state.submit_via(&cmd, Wire::Current, reservation, 105),
            Ok(Decision::Replay(Some(receipt)))
        );
        assert_eq!(state.starts(&cmd), 0);
    }
}

#[test]
fn replies_require_both_compact_keys_and_recover_original_v1_ids() {
    let cmd = play(LONG);
    let fields = cmd.current_fields(100).unwrap();
    let reply = CurrentReply {
        command_id: fields["command_id"].as_str().unwrap().into(),
        tts_request_id: fields["tts_request_id"].as_str().unwrap().into(),
        ok: true,
        first_frame_observed: Some(true),
        partial_playback: false,
    };
    let receipt = reply.normalize(&cmd).unwrap();
    let v1 = serde_json::to_value(&cmd).unwrap();
    assert_eq!(cmd.validate_route(Wire::V1, 100), Ok(89_900));
    assert_eq!(v1["command_id"], "1234567812344678a123456789abcdef");
    assert_eq!(v1["tts_request_id"], "1111111122224333b444555555555555");
    assert!(receipt.matches(&cmd));
    receipt.validate().unwrap();

    let mut other_bot = cmd.clone();
    other_bot.scope.bot_id += 1;
    let mut other_guild = cmd.clone();
    other_guild.scope.guild_id += 1;
    let mut next_session = cmd.clone();
    next_session.origin.generation += 1;
    let mut other_command = cmd.clone();
    other_command.command_id.push('1');
    let mut other_request = cmd.clone();
    other_request.tts_request_id.push('1');
    for other in [
        other_bot,
        other_guild,
        next_session,
        other_command,
        other_request,
    ] {
        assert!(reply.normalize(&other).is_err());
        assert!(!receipt.matches(&other));
    }
}

fn check_pair(cmd: &Command, keys: &mut HashSet<String>) {
    let sent = cmd.current_fields(100).unwrap();
    let retry = cmd.current_fields(500).unwrap();
    for (field, prefix) in [("command_id", "c1-"), ("tts_request_id", "r1-")] {
        let key = sent[field].as_str().unwrap();
        assert_eq!(retry[field], key);
        assert!(key.starts_with(prefix));
        assert_eq!(key.len(), 67);
        assert!(keys.insert(key.to_owned()), "duplicate {key}");
    }
}

#[test]
fn compact_keys_are_stable_and_distinct_for_3456_scoped_id_pairs() {
    let mut keys = HashSet::new();
    for bot_id in [BOT, BOT + 1] {
        for guild_id in [GUILD, GUILD + 1] {
            for worker in [SHORT, LONG, UNICODE] {
                let mut cmd = play(worker);
                cmd.scope = Scope { bot_id, guild_id };
                for generation in [7, 8, u64::MAX] {
                    cmd.origin.generation = generation;
                    for index in 0..96 {
                        // Same opaque ID in both domains, varying only its tail.
                        cmd.command_id = format!("{index:080x}");
                        cmd.tts_request_id.clone_from(&cmd.command_id);
                        check_pair(&cmd, &mut keys);
                    }
                }
            }
        }
    }
    assert_eq!(keys.len(), 2 * 3_456);
}
