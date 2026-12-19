//! Standalone regression traces for the executor side of contract v1.
//! All times are milliseconds on the scenario clock. No audio or network.

use osaka_music::{
    admission::QueueState,
    compatibility::Wire,
    history::{History, Track},
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, Origin, Outcome, Receipt, Scope},
};

fn play() -> Command {
    Command {
        scope: Scope {
            bot_id: 123_456_789_012_345_680,
            guild_id: 123_456_789_012_345_678,
        },
        origin: Origin {
            worker_id: "w1".into(),
            generation: 7,
        },
        command_id: "c1".into(),
        tts_request_id: "f1".into(),
        action: Action::Play {
            text: "A".into(),
            engine: "piper".into(),
            voice: "test".into(),
            format: "pcm".into(),
            group: "a".into(),
            part: 1,
        },
        deadline_ms: 90_000,
    }
}

fn result(play: &Command, outcome: Outcome, frame: Option<bool>) -> Receipt {
    Receipt {
        scope: play.scope,
        command_id: play.command_id.clone(),
        tts_request_id: play.tts_request_id.clone(),
        worker_id: play.origin.worker_id.clone(),
        generation: play.origin.generation,
        first_frame_observed: frame,
        partial_playback: outcome == Outcome::Partial,
        outcome,
        ok: outcome == Outcome::Completed,
    }
}

fn cancel_for(play: &Command) -> Command {
    Command {
        command_id: "c2".into(),
        action: Action::Cancel,
        ..play.clone()
    }
}

fn request_d(play: &Command) -> Command {
    let mut next = Command {
        command_id: "c3".into(),
        tts_request_id: "f2".into(),
        deadline_ms: 180_000,
        ..play.clone()
    };
    if let Action::Play { text, group, .. } = &mut next.action {
        *text = "D".into();
        *group = "d".into();
    }
    next
}

// Keep a nonempty history and queue on both sides of a playing track.
fn playing_music(state: &mut Playback, cmd: &Command, paused: bool) -> History {
    let music = state.music_mut(cmd.scope, &cmd.origin).unwrap();
    for (id, requester) in [("A", 1), ("B", 2), ("C", 3)] {
        assert!(music.enqueue(Track::new(id, "https://example.test/song", requester)));
    }
    assert!(music.skip());
    assert!(music.update_playback(music.playback_token(), 12_000, paused));
    music.clone()
}

fn admitted() -> (Playback, Command) {
    let mut state = Playback::default();
    let cmd = play();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    assert_eq!(state.submit(&cmd, 0), Ok(Decision::Accepted));
    assert_eq!(state.starts(&cmd), 0);
    (state, cmd)
}

#[test]
fn synthesis_and_packet_telemetry_cannot_substitute_for_a_mixer_frame() {
    let (mut state, cmd) = admitted();
    state.synthesized(&cmd, "piper", 1).unwrap();
    let progress = state.progress(&cmd).unwrap();
    assert_eq!(progress.effective_engine.as_deref(), Some("piper"));
    assert!(!progress.first_frame && !progress.first_packet && !progress.audio_received);
    assert_eq!(state.starts(&cmd), 0);
    // Deliver independent telemetry out of order to test the counting rule.
    state.first_packet(&cmd, 2).unwrap();
    state.audio_received(&cmd, 3).unwrap();
    let progress = state.progress(&cmd).unwrap();
    assert!(progress.first_packet && progress.audio_received);
    assert!(!progress.first_frame);
    assert_eq!(state.starts(&cmd), 0);
    assert_eq!(state.first_frame(&cmd, 4), Ok(true));
    assert_eq!(state.first_frame(&cmd, 5), Ok(false));
    assert_eq!(state.starts(&cmd), 1);
    assert_eq!(state.synthesized(&cmd, "other", 6), Err(Reject::Conflict));
}

