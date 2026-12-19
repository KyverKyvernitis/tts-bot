//! Offline round trip through the queue, current phone wire and voice owner.
//! The prepared choice is fixed before dispatch. Each test supplies the
//! synthesis observation separately, and receipts use the actual wire keys.

use osaka_music::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    playback::{Decision, Playback, Reject},
    protocol::{Action, Command, CurrentReply, Origin, Outcome as M, Receipt, Scope},
};
use osaka_tts::{queue::Snapshot, Comparator, Dispatch, Outcome as Q, Play, Session, Speech};
use tts_policy::pending::Entry;

const SHORT: &str = "phone-x-01234567";
const LONG: &str = "phone-core-phone-worker-01234567";
const CMD: &str = "1234567812344678a123456789abcdef";
const REQUEST: &str = "1111111122224333b444555555555555";
const S: Scope = Scope {
    bot_id: 123456789012345680,
    guild_id: 123456789012345678,
};
const ON: Snapshot = Snapshot {
    revision: 7,
    tts_revision: 7,
    last_disabled: 0,
    enabled: true,
};
const OFF: Snapshot = Snapshot {
    revision: 8,
    tts_revision: 8,
    last_disabled: 8,
    enabled: false,
};
const BACK: Snapshot = Snapshot {
    revision: 9,
    tts_revision: 9,
    last_disabled: 8,
    enabled: true,
};

fn state(s: Snapshot, generation: u64) -> QueueState {
    QueueState {
        revision: s.revision,
        enabled: s.enabled,
        last_disabled: s.last_disabled,
        generation,
    }
}

fn origin(session: &Session) -> Origin {
    Origin {
        worker_id: session.worker_id.clone(),
        generation: session.generation,
    }
}

fn setup(m: &mut Playback, scope: Scope, worker: &str, generation: u64) -> Comparator {
    let session = Session {
        bot_id: scope.bot_id,
        worker_id: worker.into(),
        generation,
    };
    assert!(m.claim(scope, origin(&session)));
    let mut q = Comparator::new(scope.guild_id, session, 5).unwrap();
    q.observe(ON).unwrap();
    m.observe_queue(scope, state(ON, q.queue().generation()))
        .unwrap();
    q
}

fn admit(q: &mut Comparator, snapshot: Snapshot, token: u64, group: &str) {
    let item = Entry {
        token,
        group: group.into(),
        signature: format!("speech-{token}"),
    };
    assert!(q.admit(snapshot, vec![item]).unwrap().accepted);
}

fn dispatch(
    q: &mut Comparator,
    snapshot: Snapshot,
    token: u64,
    command: &str,
    request: &str,
) -> Dispatch {
    dispatch_at(q, snapshot, token, command, request, 100)
}

fn dispatch_at(
    q: &mut Comparator,
    snapshot: Snapshot,
    token: u64,
    command: &str,
    request: &str,
    now: u64,
) -> Dispatch {
    assert_eq!(q.reserve(), Some(token));
    let speech = Speech {
        text: format!("fala {token}"),
        requested_engine: "edge".into(),
        effective_engine: "gtts".into(),
        voice: "pt".into(),
        format: "mp3".into(),
    };
    assert!(q.prepare_speech(token, speech).unwrap());
    let play = Play {
        token,
        command_id: command.into(),
        tts_request_id: request.into(),
    };
    q.dispatch(snapshot, play, now, 90_000)
        .unwrap()
        .expect("ready dispatch")
}

fn wire(d: &Dispatch) -> (Command, Admission) {
    let a = Admission {
        token: Some(d.play.token),
        revision: d.stamp.admission_revision,
        generation: d.stamp.queue_generation,
    };
    let audio = d.speech.as_ref().unwrap();
    let cmd = Command {
        scope: Scope {
            bot_id: d.origin.bot_id,
            guild_id: d.guild_id,
        },
        origin: origin(&d.origin),
        command_id: d.play.command_id.clone(),
        tts_request_id: d.play.tts_request_id.clone(),
        deadline_ms: d.deadline_ms,
        action: Action::Play {
            text: audio.text.clone(),
            engine: audio.effective_engine.clone(),
            voice: audio.voice.clone(),
            format: audio.format.clone(),
            group: d.part.group.clone(),
            part: d.part.index,
        },
    };
    (cmd, a)
}

