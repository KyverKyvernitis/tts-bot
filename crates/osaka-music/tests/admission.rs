//! 03B to 03C boundary. A successful dispatch reserves a source but does not
//! count a frame. The mixer and the panel cut are ordered, even at equal time.
use osaka_music::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
};

const SCOPE: Scope = Scope {
    bot_id: 123456789012345680,
    guild_id: 123456789012345678,
};
const ON: QueueState = QueueState {
    revision: 7,
    enabled: true,
    last_disabled: 0,
    generation: 0,
};
const OFF: QueueState = QueueState {
    revision: 8,
    enabled: false,
    last_disabled: 8,
    generation: 0,
};
const AGAIN: QueueState = QueueState {
    revision: 9,
    enabled: true,
    ..OFF
};

fn part(n: u32) -> Command {
    let start = (n - 1) * 84;
    let text = (start..(start + 84).min(241))
        .map(|i| format!("t{i:03}"))
        .collect::<Vec<_>>()
        .join(" ");
    Command {
        scope: SCOPE,
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        tts_request_id: "f1".into(),
        command_id: format!("play-{n}"),
        deadline_ms: 90_000,
        action: Action::Play {
            text,
            engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
            group: "one".into(),
            part: n,
        },
    }
}

fn setup() -> Playback {
    let mut model = Playback::default();
    assert!(model.claim(SCOPE, part(1).origin));
    model.observe_queue(SCOPE, ON).unwrap();
    model
}

fn completed(cmd: &Command) -> Receipt {
    Receipt {
        scope: cmd.scope,
        command_id: cmd.command_id.clone(),
        tts_request_id: cmd.tts_request_id.clone(),
        generation: cmd.origin.generation,
        worker_id: cmd.origin.worker_id.clone(),
        first_frame_observed: Some(true),
        outcome: Outcome::Completed,
        partial_playback: false,
        ok: true,
    }
}

fn reserved(model: &mut Playback, cmd: &Command, token: u64) -> Result<Decision, Reject> {
    let decision = model.submit_via(cmd, Wire::Current, Some(ON.admission(Some(token))), 0)?;
    if decision == Decision::Accepted {
        model.synthesized(cmd, "gtts", 0)?;
    }
    Ok(decision)
}

#[test]
fn sent_b_cannot_start_after_a_cut_even_if_the_observer_skipped_revision_eight() {
    for skip in [true, false] {
        for frame_first in [false, true] {
            let mut model = setup();
            let b = part(1);
            assert_eq!(reserved(&mut model, &b, 2), Ok(Decision::Accepted));
            if frame_first {
                assert_eq!(model.first_frame(&b, 103), Ok(true));
            }
            let observations = if skip { vec![AGAIN] } else { vec![OFF, AGAIN] };
            let revoked: Vec<_> = observations
                .into_iter()
                .filter_map(|o| model.observe_queue(SCOPE, o).unwrap())
                .collect();
            assert_eq!(model.observe_queue(SCOPE, AGAIN), Ok(None));
            if frame_first {
                assert!(revoked.is_empty());
                assert_eq!(model.first_frame(&b, 103), Ok(false));
                model.report(&b, completed(&b)).unwrap();
                assert_eq!(model.starts(&b), 1);
                assert_eq!(model.submit(&part(2), 104), Err(Reject::Conflict));
            } else {
                assert_eq!(revoked, [b.command_id.as_str()]);
                assert_eq!(model.first_frame(&b, 103), Err(Reject::Stale));
                assert!(model.report(&b, completed(&b)).is_err());
                let proof = model.receipt(&b).unwrap();
                assert_eq!(
                    (proof.outcome, proof.first_frame_observed),
                    (Outcome::Cancelled, Some(false))
                );
                assert_eq!(model.starts(&b), 0);
            }
            let d = Command {
                command_id: "c4".into(),
                tts_request_id: "f2".into(),
                ..b
            };
            assert_eq!(
                model.submit_via(&d, Wire::V1, Some(AGAIN.admission(Some(4))), 105),
                Ok(Decision::Accepted)
            );
            model.synthesized(&d, "gtts", 105).unwrap();
            assert_eq!(model.first_frame(&d, 106), Ok(true));
        }
    }
}

