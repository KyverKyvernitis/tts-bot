//! User 2/3 contract: a result for c2 is not, by itself, a result for c1.
use osaka_tts::{queue::Snapshot, Cancel, Comparator, Outcome, Play, Session};
use tts_policy::pending::Entry;

const GUILD: u64 = 123_456_789_012_345_678;
const ON: Snapshot = Snapshot {
    revision: 7,
    tts_revision: 7,
    enabled: true,
    last_disabled: 0,
};

fn owner() -> Session {
    Session {
        bot_id: 123_456_789_012_345_680,
        worker_id: "w1".into(),
        generation: 7,
    }
}

fn play(token: u64, request: &str, command: &str) -> Play {
    Play {
        token,
        tts_request_id: request.into(),
        command_id: command.into(),
    }
}

fn prepare(model: &mut Comparator, token: u64) {
    let item = Entry {
        token,
        group: format!("f{token}"),
        signature: "same".into(),
    };
    assert!(model.admit(ON, vec![item]).unwrap().accepted);
    assert_eq!(model.reserve(), Some(token));
    assert!(model.prepared(token));
}

fn clearing(guild_id: u64) -> (Comparator, Cancel) {
    let mut model = Comparator::new(guild_id, owner(), 2).unwrap();
    prepare(&mut model, 1);
    assert!(model.try_start(ON, play(1, "f1", "c1")).unwrap());
    let intent = model.clear("c2").unwrap().unwrap();
    assert!(model.queue().suspended());
    (model, intent)
}

#[test]
fn verified_play_result_survives_late_cancel_and_replay_on_the_next_request() {
    for terminal in [Outcome::Completed, Outcome::Partial] {
        let (mut model, intent) = clearing(GUILD);
        assert!(model.resolve(&owner(), "c1", "f1", terminal));
        assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Unknown));
        assert!(!model.queue().suspended());
        prepare(&mut model, 2);
        assert!(model.try_start(ON, play(2, "f2", "c3")).unwrap());

        // The original clear was for f1 only. Its redelivery must not clear f2.
        assert_eq!(model.clear("c2").unwrap(), Some(intent.clone()));
        assert!(model.ack_cancel(&intent));
        assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
        assert!(!model.ack_cancel(&intent));
        assert_eq!(model.outcome("c1"), Some(terminal));
        assert_eq!(model.first_frame("c1"), Some(true));
        assert!(!model.retry_allowed("c1"));
        assert_eq!(model.queue().generation(), 1);
        assert_eq!(model.queue().current(), Some(2));
        assert!(model.resolve(&owner(), "c3", "f2", Outcome::Completed));
    }
}

#[test]
fn absent_task_ack_does_not_prove_interruption_or_unlock_the_queue() {
    for terminal in [Outcome::Completed, Outcome::Partial] {
        let (mut model, intent) = clearing(GUILD);
        assert_eq!(model.lost_response("c1"), Some(owner()));
        assert!(model.ack_cancel(&intent));
        assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
        assert_eq!(model.outcome("c1"), Some(Outcome::Unknown));
        assert!(model.queue().suspended());
        assert!(!model.retry_allowed("c1"));
        assert_eq!(model.lost_response("c1"), Some(owner()));
        assert!(!model.resolve(&owner(), "c1", "f1", Outcome::FailedBeforeStart));

        assert!(model.resolve(&owner(), "c1", "f1", terminal));
        assert_eq!(model.outcome("c1"), Some(terminal));
        assert!(!model.queue().suspended());
        assert!(!model.confirm_cancel(&intent));
        assert_eq!(model.outcome("c1"), Some(terminal));
    }
}

#[test]
fn acknowledgement_can_precede_evidence_of_an_interruption() {
    let (mut model, intent) = clearing(GUILD);
    assert!(model.ack_cancel(&intent));
    assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
    assert_eq!(model.outcome("c1"), Some(Outcome::Unknown));
    assert!(model.queue().suspended());
    assert!(!model.ack_cancel(&intent));
    assert!(model.confirm_cancel(&intent));
    assert_eq!(model.outcome("c1"), Some(Outcome::Cancelled));
    assert!(!model.confirm_cancel(&intent));
    assert!(!model.queue().suspended());
}