// A reply belongs to the completed exchange, even if a different attempt
// or another guild is now waiting for a result.
fn reply(fields: &serde_json::Value, result: M) -> CurrentReply {
    assert!(matches!(
        result,
        M::Completed | M::Partial | M::FailedBeforeStart
    ));
    CurrentReply {
        command_id: fields["command_id"].as_str().unwrap().into(),
        tts_request_id: fields["tts_request_id"].as_str().unwrap().into(),
        ok: result == M::Completed,
        first_frame_observed: Some(result != M::FailedBeforeStart),
        partial_playback: result == M::Partial,
    }
}

fn queue_result(result: M) -> Q {
    match result {
        M::Completed => Q::Completed,
        M::Partial => Q::Partial,
        M::Cancelled => Q::Cancelled,
        M::FailedBeforeStart => Q::FailedBeforeStart,
        M::Unknown => Q::Unknown,
    }
}

fn deliver(q: &mut Comparator, r: &Receipt) -> bool {
    r.validate().unwrap();
    let session = Session {
        bot_id: r.scope.bot_id,
        worker_id: r.worker_id.clone(),
        generation: r.generation,
    };
    q.resolve_for(
        r.scope.guild_id,
        &session,
        &r.command_id,
        &r.tts_request_id,
        queue_result(r.outcome),
    )
}

fn settle(q: &mut Comparator, m: &Playback, c: &Command) -> Q {
    let r = m.receipt(c).unwrap();
    assert!(r.matches(c));
    let outcome = queue_result(r.outcome);
    assert_eq!(deliver(q, r), outcome != Q::Unknown);
    assert_eq!(q.outcome(&c.command_id), Some(outcome));
    outcome
}