#[test]
fn authorization_suspends_on_a_bad_snapshot_and_rejects_stale_generation() {
    let mut model = setup();
    let b = part(1);
    reserved(&mut model, &b, 2).unwrap();
    assert_eq!(
        model.observe_queue(
            SCOPE,
            QueueState {
                enabled: false,
                ..ON
            }
        ),
        Err(Reject::Invalid)
    );
    assert_eq!(model.first_frame(&b, 103), Err(Reject::Stale));
    assert_eq!(model.observe_queue(SCOPE, ON), Ok(None));
    let generation = QueueState {
        generation: 1,
        ..ON
    };
    assert_eq!(
        model.observe_queue(SCOPE, generation),
        Ok(Some(b.command_id.clone()))
    );
    assert_eq!(model.observe_queue(SCOPE, ON), Err(Reject::Stale));
    let d = Command {
        command_id: "c4".into(),
        tts_request_id: "f2".into(),
        ..b
    };
    assert_eq!(reserved(&mut model, &d, 4), Err(Reject::Stale));
    assert_eq!(model.active(SCOPE), None);
}

#[test]
fn an_unconfirmed_source_needs_reconciliation_after_a_cut() {
    let mut model = setup();
    let b = part(1);
    reserved(&mut model, &b, 2).unwrap();
    model.lose_response(&b).unwrap();
    assert_eq!(model.observe_queue(SCOPE, AGAIN), Ok(None));
    assert!(model.first_frame(&b, 103).is_err());
    assert_eq!(model.active(SCOPE), Some("f1"));
    assert_eq!(model.receipt(&b).unwrap().first_frame_observed, None);
    assert!(!model.can_retry(&b, 104));
    let proof = Receipt {
        outcome: Outcome::FailedBeforeStart,
        first_frame_observed: Some(false),
        ok: false,
        ..completed(&b)
    };
    model.report(&b, proof).unwrap();
    assert_eq!(model.active(SCOPE), None);
    assert!(!model.can_retry(&b, 105));
}

#[test]
fn three_gtts_parts_advance_in_order_once_and_retain_their_voice_metadata() {
    let mut model = setup();
    let mut text = vec![];
    assert_eq!(reserved(&mut model, &part(2), 2), Err(Reject::Conflict));
    for n in 1..=3 {
        let cmd = part(n);
        let Action::Play {
            text: words,
            engine,
            voice,
            format,
            ..
        } = &cmd.action
        else {
            unreachable!()
        };
        assert_eq!(
            (engine.as_str(), voice.as_str(), format.as_str()),
            ("gtts", "pt", "mp3")
        );
        assert_eq!(words.len(), if n == 3 { 364 } else { 419 });
        text.push(words.clone());
        let token = u64::from(n);
        assert_eq!(reserved(&mut model, &cmd, token), Ok(Decision::Accepted));
        model.synthesized(&cmd, "gtts", 10).unwrap();
        assert_eq!(
            model.progress(&cmd).unwrap().effective_engine.as_deref(),
            Some("gtts")
        );
        assert_eq!(model.first_frame(&cmd, 20), Ok(true));
        model.report(&cmd, completed(&cmd)).unwrap();
        assert_eq!(
            reserved(&mut model, &cmd, token),
            Ok(Decision::Replay(Some(completed(&cmd))))
        );
        let duplicate = Command {
            command_id: format!("duplicate-{n}"),
            ..cmd.clone()
        };
        assert_eq!(
            reserved(&mut model, &duplicate, token + 10),
            Err(Reject::Conflict)
        );
        assert_eq!(model.starts(&cmd), 1);
        if n == 1 {
            assert_eq!(reserved(&mut model, &part(3), 3), Err(Reject::Conflict));
            assert_eq!(reserved(&mut model, &part(2), 1), Err(Reject::Conflict));
            model.restart().unwrap();
        }
    }
    let message = text.join(" ");
    assert_eq!(message.len(), 1204);
    assert!(message.ends_with("t240"));
    assert_eq!(model.receipt(&part(1)), Some(&completed(&part(1))));
    assert_eq!(model.active(SCOPE), None);
}