#[test]
fn confirmed_interruption_is_final_and_cannot_acknowledge_a_second_clear() {
    let (mut model, intent) = clearing(GUILD);
    assert!(model.confirm_cancel(&intent));
    assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
    assert_eq!(model.outcome("c1"), Some(Outcome::Cancelled));
    assert_eq!(model.first_frame("c1"), Some(true));
    assert!(!model.retry_allowed("c1"));

    prepare(&mut model, 2);
    assert!(model.try_start(ON, play(2, "f2", "c3")).unwrap());
    let next = model.clear("c4").unwrap().unwrap();
    assert!(!model.resolve(&owner(), "c1", "f1", Outcome::Completed));
    assert!(!model.confirm_cancel(&intent));
    assert!(!model.ack_cancel(&intent));
    assert_eq!(model.outcome("c1"), Some(Outcome::Cancelled));
    assert_eq!(model.cancel_outcome("c4"), Some(Outcome::Unknown));
    assert_eq!(model.queue().current(), Some(2));
    assert!(model.queue().suspended());
    assert!(model.confirm_cancel(&next));
    assert_eq!(model.outcome("c3"), Some(Outcome::Cancelled));
}

#[test]
fn first_reply_to_an_old_clear_cannot_release_a_new_clear() {
    let (mut model, c2) = clearing(GUILD);
    assert!(model.resolve(&owner(), "c1", "f1", Outcome::Partial));
    prepare(&mut model, 2);
    assert!(model.try_start(ON, play(2, "f2", "c3")).unwrap());
    let c4 = model.clear("c4").unwrap().unwrap();
    assert!(model.ack_cancel(&c2));
    assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
    assert_eq!(model.cancel_outcome("c4"), Some(Outcome::Unknown));
    assert_eq!(model.outcome("c1"), Some(Outcome::Partial));
    assert_eq!(model.queue().current(), Some(2));
    assert!(model.queue().suspended());
    assert!(model.confirm_cancel(&c4));
    assert_eq!(model.outcome("c3"), Some(Outcome::Cancelled));
}

#[test]
fn same_worker_and_commands_cannot_cross_guild_bot_or_generation() {
    let (mut a, a_cancel) = clearing(GUILD);
    let (mut b, b_cancel) = clearing(GUILD + 1);
    let wrong_bot = Session {
        bot_id: owner().bot_id + 1,
        ..owner()
    };
    let stale = Session {
        generation: 6,
        ..owner()
    };
    for bad in [
        b_cancel.clone(),
        Cancel {
            session: wrong_bot,
            ..a_cancel.clone()
        },
        Cancel {
            session: stale,
            ..a_cancel.clone()
        },
    ] {
        assert!(!a.ack_cancel(&bad));
        assert!(!a.confirm_cancel(&bad));
        assert!(!a.resolve_for(bad.guild_id, &bad.session, "c1", "f1", Outcome::Completed));
        assert_eq!(a.cancel_outcome("c2"), Some(Outcome::Unknown));
        assert!(a.queue().suspended());
    }
    assert!(a.resolve_for(GUILD, &owner(), "c1", "f1", Outcome::Completed));
    assert!(b.confirm_cancel(&b_cancel));
    assert_eq!(a.outcome("c1"), Some(Outcome::Completed));
    assert_eq!(b.outcome("c1"), Some(Outcome::Cancelled));
}

#[test]
fn successor_needs_a_confirmed_transfer_even_after_the_play_result_arrives() {
    let (mut model, intent) = clearing(GUILD);
    let next = Session {
        worker_id: "w2".into(),
        generation: 8,
        ..owner()
    };
    model.bind(next.clone());
    assert_eq!(model.lost_response("c1"), Some(owner()));
    assert!(!model.transfer(&owner(), &next));
    assert!(!model.resolve(&next, "c1", "f1", Outcome::Completed));
    assert!(model.resolve(&owner(), "c1", "f1", Outcome::Completed));

    prepare(&mut model, 2);
    let d = play(2, "f2", "c3");
    assert!(!model.try_start(ON, d.clone()).unwrap());
    assert_eq!(model.queue().reserved(), Some(2));
    assert!(!model.transfer(
        &owner(),
        &Session {
            generation: 7,
            ..next.clone()
        }
    ));
    assert!(model.transfer(&owner(), &next));
    assert!(model.try_start(ON, d).unwrap());
    assert_eq!(model.lost_response("c3"), Some(next.clone()));
    assert!(model.ack_cancel(&intent));
    assert_eq!(model.cancel_outcome("c2"), Some(Outcome::Completed));
    assert_eq!(model.queue().current(), Some(2));
    assert!(!model.resolve(&owner(), "c3", "f2", Outcome::Completed));
    assert!(model.resolve(&next, "c3", "f2", Outcome::Completed));
}