// Both wire vectors and the observed synthesis come from outside the dispatch.
fn current_round_trip(worker: &str, wire_command: &str, wire_request: &str, observed: &str) {
    let mut m = Playback::default();
    let mut q = setup(&mut m, S, worker, 7);
    admit(&mut q, ON, 2, "B");
    let d = dispatch(&mut q, ON, 2, CMD, REQUEST);
    let speech = d.speech.as_ref().unwrap();
    assert_eq!(speech.requested_engine, "edge");
    assert_eq!(speech.effective_engine, "gtts");
    let (cmd, a) = wire(&d);
    let fields = cmd.current_fields(100).unwrap();
    assert_eq!(fields["command_id"], wire_command);
    assert_eq!(fields["tts_request_id"], wire_request);
    assert_eq!(fields["guild_id"], S.guild_id);
    assert_eq!(fields["text"], "fala 2");
    assert_eq!(fields["engine"], "gtts");
    assert_eq!(fields["voice"], "pt");
    assert_eq!(fields["audio_format"], "mp3");
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(a), 100),
        Ok(Decision::Accepted)
    );
    assert_eq!(m.progress(&cmd).unwrap().effective_engine, None);
    m.synthesized(&cmd, observed, 101).unwrap();
    let actual = m.progress(&cmd).unwrap().effective_engine.clone().unwrap();
    assert_eq!(actual, observed);
    assert_eq!(m.starts(&cmd), 0);

    // A report can set the first-frame flag. Check consumption before the
    // response and count callback invocations across both deliveries.
    let snapshot = state(ON, q.queue().generation());
    let mut calls = 0;
    for (now, expected) in [(102, true), (103, false)] {
        let started = q
            .consume_synthesized(ON, &d, now, &actual, || {
                calls += 1;
                m.consume_reserved(&cmd, a, snapshot, now).unwrap()
            })
            .unwrap();
        assert_eq!(started, expected);
    }
    assert_eq!(calls, 1);
    assert_eq!(m.starts(&cmd), 1);
    assert_eq!(q.first_frame(CMD), Some(true));
    assert_eq!(q.queue().current(), Some(2));

    let response = reply(&fields, M::Completed);
    let wrong_command = CurrentReply {
        command_id: CMD.into(),
        ..response.clone()
    };
    let wrong_request = CurrentReply {
        tts_request_id: REQUEST.into(),
        ..response.clone()
    };
    for mixed in [wrong_command, wrong_request] {
        assert!(mixed.normalize(&cmd).is_err());
        assert!(!q.resolve_for(
            S.guild_id,
            &d.origin,
            &mixed.command_id,
            &mixed.tts_request_id,
            Q::Completed
        ));
    }
    assert_eq!(q.queue().current(), Some(2));
    let receipt = response.normalize(&cmd).unwrap();
    assert_eq!(receipt.command_id, CMD);
    assert_eq!(receipt.tts_request_id, REQUEST);
    assert_eq!(receipt.worker_id, worker);
    // The transport keys do not encode voice or format. The journal must
    // still enforce the exact content admitted under these IDs.
    for (voice, format) in [("en", "mp3"), ("pt", "wav")] {
        let mut changed = d.clone();
        let audio = changed.speech.as_mut().unwrap();
        audio.voice = voice.into();
        audio.format = format.into();
        let (other, _) = wire(&changed);
        assert_eq!(m.report(&other, receipt.clone()), Err(Reject::Conflict));
        assert_eq!(m.receipt(&cmd), None);
    }
    m.report(&cmd, receipt.clone()).unwrap();
    assert_eq!(settle(&mut q, &m, &cmd), Q::Completed);

    // Redelivery must return the saved terminal without reopening the mixer.
    m.report(&cmd, response.normalize(&cmd).unwrap()).unwrap();
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(a), 104),
        Ok(Decision::Replay(Some(receipt)))
    );
    assert!(!q.resolve_dispatch(&d, Q::Completed));
    assert_eq!(q.dispatch(ON, d.play, 105, d.deadline_ms).unwrap(), None);
    assert_eq!(q.outcome(CMD), Some(Q::Completed));
    assert_eq!(q.queue().current(), None);
    assert_eq!(m.active(S), None);
    assert_eq!(m.starts(&cmd), 1);
}

#[test]
fn authorized_speech_with_compact_request_only() {
    current_round_trip(
        SHORT,
        "c:1b69b4ba630f350:1b69b4ba630f34e:7:16:phone-x-01234567:1234567812344678a123456789abcdef",
        "r1-909da3d53433e3b0e077b2def621a298c89eee083bbec6809a3eb60aebf7f4e9",
        "gtts",
    );
}

#[test]
fn authorized_speech_with_both_keys_compact() {
    current_round_trip(
        LONG,
        "c1-209fa65968da68d280049b42a5c549d6a39ac4d441a6ea00f7ef4d8d337d098b",
        "r1-f1d588e22714acc669e7c39fa2e9ae4ee1904e5f49859bce4be0a33bff804bf8",
        "gtts",
    );
}

// Consume one frame at the owner. The reply to the queue may be lost.
fn consume_at_owner(
    q: &mut Comparator,
    m: &mut Playback,
    d: &Dispatch,
    now: u64,
    deliver_confirmation: bool,
) -> (Command, serde_json::Value) {
    let (cmd, token) = wire(d);
    let fields = cmd.current_fields(now).unwrap();
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(token), now),
        Ok(Decision::Accepted)
    );
    m.synthesized(&cmd, "gtts", now + 1).unwrap();
    let observed = m.progress(&cmd).unwrap().effective_engine.clone().unwrap();
    let snapshot = q.queue().snapshot().unwrap();
    let image = state(snapshot, q.queue().generation());
    let confirmed = q
        .consume_synthesized(snapshot, d, now + 3, &observed, || {
            assert_eq!(m.consume_reserved(&cmd, token, image, now + 3), Ok(true));
            deliver_confirmation
        })
        .unwrap();
    assert_eq!(confirmed, deliver_confirmation);
    assert_eq!(m.starts(&cmd), 1);
    (cmd, fields)
}

