//! An executor can consume a frame before its reply is lost in transit.
use osaka_tts::{queue::Snapshot, Comparator, Dispatch, Outcome, Play, Session};
use tts_policy::pending::Entry;

const GUILD: u64 = 123_456_789_012_345_678;
const END: u64 = 36_000;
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
const BACK: Snapshot = Snapshot {
    revision: 9,
    tts_revision: 9,
    enabled: true,
    last_disabled: 8,
};

fn item(token: u64, group: &str) -> Entry {
    Entry {
        token,
        group: group.into(),
        signature: if token == 3 { "tail" } else { "same" }.into(),
    }
}

fn play(token: u64, request: &str, command: &str) -> Play {
    Play {
        token,
        tts_request_id: request.into(),
        command_id: command.into(),
    }
}

fn begin(second_group: &str) -> (Comparator, Dispatch) {
    let session = Session {
        bot_id: GUILD + 1,
        worker_id: "w1".into(),
        generation: 7,
    };
    let mut q = Comparator::new(GUILD, session, 5).unwrap();
    assert!(
        q.admit(ON, vec![item(2, "b"), item(3, second_group)])
            .unwrap()
            .accepted
    );
    assert_eq!(q.reserve(), Some(2));
    assert!(q.prepared(2));
    let sent = q
        .dispatch(ON, play(2, "f1", "c1"), 100, END)
        .unwrap()
        .unwrap();
    (q, sent)
}

fn lose_frame_reply(q: &mut Comparator, sent: &Dispatch, now_ms: u64) {
    let mut calls = 0;
    assert!(!q
        .consume_first_frame(ON, sent, now_ms, || {
            calls += 1;
            false
        })
        .unwrap());
    assert_eq!(calls, 1);
    assert_eq!(
        q.lost_response(&sent.play.command_id),
        Some(sent.origin.clone())
    );
}

fn no_replay(q: &mut Comparator, state: Snapshot, sent: &Dispatch) {
    assert!(q
        .dispatch(state, sent.play.clone(), 110, END)
        .unwrap()
        .is_none());
    assert!(!q
        .consume_first_frame(state, sent, 111, || panic!("duplicate frame"))
        .unwrap());
    assert!(!q.retry_allowed_at(&sent.play.command_id, 112));
}

fn uncertain(q: &mut Comparator, state: Snapshot, sent: &Dispatch) {
    no_replay(q, state, sent);
    let cmd = &sent.play.command_id;
    assert_eq!(q.lost_response(cmd), Some(sent.origin.clone()));
    assert_eq!(q.outcome(cmd), Some(Outcome::Unknown));
    assert_eq!(q.first_frame(cmd), None);
    assert_eq!(q.queue().current(), None);
}

fn settle(q: &mut Comparator, sent: &Dispatch, result: Outcome) {
    let cmd = &sent.play.command_id;
    assert_eq!(q.revocation(), None);
    assert!(q.resolve_dispatch(sent, result));
    assert!(!q.resolve_dispatch(sent, result));
    assert!(!q.resolve(&sent.origin, cmd, "f1", result));
    assert!(!q.resolve(&sent.origin, cmd, "f1", Outcome::Cancelled));
    assert_eq!(q.lost_response(cmd), None);
    assert_eq!(q.outcome(cmd), Some(result));
    assert_eq!(q.first_frame(cmd), Some(true));
}

fn prepare_d(q: &mut Comparator, state: Snapshot) {
    assert!(q.admit(state, vec![item(4, "d")]).unwrap().accepted);
    assert_eq!(q.reserve(), Some(4));
    assert!(q.prepared(4));
}