#[test]
fn output_telemetry_before_the_mixer_callback_rules_out_a_safe_retry() {
    for packet in [true, false] {
        let (mut state, cmd) = admitted();
        if packet {
            state.first_packet(&cmd, 1).unwrap();
        } else {
            state.audio_received(&cmd, 1).unwrap();
        }
        assert_eq!(state.starts(&cmd), 0);
        let failed = result(&cmd, Outcome::FailedBeforeStart, Some(false));
        assert_eq!(state.report(&cmd, failed), Err(Reject::Conflict));
        assert!(!state.can_retry(&cmd, 2));
        assert_eq!(state.active(cmd.scope), Some("f1"));
        // The deadline cannot turn positive evidence into proof of silence.
        assert_eq!(
            state.first_frame(&cmd, cmd.deadline_ms),
            Err(Reject::Expired)
        );
        assert_eq!(
            state.receipt(&cmd),
            Some(&result(&cmd, Outcome::Unknown, None))
        );
        assert_eq!(state.active(cmd.scope), Some("f1"));
        let done = result(&cmd, Outcome::Completed, Some(true));
        state.report(&cmd, done.clone()).unwrap();
        assert_eq!(state.starts(&cmd), 1);
        assert_eq!(state.receipt(&cmd), Some(&done));
        assert_eq!(state.active(cmd.scope), None);
    }
}

#[test]
fn lost_result_at_30s_and_end_of_music_leave_one_uncertain_speech_start() {
    let (mut state, cmd) = admitted();
    let music = state.music_mut(cmd.scope, &cmd.origin).unwrap();
    assert!(music.enqueue(Track::new("song-1", "https://example.test/a", 1)));
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    state.lose_response(&cmd).unwrap(); // 30_000, before A finishes at 36_000
    let music = state.music_mut(cmd.scope, &cmd.origin).unwrap();
    assert!(music.finish(music.playback_token())); // 30_001
    assert_eq!(music.current(), None);
    let pending = result(&cmd, Outcome::Unknown, Some(true));
    assert_eq!(state.receipt(&cmd), Some(&pending));
    assert!(!state.can_retry(&cmd, 30_002));
    state.restart().unwrap();
    assert_eq!(state.active(cmd.scope), Some("f1"));
    assert_eq!(
        state.submit(&cmd, 30_003),
        Ok(Decision::Replay(Some(pending)))
    );
    assert!(!matches!(state.first_frame(&cmd, 30_004), Ok(true)));
    assert_eq!(state.starts(&cmd), 1);
    assert!(!state.can_retry(&cmd, 30_005));
    let duplicate = Command {
        command_id: "c3".into(),
        ..cmd.clone()
    };
    assert_eq!(state.submit(&duplicate, 30_006), Err(Reject::Conflict));
    let query = Command {
        command_id: "q1".into(),
        action: Action::Query {
            target_command_id: "c1".into(),
        },
        ..cmd.clone()
    };
    assert_eq!(
        state.submit(&query, 30_007),
        Ok(Decision::Replay(state.receipt(&cmd).cloned()))
    );
    let complete = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, complete.clone()).unwrap();
    assert_eq!(state.receipt(&cmd), Some(&complete));
    assert_eq!(
        state.submit(&query, 36_000),
        Ok(Decision::Replay(Some(complete)))
    );
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(state.starts(&cmd), 1);
}

#[test]
fn unknown_first_frame_is_not_proof_of_failure_before_start() {
    let (mut state, cmd) = admitted();
    state.lose_response(&cmd).unwrap();
    let unknown = result(&cmd, Outcome::Unknown, None);
    assert_eq!(state.receipt(&cmd), Some(&unknown));
    assert!(!state.can_retry(&cmd, 1));
    let ambiguous = result(&cmd, Outcome::FailedBeforeStart, None);
    assert!(state.report(&cmd, ambiguous).is_err());
    assert_eq!(state.receipt(&cmd), Some(&unknown));
    assert_eq!(state.starts(&cmd), 0);

    let verified = result(&cmd, Outcome::FailedBeforeStart, Some(false));
    state.report(&cmd, verified).unwrap();
    assert!(state.can_retry(&cmd, 2));
    assert!(state.can_retry(&cmd, 89_000));
    assert!(!state.can_retry(&cmd, 89_001));
    assert!(!state.can_retry(&cmd, cmd.deadline_ms));
    let mut retry = Command {
        command_id: "retry".into(),
        ..cmd.clone()
    };
    retry.deadline_ms += 1;
    assert_eq!(state.submit(&retry, 2), Err(Reject::Conflict));
    retry.deadline_ms = cmd.deadline_ms;
    assert_eq!(state.submit(&retry, 2), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&retry, 3), Ok(true));
    assert_eq!(state.starts(&cmd), 0);
    assert_eq!(state.starts(&retry), 1);
}

