//! Offline checks of the queue-facing guarantees from the v1 voice scenarios.
use nucleo_fluxo_tts::replay::{MemoryBudget, ReplayBuffer, ReplayError};
use osaka_tts::queue::{GuildQueue, Snapshot};
use osaka_tts::{Comparator, Outcome, Play, Session};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use tts_policy::pending::Entry;

const GUILD: u64 = 123_456_789_012_345_678;
const CONTROL: u64 = 123_456_789_012_345_679;
const END_MS: u64 = 36_000;
const A: u64 = 1;
const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;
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
const REENABLED: Snapshot = Snapshot {
    revision: 9,
    tts_revision: 9,
    enabled: true,
    last_disabled: 8,
};

fn item(token: u64) -> Entry {
    let (group, signature) = match token {
        A => ("a", "a"),
        B => ("b", "same"),
        C => ("c", "c"),
        D => ("d", "same"),
        _ => unreachable!(),
    };
    Entry {
        token,
        group: group.into(),
        signature: signature.into(),
    }
}

fn origin() -> Session {
    Session {
        bot_id: 123_456_789_012_345_680,
        worker_id: "w1".into(),
        generation: 7,
    }
}

fn play_a() -> Play {
    Play {
        token: A,
        tts_request_id: "f1".into(),
        command_id: "c1".into(),
    }
}

fn initial(guild: u64) -> Comparator {
    let mut model = Comparator::new(guild, origin(), 3).unwrap();
    model.observe(ON).unwrap();
    for token in [A, B, C] {
        assert!(model.admit(ON, vec![item(token)]).unwrap().accepted);
    }
    assert_eq!(model.reserve(), Some(A));
    assert!(model.prepared(A));
    assert!(model.try_start(ON, play_a()).unwrap());
    assert_eq!(model.reserve(), Some(B));
    assert_eq!(model.queue().pending(), [C]);
    model
}

#[test]
fn initial_read_and_disabled_notifications_need_no_pending_queue() {
    for first in [ON, OFF] {
        let mut queue = GuildQueue::new(3).unwrap();
        assert!(queue.observe(first).unwrap().discarded.is_empty());
        assert!(!queue.allocated());
        for _ in 0..2 {
            let receipt = queue.observe(OFF).unwrap();
            assert_eq!(receipt.tts_revision, 8);
            assert!(receipt.discarded.is_empty());
        }
        assert!(!queue.admit(OFF, vec![item(A)]).unwrap().accepted);
        assert_eq!(queue.reserve(), None);
        assert!(!queue.allocated());
    }
}

