//! Recovery at the boundary between a queue snapshot and the mixer.
use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Scope},
};

const SCOPE: Scope = Scope {
    bot_id: 123456789012345680,
    guild_id: 123456789012345678,
};
const ON: QueueState = QueueState {
    revision: 7,
    last_disabled: 0,
    enabled: true,
    generation: 0,
};
const INCOMPLETE: QueueState = QueueState {
    revision: 8,
    enabled: false,
    ..ON
};

fn setup(model: &mut Playback, scope: Scope) -> Command {
    let b = Command {
        scope,
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: "cb".into(),
        tts_request_id: "fb".into(),
        deadline_ms: 90_000,
        action: Action::Play {
            text: "B".into(),
            engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
            group: "b".into(),
            part: 1,
        },
    };
    assert!(model.claim(scope, b.origin.clone()));
    assert_eq!(model.observe_queue(scope, ON), Ok(None));
    b
}

fn reserve(model: &mut Playback, cmd: &Command, queue: QueueState) {
    let admission = queue.admission(Some(2));
    assert_eq!(
        model.submit_via(cmd, Wire::Current, Some(admission), 100),
        Ok(Decision::Accepted)
    );
    model.synthesized(cmd, "gtts", 101).unwrap();
}

#[test]
fn an_old_callback_cannot_resume_a_reservation_after_an_incomplete_read() {
    for revision in [8, 10] {
        let mut model = Playback::default();
        let b = setup(&mut model, SCOPE);
        reserve(&mut model, &b, ON);
        let admission = ON.admission(Some(2));
        assert_eq!(model.observe_queue(SCOPE, INCOMPLETE), Err(Reject::Invalid));
        assert_eq!(
            model.consume_reserved(&b, admission, ON, 103),
            Err(Reject::Stale)
        );
        assert_eq!(model.first_frame(&b, 104), Err(Reject::Stale));
        assert_eq!(model.starts(&b), 0);
        assert_eq!(model.active(SCOPE), Some("fb"));
        assert_eq!(model.receipt(&b), None);

        // A corrected read with no intervening cut permits the original token.
        let corrected = QueueState { revision, ..ON };
        assert_eq!(
            model.consume_reserved(&b, admission, corrected, 105),
            Ok(true)
        );
        assert_eq!(
            model.consume_reserved(&b, admission, corrected, 106),
            Ok(false)
        );
        assert_eq!(model.starts(&b), 1);
    }
}

#[test]
fn a_correction_that_confirms_the_cut_revokes_the_original_token_once() {
    let mut model = Playback::default();
    let b = setup(&mut model, SCOPE);
    reserve(&mut model, &b, ON);
    let admission = ON.admission(Some(2));
    assert_eq!(
        model.consume_reserved(&b, admission, INCOMPLETE, 102),
        Err(Reject::Invalid)
    );
    assert_eq!(model.observe_queue(SCOPE, ON), Err(Reject::Stale));
    let off = QueueState {
        last_disabled: 8,
        ..INCOMPLETE
    };
    assert_eq!(
        model.observe_queue(SCOPE, off),
        Ok(Some(b.command_id.clone()))
    );
    assert_eq!(model.observe_queue(SCOPE, off), Ok(None));
    assert_eq!(model.receipt(&b).unwrap().outcome, Outcome::Cancelled);
    assert_eq!(model.active(SCOPE), None);
    assert_eq!(model.starts(&b), 0);
}

#[test]
fn the_highest_pending_revision_survives_both_kinds_of_restart() {
    // Start without a reservation so an Unknown receipt cannot mask a lost floor.
    let mut model = Playback::default();
    let b = setup(&mut model, SCOPE);
    let high = QueueState {
        revision: 12,
        ..INCOMPLETE
    };
    for invalid in [INCOMPLETE, high, high] {
        assert_eq!(model.observe_queue(SCOPE, invalid), Err(Reject::Invalid));
    }
    model.restart_worker("w1").unwrap();
    assert_eq!(model.observe_queue(SCOPE, INCOMPLETE), Err(Reject::Stale));
    model.restart().unwrap();
    for revision in [7, 8, 11] {
        assert_eq!(
            model.observe_queue(SCOPE, QueueState { revision, ..ON }),
            Err(Reject::Stale)
        );
        assert_eq!(model.submit(&b, 99), Err(Reject::Stale));
        assert_eq!(model.active(SCOPE), None);
    }
    let corrected = QueueState { revision: 12, ..ON };
    assert_eq!(model.observe_queue(SCOPE, corrected), Ok(None));
    reserve(&mut model, &b, corrected);
    assert_eq!(model.first_frame(&b, 103), Ok(true));
}

#[test]
fn restoring_a_reservation_still_requires_the_original_executors_result() {
    let mut model = Playback::default();
    let b = setup(&mut model, SCOPE);
    reserve(&mut model, &b, ON);
    assert_eq!(model.observe_queue(SCOPE, INCOMPLETE), Err(Reject::Invalid));
    model.restart().unwrap();
    let admission = ON.admission(Some(2));
    assert_eq!(model.observe_queue(SCOPE, ON), Err(Reject::Stale));
    assert_eq!(
        model.consume_reserved(&b, admission, ON, 103),
        Err(Reject::Stale)
    );
    assert_eq!(
        model.observe_queue(SCOPE, QueueState { revision: 8, ..ON }),
        Ok(None)
    );
    assert_eq!(model.first_frame(&b, 104), Err(Reject::Stale));
    assert_eq!(model.receipt(&b).unwrap().outcome, Outcome::Unknown);
    assert_eq!(model.active(SCOPE), Some("fb"));
    assert!(!model.can_retry(&b, 105));
    assert_eq!(model.starts(&b), 0);
}