#[test]
fn cut_after_lost_frame_reply_accepts_the_origin_receipt() {
    for first_cut in [BACK, OFF] {
        for result in [Outcome::Completed, Outcome::Partial] {
            let (mut q, sent) = begin("c");
            lose_frame_reply(&mut q, &sent, 103);
            let receipt = q.observe(first_cut).unwrap();
            q.observe(BACK).unwrap();
            uncertain(&mut q, BACK, &sent);
            assert_eq!(receipt.discarded, [3]);
            prepare_d(&mut q, BACK);
            assert!(!q.try_start(BACK, play(4, "fd", "cd")).unwrap());
            settle(&mut q, &sent, result);
            assert!(q.try_start(BACK, play(4, "fd", "cd")).unwrap());
            assert_eq!(q.observe(first_cut).unwrap(), receipt);
            no_replay(&mut q, BACK, &sent);
            assert_eq!(q.queue().current(), Some(4));
            assert_eq!(q.queue().discarded(), [3]);
        }
    }
}

#[test]
fn clear_after_lost_frame_reply_preserves_the_origin_receipt_in_both_orders() {
    for ack_first in [false, true] {
        for result in [Outcome::Completed, Outcome::Partial] {
            let (mut q, sent) = begin("c");
            lose_frame_reply(&mut q, &sent, 103);
            let cancel = q.clear("c2").unwrap().unwrap();
            assert_eq!(q.cancel_outcome("c2"), Some(Outcome::Unknown));
            if ack_first {
                assert!(q.ack_cancel(&cancel));
            }
            uncertain(&mut q, ON, &sent);
            assert!(!q.admit(ON, vec![item(4, "d")]).unwrap().accepted);
            settle(&mut q, &sent, result);
            prepare_d(&mut q, ON);
            assert!(q.try_start(ON, play(4, "fd", "cd")).unwrap());
            assert_eq!(q.ack_cancel(&cancel), !ack_first);
            assert_eq!(q.cancel_outcome("c2"), Some(Outcome::Completed));
            assert_eq!(q.clear("c2").unwrap(), Some(cancel.clone()));
            assert!(!q.confirm_cancel(&cancel));
            assert_eq!(q.outcome("c1"), Some(result));
            assert_eq!(q.queue().current(), Some(4));
            assert_eq!(q.queue().discarded(), [3]);
        }
    }
}

#[test]
fn transport_loss_alone_cannot_validate_playback_revoked_before_the_callback() {
    for clear in [false, true] {
        for loss_before_cut in [false, true] {
            let (mut q, sent) = begin("c");
            if loss_before_cut {
                assert_eq!(q.lost_response("c1"), Some(sent.origin.clone()));
            }
            let state = if clear {
                let cancel = q.clear("c2").unwrap().unwrap();
                assert!(q.ack_cancel(&cancel));
                ON
            } else {
                q.observe(BACK).unwrap();
                BACK
            };
            uncertain(&mut q, state, &sent);
            assert_eq!(q.revocation(), Some(&sent));
            for result in [Outcome::Completed, Outcome::Partial] {
                assert!(!q.resolve(&sent.origin, "c1", "f1", result));
            }
            assert_eq!(q.first_frame("c1"), None);
            assert_eq!(q.outcome("c1"), Some(Outcome::Unknown));
            assert!(q.resolve(&sent.origin, "c1", "f1", Outcome::Cancelled));
            assert_eq!(q.first_frame("c1"), Some(false));
            prepare_d(&mut q, state);
            assert!(q.try_start(state, play(4, "fd", "cd")).unwrap());
            assert_eq!(q.queue().discarded(), [2, 3]);
        }
    }
}

#[test]
fn a_proven_stop_after_a_lost_frame_does_not_prove_silence() {
    let (mut q, sent) = begin("c");
    lose_frame_reply(&mut q, &sent, 103);
    let cancel = q.clear("stop").unwrap().unwrap();
    assert!(q.ack_cancel(&cancel));
    uncertain(&mut q, ON, &sent);
    assert!(q.confirm_cancel(&cancel));
    assert_eq!(q.outcome("c1"), Some(Outcome::Cancelled));
    assert_eq!(q.first_frame("c1"), None);
    assert_eq!(q.queue().discarded(), [3]);
    no_replay(&mut q, ON, &sent);
    prepare_d(&mut q, ON);
    assert!(q.try_start(ON, play(4, "fd", "cd")).unwrap());
}

