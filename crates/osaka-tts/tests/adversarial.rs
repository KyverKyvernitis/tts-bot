//! Boundary cases shared with the store (03A) and the executor (03C).
use osaka_tts::{queue::Snapshot, Cancel, Comparator, Outcome, Play, Session};
use tts_policy::pending::Entry;

const GUILD: u64 = 123_456_789_012_345_678;
const LEGACY: Snapshot = Snapshot {
    revision: 7,
    tts_revision: 0,
    enabled: true,
    last_disabled: 0,
};
const ON: Snapshot = Snapshot {
    tts_revision: 7,
    ..LEGACY
};

fn origin() -> Session {
    Session {
        bot_id: 123_456_789_012_345_680,
        worker_id: "w1".into(),
        generation: 7,
    }
}

fn prepared(state: Snapshot) -> Comparator {
    let mut q = Comparator::new(GUILD, origin(), 2).unwrap();
    q.observe(state).unwrap();
    for token in [1, 2] {
        let item = Entry {
            token,
            group: format!("f{token}"),
            signature: format!("audio-{token}"),
        };
        assert!(q.admit(state, vec![item]).unwrap().accepted);
    }
    assert_eq!(q.reserve(), Some(1));
    assert!(q.prepared(1));
    q
}

fn speech(token: u64, command: &str) -> Play {
    Play {
        token,
        command_id: command.into(),
        tts_request_id: format!("f{token}"),
    }
}

#[test]
fn boundary_whitespace_never_changes_state_or_shadows_a_command() {
    let mut q = prepared(ON);
    for id in [" c1", "c1 ", "\tc1", "c1\n", "\u{a0}c1"] {
        assert!(q.try_start(ON, speech(1, id)).is_err());
        let malformed = Play {
            tts_request_id: id.replace("c1", "f1"),
            ..speech(1, "c1")
        };
        assert!(q.unconfirmed(ON, malformed).is_err());
        assert_eq!(q.queue().reserved(), Some(1));
    }
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
    for id in [" c1 ", " c2", "c2\t", "c2\u{a0}"] {
        assert!(q.clear(id).is_err());
        assert_eq!(q.queue().generation(), 0);
        assert!(!q.queue().suspended());
        assert_eq!(q.queue().pending(), [2]);
    }
    let cancel = q.clear("c2").unwrap().unwrap();
    assert_eq!(cancel.tts_request_id, "f1");
    assert!(q.confirm_cancel(&cancel));
}