fn cut_and_clear(
    q: &mut Comparator,
    m: &mut Playback,
    play: &Command,
    next: &Session,
    panel_first: bool,
) -> (osaka_tts::Cancel, Command) {
    let mut target = None;
    for panel in [panel_first, !panel_first] {
        if panel {
            let cut = q.observe(OFF).unwrap();
            let expected: &[u64] = if panel_first { &[3] } else { &[] };
            assert_eq!(cut.discarded, expected);
        } else {
            let intent = q
                .clear("stop-b")
                .unwrap()
                .expect("the original play still needs reconciliation");
            assert_eq!(origin(&intent.session), play.origin);
            assert_eq!(intent.guild_id, play.scope.guild_id);
            assert_eq!(intent.tts_request_id, play.tts_request_id);
            let cancel = Command {
                command_id: intent.command_id.clone(),
                tts_request_id: intent.tts_request_id.clone(),
                origin: origin(&intent.session),
                action: Action::Cancel,
                ..play.clone()
            };
            let wrong = Command {
                origin: origin(next),
                ..cancel.clone()
            };
            assert_eq!(m.submit(&wrong, 110), Err(Reject::WrongOwner));
            assert_eq!(m.submit(&cancel, 111), Ok(Decision::Accepted));
            assert_eq!(m.confirm_cancel(&wrong), Err(Reject::Stale));
            assert!(!q.ack_cancel(&osaka_tts::Cancel {
                session: next.clone(),
                ..intent.clone()
            }));
            target = Some((intent, cancel));
        }
        let image = state(q.queue().snapshot().unwrap(), q.queue().generation());
        assert_eq!(m.observe_queue(S, image), Ok(None));
        assert_eq!(q.revocation(), None);
        assert_eq!(q.queue().discarded(), &[3]);
    }
    assert_eq!(q.queue().generation(), 1);
    assert!(q.observe(BACK).unwrap().discarded.is_empty());
    assert_eq!(m.observe_queue(S, state(BACK, 1)), Ok(None));
    target.expect("one clear")
}