#[test]
fn another_guild_or_bot_with_identical_ids_has_an_independent_floor() {
    let mut model = Playback::default();
    let blocked = setup(&mut model, SCOPE);
    reserve(&mut model, &blocked, ON);
    assert_eq!(model.observe_queue(SCOPE, INCOMPLETE), Err(Reject::Invalid));
    for scope in [
        Scope {
            guild_id: SCOPE.guild_id + 1,
            ..SCOPE
        },
        Scope {
            bot_id: SCOPE.bot_id + 1,
            ..SCOPE
        },
    ] {
        let other = setup(&mut model, scope);
        reserve(&mut model, &other, ON);
        assert_eq!(
            model.consume_reserved(&other, ON.admission(Some(2)), ON, 103),
            Ok(true)
        );
        assert_eq!(
            model.observe_queue(scope, QueueState { revision: 9, ..ON }),
            Ok(None)
        );
        assert_eq!(model.starts(&other), 1);
    }
    assert_eq!(model.observe_queue(SCOPE, ON), Err(Reject::Stale));
    assert_eq!(model.starts(&blocked), 0);
}

#[test]
fn a_new_voice_owner_inherits_the_floor_but_ignores_retired_callbacks() {
    let mut model = Playback::default();
    let old = setup(&mut model, SCOPE);
    reserve(&mut model, &old, ON);
    let old_admission = ON.admission(Some(2));
    assert_eq!(model.observe_queue(SCOPE, INCOMPLETE), Err(Reject::Invalid));
    assert_eq!(model.revoke_reservation(&old, old_admission), Ok(true));
    assert!(model.release(SCOPE, &old.origin));
    let next = Command {
        origin: Origin {
            worker_id: "w2".into(),
            generation: 8,
        },
        command_id: "cd".into(),
        tts_request_id: "fd".into(),
        ..old.clone()
    };
    assert!(model.claim(SCOPE, next.origin.clone()));
    // Neither a change of voice owner nor a queue clear proves panel revision 8.
    let cleared = QueueState {
        generation: 1,
        ..ON
    };
    assert_eq!(model.observe_queue(SCOPE, cleared), Err(Reject::Stale));
    assert_eq!(model.submit(&next, 99), Err(Reject::Stale));
    let corrected = QueueState {
        revision: 8,
        ..cleared
    };
    assert_eq!(model.observe_queue(SCOPE, corrected), Ok(None));
    reserve(&mut model, &next, corrected);
    // A retired queue packet and a retired worker carrying a current-generation
    // packet must both be rejected before either can raise the new floor.
    let late = QueueState {
        revision: u64::MAX,
        ..INCOMPLETE
    };
    assert_eq!(model.observe_queue(SCOPE, late), Err(Reject::Stale));
    let forged = QueueState {
        generation: 1,
        ..late
    };
    assert_eq!(
        model.consume_reserved(&old, old_admission, forged, 102),
        Err(Reject::Stale)
    );
    assert_eq!(
        model.consume_reserved(&next, corrected.admission(Some(2)), corrected, 103),
        Ok(true)
    );
    assert_eq!(model.starts(&old), 0);
    assert_eq!(model.starts(&next), 1);
}

#[test]
fn a_clear_during_recovery_cannot_be_undone_by_the_previous_queue() {
    let mut model = Playback::default();
    let b = setup(&mut model, SCOPE);
    reserve(&mut model, &b, ON);
    let incomplete_after_clear = QueueState {
        generation: 1,
        ..INCOMPLETE
    };
    assert_eq!(
        model.observe_queue(SCOPE, incomplete_after_clear),
        Err(Reject::Invalid)
    );
    let corrected = QueueState { revision: 8, ..ON };
    assert_eq!(
        model.consume_reserved(&b, ON.admission(Some(2)), corrected, 103),
        Err(Reject::Stale)
    );
    assert_eq!(model.starts(&b), 0);
    assert_eq!(
        model.observe_queue(
            SCOPE,
            QueueState {
                generation: 1,
                ..corrected
            }
        ),
        Ok(Some(b.command_id.clone()))
    );
    assert_eq!(model.receipt(&b).unwrap().outcome, Outcome::Cancelled);
}

#[test]
fn saving_off_twice_cannot_invent_a_second_cut_or_lower_the_floor() {
    let mut model = Playback::default();
    setup(&mut model, SCOPE);
    let disabled = QueueState {
        last_disabled: 8,
        ..INCOMPLETE
    };
    model.observe_queue(SCOPE, disabled).unwrap();
    let wrong = QueueState {
        last_disabled: 9,
        revision: 9,
        ..disabled
    };
    assert_eq!(model.observe_queue(SCOPE, wrong), Err(Reject::Invalid));
    model.restart().unwrap();
    assert_eq!(model.observe_queue(SCOPE, disabled), Err(Reject::Stale));
    let saved_again = QueueState {
        revision: 9,
        ..disabled
    };
    assert_eq!(model.observe_queue(SCOPE, saved_again), Ok(None));
    let enabled = QueueState {
        revision: 10,
        last_disabled: 8,
        ..ON
    };
    assert_eq!(model.observe_queue(SCOPE, enabled), Ok(None));
}
