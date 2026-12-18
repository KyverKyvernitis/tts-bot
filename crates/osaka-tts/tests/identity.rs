//! Identity shared by the local queue and the v1 executor (#39).
use osaka_tts::{queue::Snapshot, Cancel, Comparator, Dispatch, Outcome, Play, Session, Speech};
use tts_policy::pending::Entry;

const ON: Snapshot = Snapshot {
    revision: 7,
    tts_revision: 7,
    enabled: true,
    last_disabled: 0,
};
const OFF: Snapshot = Snapshot {
    revision: 8,
    tts_revision: 8,
    enabled: false,
    last_disabled: 8,
};

fn worker(id: &str, generation: u64) -> Session {
    Session {
        bot_id: 18,
        worker_id: id.into(),
        generation,
    }
}

fn play(command: &str, request: &str) -> Play {
    Play {
        token: 1,
        command_id: command.into(),
        tts_request_id: request.into(),
    }
}

fn reserved() -> Comparator {
    let mut q = Comparator::new(17, worker("w1", 7), 2).unwrap();
    let items = (1..=2)
        .map(|token| Entry {
            token,
            group: format!("g{token}"),
            signature: format!("audio-{token}"),
        })
        .collect();
    assert!(q.admit(ON, items).unwrap().accepted);
    assert_eq!(q.reserve(), Some(1));
    q
}

// Unicode White_Space plus C0, DEL and C1 controls. Exercise the middle as
// well as both ends. Trimming alone would silently miss "stop me".
fn malformed() -> impl Iterator<Item = String> {
    let separators = ('\0'..='\u{20}')
        .chain('\u{7f}'..='\u{a0}')
        .chain([
            '\u{1680}', '\u{2028}', '\u{2029}', '\u{202f}', '\u{205f}', '\u{3000}',
        ])
        .chain('\u{2000}'..='\u{200a}');
    std::iter::once(String::new())
        .chain(separators.flat_map(|c| [format!("a{c}b"), format!("{c}ab"), format!("ab{c}")]))
}

#[test]
fn invalid_clear_cannot_advance_the_generation_or_interrupt_a_play() {
    let mut q = reserved();
    assert!(q.prepared(1));
    assert!(q.try_start(ON, play("c1", "f1")).unwrap());
    assert!(q.clear("stop me").is_err());
    for id in malformed() {
        assert!(q.clear(&id).is_err(), "{id:?}");
        assert_eq!(q.cancel_outcome(&id), None);
    }
    assert_eq!(q.queue().generation(), 0);
    assert_eq!(q.queue().current(), Some(1));
    assert_eq!(q.queue().pending(), [2]);
    assert_eq!(q.outcome("c1"), None);
    let stop = q.clear("stop").unwrap().unwrap();
    assert_eq!(q.queue().generation(), 1);
    assert_eq!(q.queue().discarded(), [2]);
    assert!(q.confirm_cancel(&stop));
    assert_eq!(q.outcome("c1"), Some(Outcome::Cancelled));
}

#[test]
fn invalid_dispatch_cannot_apply_a_cut_or_spend_an_attempt() {
    let mut q = reserved();
    assert!(q.prepared(1));
    for id in malformed() {
        for bad in [play(&id, "f1"), play("c1", &id)] {
            assert!(q.dispatch(OFF, bad, 0, 90_000).is_err(), "{id:?}");
            assert_eq!(q.queue().snapshot(), Some(ON));
            assert_eq!(q.queue().reserved(), Some(1));
            assert!(q.queue().discarded().is_empty());
        }
    }
    let sent = q
        .dispatch(ON, play("c1", "f1"), 0, 90_000)
        .unwrap()
        .unwrap();
    assert_eq!(sent.attempt, 1);
    assert!(q.consume_first_frame(ON, &sent, 1, || true).unwrap());
}