#[test]
fn partial_playback_survives_repeated_delivery_and_restart() {
    let (mut state, cmd) = admitted();
    assert_eq!(state.submit(&cmd, 1), Ok(Decision::Replay(None)));
    assert_eq!(state.first_frame(&cmd, 2), Ok(true));
    assert!(!matches!(state.first_frame(&cmd, 3), Ok(true)));
    let impossible = result(&cmd, Outcome::FailedBeforeStart, Some(false));
    assert!(state.report(&cmd, impossible).is_err());
    assert!(!state.can_retry(&cmd, 4));
    let partial = result(&cmd, Outcome::Partial, Some(true));
    state.report(&cmd, partial.clone()).unwrap();
    state.restart().unwrap();
    assert_eq!(
        state.submit(&cmd, 30_001),
        Ok(Decision::Replay(Some(partial)))
    );
    assert_eq!(state.starts(&cmd), 1);
    assert!(!state.can_retry(&cmd, 30_002));
}

#[test]
fn ids_are_scoped_and_content_conflicts_cannot_reuse_a_receipt() {
    let (mut state, cmd) = admitted();
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    let terminal = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, terminal.clone()).unwrap();
    state.restart().unwrap();
    let mut other = cmd.clone();
    if let Action::Play { text, .. } = &mut other.action {
        *text = "Different content".into();
    }
    assert_eq!(state.submit(&other, 36_001), Err(Reject::Conflict));
    assert_eq!(state.receipt(&cmd), Some(&terminal));
    for scope in [
        Scope {
            guild_id: cmd.scope.guild_id + 1,
            ..cmd.scope
        },
        Scope {
            bot_id: cmd.scope.bot_id + 1,
            ..cmd.scope
        },
    ] {
        let other = Command {
            scope,
            ..cmd.clone()
        };
        assert!(state.claim(scope, other.origin.clone()));
        assert_eq!(state.submit(&other, 36_002), Ok(Decision::Accepted));
        // Both commands use w1/7 and c1/f1. Only the scope distinguishes
        // the receipts, even when the unscoped fields are all valid.
        assert_ne!(cmd.transport_id().unwrap(), other.transport_id().unwrap());
        assert!(state.report(&other, terminal.clone()).is_err());
        assert_eq!(state.receipt(&other), None);
        assert_eq!(state.starts(&other), 0);
        assert_eq!(state.active(scope), Some("f1"));
        assert_eq!(state.receipt(&cmd), Some(&terminal));
    }
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(state.starts(&cmd), 1);
}

#[test]
fn clear_at_12s_needs_confirmation_and_preserves_the_control_guild() {
    let (mut state, cmd) = admitted();
    let music = playing_music(&mut state, &cmd, false);
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    let mut control = cmd.clone();
    control.scope.guild_id += 1;
    assert!(state.claim(control.scope, control.origin.clone()));
    assert_eq!(state.submit(&control, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&control, 0), Ok(true));
    let cancel = cancel_for(&cmd);
    for id in [" c1 ", " c2", "c2 "] {
        let invalid = Command {
            command_id: id.into(),
            ..cancel.clone()
        };
        assert_eq!(state.submit(&invalid, 11_999), Err(Reject::Invalid));
        assert_eq!(state.receipt(&cmd), None);
        assert_eq!(state.active(cmd.scope), Some("f1"));
    }
    assert_eq!(state.submit(&cancel, 12_000), Ok(Decision::Accepted));
    assert_eq!(state.active(cmd.scope), Some("f1"));
    assert!(matches!(
        state.submit(&cancel, 12_000),
        Ok(Decision::Replay(_))
    ));
    state.confirm_cancel(&cancel).unwrap(); // 12_001
    assert!(state.cancel_acknowledged(&cancel));
    assert_eq!(state.receipt(&cancel), None);
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(
        state.receipt(&cmd),
        Some(&result(&cmd, Outcome::Cancelled, Some(true)))
    );
    assert_eq!(state.active(control.scope), Some("f1"));
    assert_eq!(state.starts(&control), 1);
    assert!(!state.can_retry(&cmd, 12_002));
    assert_eq!(state.starts(&cmd), 1);
    assert_eq!(state.music(cmd.scope), Some(&music));
}

