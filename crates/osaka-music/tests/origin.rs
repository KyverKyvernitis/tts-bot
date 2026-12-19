//! Executor side of a lost first-frame confirmation at the 03B/03C boundary.
//! The queue may miss the callback. Only the original attempt can settle it.

use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
};

const HOME: Scope = Scope {
    bot_id: 123_456_789_012_345_680,
    guild_id: 123_456_789_012_345_678,
};
const ON: QueueState = QueueState {
    revision: 7,
    enabled: true,
    last_disabled: 0,
    generation: 0,
};
// The observer missed revision 8 (disabled). A clear instead advances the queue generation.
const BACK: QueueState = QueueState {
    revision: 9,
    last_disabled: 8,
    ..ON
};
const CLEARED: QueueState = QueueState {
    generation: 1,
    ..ON
};

fn play(scope: Scope, name: &str, id: u64) -> Command {
    Command {
        scope,
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: format!("c{id}"),
        tts_request_id: format!("f{name}"),
        action: Action::Play {
            text: name.into(),
            engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
            group: name.into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

fn cancel(play: &Command) -> Command {
    Command {
        command_id: "stop-b".into(),
        action: Action::Cancel,
        ..play.clone()
    }
}

fn proof(play: &Command, outcome: Outcome, frame: bool) -> Receipt {
    Receipt {
        scope: play.scope,
        command_id: play.command_id.clone(),
        tts_request_id: play.tts_request_id.clone(),
        worker_id: play.origin.worker_id.clone(),
        generation: play.origin.generation,
        first_frame_observed: Some(frame),
        partial_playback: outcome == Outcome::Partial,
        outcome,
        ok: outcome == Outcome::Completed,
    }
}

fn reserve_b(state: &mut Playback, scope: Scope) -> Command {
    let b = play(scope, "b", 2);
    assert!(state.claim(scope, b.origin.clone()));
    assert_eq!(state.observe_queue(scope, ON), Ok(None));
    assert_eq!(
        state.submit_via(&b, Wire::Current, Some(ON.admission(Some(2))), 100),
        Ok(Decision::Accepted)
    );
    state.synthesized(&b, "gtts", 101).unwrap();
    b
}

fn lost_frame_confirmation(state: &mut Playback, b: &Command) {
    assert_eq!(
        state.consume_reserved(b, ON.admission(Some(2)), ON, 103),
        Ok(true)
    );
    state.lose_response(b).unwrap();
    assert_eq!(state.receipt(b), Some(&proof(b, Outcome::Unknown, true)));
}

#[test]
fn lost_confirmation_then_cut_or_clear_needs_the_play_result_before_d() {
    for next in [BACK, CLEARED] {
        for outcome in [Outcome::Completed, Outcome::Partial] {
            let mut state = Playback::default();
            let b = reserve_b(&mut state, HOME);
            lost_frame_confirmation(&mut state, &b);
            let stop = cancel(&b);
            if next == CLEARED {
                assert_eq!(state.submit(&stop, 104), Ok(Decision::Accepted));
                state.acknowledge_cancel(&stop).unwrap();
                assert!(state.cancel_acknowledged(&stop));
                assert_eq!(state.receipt(&stop), None);
            }
            assert_eq!(state.observe_queue(HOME, next), Ok(None));
            let ticket = ON.admission(Some(2));
            assert_eq!(state.revoke_reservation(&b, ticket), Ok(false));
            state.restart().unwrap();
            assert_eq!(
                state.report(&b, proof(&b, Outcome::FailedBeforeStart, false)),
                Err(Reject::Conflict)
            );
            assert_eq!(
                state.submit_via(&b, Wire::Current, Some(next.admission(Some(2))), 105),
                Err(Reject::Conflict)
            );
            assert_eq!(
                state.submit_via(&b, Wire::Current, Some(ticket), 105),
                Ok(Decision::Replay(Some(proof(&b, Outcome::Unknown, true))))
            );
            assert!(state.consume_reserved(&b, ticket, next, 106).is_err());
            assert!(!state.can_retry(&b, 106));
            let d = play(HOME, "d", 4);
            let fresh = next.admission(Some(4));
            assert_eq!(
                state.submit_via(&d, Wire::Current, Some(fresh), 107),
                Err(Reject::Busy)
            );
            assert_eq!(state.active(HOME), Some("fb"));
            assert_eq!(state.progress(&d), None);

            let done = proof(&b, outcome, true);
            state.report(&b, done.clone()).unwrap();
            assert_eq!(state.active(HOME), None);
            assert_eq!(
                state.submit_via(&d, Wire::Current, Some(fresh), 108),
                Ok(Decision::Accepted)
            );
            state.synthesized(&d, "gtts", 109).unwrap();
            state.report(&b, done.clone()).unwrap();
            if next == CLEARED {
                state.confirm_cancel(&stop).unwrap();
            }
            assert_eq!(
                state.submit_via(&b, Wire::Current, Some(ticket), 110),
                Ok(Decision::Replay(Some(done)))
            );
            assert_eq!(state.active(HOME), Some("fd"));
            assert_eq!(state.consume_reserved(&d, fresh, next, 111), Ok(true));
            assert_eq!((state.starts(&b), state.starts(&d)), (1, 1));
        }
    }
}

#[test]
fn cut_before_consumption_proves_zero_frames_even_if_the_reply_is_lost_later() {
    for next in [BACK, CLEARED] {
        let mut state = Playback::default();
        let b = reserve_b(&mut state, HOME);
        assert_eq!(
            state.observe_queue(HOME, next),
            Ok(Some(b.command_id.clone()))
        );
        state.lose_response(&b).unwrap();
        state.restart().unwrap();
        let ticket = ON.admission(Some(2));
        assert_eq!(
            state.consume_reserved(&b, ticket, next, 103),
            Err(Reject::Stale)
        );
        for outcome in [Outcome::Completed, Outcome::Partial] {
            assert_eq!(
                state.report(&b, proof(&b, outcome, true)),
                Err(Reject::Stale)
            );
        }
        assert_eq!(
            state.submit_via(&b, Wire::Current, Some(ticket), 104),
            Ok(Decision::Replay(Some(proof(&b, Outcome::Cancelled, false))))
        );
        assert_eq!(state.starts(&b), 0);
        assert_eq!(state.active(HOME), None);
        assert!(!state.can_retry(&b, 105));
    }
}

#[test]
fn identical_ids_in_other_guilds_or_bots_cannot_settle_a_missing_confirmation() {
    let mut state = Playback::default();
    let b = reserve_b(&mut state, HOME);
    let other_guild = reserve_b(
        &mut state,
        Scope {
            guild_id: HOME.guild_id + 1,
            ..HOME
        },
    );
    let other_bot = reserve_b(
        &mut state,
        Scope {
            bot_id: HOME.bot_id + 1,
            ..HOME
        },
    );
    lost_frame_confirmation(&mut state, &b);
    let stop = cancel(&b);
    assert_eq!(state.submit(&stop, 104), Ok(Decision::Accepted));
    state.acknowledge_cancel(&stop).unwrap();
    assert_eq!(state.observe_queue(HOME, CLEARED), Ok(None));
    for other in [other_guild, other_bot] {
        let proof = proof(&other, Outcome::Completed, true);
        assert_eq!(state.report(&b, proof.clone()), Err(Reject::Stale));
        assert_eq!(state.receipt(&other), None);
        assert_eq!(
            state.consume_reserved(&other, ON.admission(Some(2)), ON, 105),
            Ok(true)
        );
        state.report(&other, proof).unwrap();
        assert_eq!(state.active(other.scope), None);
        assert_eq!(state.starts(&other), 1);
    }
    assert_eq!(state.active(HOME), Some("fb"));
    assert_eq!(state.receipt(&b), Some(&proof(&b, Outcome::Unknown, true)));
    state.confirm_cancel(&stop).unwrap();
    assert_eq!(
        state.receipt(&b),
        Some(&proof(&b, Outcome::Cancelled, true))
    );
    assert_eq!(
        state.report(&b, proof(&b, Outcome::Completed, true)),
        Err(Reject::Stale)
    );
    assert_eq!(state.active(HOME), None);
    assert_eq!(state.starts(&b), 1);
}

#[test]
fn retry_and_owner_generation_fence_delayed_origin_reports() {
    let mut state = Playback::default();
    let first = reserve_b(&mut state, HOME);
    state
        .report(&first, proof(&first, Outcome::FailedBeforeStart, false))
        .unwrap();
    assert!(state.can_retry(&first, 102));
    let b = Command {
        command_id: "retry-b".into(),
        ..first.clone()
    };
    let ticket = ON.admission(Some(2));
    assert_eq!(
        state.submit_via(&b, Wire::Current, Some(ticket), 102),
        Ok(Decision::Accepted)
    );
    state.synthesized(&b, "gtts", 102).unwrap();
    lost_frame_confirmation(&mut state, &b);
    assert_eq!(state.observe_queue(HOME, BACK), Ok(None));
    let done = proof(&b, Outcome::Completed, true);
    for wrong in [
        proof(&first, Outcome::Completed, true),
        Receipt {
            worker_id: "w2".into(),
            ..done.clone()
        },
        Receipt {
            generation: done.generation + 1,
            ..done.clone()
        },
        Receipt {
            tts_request_id: "fd".into(),
            ..done.clone()
        },
    ] {
        assert_eq!(state.report(&b, wrong), Err(Reject::Stale));
        assert_eq!(state.receipt(&b), Some(&proof(&b, Outcome::Unknown, true)));
    }
    assert!(!state.release(HOME, &b.origin));
    state.report(&b, done.clone()).unwrap();
    assert!(state.release(HOME, &b.origin));
    assert!(!state.claim(HOME, b.origin.clone()));
    let mut d = play(HOME, "d", 4);
    d.origin.generation += 1;
    assert!(state.claim(HOME, d.origin.clone()));
    let fresh = BACK.admission(Some(4));
    assert_eq!(
        state.submit_via(&d, Wire::Current, Some(fresh), 105),
        Ok(Decision::Accepted)
    );
    state.synthesized(&d, "gtts", 106).unwrap();
    assert_eq!(state.report(&b, done), Err(Reject::Stale));
    let stale = Receipt {
        generation: b.origin.generation,
        ..proof(&d, Outcome::Completed, true)
    };
    assert_eq!(state.report(&d, stale), Err(Reject::Stale));
    assert_eq!(state.active(HOME), Some("fd"));
    assert_eq!(state.consume_reserved(&d, fresh, BACK, 107), Ok(true));
    assert_eq!(
        (state.starts(&first), state.starts(&b), state.starts(&d)),
        (0, 1, 1)
    );
}