fn recover_after_lost_frame(paused: bool, panel_first: bool, ack_first: bool, result: M) {
    use osaka_music::history::Track;

    let mut m = Playback::default();
    let mut q = setup(&mut m, S, LONG, 7);
    admit(&mut q, ON, 2, "B");
    admit(&mut q, ON, 3, "C");
    let sent = dispatch(&mut q, ON, 2, CMD, REQUEST);
    let music = m.music_mut(S, &origin(&sent.origin)).unwrap();
    for (id, requester) in [("past", 1), ("playing", 2), ("queued", 3)] {
        assert!(music.enqueue(Track::new(id, "https://example.test/song", requester)));
    }
    assert!(music.skip());
    assert!(music.update_playback(music.playback_token(), 34_000, paused));
    assert_eq!(music.played()[0].queue_item_id, "past");
    assert_eq!(music.current().unwrap().queue_item_id, "playing");
    assert_eq!(music.queue()[0].queue_item_id, "queued");
    let before = music.clone();

    let (b, fields) = consume_at_owner(&mut q, &mut m, &sent, 100, false);
    assert_eq!(q.lost_response(CMD), Some(sent.origin.clone()));
    m.lose_response(&b).unwrap();
    m.restart_worker(LONG).unwrap();
    assert_eq!(m.music(S), Some(&before));
    let pending = m.receipt(&b).unwrap().clone();
    assert_eq!(pending.first_frame_observed, Some(true));
    assert_eq!(settle(&mut q, &m, &b), Q::Unknown);
    assert_eq!(q.first_frame(CMD), None);
    assert!(!q.retry_allowed_at(CMD, 104) && !m.can_retry(&b, 104));
    assert!(!q
        .consume_first_frame(ON, &sent, 105, || panic!("reopened B"))
        .unwrap());
    let token = wire(&sent).1;
    assert_eq!(
        m.submit_via(&b, Wire::Current, Some(token), 106),
        Ok(Decision::Replay(Some(pending.clone())))
    );
    assert!(m.consume_reserved(&b, token, state(ON, 0), 107).is_err());
    assert_eq!(m.starts(&b), 1);

    let next = Session {
        bot_id: S.bot_id,
        worker_id: SHORT.into(),
        generation: 8,
    };
    q.bind(next.clone());
    assert!(m.bind(S, next.worker_id.clone()));
    let (intent, cancel) = cut_and_clear(&mut q, &mut m, &b, &next, panel_first);
    assert_eq!(intent.session, sent.origin);
    let stop = cancel.current_fields(111).unwrap();
    assert_eq!(stop["action"], "cancel_tts");
    assert_eq!(stop["tts_request_id"], fields["tts_request_id"]);
    assert_ne!(stop["command_id"], fields["command_id"]);
    assert_eq!(q.cancel_outcome("stop-b"), Some(Q::Unknown));
    if ack_first {
        m.acknowledge_cancel(&cancel).unwrap();
        assert!(q.ack_cancel(&intent));
    }
    assert_eq!(m.receipt(&cancel), None);
    assert_eq!(m.receipt(&b), Some(&pending));
    assert_eq!(q.outcome(CMD), Some(Q::Unknown));
    assert_eq!(m.active(S), Some(REQUEST));
    assert!(!m.release(S, &b.origin));
    assert!(!q.transfer(&sent.origin, &next));
    assert_eq!(m.music(S), Some(&before));

    // Only the active owner can certify the interruption. A generic ACK and
    // the phone's play reply cannot stand in for this evidence.
    let expected = queue_result(result);
    if result == M::Cancelled {
        m.confirm_cancel(&cancel).unwrap();
        assert_eq!(
            m.report(&b, reply(&fields, M::Completed).normalize(&b).unwrap()),
            Err(Reject::Stale)
        );
    } else {
        m.report(&b, reply(&fields, result).normalize(&b).unwrap())
            .unwrap();
    }
    let terminal = m.receipt(&b).unwrap().clone();
    assert_eq!(terminal.outcome, result);
    assert_eq!(terminal.first_frame_observed, Some(true));
    assert_eq!(settle(&mut q, &m, &b), expected);
    // resolve_for carries only the outcome. A stop proves neither silence
    // nor consumption to the queue, even when the owner recorded a frame.
    assert_eq!(q.first_frame(CMD), (result != M::Cancelled).then_some(true));
    assert_eq!(m.active(S), None);
    if !ack_first {
        // The old owner acknowledges now. Its reply reaches the queue during D.
        m.acknowledge_cancel(&cancel).unwrap();
        assert_eq!(q.cancel_outcome("stop-b"), Some(Q::Unknown));
    }
    assert!(m.cancel_acknowledged(&cancel));
    assert!(m.release(S, &b.origin));
    assert!(m.claim(S, origin(&next)));
    assert!(q.transfer(&sent.origin, &next));
    assert_eq!(m.music(S), Some(&before));

    admit(&mut q, BACK, 4, "D");
    let successor = dispatch_at(&mut q, BACK, 4, "play-d", "fd", 200);
    assert_eq!(successor.origin, next);
    let (d, sent_d) = consume_at_owner(&mut q, &mut m, &successor, 200, true);
    assert_eq!(q.ack_cancel(&intent), !ack_first);
    assert!(!q.ack_cancel(&intent));
    assert_eq!(q.cancel_outcome("stop-b"), Some(Q::Completed));
    assert_eq!(q.clear("stop-b").unwrap(), Some(intent));
    assert_eq!(m.confirm_cancel(&cancel), Err(Reject::Stale));
    assert_eq!(q.queue().generation(), 1);
    assert_eq!(q.queue().discarded(), &[3]);
    assert!(!q.resolve_dispatch(&sent, expected));
    assert_eq!(q.outcome(CMD), Some(expected));
    assert_eq!(m.receipt(&b), Some(&terminal));
    assert_eq!(m.starts(&b), 1);
    assert_eq!(q.queue().current(), Some(4));
    assert_eq!(m.active(S), Some("fd"));
    m.report(&d, reply(&sent_d, M::Completed).normalize(&d).unwrap())
        .unwrap();
    assert_eq!(settle(&mut q, &m, &d), Q::Completed);
    assert_eq!(m.active(S), None);
    assert_eq!(m.music(S), Some(&before));
}