#[test]
fn invalid_cancellations_never_mark_the_request_or_claim_a_command_id() {
    let mut q = reserved();
    assert!(q.prepared(1));
    for id in malformed() {
        assert!(q.cancel_request("f1", &id).is_err(), "{id:?}");
        assert!(q.cancel_request(&id, "c1").is_err(), "{id:?}");
        for (command, request) in [(id.as_str(), "f1"), ("c1", id.as_str())] {
            let cancel = Cancel {
                guild_id: 17,
                session: worker("w1", 7),
                command_id: command.into(),
                tts_request_id: request.into(),
            };
            assert!(q.cancelled_before_play(cancel).is_err(), "{id:?}");
        }
        assert_eq!(q.cancel_outcome(&id), None);
        assert_eq!(q.cancel_outcome("c1"), None);
    }
    assert!(q.try_start(ON, play("c1", "f1")).unwrap());
    let cancel = q.cancel_request("f1", "c2").unwrap().unwrap();
    assert!(q.confirm_cancel(&cancel));
    assert_eq!(q.queue().next(), Some(2));
}

#[test]
fn one_bad_group_rejects_the_entire_batch_before_any_queue_change() {
    let mut q = reserved();
    let entry = |token, group: &str| Entry {
        token,
        group: group.into(),
        signature: format!("audio-{token}"),
    };
    for id in malformed() {
        let batch = vec![entry(3, "g3"), entry(4, &id)];
        assert!(q.admit(OFF, batch).is_err(), "{id:?}");
        assert_eq!(q.queue().snapshot(), Some(ON));
        assert_eq!(q.queue().reserved(), Some(1));
        assert_eq!(q.queue().pending(), [2]);
        assert!(q.queue().discarded().is_empty());
    }
    assert!(q.admit(ON, vec![entry(3, "g3")]).unwrap().accepted);
    assert_eq!(q.queue().pending(), [2, 3]);
}

#[test]
fn malformed_workers_cannot_claim_a_session_or_block_the_valid_origin() {
    let mut q = reserved();
    assert!(q.prepared(1));
    for id in malformed() {
        let bad = worker(&id, 8);
        assert!(Comparator::new(17, bad.clone(), 2).is_err(), "{id:?}");
        q.bind(bad.clone());
        assert!(!q.transfer(&worker("w1", 7), &bad));
    }
    assert!(q.try_start(ON, play("c1", "f1")).unwrap());
    assert!(q.resolve(&worker("w1", 7), "c1", "f1", Outcome::Completed));
}

#[test]
fn unicode_limits_reject_truncation_collisions_and_preserve_the_exact_ids() {
    let command = "声".repeat(96);
    let request = "🎧".repeat(80);
    let long_command = format!("{command}x");
    let long_request = format!("{request}x");
    let mut q = reserved();
    assert!(q.prepared(1));
    assert!(q.clear(&long_command).is_err());
    assert!(q.cancel_request(&long_request, &command).is_err());
    assert!(q.cancel_request(&request, &long_command).is_err());
    for bad in [play(&long_command, &request), play(&command, &long_request)] {
        assert!(q
            .cancelled_before_play(Cancel {
                guild_id: 17,
                session: worker("w1", 7),
                command_id: bad.command_id.clone(),
                tts_request_id: bad.tts_request_id.clone(),
            })
            .is_err());
        assert!(q.dispatch(ON, bad, 0, 90_000).is_err());
    }
    let valid = play(&command, &request);
    let d = q.dispatch(ON, valid.clone(), 0, 90_000).unwrap().unwrap();
    assert_eq!(d.play, valid);
    assert_eq!(d.attempt, 1);
    assert!(q.dispatch(OFF, play(&command, "other"), 1, 90_000).is_err());
    assert!(q.cancel_request(&request, &command).is_err());
    assert_eq!(q.queue().snapshot(), Some(ON));
    assert!(q.consume_first_frame(ON, &d, 1, || true).unwrap());
    assert!(q.clear(&command).is_err());
    let stop = "💡".repeat(96);
    let cancel = q.cancel_request(&request, &stop).unwrap().unwrap();
    assert_eq!(cancel.tts_request_id, request);
    assert!(q.confirm_cancel(&cancel));
    assert_eq!(q.queue().pending(), [2]);
}