#[test]
fn multipart_without_cut_continues_only_after_proven_completion() {
    for result in [Outcome::Completed, Outcome::Partial] {
        let (mut q, sent) = begin("b");
        assert_eq!(sent.part.total, 2);
        lose_frame_reply(&mut q, &sent, 103);
        uncertain(&mut q, ON, &sent);
        assert!(!q.abort_reservation(2));
        settle(&mut q, &sent, result);
        if result == Outcome::Completed {
            assert_eq!(q.reserve(), Some(3));
            assert!(q.prepared(3));
            let tail = q
                .dispatch(ON, play(3, "f1", "tail"), 120, END)
                .unwrap()
                .unwrap();
            assert_eq!(tail.part.index, 2);
            assert!(q.consume_first_frame(ON, &tail, 121, || true).unwrap());
            assert!(q.resolve(&sent.origin, "tail", "f1", Outcome::Completed));
            assert!(q.queue().discarded().is_empty());
        } else {
            assert_eq!(q.reserve(), None);
            assert_eq!(q.queue().discarded(), [3]);
        }
        prepare_d(&mut q, ON);
        assert!(q.try_start(ON, play(4, "fd", "cd")).unwrap());
    }
}

#[test]
fn prior_attempt_and_foreign_receipts_cannot_unlock_a_retry_after_cut() {
    let (mut q, first) = begin("c");
    lose_frame_reply(&mut q, &first, 103);
    assert!(q.resolve(&first.origin, "c1", "f1", Outcome::FailedBeforeStart));
    assert!(q.retry_allowed_at("c1", 104));
    let retry = q
        .dispatch(ON, play(2, "f1", "retry"), 105, END)
        .unwrap()
        .unwrap();
    assert_eq!(retry.attempt, 2);
    lose_frame_reply(&mut q, &retry, 106);
    q.observe(BACK).unwrap();
    no_replay(&mut q, BACK, &first);
    let mut wrong_attempt = retry.clone();
    wrong_attempt.attempt = first.attempt;
    assert!(!q.resolve_dispatch(&first, Outcome::Completed));
    assert!(!q.resolve_dispatch(&wrong_attempt, Outcome::Completed));
    let from = &first.origin;
    let newer = Session {
        generation: 8,
        ..from.clone()
    };
    let other = Session {
        worker_id: "w2".into(),
        ..from.clone()
    };
    for (guild, origin, cmd, request) in [
        (GUILD, from, "c1", "f1"),
        (GUILD + 1, from, "retry", "f1"),
        (GUILD, &newer, "retry", "f1"),
        (GUILD, &other, "retry", "f1"),
        (GUILD, from, "retry", "other"),
    ] {
        assert!(!q.resolve_for(guild, origin, cmd, request, Outcome::Completed));
    }
    uncertain(&mut q, BACK, &retry);
    settle(&mut q, &retry, Outcome::Completed);
    assert_eq!(q.first_frame("c1"), Some(false));
    assert_eq!(q.outcome("c1"), Some(Outcome::FailedBeforeStart));
    assert_eq!(q.queue().discarded(), [3]);
}

#[test]
fn proof_of_no_frame_after_cut_does_not_restore_a_superseded_reservation() {
    let (mut q, sent) = begin("c");
    lose_frame_reply(&mut q, &sent, 103);
    q.observe(BACK).unwrap();
    prepare_d(&mut q, BACK);
    assert!(q.resolve(&sent.origin, "c1", "f1", Outcome::FailedBeforeStart));
    assert_eq!(q.first_frame("c1"), Some(false));
    assert!(!q.retry_allowed_at("c1", 110));
    assert_eq!(q.queue().reserved(), Some(4));
    assert!(q.try_start(BACK, play(4, "fd", "cd")).unwrap());
}