#[test]
fn cancelling_between_or_during_parts_suppresses_only_that_request() {
    for during_second in [false, true] {
        let mut model = setup();
        let first = part(1);
        reserved(&mut model, &first, 1).unwrap();
        model.first_frame(&first, 1).unwrap();
        model.report(&first, completed(&first)).unwrap();
        if during_second {
            reserved(&mut model, &part(2), 2).unwrap();
            model.first_frame(&part(2), 2).unwrap();
        }
        let cancel = Command {
            command_id: "c2".into(),
            action: Action::Cancel,
            ..first.clone()
        };
        model.submit(&cancel, 5).unwrap();
        model.confirm_cancel(&cancel).unwrap();
        assert_eq!(model.receipt(&first), Some(&completed(&first)));
        if !during_second {
            assert_eq!(reserved(&mut model, &part(2), 2), Ok(Decision::Cancelled));
        }
        assert_eq!(model.receipt(&part(2)).unwrap().outcome, Outcome::Cancelled);
        model.restart().unwrap();
        assert_eq!(reserved(&mut model, &part(3), 3), Ok(Decision::Cancelled));
        assert_eq!(model.starts(&part(3)), 0);
        let other = Command {
            tts_request_id: "f2".into(),
            command_id: "other".into(),
            ..first
        };
        assert_eq!(reserved(&mut model, &other, 4), Ok(Decision::Accepted));
        model.confirm_cancel(&cancel).unwrap();
        assert_eq!(model.first_frame(&other, 10), Ok(true));
    }
}

#[test]
fn a_preparation_failure_or_whole_group_eviction_releases_exactly_once() {
    let mut model = setup();
    let cmd = part(1);
    let a = ON.admission(Some(1));
    reserved(&mut model, &cmd, 1).unwrap();
    assert_eq!(
        model.revoke_reservation(
            &cmd,
            Admission {
                token: Some(2),
                ..a
            }
        ),
        Err(Reject::Stale)
    );
    assert_eq!(model.revoke_reservation(&cmd, a), Ok(true));
    assert_eq!(model.revoke_reservation(&cmd, a), Ok(false));
    assert!(model.first_frame(&cmd, 10).is_err());
    assert_eq!(model.active(SCOPE), None);
    assert_eq!(reserved(&mut model, &part(2), 2), Ok(Decision::Cancelled));
    let other = Command {
        tts_request_id: "f2".into(),
        command_id: "other".into(),
        ..cmd
    };
    assert_eq!(reserved(&mut model, &other, 4), Ok(Decision::Accepted));
    assert_eq!(model.first_frame(&other, 11), Ok(true));
}

#[test]
fn a_stale_attempt_or_token_cannot_consume_or_revoke_the_current_part() {
    let mut model = setup();
    let first = part(1);
    let a = ON.admission(Some(1));
    reserved(&mut model, &first, 1).unwrap();
    model
        .report(
            &first,
            Receipt {
                outcome: Outcome::FailedBeforeStart,
                ok: false,
                first_frame_observed: Some(false),
                ..completed(&first)
            },
        )
        .unwrap();
    let retry = Command {
        command_id: "retry-1".into(),
        ..first.clone()
    };
    reserved(&mut model, &retry, 1).unwrap();
    assert_eq!(
        model.consume_reserved(&first, a, OFF, 10),
        Err(Reject::Stale)
    );
    assert_eq!(
        model.consume_reserved(&retry, ON.admission(Some(2)), OFF, 11),
        Err(Reject::Stale)
    );
    assert_eq!(model.consume_reserved(&retry, a, ON, 12), Ok(true));
    assert_eq!(model.consume_reserved(&retry, a, ON, 13), Ok(false));
    assert_eq!(model.starts(&first), 0);
    assert_eq!(model.starts(&retry), 1);
}