fn submitted(requested: &str, effective: &str, voice: &str) -> (Comparator, Dispatch) {
    let mut q = reserved();
    let speech = Speech {
        text: "Fala autorizada".into(),
        requested_engine: requested.into(),
        effective_engine: effective.into(),
        voice: voice.into(),
        format: "mp3".into(),
    };
    assert!(q.prepare_speech(1, speech).unwrap());
    let sent = q
        .dispatch(ON, play("c1", "f1"), 0, 90_000)
        .unwrap()
        .unwrap();
    (q, sent)
}

#[test]
fn an_unapproved_engine_revokes_the_source_and_cannot_replay() {
    for (requested, observed) in [
        ("gtts", "edge"),
        ("gtts", ""),
        ("gtts", "\u{a0}"),
        // Edge was requested, but only the initial gTTS fallback is prepared.
        ("edge", "edge"),
    ] {
        let (mut q, sent) = submitted(requested, "gtts", "pt");
        assert!(!q
            .consume_synthesized(ON, &sent, 1, observed, || panic!("wrong engine"))
            .unwrap());
        assert_eq!(q.queue().current(), None);
        assert_eq!(q.queue().discarded(), [1]);
        assert_eq!(q.revocation(), Some(&sent));
        assert_eq!(q.outcome("c1"), Some(Outcome::Unknown));
        assert!(!q.retry_allowed_at("c1", 2));
        assert!(!q
            .consume_first_frame(ON, &sent, 2, || panic!("untyped replay"))
            .unwrap());
        assert!(!q
            .consume_synthesized(ON, &sent, 3, "gtts", || panic!("relabelled replay"))
            .unwrap());
        assert_eq!(q.reserve(), Some(2));
        assert!(q.prepared(2));
        let next = Play {
            token: 2,
            ..play("c2", "f2")
        };
        assert!(!q.try_start(ON, next.clone()).unwrap());
        assert!(!q.resolve(&sent.origin, "c1", "f1", Outcome::Completed));
        assert!(q.resolve(&sent.origin, "c1", "f1", Outcome::FailedBeforeStart));
        assert!(!q.retry_allowed_at("c1", 4));
        assert!(q.try_start(ON, next).unwrap());
        assert_eq!(q.queue().discarded(), [1]);
    }
}

#[test]
fn altered_voice_cannot_start_or_poison_the_authentic_dispatch() {
    for (requested, effective, voice, observed) in [
        ("gtts", "gtts", "pt", "gtts"),
        ("edge", "gtts", "pt", "Google-TTS"),
        ("edge", "edge", "pt-BR-FranciscaNeural", "edge"),
    ] {
        let (mut q, sent) = submitted(requested, effective, voice);
        let mut forged = sent.clone();
        forged.speech.as_mut().unwrap().voice = "other".into();
        for report in [observed, ""] {
            assert!(!q
                .consume_synthesized(ON, &forged, 1, report, || panic!("wrong voice"))
                .unwrap());
        }
        assert!(!q.resolve_dispatch(&forged, Outcome::Completed));
        assert!(!q.resolve_dispatch(&forged, Outcome::FailedBeforeStart));
        assert_eq!(q.queue().reserved(), Some(1));
        assert_eq!(q.revocation(), None);
        assert!(q
            .consume_synthesized(ON, &sent, 2, observed, || true)
            .unwrap());
        assert!(!q
            .consume_synthesized(ON, &sent, 3, observed, || panic!("duplicate frame"))
            .unwrap());
        assert_eq!(q.queue().current(), Some(1));
        assert!(!q.resolve_dispatch(&forged, Outcome::Cancelled));
        assert!(q.resolve_dispatch(&sent, Outcome::Completed));
        assert_eq!(q.reserve(), Some(2));
    }
}

#[test]
fn a_queue_only_dispatch_cannot_authorize_synthesized_audio() {
    let mut q = reserved();
    assert!(q.prepared(1));
    let sent = q
        .dispatch(ON, play("c1", "f1"), 0, 90_000)
        .unwrap()
        .unwrap();
    assert!(sent.speech.is_none());
    assert!(!q
        .consume_synthesized(ON, &sent, 1, "gtts", || panic!("no synthesis identity"))
        .unwrap());
    assert_eq!(q.revocation(), Some(&sent));
    assert!(q.resolve(&sent.origin, "c1", "f1", Outcome::Cancelled));
    assert_eq!(q.reserve(), Some(2));
}