#[test]
fn unconfirmed_owner_and_late_callbacks_cannot_start_a_second_emitter() {
    let (mut state, cmd) = admitted();
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    state.lose_owner(cmd.scope);
    let next = Origin {
        worker_id: "w2".into(),
        generation: 8,
    };
    assert!(!state.claim(cmd.scope, next.clone()));
    for (worker, generation) in [("w1", 6), ("w2", 7)] {
        let mut stale = result(&cmd, Outcome::Completed, Some(true));
        stale.worker_id = worker.into();
        stale.generation = generation;
        assert!(state.report(&cmd, stale).is_err());
        assert_eq!(state.active(cmd.scope), Some("f1"));
    }
    assert!(!state.can_retry(&cmd, 10));
    assert_eq!(state.starts(&cmd), 1);
    assert!(!state.release(cmd.scope, &cmd.origin));
    let done = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, done.clone()).unwrap();
    assert!(state.release(cmd.scope, &cmd.origin));
    assert!(state.claim(cmd.scope, next.clone()));
    let new_play = Command {
        origin: next,
        command_id: "c3".into(),
        tts_request_id: "f2".into(),
        ..cmd.clone()
    };
    assert_eq!(state.submit(&new_play, 36_001), Ok(Decision::Accepted));
    assert_eq!(state.report(&cmd, done), Err(Reject::Stale));
    assert_eq!(state.active(cmd.scope), Some("f2"));
}

#[test]
fn retry_preserves_budget_and_the_old_callback_cannot_complete_the_retry() {
    let (mut state, cmd) = admitted();
    let failed = result(&cmd, Outcome::FailedBeforeStart, Some(false));
    state.report(&cmd, failed.clone()).unwrap();
    let mut next = Command {
        command_id: "retry".into(),
        ..cmd.clone()
    };
    next.deadline_ms += 1;
    assert_eq!(state.submit(&next, 10), Err(Reject::Conflict));
    next.deadline_ms = cmd.deadline_ms;
    assert_eq!(state.submit(&next, 11), Ok(Decision::Accepted));
    assert!(!state.can_retry(&cmd, 12));
    assert_eq!(state.report(&cmd, failed), Err(Reject::Stale));
    assert_eq!(
        state.first_frame(&next, cmd.deadline_ms),
        Err(Reject::Expired)
    );
    assert_eq!(state.starts(&next), 0);
}

#[test]
fn insufficient_transport_budget_does_not_reserve_the_slot() {
    for now in [89_001, 90_000] {
        let cmd = play();
        let mut state = Playback::default();
        assert!(state.claim(cmd.scope, cmd.origin.clone()));
        assert!(cmd.current_fields(now).is_err());
        assert_eq!(state.submit(&cmd, now), Err(Reject::Expired));
        assert_eq!(
            state.submit_via(&cmd, Wire::V1, None, now),
            Err(Reject::Expired)
        );
        assert_eq!(state.active(cmd.scope), None);
        assert_eq!(state.progress(&cmd), None);
        assert_eq!(state.receipt(&cmd), None);

        let next = request_d(&cmd);
        assert_eq!(state.submit(&next, 90_001), Ok(Decision::Accepted));
        assert_eq!(state.first_frame(&next, 90_002), Ok(true));
        assert_eq!(state.starts(&cmd), 0);
    }
}

#[test]
fn compact_legacy_ids_do_not_bypass_input_limits_or_leak_reservations() {
    let mut cmd = play();
    cmd.command_id = "x".repeat(96);
    cmd.tts_request_id = "r".repeat(80);
    let mut state = Playback::default();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    for invalid in [
        Command {
            command_id: "x".repeat(97),
            ..cmd.clone()
        },
        Command {
            tts_request_id: "r".repeat(81),
            ..cmd.clone()
        },
    ] {
        assert!(invalid.current_fields(0).is_err());
        for wire in [Wire::Current, Wire::V1] {
            assert_eq!(
                state.submit_via(&invalid, wire, None, 0),
                Err(Reject::Invalid)
            );
            assert_eq!(state.active(cmd.scope), None);
            assert_eq!(state.progress(&invalid), None);
        }
    }

    // Only the expanded keys exceed the limits. Both wires share the original journal.
    let fields = cmd.current_fields(0).unwrap();
    assert!(fields["command_id"].as_str().unwrap().starts_with("c1-"));
    assert!(fields["tts_request_id"]
        .as_str()
        .unwrap()
        .starts_with("r1-"));
    assert_eq!(
        state.submit_via(&cmd, Wire::Current, None, 0),
        Ok(Decision::Accepted)
    );
    assert_eq!(state.first_frame(&cmd, 1), Ok(true));
    let proof = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, proof.clone()).unwrap();
    assert_eq!(
        state.submit_via(&cmd, Wire::V1, None, 2),
        Ok(Decision::Replay(Some(proof)))
    );
    assert_eq!(state.starts(&cmd), 1);
}