fn recovery_orders(terminal: M) {
    for paused in [false, true] {
        for panel_first in [false, true] {
            for ack_first in [false, true] {
                recover_after_lost_frame(paused, panel_first, ack_first, terminal);
            }
        }
    }
}

#[test]
fn completed_after_restart_survives_panel_cut_and_clear() {
    recovery_orders(M::Completed);
}

#[test]
fn partial_after_restart_survives_panel_cut_and_clear() {
    recovery_orders(M::Partial);
}

#[test]
fn confirmed_stop_after_restart_preserves_the_owners_frame_evidence() {
    recovery_orders(M::Cancelled);
}

// This missing cut marker would suspend a live session. A stale callback
// must fail its identity check before applying this snapshot.
const INCOMPLETE: Snapshot = Snapshot {
    last_disabled: 0,
    ..OFF
};

fn complete_live_reservation(
    q: &mut Comparator,
    m: &mut Playback,
    d: &Dispatch,
    fields: &serde_json::Value,
    now: u64,
) {
    let (cmd, ticket) = wire(d);
    assert_eq!(m.receipt(&cmd), None);
    assert_eq!(m.starts(&cmd), 0);
    assert_eq!(q.first_frame(&cmd.command_id), None);
    assert!(!q.queue().suspended());
    let snapshot = state(ON, q.queue().generation());
    m.synthesized(&cmd, "gtts", now).unwrap();
    let observed = m.progress(&cmd).unwrap().effective_engine.clone().unwrap();
    assert!(q
        .consume_synthesized(ON, d, now + 1, &observed, || m
            .consume_reserved(&cmd, ticket, snapshot, now + 1)
            .unwrap())
        .unwrap());
    assert_eq!(q.queue().current(), Some(d.play.token));
    assert_eq!(m.starts(&cmd), 1);
    let received = reply(fields, M::Completed).normalize(&cmd).unwrap();
    m.report(&cmd, received).unwrap();
    assert_eq!(settle(q, m, &cmd), Q::Completed);
    assert_eq!(q.queue().current(), None);
    assert_eq!(m.starts(&cmd), 1);
}

fn reject_late_success(q: &mut Comparator, m: &mut Playback, cmd: &Command, late: &Receipt) {
    assert_eq!(late.outcome, M::Completed);
    assert_eq!(m.report(cmd, late.clone()), Err(Reject::Stale));
    assert!(!deliver(q, late));
    assert_eq!(m.starts(cmd), 0);
}

