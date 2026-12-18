//! Standalone regression traces for the executor side of contract v1.
//! All times are milliseconds on the scenario clock. No audio or network.

use osaka_music::{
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
    state.synthesized(&cmd, "effective", 1).unwrap();
    let progress = state.progress(&cmd).unwrap();
    assert_eq!(progress.effective_engine.as_deref(), Some("effective"));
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
fn lost_result_at_30s_and_end_of_music_leave_one_uncertain_speech_start() {
    let (mut state, cmd) = admitted();
    let mut music = History::default();
    assert!(music.enqueue(Track::new("song-1", "https://example.test/a", 1)));
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    state.lose_response(&cmd).unwrap(); // 30_000, before A finishes at 36_000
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
        other.scope = scope;
        assert!(state.claim(scope, other.origin.clone()));
        assert_eq!(state.submit(&other, 36_002), Ok(Decision::Accepted));
        assert_eq!(state.starts(&other), 0);
        assert_eq!(state.active(scope), Some("f1"));
    }
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(state.starts(&cmd), 1);
}

#[test]
fn clear_at_12s_needs_confirmation_and_preserves_the_control_guild() {
    let (mut state, cmd) = admitted();
    assert_eq!(state.first_frame(&cmd, 0), Ok(true));
    let mut control = cmd.clone();
    control.scope.guild_id += 1;
    assert!(state.claim(control.scope, control.origin.clone()));
    assert_eq!(state.submit(&control, 0), Ok(Decision::Accepted));
    assert_eq!(state.first_frame(&control, 0), Ok(true));
    let cancel = Command {
        action: Action::Cancel,
        command_id: "c2".into(),
        ..cmd.clone()
    };
    assert_eq!(state.submit(&cancel, 12_000), Ok(Decision::Accepted));
    assert_eq!(state.active(cmd.scope), Some("f1"));
    assert!(matches!(
        state.submit(&cancel, 12_000),
        Ok(Decision::Replay(_))
    ));
    state.confirm_cancel(&cancel).unwrap(); // 12_001
    assert_eq!(state.active(cmd.scope), None);
    assert_eq!(
        state.receipt(&cmd),
        Some(&result(&cmd, Outcome::Cancelled, Some(true)))
    );
    assert_eq!(state.active(control.scope), Some("f1"));
    assert_eq!(state.starts(&control), 1);
    assert!(!state.can_retry(&cmd, 12_002));
    assert_eq!(state.starts(&cmd), 1);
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
fn late_cancel_ack_does_not_interrupt_a_different_request() {
    let (mut state, cmd) = admitted();
    let cancel = Command {
        command_id: "c2".into(),
        action: Action::Cancel,
        ..cmd.clone()
    };
    state.first_frame(&cmd, 1).unwrap();
    state.submit(&cancel, 100).unwrap();
    let done = result(&cmd, Outcome::Completed, Some(true));
    state.report(&cmd, done.clone()).unwrap();
    let next = Command {
        command_id: "c3".into(),
        tts_request_id: "f2".into(),
        ..cmd.clone()
    };
    state.submit(&next, 101).unwrap();
    state.confirm_cancel(&cancel).unwrap();
    state.confirm_cancel(&cancel).unwrap();
    assert_eq!(state.receipt(&cmd), Some(&done));
    assert_eq!(state.active(cmd.scope), Some("f2"));
    assert_eq!(state.starts(&cancel), 0);
    assert_eq!(state.first_frame(&next, 102), Ok(true));
}

#[test]
fn stopping_an_uncertain_source_cannot_prove_it_never_started() {
    let (mut state, cmd) = admitted();
    state.lose_response(&cmd).unwrap();
    let cancel = Command {
        command_id: "c2".into(),
        action: Action::Cancel,
        ..cmd.clone()
    };
    state.submit(&cancel, 100).unwrap();
    state.confirm_cancel(&cancel).unwrap();
    for command in [&cmd, &cancel] {
        let r = state.receipt(command).unwrap();
        r.validate().unwrap();
        assert_eq!(r.outcome, Outcome::Cancelled);
        assert_eq!(r.first_frame_observed, None);
    }
    assert!(!state.can_retry(&cmd, 101));
}

#[test]
fn confirmed_transfer_preserves_playhead_queue_history_and_pause() {
    let cmd = play();
    let mut state = Playback::default();
    assert!(state.claim(cmd.scope, cmd.origin.clone()));
    let music = state.music_mut(cmd.scope, &cmd.origin).unwrap();
    for (id, requester) in [("A", 1), ("B", 2), ("C", 3)] {
        assert!(music.enqueue(Track::new(id, "same", requester)));
    }
    assert!(music.skip());
    assert!(music.update_playback(music.playback_token(), 12_000, true));
    let before = music.clone();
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