#[test]
fn a_local_source_admitted_with_one_second_left_expires_before_its_first_frame() {
    let cmd = play();
    let mut state = Playback::default();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    assert!(cmd.current_fields(89_000).is_ok());
    assert_eq!(state.submit(&cmd, 89_000), Ok(Decision::Accepted));
    state.synthesized(&cmd, "piper", 89_999).unwrap();
    assert_eq!(state.first_frame(&cmd, 90_000), Err(Reject::Expired));
    assert_eq!(state.starts(&cmd), 0);
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(
        state.receipt(&cmd),
        Some(&result(&cmd, Outcome::FailedBeforeStart, Some(false)))
    );
    assert!(!state.can_retry(&cmd, 90_000));
    let next = request_d(&cmd);
    assert_eq!(state.submit(&next, 90_001), Ok(Decision::Accepted));
    assert!(state.first_frame(&cmd, 90_002).is_err());
    assert_eq!(state.first_frame(&next, 90_003), Ok(true));
    assert_eq!(state.active(cmd.scope), Some("f2"));
}

#[test]
fn elapsed_time_alone_cannot_release_an_unknown_remote_source() {
    let (mut state, cmd) = admitted();
    state.lose_response(&cmd).unwrap();
    assert!(state.first_frame(&cmd, 90_000).is_err());
    assert_eq!(
        state.receipt(&cmd),
        Some(&result(&cmd, Outcome::Unknown, None))
    );
    assert_eq!(state.active(cmd.scope), Some("f1"));
    let next = request_d(&cmd);
    assert_eq!(state.submit(&next, 90_001), Err(Reject::Busy));
    state
        .report(&cmd, result(&cmd, Outcome::Completed, Some(true)))
        .unwrap();
    assert_eq!(state.starts(&cmd), 1);
    assert_eq!(state.submit(&next, 90_002), Ok(Decision::Accepted));
}

#[test]
fn an_unreachable_owner_cannot_prove_zero_frames_during_a_queue_cut() {
    let (mut state, cmd) = admitted();
    state.lose_owner(cmd.scope);
    let cut = QueueState {
        revision: 9,
        enabled: true,
        last_disabled: 8,
        generation: 0,
    };
    assert_eq!(state.observe_queue(cmd.scope, cut), Ok(None));
    assert_eq!(state.active(cmd.scope), Some("f1"));
    assert!(!state.release(cmd.scope, &cmd.origin));
    assert!(!state.can_retry(&cmd, 103));
    let finished = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, finished.clone()).unwrap();
    assert_eq!(state.receipt(&cmd), Some(&finished));
    assert_eq!(state.starts(&cmd), 1);
    assert!(state.release(cmd.scope, &cmd.origin));
}