#[test]
fn identical_ids_in_two_guilds_isolate_a_pre_frame_cut_and_late_success() {
    let other = Scope {
        guild_id: S.guild_id + 1,
        ..S
    };
    let mut m = Playback::default();
    let mut a = setup(&mut m, S, LONG, 7);
    let mut b = setup(&mut m, other, LONG, 7);
    admit(&mut a, ON, 2, "B");
    admit(&mut b, ON, 2, "B");
    let left = dispatch(&mut a, ON, 2, CMD, REQUEST);
    let right = dispatch(&mut b, ON, 2, CMD, REQUEST);
    assert_eq!(left.play, right.play);
    let (ca, ta) = wire(&left);
    let (cb, tb) = wire(&right);
    let fa = ca.current_fields(100).unwrap();
    let fb = cb.current_fields(100).unwrap();
    for key in ["command_id", "tts_request_id"] {
        assert_ne!(fa[key], fb[key]);
    }
    for (cmd, ticket) in [(&ca, ta), (&cb, tb)] {
        assert_eq!(
            m.submit_via(cmd, Wire::Current, Some(ticket), 100),
            Ok(Decision::Accepted)
        );
        assert_eq!(m.active(cmd.scope), Some(REQUEST));
    }

    m.synthesized(&ca, "gtts", 101).unwrap();
    assert_eq!(a.observe(BACK).unwrap().discarded, [2]);
    assert_eq!(a.revocation(), Some(&left));
    assert_eq!(m.observe_queue(S, state(BACK, 0)), Ok(Some(CMD.into())));
    assert_eq!(m.receipt(&ca).unwrap().first_frame_observed, Some(false));
    assert_eq!(
        m.consume_reserved(&ca, ta, state(BACK, 0), 102),
        Err(Reject::Stale)
    );

    // A's keys match its own revoked attempt. They must not confirm
    // either that attempt or B's still-live reservation.
    let late = reply(&fa, M::Completed);
    assert!(late.normalize(&cb).is_err());
    let forged = late.normalize(&ca).unwrap();
    reject_late_success(&mut a, &mut m, &ca, &forged);
    reject_late_success(&mut b, &mut m, &cb, &forged);
    assert_eq!(settle(&mut a, &m, &ca), Q::Cancelled);
    assert_eq!(a.first_frame(CMD), Some(false));
    assert!(!b
        .consume_synthesized(INCOMPLETE, &left, 103, "gtts", || panic!("other guild"))
        .unwrap());
    assert_eq!(m.active(other), Some(REQUEST));
    complete_live_reservation(&mut b, &mut m, &right, &fb, 104);
    assert_eq!(m.starts(&ca), 0);
    assert_eq!(a.queue().discarded(), &[2]);
    assert!(b.queue().discarded().is_empty());
}

#[test]
fn a_retired_voice_generation_cannot_settle_or_suspend_the_retry() {
    let mut m = Playback::default();
    let mut q = setup(&mut m, S, LONG, 7);
    admit(&mut q, ON, 2, "B");
    let old = dispatch(&mut q, ON, 2, CMD, REQUEST);
    let (before, ticket) = wire(&old);
    let fields = before.current_fields(100).unwrap();
    assert_eq!(
        m.submit_via(&before, Wire::Current, Some(ticket), 100),
        Ok(Decision::Accepted)
    );
    let previous = reply(&fields, M::FailedBeforeStart);
    m.report(&before, previous.normalize(&before).unwrap())
        .unwrap();
    assert_eq!(settle(&mut q, &m, &before), Q::FailedBeforeStart);
    assert!(m.can_retry(&before, 110) && q.retry_allowed_at(CMD, 110));

    // Same worker, request and reservation. A retry needs a new command.
    let next = Session {
        generation: 8,
        ..old.origin.clone()
    };
    q.bind(next.clone());
    assert!(m.release(S, &before.origin));
    assert!(m.claim(S, origin(&next)));
    assert!(q.transfer(&old.origin, &next));
    let retry = Play {
        command_id: "retry-b".into(),
        ..old.play.clone()
    };
    let live = q
        .dispatch(ON, retry, 110, old.deadline_ms)
        .unwrap()
        .unwrap();
    let (cmd, fresh) = wire(&live);
    assert_eq!((live.attempt, fresh), (2, ticket));
    let projected = cmd.current_fields(110).unwrap();
    assert_ne!(projected["tts_request_id"], fields["tts_request_id"]);
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(fresh), 110),
        Ok(Decision::Accepted)
    );
    assert!(previous.normalize(&cmd).is_err());
    assert_eq!(
        m.report(&before, previous.normalize(&before).unwrap()),
        Err(Reject::Stale)
    );
    assert!(!q.resolve_dispatch(&old, Q::FailedBeforeStart));

    // Isolate the generation as well, keeping even the new command ID.
    let stale = Dispatch {
        origin: old.origin.clone(),
        ..live.clone()
    };
    for delayed in [&old, &stale] {
        let (retired, admission) = wire(delayed);
        let old_reply = reply(&retired.current_fields(110).unwrap(), M::Completed);
        assert!(old_reply.normalize(&cmd).is_err());
        reject_late_success(
            &mut q,
            &mut m,
            &cmd,
            &old_reply.normalize(&retired).unwrap(),
        );
        assert!(!q
            .consume_synthesized(INCOMPLETE, delayed, 111, "gtts", || panic!("retired"))
            .unwrap());
        assert_eq!(
            m.consume_reserved(&retired, admission, state(INCOMPLETE, 0), 111),
            Err(Reject::Stale)
        );
        assert!(!q.resolve_dispatch(delayed, Q::Completed));
    }
    assert_eq!(m.owner(S), Some(&cmd.origin));
    assert_eq!(m.active(S), Some(REQUEST));
    complete_live_reservation(&mut q, &mut m, &live, &projected, 112);
    assert_eq!(m.starts(&before), 0);
}