#[test]
fn panel_toggle_preserves_music_and_history_in_both_frame_orders() {
    use osaka_music::history::Track;
    for frame_first in [false, true] {
        let mut model = setup();
        let cmd = part(1);
        let music = model.music_mut(SCOPE, &cmd.origin).unwrap();
        for (id, user) in [("one", 11), ("two", 22), ("three", 33)] {
            assert!(music.enqueue(Track::new(id, "same", user)));
        }
        assert!(music.skip());
        assert!(music.update_playback(music.playback_token(), 34_000, false));
        let before = music.clone();
        let a = ON.admission(Some(2));
        reserved(&mut model, &cmd, 2).unwrap();
        if frame_first {
            assert_eq!(model.consume_reserved(&cmd, a, ON, 103), Ok(true));
            assert_eq!(model.observe_queue(SCOPE, AGAIN), Ok(None));
            model.report(&cmd, completed(&cmd)).unwrap();
        } else {
            assert_eq!(
                model.consume_reserved(&cmd, a, AGAIN, 103),
                Err(Reject::Stale)
            );
            assert_eq!(model.receipt(&cmd).unwrap().outcome, Outcome::Cancelled);
        }
        assert_eq!(model.music(SCOPE), Some(&before));
        assert_eq!(model.starts(&cmd), u32::from(frame_first));
    }
}

#[test]
fn a_reservation_needs_observed_synthesis_even_through_the_direct_callback() {
    for wire in [Wire::Current, Wire::V1] {
        let mut model = setup();
        let cmd = part(1);
        let a = ON.admission(Some(1));
        assert_eq!(
            model.submit_via(&cmd, wire, Some(a), 0),
            Ok(Decision::Accepted)
        );
        assert_eq!(model.first_frame(&cmd, 1), Err(Reject::Stale));
        assert_eq!(model.consume_reserved(&cmd, a, ON, 1), Err(Reject::Stale));
        assert_eq!(model.starts(&cmd), 0);
        assert_eq!(model.receipt(&cmd), None);

        let mut swapped = cmd.clone();
        if let Action::Play { voice, .. } = &mut swapped.action {
            *voice = "other".into();
        }
        assert_eq!(
            model.synthesized(&swapped, "gtts", 2),
            Err(Reject::Conflict)
        );
        assert_eq!(model.progress(&cmd).unwrap().effective_engine, None);
        model.synthesized(&cmd, "gtts", 3).unwrap();
        assert_eq!(model.consume_reserved(&cmd, a, ON, 4), Ok(true));
        assert_eq!(model.synthesized(&cmd, "edge", 5), Err(Reject::Conflict));
        assert_eq!(
            model.progress(&cmd).unwrap().effective_engine.as_deref(),
            Some("gtts")
        );
        assert_eq!(model.consume_reserved(&cmd, a, ON, 6), Ok(false));
        assert_eq!(model.starts(&cmd), 1);
    }
}

#[test]
fn an_engine_mismatch_cannot_be_ignored_relabelled_or_replayed() {
    let a = ON.admission(Some(1));
    for stamp in [Some(a), None] {
        for (actual, error) in [("edge", Reject::Conflict), (" ", Reject::Invalid)] {
            let mut model = setup();
            let cmd = part(1);
            model.submit_via(&cmd, Wire::Current, stamp, 0).unwrap();
            assert_eq!(model.synthesized(&cmd, actual, 1), Err(error));
            assert_eq!(
                model.progress(&cmd).unwrap().effective_engine.as_deref(),
                Some(actual)
            );
            assert!(model.synthesized(&cmd, "gtts", 2).is_err());
            assert!(model.first_frame(&cmd, 3).is_err());
            assert!(model.consume_reserved(&cmd, a, ON, 3).is_err());
            assert!(model.report(&cmd, completed(&cmd)).is_err());
            let failure = model.receipt(&cmd).unwrap().clone();
            failure.validate().unwrap();
            assert_eq!(failure.outcome, Outcome::FailedBeforeStart);
            assert_eq!(model.active(SCOPE), None);
            assert_eq!(model.starts(&cmd), 0);
            model.restart().unwrap();
            assert_eq!(
                model.submit_via(&cmd, Wire::Current, stamp, 4),
                Ok(Decision::Replay(Some(failure)))
            );
            assert!(model.can_retry(&cmd, 5));
            let retry = Command {
                command_id: "retry".into(),
                ..cmd.clone()
            };
            model.submit_via(&retry, Wire::Current, stamp, 5).unwrap();
            assert!(model.synthesized(&cmd, "edge", 6).is_err());
            model.synthesized(&retry, "gtts", 6).unwrap();
            assert_eq!(model.first_frame(&retry, 7), Ok(true));
            assert_eq!((model.starts(&cmd), model.starts(&retry)), (0, 1));
        }
    }
}