#[test]
fn birthday_after_cut_is_not_a_second_tts_revision() {
    let mut model = initial(GUILD);
    let birthday = Snapshot { revision: 9, ..OFF };
    let receipt = model.observe(birthday).unwrap();
    assert_eq!(receipt.tts_revision, 8);
    assert_eq!(receipt.discarded, [B, C]);
    // The TTS acknowledgement was lost. Redeliver the section, then an old snapshot.
    assert_eq!(model.observe(OFF).unwrap().discarded, receipt.discarded);
    model.observe(ON).unwrap();
    assert_eq!(model.queue().snapshot(), Some(birthday));
    assert_eq!(model.queue().discarded(), &[B, C]);
    assert_eq!(model.queue().current(), Some(A));
    assert!(!model.admit(birthday, vec![item(D)]).unwrap().accepted);
    assert!(model.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert!(!model.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert_eq!(model.outcome("c1"), Some(Outcome::Completed));
    assert_eq!(model.queue().next(), None);
}

#[test]
fn admission_reconciles_the_cut_even_before_the_next_poll() {
    for saw_disabled in [false, true] {
        let mut model = initial(GUILD);
        if saw_disabled {
            model.observe(OFF).unwrap();
            assert!(!model.admit(OFF, vec![item(D)]).unwrap().accepted);
        }
        assert!(model.admit(REENABLED, vec![item(D)]).unwrap().accepted);
        assert!(!model.prepared(B));
        assert_eq!(model.queue().discarded(), &[B, C]);
        assert_eq!(model.queue().current(), Some(A));
        assert_eq!(model.queue().generation(), 0);
        let stamp = model.queue().stamp(D).unwrap();
        assert_eq!((stamp.admission_revision, stamp.queue_generation), (9, 0));
        assert!(model.resolve(&origin(), "c1", "f1", Outcome::Completed));
        assert_eq!(model.reserve(), Some(D));
        assert!(model.prepared(D));
        let play_d = Play {
            token: D,
            tts_request_id: "f4".into(),
            command_id: "c4".into(),
        };
        assert!(model.try_start(REENABLED, play_d).unwrap());
        assert_eq!(model.queue().current(), Some(D));
    }
}

#[test]
fn reservation_without_audio_is_not_playback() {
    let mut model = initial(GUILD);
    assert!(model.resolve(&origin(), "c1", "f1", Outcome::Completed));
    let play_b = Play {
        token: B,
        tts_request_id: "fb".into(),
        command_id: "cb".into(),
    };
    assert!(!model.try_start(ON, play_b).unwrap());
    assert_eq!(model.queue().current(), None);
    assert_eq!(model.queue().reserved(), Some(B));
    assert!(model.clear("c2").unwrap().is_none());
    assert_eq!(model.queue().generation(), 1);
    assert_eq!(model.queue().discarded(), &[B, C]);
    assert!(!model.prepared(B));
    assert_eq!(model.queue().next(), None);
}

#[test]
fn clear_at_12s_and_34s_cancels_only_the_original_speech() {
    use Event::*;
    enum Event {
        Rebind,
        Clear,
        Confirm,
        ScheduledEnd,
    }

    for clear_ms in [12_000, 34_000] {
        let mut model = initial(GUILD);
        let control = initial(CONTROL);
        let mut events = vec![
            (END_MS, 4, ScheduledEnd),
            (clear_ms, 2, Clear),
            (clear_ms + 1, 3, Confirm),
        ];
        if clear_ms == 34_000 {
            events.push((33_000, 1, Rebind));
        }
        events.sort_by_key(|&(at_ms, seq, _)| (at_ms, seq));
        let mut cancel = None;
        for (_, _, event) in events {
            match event {
                Rebind => model.bind(Session {
                    worker_id: "w2".into(),
                    ..origin()
                }),
                Clear => {
                    let target = model.clear("c2").unwrap().unwrap();
                    assert_eq!(target.guild_id, GUILD);
                    assert_eq!(target.session, origin());
                    assert_eq!(target.command_id, "c2");
                    assert_eq!(target.tts_request_id, "f1");
                    assert_eq!(model.queue().generation(), 1);
                    assert_eq!(model.queue().discarded(), &[B, C]);
                    assert!(model.queue().suspended());
                    assert!(!model.admit(ON, vec![item(D)]).unwrap().accepted);
                    assert_ne!(model.outcome("c1"), Some(Outcome::Cancelled));
                    cancel = Some(target);
                }
                Confirm => {
                    let target = cancel.take().unwrap();
                    let mut stale = target.clone();
                    stale.session.generation += 1;
                    assert!(!model.confirm_cancel(&stale));
                    assert!(model.queue().suspended());
                    assert!(model.confirm_cancel(&target));
                    assert!(!model.confirm_cancel(&target));
                    assert!(!model.queue().suspended());
                    assert_eq!(model.queue().current(), None);
                    assert_eq!(model.outcome("c1"), Some(Outcome::Cancelled));
                }
                ScheduledEnd => {
                    assert!(!model.resolve(&origin(), "c1", "f1", Outcome::Completed));
                    assert_eq!(model.outcome("c1"), Some(Outcome::Cancelled));
                    assert!(!model.prepared(B));
                    assert_eq!(model.queue().next(), None);
                }
            }
        }
        assert_eq!(control.queue().current(), Some(A));
        assert_eq!(control.queue().reserved(), Some(B));
        assert_eq!(control.queue().pending(), [C]);
        assert_eq!(control.queue().generation(), 0);
    }
}

#[test]
fn lost_result_at_30s_never_authorizes_replay() {
    let mut model = initial(GUILD);
    let new_session = Session {
        worker_id: "w2".into(),
        ..origin()
    };
    // The model takes no music state. Losing c1 and then rebinding must
    // still address w1, even after the expected duration of the speech.
    for at_ms in [30_000, 30_001, 30_002, END_MS] {
        match at_ms {
            30_000 => assert_eq!(model.lost_response("c1"), Some(origin())),
            30_001 => model.bind(new_session.clone()),
            30_002 => assert_eq!(model.lost_response("c1"), Some(origin())),
            END_MS => assert!(!model.resolve(&new_session, "c1", "f1", Outcome::Completed)),
            _ => unreachable!(),
        }
        assert_eq!(model.outcome("c1"), Some(Outcome::Unknown));
        assert!(!model.retry_allowed("c1"));
        assert!(!model.try_start(ON, play_a()).unwrap());
    }
    assert!(model.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert_eq!(model.outcome("c1"), Some(Outcome::Completed));
    assert!(!model.retry_allowed("c1"));
}

#[test]
fn explicit_partial_receipt_rules_out_another_route() {
    let mut model = initial(GUILD);
    assert!(!model.resolve(&origin(), "c1", "f1", Outcome::FailedBeforeStart));
    assert!(model.resolve(&origin(), "c1", "f1", Outcome::Partial));
    assert!(!model.retry_allowed("c1"));
    assert_eq!(model.queue().current(), None);
    assert_eq!(model.queue().reserved(), Some(B));
    assert_eq!(model.lost_response("c1"), None);
    assert!(!model.resolve(&origin(), "c1", "f1", Outcome::Completed));
    assert_eq!(model.outcome("c1"), Some(Outcome::Partial));
}

#[test]
fn late_playback_receipt_cannot_revive_a_revoked_reservation() {
    for outcome in [Outcome::Partial, Outcome::Completed] {
        for cut in [false, true] {
            let mut model = Comparator::new(GUILD, origin(), 3).unwrap();
            let play = Play {
                token: B,
                tts_request_id: "fb".into(),
                command_id: "cb".into(),
            };
            assert!(model.admit(ON, vec![item(B)]).unwrap().accepted);
            assert_eq!(model.reserve(), Some(B));
            assert!(model.prepared(B));
            assert!(model.unconfirmed(ON, play.clone()).unwrap());
            assert_eq!(model.outcome("cb"), Some(Outcome::Unknown));
            assert!(!model.retry_allowed("cb"));
            if cut {
                assert!(model.admit(REENABLED, vec![item(D)]).unwrap().accepted);
                assert_eq!(model.reserve(), Some(D));
                assert_eq!(model.revocation().unwrap().play, play);
                assert!(!model.resolve(&origin(), "cb", "fb", outcome));
                assert_eq!(model.outcome("cb"), Some(Outcome::Unknown));
                assert!(!model.retry_allowed("cb"));
                assert!(model.resolve(&origin(), "cb", "fb", Outcome::Cancelled));
            } else {
                assert!(model.resolve(&origin(), "cb", "fb", outcome));
            }
            assert!(!model.resolve(&origin(), "cb", "fb", outcome));
            assert_eq!(
                model.outcome("cb"),
                Some(if cut { Outcome::Cancelled } else { outcome })
            );
            assert!(!model.retry_allowed("cb"));
            let latest = if cut { REENABLED } else { ON };
            assert!(!model.try_start(latest, play).unwrap());
            assert_eq!(model.queue().current(), None);
            assert_eq!(model.queue().reserved(), cut.then_some(D));
        }
    }
}

#[test]
fn correcting_a_snapshot_does_not_acknowledge_an_unconfirmed_cancel() {
    let mut model = Comparator::new(GUILD, origin(), 3).unwrap();
    assert!(model.admit(ON, vec![item(A)]).unwrap().accepted);
    assert_eq!(model.reserve(), Some(A));
    assert!(model.prepared(A));
    assert!(model.unconfirmed(ON, play_a()).unwrap());
    assert_eq!(model.outcome("c1"), Some(Outcome::Unknown));
    let cancel = model.clear("c2").unwrap().unwrap();
    let missing_cut = Snapshot {
        last_disabled: 0,
        ..OFF
    };
    assert!(model.observe(missing_cut).is_err());
    assert!(!model.admit(REENABLED, vec![item(D)]).unwrap().accepted);
    assert!(!model.retry_allowed("c1"));
    assert!(model.confirm_cancel(&cancel));
    assert!(model.admit(REENABLED, vec![item(D)]).unwrap().accepted);
    assert_eq!(model.queue().generation(), 1);
    assert_eq!(model.queue().next(), Some(D));
}

#[test]
fn cancelling_one_reader_leaves_the_slow_reader_and_producer_alive() {
    let budget = Arc::new(MemoryBudget::new(6));
    let buffer = ReplayBuffer::new("unused", budget.clone(), 6, 6).unwrap();
    let fast = AtomicBool::new(false);
    let slow = AtomicBool::new(false);
    buffer.append(b"abcd").unwrap();
    assert_eq!(buffer.read_next_at(0, 4, &fast).unwrap().unwrap(), b"abcd");
    assert_eq!(buffer.read_next_at(0, 1, &slow).unwrap().unwrap(), b"a");
    fast.store(true, Ordering::Release);
    buffer.wake_readers();
    buffer.append(b"ef").unwrap();
    buffer.finish(None);
    assert!(matches!(
        buffer.read_next_at(4, 2, &fast),
        Err(ReplayError::Cancelled)
    ));
    assert_eq!(buffer.read_next_at(1, 5, &slow).unwrap().unwrap(), b"bcdef");
    assert_eq!(buffer.read_next_at(6, 1, &slow).unwrap(), None);
    assert_eq!(budget.used(), 6);
    drop(buffer);
    assert_eq!(budget.used(), 0);
}

#[test]
fn partial_synthesis_cannot_publish_cache() {
    let buffer = ReplayBuffer::new("unused", Arc::new(MemoryBudget::new(4)), 4, 4).unwrap();
    let cache = Path::new("unused/cache");
    buffer.append(b"abc").unwrap();
    assert!(matches!(
        buffer.copy_to(cache),
        Err(ReplayError::Incomplete)
    ));
    assert!(matches!(
        buffer.append(b"de"),
        Err(ReplayError::CapacityExceeded)
    ));
    buffer.finish(Some("provider stopped".into()));
    assert_eq!(buffer.read_at(0, 4).unwrap(), b"abc");
    assert!(matches!(
        buffer.copy_to(cache),
        Err(ReplayError::Incomplete)
    ));
}

#[test]
fn only_a_confirmed_non_start_allows_a_valid_retry() {
    for cut in [false, true] {
        let mut model = Comparator::new(GUILD, origin(), 1).unwrap();
        assert!(model.admit(ON, vec![item(A)]).unwrap().accepted);
        assert_eq!(model.reserve(), Some(A));
        assert!(!model.unconfirmed(ON, play_a()).unwrap());
        assert!(model.prepared(A));
        assert!(model.unconfirmed(ON, play_a()).unwrap());
        let retry = Play {
            command_id: "c3".into(),
            ..play_a()
        };
        assert_eq!(model.first_frame("c1"), None);
        assert!(!model.try_start(ON, retry.clone()).unwrap());
        assert!(!model.resolve(&origin(), "c1", "another", Outcome::FailedBeforeStart));
        assert!(!model.retry_allowed("c1"));
        assert!(model.resolve(&origin(), "c1", "f1", Outcome::FailedBeforeStart));
        assert_eq!(model.first_frame("c1"), Some(false));
        assert!(model.retry_allowed("c1"));
        let latest = if cut { REENABLED } else { ON };
        assert_eq!(model.try_start(latest, retry).unwrap(), !cut);
        assert_eq!(model.first_frame("c3"), (!cut).then_some(true));
        assert!(!model.retry_allowed("c1"));
    }
}

#[test]
fn command_reuse_and_delayed_clear_do_not_interfere_with_a_new_item() {
    let mut model = initial(GUILD);
    assert!(model.clear("c1").is_err());
    assert!(model.clear(&"x".repeat(97)).is_err());
    assert!(model
        .try_start(
            ON,
            Play {
                token: B,
                ..play_a()
            }
        )
        .is_err());
    assert!(model
        .try_start(
            ON,
            Play {
                tts_request_id: "x".repeat(81),
                ..play_a()
            }
        )
        .is_err());
    assert_eq!(model.queue().generation(), 0);
    let cancel = model.clear("c2").unwrap().unwrap();
    assert!(model.confirm_cancel(&cancel));
    assert!(model.admit(ON, vec![item(D)]).unwrap().accepted);
    assert_eq!(model.clear("c2").unwrap(), Some(cancel));
    assert_eq!(model.queue().generation(), 1);
    assert_eq!(model.queue().pending(), [D]);
}

#[test]
fn previously_cancelled_play_does_not_block_the_next_reservation() {
    let mut model = Comparator::new(GUILD, origin(), 2).unwrap();
    let cancel = osaka_tts::Cancel {
        guild_id: GUILD,
        session: origin(),
        command_id: "c2".into(),
        tts_request_id: "f1".into(),
    };
    model.cancelled_before_play(cancel.clone()).unwrap();
    model.cancelled_before_play(cancel).unwrap();
    assert!(model.admit(ON, vec![item(A), item(B)]).unwrap().accepted);
    assert_eq!(model.reserve(), Some(A));
    assert!(model.prepared(A));
    assert!(!model.try_start(ON, play_a()).unwrap());
    assert!(!model.retry_allowed("c1"));
    assert_eq!(model.queue().discarded(), &[A]);
    assert_eq!(model.reserve(), Some(B));
}