#[test]
fn lost_or_delayed_cancel_ack_preserves_the_play_result_in_both_orders() {
    for outcome in [Outcome::Completed, Outcome::Partial] {
        for ack_first in [false, true] {
            let (mut state, cmd) = admitted();
            let music = playing_music(&mut state, &cmd, false);
            let cancel = cancel_for(&cmd);
            let next = request_d(&cmd);
            assert_eq!(state.first_frame(&cmd, 0), Ok(true));
            assert_eq!(state.submit(&cancel, 12_000), Ok(Decision::Accepted));
            state.lose_response(&cancel).unwrap();
            assert!(!state.cancel_acknowledged(&cancel));
            assert_eq!(state.receipt(&cancel), None);
            if ack_first {
                // The legacy agent acknowledges c2 even if no task was found.
                state.acknowledge_cancel(&cancel).unwrap();
                assert!(state.cancel_acknowledged(&cancel));
            }
            let unknown = result(&cmd, Outcome::Unknown, Some(true));
            assert_eq!(state.receipt(&cmd), Some(&unknown));
            assert_eq!(state.active(cmd.scope), Some("f1"));
            assert!(!state.can_retry(&cmd, 12_001));
            assert_eq!(state.submit(&next, 12_002), Err(Reject::Busy));
            assert_eq!(state.starts(&next), 0);
            assert_eq!(state.music(cmd.scope), Some(&music));

            // A verified result of c1 is sufficient even with c2 outstanding.
            let done = result(&cmd, outcome, Some(true));
            state.report(&cmd, done.clone()).unwrap();
            assert_eq!(state.active(cmd.scope), None);
            assert_eq!(state.cancel_acknowledged(&cancel), ack_first);
            assert_eq!(state.submit(&next, 36_001), Ok(Decision::Accepted));
            assert_eq!(state.first_frame(&next, 36_002), Ok(true));
            state.acknowledge_cancel(&cancel).unwrap();
            state.confirm_cancel(&cancel).unwrap();
            state.confirm_cancel(&cancel).unwrap();
            assert!(state.cancel_acknowledged(&cancel));
            assert_eq!(state.receipt(&cancel), None);
            assert_eq!(state.receipt(&cmd), Some(&done));
            assert_eq!(state.starts(&cmd), 1);
            assert_eq!(state.starts(&cancel), 0);
            assert_eq!(state.active(cmd.scope), Some("f2"));
            assert_eq!(state.starts(&next), 1);
            assert_eq!(state.receipt(&next), None);
            assert_eq!(state.music(cmd.scope), Some(&music));
        }
    }
}

#[test]
fn stopping_an_uncertain_source_cannot_prove_it_never_started() {
    let (mut state, cmd) = admitted();
    state.lose_response(&cmd).unwrap();
    let cancel = cancel_for(&cmd);
    state.submit(&cancel, 100).unwrap();
    state.acknowledge_cancel(&cancel).unwrap();
    assert!(state.cancel_acknowledged(&cancel));
    assert_eq!(state.receipt(&cancel), None);
    assert_eq!(
        state.receipt(&cmd),
        Some(&result(&cmd, Outcome::Unknown, None))
    );
    assert_eq!(state.active(cmd.scope), Some("f1"));
    assert!(state.first_frame(&cmd, 101).is_err());
    assert_eq!(state.starts(&cmd), 0);
    state.confirm_cancel(&cancel).unwrap();
    assert_eq!(state.receipt(&cancel), None);
    let receipt = state.receipt(&cmd).unwrap();
    receipt.validate().unwrap();
    assert_eq!(receipt.outcome, Outcome::Cancelled);
    assert_eq!(receipt.first_frame_observed, None);
    assert_eq!(state.active(cmd.scope), None);
    assert!(!state.can_retry(&cmd, 101));
}

#[test]
fn proven_interruption_wins_over_a_contradictory_late_result() {
    let (mut state, cmd) = admitted();
    let cancel = cancel_for(&cmd);
    let next = request_d(&cmd);
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    assert_eq!(state.submit(&cancel, 12_000), Ok(Decision::Accepted));
    state.confirm_cancel(&cancel).unwrap();
    assert_eq!(state.submit(&next, 12_002), Ok(Decision::Accepted));
    for outcome in [Outcome::Completed, Outcome::Partial] {
        assert_eq!(
            state.report(&cmd, result(&cmd, outcome, Some(true))),
            Err(Reject::Stale)
        );
        assert_eq!(
            state.receipt(&cmd),
            Some(&result(&cmd, Outcome::Cancelled, Some(true)))
        );
        assert_eq!(state.active(cmd.scope), Some("f2"));
    }
    assert_eq!(state.first_frame(&next, 12_003), Ok(true));
}