#[test]
fn a_conflicting_second_observation_after_a_packet_cannot_prove_non_start() {
    let mut model = setup();
    let cmd = part(1);
    reserved(&mut model, &cmd, 1).unwrap();
    model.first_packet(&cmd, 1).unwrap();
    assert_eq!(model.synthesized(&cmd, "edge", 2), Err(Reject::Conflict));
    assert_eq!(
        model.consume_reserved(&cmd, ON.admission(Some(1)), ON, 3),
        Err(Reject::Stale)
    );
    let receipt = model.receipt(&cmd).unwrap();
    assert_eq!(
        (receipt.outcome, receipt.first_frame_observed),
        (Outcome::Unknown, None)
    );
    assert_eq!(model.starts(&cmd), 0);
    assert_eq!(model.active(SCOPE), Some("f1"));
    assert!(!model.can_retry(&cmd, 4));
    // Evidence from the original executor still settles an uncertain play.
    model.report(&cmd, completed(&cmd)).unwrap();
    assert_eq!(model.starts(&cmd), 1);
    assert!(!model.can_retry(&cmd, 5));
}

#[test]
fn the_first_part_fixes_the_authorized_voice_engine_and_format() {
    let mut model = setup();
    let first = part(1);
    reserved(&mut model, &first, 1).unwrap();
    assert_eq!(model.first_frame(&first, 1), Ok(true));
    model.report(&first, completed(&first)).unwrap();
    for change in ["engine", "voice", "format"] {
        let mut second = part(2);
        let Action::Play {
            engine,
            voice,
            format,
            ..
        } = &mut second.action
        else {
            unreachable!()
        };
        match change {
            "engine" => *engine = "edge".into(),
            "voice" => *voice = "other".into(),
            _ => *format = "wav".into(),
        }
        assert_eq!(reserved(&mut model, &second, 2), Err(Reject::Conflict));
        assert_eq!(model.progress(&second), None);
    }
    assert_eq!(reserved(&mut model, &part(2), 2), Ok(Decision::Accepted));
    assert_eq!(
        model.consume_reserved(&part(2), ON.admission(Some(2)), ON, 2),
        Ok(true)
    );
}

#[test]
fn a_suspension_blocks_playout_but_cannot_hide_conflicting_synthesis() {
    let mut model = setup();
    let cmd = part(1);
    reserved(&mut model, &cmd, 1).unwrap();
    let bad = QueueState {
        last_disabled: 0,
        ..OFF
    };
    assert_eq!(model.observe_queue(SCOPE, bad), Err(Reject::Invalid));
    assert_eq!(model.synthesized(&cmd, "edge", 2), Err(Reject::Conflict));
    let corrected = QueueState { revision: 8, ..ON };
    model.observe_queue(SCOPE, corrected).unwrap();
    assert_eq!(model.first_frame(&cmd, 3), Err(Reject::Stale));
    assert_eq!(model.starts(&cmd), 0);
    assert_eq!(
        model.receipt(&cmd).unwrap().outcome,
        Outcome::FailedBeforeStart
    );
}