#[test]
fn a_command_cannot_be_recycled_after_completion_or_for_a_different_action() {
    let mut q = prepared(ON);
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
    assert!(q.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert_eq!(q.reserve(), Some(2));
    assert!(q.prepared(2));
    assert!(!q.try_start(ON, speech(1, "c1")).unwrap());
    assert!(q.try_start(ON, speech(2, "c1")).is_err());
    assert!(q.clear("c1").is_err());
    assert_eq!(q.queue().reserved(), Some(2));
    assert_eq!(q.outcome("c1"), Some(Outcome::Completed));
    assert!(q.try_start(ON, speech(2, "c3")).unwrap());
}

#[test]
fn a_rejected_early_cancel_cannot_poison_a_later_valid_request() {
    let mut q = prepared(ON);
    let cancel = Cancel {
        guild_id: GUILD,
        session: origin(),
        tts_request_id: "f1".into(),
        command_id: " c2 ".into(),
    };
    assert!(q.cancelled_before_play(cancel.clone()).is_err());
    assert!(q
        .cancelled_before_play(Cancel {
            tts_request_id: "f1 ".into(),
            command_id: "c2".into(),
            ..cancel
        })
        .is_err());
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
}

#[test]
fn contradicting_a_seen_revision_fences_both_promotion_and_reservation() {
    let contradiction = Snapshot {
        enabled: false,
        ..ON
    };
    let mut q = prepared(ON);
    assert!(q.observe(contradiction).is_err());
    assert!(q.queue().suspended());
    assert!(!matches!(q.try_start(ON, speech(1, "c1")), Ok(true)));
    assert_eq!(q.queue().reserved(), Some(1));
    q.observe(ON).unwrap();
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
    assert!(q.observe(contradiction).is_err());
    assert_eq!(q.reserve(), None);
    assert_eq!(q.queue().current(), Some(1));
    q.observe(ON).unwrap();
    assert_eq!(q.reserve(), Some(2));
}

#[test]
fn a_birthday_only_write_preserves_legacy_tts_zero() {
    for revision in [0, 7] {
        let legacy = Snapshot { revision, ..LEGACY };
        let mut q = prepared(legacy);
        let birthday = Snapshot {
            revision: revision + 1,
            ..legacy
        };
        let receipt = q.observe(birthday).unwrap();
        assert_eq!(receipt.tts_revision, 0);
        assert!(receipt.discarded.is_empty());
        assert_eq!(q.queue().snapshot(), Some(birthday));
        assert!(q.queue().receipt(revision + 1).is_none());
        assert!(q.try_start(birthday, speech(1, "c1")).unwrap());
    }
}

#[test]
fn missing_marker_holds_the_reservation_until_the_corrected_image() {
    let mut q = prepared(ON);
    let corrected = Snapshot {
        revision: 9,
        tts_revision: 9,
        last_disabled: 8,
        ..ON
    };
    // The v1 decoder found no marker in revision 9. Never turn this into 0.
    q.invalidate(9);
    assert!(q.queue().suspended());
    assert_eq!(q.queue().snapshot(), Some(ON));
    assert!(q.queue().receipt(9).is_none());
    assert!(!matches!(q.try_start(ON, speech(1, "c1")), Ok(true)));
    assert_eq!(q.queue().reserved(), Some(1));
    let cut = q.observe(corrected).unwrap();
    assert_eq!(cut.discarded, [1, 2]);
    assert!(!q.queue().suspended());
    assert_eq!(q.observe(corrected).unwrap(), cut);
    assert_eq!(q.queue().discarded(), &[1, 2]);
    assert!(!q.prepared(1));
    assert!(!q.try_start(corrected, speech(1, "c1")).unwrap());
}

#[test]
fn second_off_keeps_the_original_cut_and_does_not_repeat_a_discard() {
    let mut q = prepared(ON);
    let off = Snapshot {
        revision: 8,
        tts_revision: 8,
        last_disabled: 8,
        enabled: false,
    };
    let repeated = Snapshot {
        revision: 9,
        tts_revision: 9,
        ..off
    };
    let receipt = q.observe(off).unwrap();
    assert_eq!(receipt.discarded, [1, 2]);
    assert!(q.observe(repeated).unwrap().discarded.is_empty());
    assert_eq!(q.observe(off).unwrap(), receipt);
    assert_eq!(q.queue().discarded(), &[1, 2]);
    assert_eq!(q.queue().snapshot(), Some(repeated));
}

#[test]
fn an_expired_or_subsecond_phone_command_cannot_pin_the_queue() {
    for now in [89_001, 90_000, 90_001] {
        let mut q = prepared(ON);
        assert!(!matches!(
            q.try_start_until(ON, speech(1, "c1"), now, 90_000),
            Ok(true)
        ));
        assert_eq!(q.queue().discarded(), &[1]);
        assert_eq!(q.queue().current(), None);
        assert_eq!(q.reserve(), Some(2));
        assert!(q.prepared(2));
        assert!(q
            .try_start_until(ON, speech(2, "c3"), now, now + 1_000)
            .unwrap());
        assert_eq!(q.queue().current(), Some(2));
    }
}

#[test]
fn an_expired_first_part_releases_only_its_own_occurrence() {
    let mut q = Comparator::new(GUILD, origin(), 4).unwrap();
    let item = |token| Entry {
        token,
        group: "shared-label".into(),
        signature: format!("part-{token}"),
    };
    assert!(
        q.admit(ON, vec![item(1), item(2), item(3)])
            .unwrap()
            .accepted
    );
    assert!(q.admit(ON, vec![item(4)]).unwrap().accepted);
    assert_eq!(q.reserve(), Some(1));
    assert!(q.prepared(1));
    assert!(!q
        .try_start_until(ON, speech(1, "c1"), 89_001, 90_000)
        .unwrap());
    assert_eq!(q.queue().discarded(), &[1, 2, 3]);
    assert!(!q.prepared(1));
    assert_eq!(q.reserve(), Some(4));
    assert!(q.prepared(4));
    assert!(q.try_start(ON, speech(4, "c4")).unwrap());
}

#[test]
fn a_route_preference_does_not_transfer_ownership() {
    let mut q = prepared(ON);
    let new = Session {
        worker_id: "w2".into(),
        generation: 8,
        ..origin()
    };
    q.bind(new.clone());
    let stale = Session {
        generation: 6,
        ..origin()
    };
    assert!(!q.transfer(&stale, &new));
    assert!(!matches!(q.try_start(ON, speech(1, "c1")), Ok(true)));
    assert_eq!(q.queue().reserved(), Some(1));
    assert!(q.transfer(&origin(), &new));
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
    assert!(!q.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert_eq!(q.lost_response("c1"), Some(new.clone()));
    assert!(q.resolve(&new, "c1", "f1", Outcome::Completed));
}

#[test]
fn a_worker_change_between_send_and_first_frame_cannot_replay_the_old_send() {
    let mut q = prepared(ON);
    let sent = q.dispatch(ON, speech(1, "c1"), 0, 90_000).unwrap().unwrap();
    let next = Session {
        worker_id: "w2".into(),
        generation: 8,
        ..origin()
    };
    q.bind(next.clone());
    assert!(!q.transfer(&origin(), &next));
    assert!(!q
        .consume_first_frame(ON, &sent, 1, || panic!("pending transfer"))
        .unwrap());
    assert!(!q.resolve(&next, "c1", "f1", Outcome::FailedBeforeStart));
    assert_eq!(q.lost_response("c1"), Some(origin()));
    assert!(!q.retry_allowed_at("c1", 1));
    assert!(q.resolve(&origin(), "c1", "f1", Outcome::FailedBeforeStart));
    assert!(q.transfer(&origin(), &next));
    let retry = q.dispatch(ON, speech(1, "c3"), 2, 90_000).unwrap().unwrap();
    assert_eq!(retry.origin, next);
    assert!(!q
        .consume_first_frame(ON, &sent, 3, || panic!("obsolete worker"))
        .unwrap());
    assert!(q.consume_first_frame(ON, &retry, 3, || true).unwrap());
    assert_eq!(q.queue().current(), Some(1));
}

#[test]
fn expiry_after_dispatch_requires_the_origin_to_rule_out_playback() {
    let mut q = prepared(ON);
    let sent = q.dispatch(ON, speech(1, "c1"), 0, 90_000).unwrap().unwrap();
    assert!(!q
        .consume_first_frame(ON, &sent, 90_000, || panic!("expired frame"))
        .unwrap());
    assert_eq!(q.revocation(), Some(&sent));
    assert_eq!(q.outcome("c1"), Some(Outcome::Unknown));
    assert!(!q.retry_allowed_at("c1", 90_000));
    assert_eq!(q.reserve(), Some(2));
    assert!(q.prepared(2));
    assert!(!q.try_start(ON, speech(2, "c3")).unwrap());
    assert!(!q.resolve_for(GUILD + 1, &origin(), "c1", "f1", Outcome::FailedBeforeStart));
    assert!(!q.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert!(q.resolve(&origin(), "c1", "f1", Outcome::FailedBeforeStart));
    assert!(q.try_start(ON, speech(2, "c3")).unwrap());
    assert_eq!(q.queue().discarded(), &[1]);
}

#[test]
fn a_new_attempt_must_keep_the_budget_and_ignore_stale_frames() {
    let mut q = prepared(ON);
    let failed = q.dispatch(ON, speech(1, "c1"), 0, 90_000).unwrap().unwrap();
    assert!(q.resolve(&origin(), "c1", "f1", Outcome::FailedBeforeStart));
    assert!(q.retry_allowed_at("c1", 89_000));
    assert!(!q.retry_allowed_at("c1", 89_001));
    assert!(q.dispatch(ON, speech(1, "c1"), 1, 90_001).is_err());
    assert!(q
        .dispatch(ON, speech(1, "c3"), 1, 90_001)
        .unwrap()
        .is_none());
    let retry = q.dispatch(ON, speech(1, "c3"), 1, 90_000).unwrap().unwrap();
    assert_eq!(retry.attempt, 2);
    let mut altered = retry.clone();
    altered.deadline_ms += 1;
    for wrong in [failed, altered] {
        assert!(!q
            .consume_first_frame(ON, &wrong, 2, || panic!("stale frame"))
            .unwrap());
    }
    assert!(q.consume_first_frame(ON, &retry, 2, || true).unwrap());
    assert!(!q
        .consume_first_frame(ON, &retry, 2, || panic!("duplicate frame"))
        .unwrap());
    assert_eq!(q.queue().current(), Some(1));
}

#[test]
fn admission_during_clear_is_not_a_fresh_read_of_the_same_revision() {
    let mut q = prepared(ON);
    assert!(q.try_start(ON, speech(1, "c1")).unwrap());
    let cancel = q.clear("c2").unwrap().unwrap();
    q.invalidate(7);
    let d = Entry {
        token: 3,
        group: "f3".into(),
        signature: "audio-3".into(),
    };
    assert!(!q.admit(ON, vec![d.clone()]).is_ok_and(|a| a.accepted));
    assert!(q.confirm_cancel(&cancel));
    assert!(q.queue().suspended());
    assert!(!q.admit(ON, vec![d.clone()]).is_ok_and(|a| a.accepted));
    q.observe(ON).unwrap();
    assert!(q.admit(ON, vec![d]).unwrap().accepted);
}