#[test]
fn acknowledgement_without_a_task_keeps_the_barrier_but_creates_no_play_receipt() {
    let cmd = play();
    let cancel = cancel_for(&cmd);
    let next = request_d(&cmd);
    let mut state = Playback::default();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    assert_eq!(state.submit(&cancel, 0), Ok(Decision::Accepted));
    state.acknowledge_cancel(&cancel).unwrap();
    state.restart_worker("w1").unwrap();
    assert!(state.cancel_acknowledged(&cancel));
    assert_eq!(state.receipt(&cmd), None);
    assert_eq!(state.receipt(&cancel), None);
    assert_eq!(state.active(cmd.scope), None);

    assert_eq!(state.submit(&next, 60_000), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&next, 60_001), Ok(true));
    assert_eq!(state.submit(&cmd, 61_000), Ok(Decision::Cancelled));
    assert!(state.first_frame(&cmd, 61_001).is_err());
    state.acknowledge_cancel(&cancel).unwrap();
    assert_eq!(state.starts(&cmd), 0);
    assert_eq!(state.active(cmd.scope), Some("f2"));
    assert_eq!(state.starts(&next), 1);
}

#[test]
fn confirmed_transfer_preserves_playhead_queue_history_and_pause() {
    let cmd = play();
    let mut state = Playback::default();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    let before = playing_music(&mut state, &cmd, true);
    state.restart_worker("w1").unwrap();
    state.lose_owner(cmd.scope);
    assert!(state.music_mut(cmd.scope, &cmd.origin).is_err());
    let next = Origin {
        worker_id: "w2".into(),
        generation: 8,
    };
    assert!(!state.claim(cmd.scope, next.clone()));
    assert!(state.release(cmd.scope, &cmd.origin));
    assert!(state.claim(cmd.scope, next.clone()));
    assert!(state.music_mut(cmd.scope, &cmd.origin).is_err());
    assert_eq!(state.music(cmd.scope), Some(&before));
    assert!(state.music_mut(cmd.scope, &next).unwrap().previous());
    assert_eq!(
        state
            .music(cmd.scope)
            .unwrap()
            .current()
            .unwrap()
            .queue_item_id,
        "A"
    );
}

#[test]
fn after_rebinding_only_a_confirmed_handoff_can_start_d() {
    for restart_worker in [false, true] {
        let (mut state, cmd) = admitted();
        let scope = cmd.scope;
        let before = playing_music(&mut state, &cmd, false);
        let cancel = cancel_for(&cmd);
        let old_route = request_d(&cmd);
        let new_route = Command {
            origin: Origin {
                worker_id: "w2".into(),
                generation: 8,
            },
            ..old_route.clone()
        };
        assert_eq!(state.first_frame(&cmd, 0), Ok(true));
        assert!(state.bind(scope, "w2".into())); // 33_000
        assert_eq!(state.owner(scope), Some(&cmd.origin));
        assert_eq!(state.submit(&cancel, 34_000), Ok(Decision::Accepted));
        state.acknowledge_cancel(&cancel).unwrap();
        assert!(!state.release(scope, &cmd.origin));
        state.confirm_cancel(&cancel).unwrap();
        assert_eq!(state.active(scope), None);
        assert_eq!(state.music(scope), Some(&before));
        if restart_worker {
            state.restart_worker("w1").unwrap();
        }

        // The old session still owns music, but may not take another play.
        assert_eq!(state.submit(&old_route, 34_002), Err(Reject::WrongOwner));
        assert_eq!(state.submit(&new_route, 34_003), Err(Reject::WrongOwner));
        assert_eq!(state.active(scope), None);
        assert_eq!(state.progress(&old_route), None);
        assert_eq!(state.progress(&new_route), None);
        assert!(!state.claim(scope, new_route.origin.clone()));
        assert!(state.release(scope, &cmd.origin));
        assert_eq!(state.submit(&new_route, 34_004), Err(Reject::WrongOwner));
        assert!(!state.claim(
            scope,
            Origin {
                worker_id: "w2".into(),
                generation: 7
            }
        ));
        assert!(state.claim(scope, new_route.origin.clone()));
        assert_eq!(state.submit(&new_route, 34_005), Ok(Decision::Accepted));
        assert_eq!(state.first_frame(&new_route, 34_006), Ok(true));
        assert!(state.first_frame(&old_route, 34_007).is_err());
        assert_eq!(state.starts(&old_route), 0);
        assert_eq!(state.starts(&new_route), 1);
        assert_eq!(state.active(scope), Some("f2"));
        assert_eq!(state.owner(scope), Some(&new_route.origin));
        assert_eq!(state.music(scope), Some(&before));
    }
}