#[test]
fn absent_or_divergent_synthesis_cannot_be_repaired_by_a_late_success() {
    for observation in [None, Some("edge")] {
        let mut m = Playback::default();
        let mut q = setup(&mut m, S, LONG, 7);
        admit(&mut q, ON, 2, "B");
        let sent = dispatch(&mut q, ON, 2, CMD, REQUEST);
        let (cmd, ticket) = wire(&sent);
        let fields = cmd.current_fields(100).unwrap();
        assert_eq!(fields["engine"], "gtts");
        assert_eq!(
            m.submit_via(&cmd, Wire::Current, Some(ticket), 100),
            Ok(Decision::Accepted)
        );
        if let Some(actual) = observation {
            assert_eq!(m.synthesized(&cmd, actual, 101), Err(Reject::Conflict));
        }
        let observed = m.progress(&cmd).unwrap().effective_engine.as_deref();
        assert_eq!(observed, observation);
        assert!(!q
            .consume_synthesized(ON, &sent, 102, observed.unwrap_or(""), || panic!(
                "unauthorized"
            ))
            .unwrap());
        assert_eq!(q.revocation(), Some(&sent));
        assert_eq!(
            m.consume_reserved(&cmd, ticket, state(ON, 0), 102),
            Err(Reject::Stale)
        );
        // Relay the queue's veto to the executor. A mismatch has already
        // recorded a non-start and must keep that terminal result.
        assert_eq!(
            m.revoke_reservation(&cmd, ticket),
            Ok(observation.is_none())
        );
        assert!(m.synthesized(&cmd, "gtts", 103).is_err());
        assert!(!q
            .consume_first_frame(ON, &sent, 104, || panic!("revoked"))
            .unwrap());
        let late = reply(&fields, M::Completed).normalize(&cmd).unwrap();
        reject_late_success(&mut q, &mut m, &cmd, &late);
        assert_eq!(m.receipt(&cmd).unwrap().first_frame_observed, Some(false));
        let expected = if observation.is_none() {
            Q::Cancelled
        } else {
            Q::FailedBeforeStart
        };
        assert_eq!(settle(&mut q, &m, &cmd), expected);
        assert_eq!(q.first_frame(CMD), Some(false));
        assert_eq!(q.queue().current(), None);
        assert!(!q.retry_allowed(CMD));
        assert_eq!(m.starts(&cmd), 0);

        // A rejected source cannot keep the next authorized speech waiting.
        admit(&mut q, ON, 4, "D");
        let next = dispatch_at(&mut q, ON, 4, "play-d", "fd", 110);
        let (d, sent_d) = consume_at_owner(&mut q, &mut m, &next, 110, true);
        m.report(&d, reply(&sent_d, M::Completed).normalize(&d).unwrap())
            .unwrap();
        assert_eq!(settle(&mut q, &m, &d), Q::Completed);
    }
}
