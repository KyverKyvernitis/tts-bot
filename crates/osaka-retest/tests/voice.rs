//! Laboratório isolado de #26. Testes com dados sintéticos e relógio simulado.
//! A fila e o executor não enviam áudio nem abrem conexões.

use osaka_music::{
    admission::{Admission, QueueState},
    compatibility::Wire,
    playback::{Decision, Playback},
    protocol::{Action, Command, Origin, Outcome as M, Receipt, Scope},
};
use osaka_tts::{queue::Snapshot, Comparator, Dispatch, Outcome as Q, Play, Session, Speech};
use tts_policy::{pending::Entry, split_text};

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
fn start(cap: usize) -> (Comparator, Playback) {
    let origin = Origin {
        worker_id: "w1".into(),
        generation: 7,
    };
    let mut q = Comparator::new(
        S.guild_id,
        Session {
            bot_id: S.bot_id,
            worker_id: origin.worker_id.clone(),
            generation: origin.generation,
        },
        cap,
    )
    .unwrap();
    let mut m = Playback::default();
    assert!(m.claim(S, origin));
    m.observe_queue(S, state(ON, 0)).unwrap();
    q.observe(ON).unwrap();
    (q, m)
}
fn batch(start: u64, end: u64, g: &str) -> Vec<Entry> {
    (start..=end)
        .map(|token| Entry {
            token,
            group: g.into(),
            signature: format!("key-{token}"),
        })
        .collect()
}
fn play(token: u64, request: &str) -> Play {
    Play {
        token,
        command_id: format!("c{token}"),
        tts_request_id: request.into(),
    }
}
fn prepare(q: &mut Comparator, token: u64, text: &str) {
    assert_eq!(q.reserve(), Some(token));
    assert!(q
        .prepare_speech(
            token,
            Speech {
                text: text.into(),
                requested_engine: "gtts".into(),
                effective_engine: "gtts".into(),
                voice: "pt".into(),
                format: "mp3".into()
            }
        )
        .unwrap());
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
        origin: Origin {
            worker_id: d.origin.worker_id.clone(),
            generation: d.origin.generation,
        },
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
fn send(q: &mut Comparator, m: &mut Playback, s: Snapshot, p: Play, now: u64) -> Dispatch {
    let d = q.dispatch(s, p, now, 90_000).unwrap().unwrap();
    let (cmd, a) = wire(&d);
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(a), now),
        Ok(Decision::Accepted)
    );
    m.synthesized(&cmd, &d.speech.as_ref().unwrap().effective_engine, now + 1)
        .unwrap();
    assert_eq!(
        m.progress(&cmd).unwrap().effective_engine.as_deref(),
        Some("gtts")
    );
    d
}
fn frame(q: &mut Comparator, m: &mut Playback, s: Snapshot, d: &Dispatch, t: u64) {
    let (cmd, a) = wire(d);
    let snapshot = state(s, q.queue().generation());
    assert!(q
        .consume_first_frame(s, d, t, || m
            .consume_reserved(&cmd, a, snapshot, t)
            .unwrap())
        .unwrap());
    assert!(!q
        .consume_first_frame(s, d, t, || panic!("duplicate"))
        .unwrap());
    assert_eq!(m.starts(&cmd), 1);
}
fn proof(c: &Command, outcome: M) -> Receipt {
    Receipt {
        scope: c.scope,
        command_id: c.command_id.clone(),
        tts_request_id: c.tts_request_id.clone(),
        worker_id: c.origin.worker_id.clone(),
        generation: c.origin.generation,
        first_frame_observed: Some(matches!(outcome, M::Completed | M::Partial)),
        outcome,
        partial_playback: outcome == M::Partial,
        ok: outcome == M::Completed,
    }
}
fn settle(q: &mut Comparator, m: &Playback, c: &Command) -> Q {
    let r = m.receipt(c).unwrap();
    r.validate().unwrap();
    assert!(r.matches(c));
    let o = match r.outcome {
        M::Completed => Q::Completed,
        M::Partial => Q::Partial,
        M::Cancelled => Q::Cancelled,
        M::FailedBeforeStart => Q::FailedBeforeStart,
        M::Unknown => Q::Unknown,
    };
    let session = Session {
        bot_id: r.scope.bot_id,
        worker_id: r.worker_id.clone(),
        generation: r.generation,
    };
    assert_eq!(
        q.resolve_for(
            r.scope.guild_id,
            &session,
            &r.command_id,
            &r.tts_request_id,
            o
        ),
        o != Q::Unknown
    );
    assert_eq!(q.outcome(&c.command_id), Some(o));
    o
}
fn finish(q: &mut Comparator, m: &mut Playback, d: &Dispatch, o: M) {
    let (cmd, a) = wire(d);
    let r = proof(&cmd, o);
    m.report(&cmd, r.clone()).unwrap();
    settle(q, m, &cmd);
    assert_eq!(
        m.submit_via(&cmd, Wire::Current, Some(a), 200),
        Ok(Decision::Replay(Some(r)))
    );
    assert_eq!(m.starts(&cmd), u32::from(o != M::FailedBeforeStart));
}
fn next(q: &mut Comparator, m: &mut Playback, s: Snapshot) {
    prepare(q, 4, "D");
    let d = send(q, m, s, play(4, "f2"), 220);
    frame(q, m, s, &d, 223);
    finish(q, m, &d, M::Completed);
}
#[test]
fn whole_message() {
    let (mut q, mut m) = start(4);
    let text = (0..=240)
        .map(|n| format!("t{n:03}"))
        .collect::<Vec<_>>()
        .join(" ");
    assert!(q.admit(ON, batch(1, 3, "one")).unwrap().accepted);
    assert!(q.admit(ON, batch(4, 4, "next")).unwrap().accepted);
    let mut heard = vec![];
    for (i, line) in split_text(&text, false, 420, 3).iter().enumerate() {
        let n = i as u64 + 1;
        prepare(&mut q, n, line);
        let d = send(&mut q, &mut m, ON, play(n, "f1"), 100 + 10 * n);
        let (c, a) = wire(&d);
        let Action::Play {
            text,
            engine,
            voice,
            format,
            part,
            ..
        } = &c.action
        else {
            unreachable!()
        };
        assert_eq!(
            (engine.as_str(), voice.as_str(), format.as_str(), *part),
            ("gtts", "pt", "mp3", n as u32)
        );
        frame(&mut q, &mut m, ON, &d, 103 + 10 * n);
        heard.push(text.clone());
        finish(&mut q, &mut m, &d, M::Completed);
        assert!(q
            .dispatch(ON, d.play.clone(), 200, d.deadline_ms)
            .unwrap()
            .is_none());
        assert!(m.consume_reserved(&c, a, state(ON, 0), 201).is_err());
        assert_eq!(m.starts(&c), 1);
        if n == 1 {
            m.restart().unwrap();
        }
    }
    assert_eq!(
        heard.iter().map(String::len).collect::<Vec<_>>(),
        [419, 419, 364]
    );
    assert_eq!(heard.join(" "), text);
    next(&mut q, &mut m, ON);
}

#[test]
fn first_frame_or_cut() {
    for split in [false, true] {
        for frame_first in [false, true] {
            let (mut q, mut m) = start(3);
            q.admit(ON, batch(2, 2, "B")).unwrap();
            q.admit(ON, batch(3, 3, "C")).unwrap();
            prepare(&mut q, 2, "B");
            let b = send(&mut q, &mut m, ON, play(2, "fb"), 100);
            let (c, a) = wire(&b);
            if frame_first {
                frame(&mut q, &mut m, ON, &b, 103);
            }
            let mut revoked = vec![];
            for s in if split { vec![OFF, BACK] } else { vec![BACK] } {
                q.observe(s).unwrap();
                if let Some(id) = m.observe_queue(S, state(s, 0)).unwrap() {
                    revoked.push(id);
                }
            }
            assert!(!q
                .consume_first_frame(BACK, &b, 103, || panic!("unauthorized frame"))
                .unwrap());
            if frame_first {
                assert!(revoked.is_empty());
                assert_eq!(q.queue().discarded(), &[3]);
                finish(&mut q, &mut m, &b, M::Completed);
            } else {
                assert_eq!(revoked, ["c2"]);
                assert_eq!(q.revocation(), Some(&b));
                assert_eq!(q.queue().discarded(), &[2, 3]);
                assert!(m.consume_reserved(&c, a, state(BACK, 0), 103).is_err());
                assert!(m.report(&c, proof(&c, M::Completed)).is_err());
                assert!(!q.resolve(&b.origin, "c2", "fb", Q::Completed));
                assert_eq!(m.receipt(&c).unwrap().first_frame_observed, Some(false));
                assert_eq!(settle(&mut q, &m, &c), Q::Cancelled);
            }
            assert_eq!(m.starts(&c), u32::from(frame_first));
            assert!(q.admit(BACK, batch(4, 4, "D")).unwrap().accepted);
            next(&mut q, &mut m, BACK);
        }
    }
}

#[test]
fn eviction_or_abort_before_first_frame() {
    for evict in [false, true] {
        let (mut q, mut m) = start(3);
        q.admit(ON, batch(1, 3, "A")).unwrap();
        prepare(&mut q, 1, "A1");
        let d = send(&mut q, &mut m, ON, play(1, "f1"), 100);
        let (c, a) = wire(&d);
        if !evict {
            assert!(q.abort_reservation(1));
        }
        let admitted = q.admit(ON, batch(4, 5, "D")).unwrap();
        assert_eq!(admitted.dropped_count, if evict { 3 } else { 0 });
        assert_eq!(q.queue().discarded(), &[1, 2, 3]);
        assert!(!q.abort_reservation(1));
        assert_eq!(q.revocation(), Some(&d));
        assert!(m.revoke_reservation(&c, a).unwrap());
        assert!(!m.revoke_reservation(&c, a).unwrap());
        assert!(m.first_frame(&c, 103).is_err());
        assert_eq!(m.starts(&c), 0);
        assert!(!q
            .consume_first_frame(ON, &d, 103, || panic!("orphan"))
            .unwrap());
        assert_eq!(settle(&mut q, &m, &c), Q::Cancelled);
        next(&mut q, &mut m, ON);
        assert_eq!(q.reserve(), Some(5));
    }
}
#[test]
fn natural_result_before_or_after_ack() {
    for o in [M::Completed, M::Partial] {
        for ack_first in [true, false] {
            let (mut q, mut m) = start(3);
            q.admit(ON, batch(1, 3, "A")).unwrap();
            prepare(&mut q, 1, "A");
            let d = send(&mut q, &mut m, ON, play(1, "f1"), 100);
            frame(&mut q, &mut m, ON, &d, 103);
            let (c, _) = wire(&d);
            let x = q.clear("c2").unwrap().unwrap();
            assert_eq!(x.session, d.origin);
            let cancel = Command {
                command_id: x.command_id.clone(),
                action: Action::Cancel,
                ..c.clone()
            };
            assert_eq!(m.submit(&cancel, 110), Ok(Decision::Accepted));
            m.lose_response(&cancel).unwrap();
            assert_eq!(q.queue().discarded(), &[2, 3]);
            assert_eq!(q.cancel_outcome("c2"), Some(Q::Unknown));
            assert_eq!(settle(&mut q, &m, &c), Q::Unknown);
            assert!(!q.retry_allowed("c1") && !m.can_retry(&c, 111));
            if ack_first {
                m.acknowledge_cancel(&cancel).unwrap();
                assert!(q.ack_cancel(&x));
                assert_eq!(q.outcome("c1"), Some(Q::Unknown));
                assert_eq!(q.cancel_outcome("c2"), Some(Q::Completed));
            }
            finish(&mut q, &mut m, &d, o);
            assert_eq!(q.queue().current(), None);
            m.observe_queue(S, state(ON, q.queue().generation()))
                .unwrap();
            assert!(q.admit(ON, batch(4, 4, "D")).unwrap().accepted);
            prepare(&mut q, 4, "D");
            let next = send(&mut q, &mut m, ON, play(4, "f2"), 210);
            frame(&mut q, &mut m, ON, &next, 213);
            assert_eq!(q.ack_cancel(&x), !ack_first);
            m.acknowledge_cancel(&cancel).unwrap();
            assert!(m.cancel_acknowledged(&cancel));
            assert_eq!(q.cancel_outcome("c2"), Some(Q::Completed));
            assert_eq!(
                q.outcome("c1"),
                Some(if o == M::Completed {
                    Q::Completed
                } else {
                    Q::Partial
                })
            );
            assert_eq!(m.receipt(&c).unwrap().outcome, o);
            assert_eq!(q.queue().current(), Some(4));
            assert_eq!(m.active(S), Some("f2"));
            finish(&mut q, &mut m, &next, M::Completed);
        }
    }
}

#[test]
fn cancel_target_and_preserve_next() {
    for phase in ["between", "sent", "playing"] {
        let (mut q, mut m) = start(4);
        q.admit(ON, batch(1, 3, "A")).unwrap();
        q.admit(ON, batch(4, 4, "D")).unwrap();
        prepare(&mut q, 1, "A1");
        let d = send(&mut q, &mut m, ON, play(1, "f1"), 100);
        frame(&mut q, &mut m, ON, &d, 103);
        finish(&mut q, &mut m, &d, M::Completed);
        prepare(&mut q, 2, "A2");
        let b = if phase == "between" {
            None
        } else {
            let second = send(&mut q, &mut m, ON, play(2, "f1"), 111);
            if phase == "playing" {
                frame(&mut q, &mut m, ON, &second, 114);
            }
            Some(second)
        };
        let intent = q.cancel_request("f1", "stop").unwrap();
        if let Some(b) = b {
            let x = intent.unwrap();
            let (c, _) = wire(&b);
            let cancel = Command {
                command_id: x.command_id.clone(),
                action: Action::Cancel,
                ..c.clone()
            };
            assert_eq!(m.submit(&cancel, 120), Ok(Decision::Accepted));
            m.acknowledge_cancel(&cancel).unwrap();
            assert!(q.ack_cancel(&x));
            assert_eq!(settle(&mut q, &m, &c), Q::Unknown);
            assert!(!q
                .consume_first_frame(ON, &b, 125, || panic!("cancelled"))
                .unwrap());
            m.confirm_cancel(&cancel).unwrap();
            assert_eq!(settle(&mut q, &m, &c), Q::Cancelled);
            assert_eq!(m.starts(&c), u32::from(phase == "playing"));
        } else {
            let mut late = wire(&d).0;
            late.command_id = "late-c2".into();
            if let Action::Play { part, text, .. } = &mut late.action {
                *part = 2;
                *text = "A2".into();
            }
            if let Some(x) = intent {
                let cancel = Command {
                    command_id: x.command_id.clone(),
                    action: Action::Cancel,
                    ..late.clone()
                };
                assert_eq!(m.submit(&cancel, 120), Ok(Decision::Accepted));
                m.confirm_cancel(&cancel).unwrap();
                assert!(q.confirm_cancel(&x));
            }
            m.restart().unwrap();
            let late_result = m.submit_via(
                &late,
                Wire::Current,
                Some(state(ON, 0).admission(Some(2))),
                130,
            );
            assert_eq!(late_result, Ok(Decision::Cancelled));
            assert_eq!(m.starts(&late), 0);
        }
        assert_eq!(m.receipt(&wire(&d).0).unwrap().outcome, M::Completed);
        assert_eq!(
            q.queue().discarded(),
            if phase == "playing" {
                &[3][..]
            } else {
                &[2, 3][..]
            }
        );
        assert_eq!(q.queue().next(), Some(4));
        assert!(!q.prepared(3));
        next(&mut q, &mut m, ON);
    }
}

#[test]
fn retry_with_and_without_cut() {
    for cut in [false, true] {
        let (mut q, mut m) = start(4);
        q.admit(ON, batch(1, 3, "A")).unwrap();
        prepare(&mut q, 1, "A1");
        let d = send(&mut q, &mut m, ON, play(1, "f1"), 100);
        let (c, a) = wire(&d);
        assert_eq!(q.lost_response("c1"), Some(d.origin.clone()));
        m.lose_response(&c).unwrap();
        if cut {
            q.observe(BACK).unwrap();
            assert!(m.observe_queue(S, state(BACK, 0)).unwrap().is_none());
            assert_eq!(q.revocation(), Some(&d));
        }
        assert_eq!(settle(&mut q, &m, &c), Q::Unknown);
        assert!(!q.retry_allowed("c1"));
        assert!(!m.can_retry(&c, 104));
        assert!(!q
            .consume_first_frame(if cut { BACK } else { ON }, &d, 104, || panic!("uncertain"))
            .unwrap());
        finish(&mut q, &mut m, &d, M::FailedBeforeStart);
        assert_eq!(q.retry_allowed_at("c1", 110), !cut);
        assert_eq!(m.can_retry(&c, 110), !cut);
        if cut {
            q.admit(BACK, batch(4, 4, "D")).unwrap();
            next(&mut q, &mut m, BACK);
        } else {
            let retry = send(
                &mut q,
                &mut m,
                ON,
                Play {
                    command_id: "retry".into(),
                    ..play(1, "f1")
                },
                110,
            );
            assert_eq!(retry.attempt, 2);
            assert!(m.consume_reserved(&c, a, state(OFF, 0), 111).is_err());
            frame(&mut q, &mut m, ON, &retry, 113);
            finish(&mut q, &mut m, &retry, M::Completed);
            assert_eq!(q.reserve(), Some(2));
            assert_eq!(m.starts(&c), 0);
        }
    }
}

#[test]
fn transfer_after_verified_non_start() {
    let (mut q, mut m) = start(3);
    q.admit(ON, batch(1, 3, "A")).unwrap();
    prepare(&mut q, 1, "A1");
    let d = send(&mut q, &mut m, ON, play(1, "f1"), 100);
    let (c, a) = wire(&d);
    let new = Session {
        worker_id: "w2".into(),
        generation: 8,
        bot_id: S.bot_id,
    };
    q.bind(new.clone());
    assert!(m.bind(S, new.worker_id.clone()));
    assert!(!m.release(S, &c.origin));
    assert!(!q.transfer(&d.origin, &new));
    assert!(!q
        .consume_first_frame(ON, &d, 103, || panic!("pending transfer"))
        .unwrap());
    finish(&mut q, &mut m, &d, M::FailedBeforeStart);
    assert!(!q.retry_allowed("c1"));
    assert!(m.release(S, &c.origin));
    assert!(m.claim(
        S,
        Origin {
            worker_id: new.worker_id.clone(),
            generation: 8
        }
    ));
    assert!(q.transfer(&d.origin, &new));
    let retry = send(
        &mut q,
        &mut m,
        ON,
        Play {
            command_id: "retry".into(),
            ..play(1, "f1")
        },
        110,
    );
    assert_eq!(retry.origin, new);
    assert_eq!(retry.attempt, 2);
    assert!(m.consume_reserved(&c, a, state(ON, 0), 112).is_err());
    frame(&mut q, &mut m, ON, &retry, 113);
    finish(&mut q, &mut m, &retry, M::Completed);
    assert_eq!(m.starts(&c), 0);
}

#[test]
fn store_to_queue_to_executor() {
    use osaka_store::{Error, GuildDocument, Store};
    use serde_json::json;
    for cut in [0, 8] {
        let seven = GuildDocument::from_records([
            json!({"guild_id":S.guild_id.to_string(),"dashboard_revision":7,"tts_enabled":true}),
        ])
        .unwrap();
        let id = seven.guild_id;
        let mut st = Store::default();
        st.observe(seven).unwrap();
        let view = |d: &GuildDocument| Snapshot {
            revision: d.dashboard_revision,
            tts_revision: d.tts_revision(),
            enabled: d.tts_enabled,
            last_disabled: d.tts_last_disabled_revision,
        };
        let mut m = Playback::default();
        let origin = Origin {
            worker_id: "w1".into(),
            generation: 7,
        };
        assert!(m.claim(S, origin.clone()));
        let mut q = Comparator::new(
            S.guild_id,
            Session {
                bot_id: S.bot_id,
                worker_id: origin.worker_id,
                generation: 7,
            },
            3,
        )
        .unwrap();
        let s = view(st.voice(id).unwrap());
        assert_eq!(s.tts_revision, 0);
        m.observe_queue(S, state(s, 0)).unwrap();
        q.admit(s, batch(2, 2, "B")).unwrap();
        q.admit(s, batch(3, 3, "C")).unwrap();
        prepare(&mut q, 2, "B");
        let d = send(&mut q, &mut m, s, play(2, "fb"), 100);
        let (c, _) = wire(&d);
        let mut doc = json!({"guild_id":S.guild_id.to_string(),"dashboard_revision":9,"tts_enabled":true,"dashboard_changed_sections":["tts"]});
        assert!(st.observe_records(id, [doc.clone()]).is_err());
        assert_eq!(st.voice(id), Err(Error::Suspended));
        q.invalidate(9);
        assert!(q
            .consume_first_frame(s, &d, 103, || panic!("missing map"))
            .is_err());
        doc["dashboard_section_revisions"] = json!({"tts":9});
        assert!(st.observe_records(id, [doc.clone()]).is_err());
        assert_eq!(st.voice(id), Err(Error::Suspended));
        q.invalidate(9);
        assert!(q
            .consume_first_frame(s, &d, 104, || panic!("missing marker"))
            .is_err());
        doc["tts_last_disabled_revision"] = json!(cut);
        let keys = st.observe_records(id, [doc]).unwrap();
        assert_eq!(keys.len(), 1);
        let fresh = view(st.voice(id).unwrap());
        let n = if cut == 0 { 0 } else { 2 };
        assert_eq!(
            st.apply(&keys[0], |r| q.observe(view(r)).unwrap().discarded.len()),
            Ok(n)
        );
        let mut restored: Store =
            serde_json::from_slice(&serde_json::to_vec(&st).unwrap()).unwrap();
        assert_eq!(restored.apply(&keys[0], |_| panic!("second cut")), Ok(n));
        restored.confirm(&keys[0]).unwrap();
        if cut == 0 {
            frame(&mut q, &mut m, fresh, &d, 105);
            finish(&mut q, &mut m, &d, M::Completed);
            assert_eq!(q.reserve(), Some(3));
        } else {
            assert_eq!(q.revocation(), Some(&d));
            assert_eq!(
                m.observe_queue(S, state(fresh, 0)).unwrap(),
                Some(c.command_id.clone())
            );
            assert_eq!(settle(&mut q, &m, &c), Q::Cancelled);
            assert_eq!(m.starts(&c), 0);
            assert_eq!(q.queue().discarded(), &[2, 3]);
            q.admit(fresh, batch(4, 4, "D")).unwrap();
            next(&mut q, &mut m, fresh);
        }
    }
}

// Órion, #42.
#[test]
fn orion_section_floor_after_restart() {
    use osaka_store::{Error, GuildDocument, Store};
    use serde_json::{from_value, json, to_value};
    let seven = GuildDocument::from_records([json!({
        "type":"guild","guild_id":S.guild_id.to_string(),
        "dashboard_revision":7,"dashboard_section_revisions":{"tts":7},
        "tts_enabled":true,"tts_last_disabled_revision":0
    })])
    .unwrap();
    let id = seven.guild_id;
    let nine = seven
        .advance(7, "tts", Some(false))
        .unwrap()
        .advance(8, "tts", Some(true))
        .unwrap();
    let ten = nine.advance(9, "birthday", None).unwrap();
    let mut partial = to_value(&nine).unwrap();
    partial
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    let mut st = Store::default();
    st.observe(seven).unwrap();
    assert!(st.observe_records(id, [partial]).is_err());
    st = from_value(to_value(st).unwrap()).unwrap();
    let mut stale = to_value(&ten).unwrap();
    stale["dashboard_section_revisions"]["tts"] = json!(7);
    stale["tts_last_disabled_revision"] = json!(0);
    let _ = st.observe_records(id, [stale]);
    assert_eq!(st.voice(id), Err(Error::Suspended));
    let keys = st.observe_records(id, [to_value(ten).unwrap()]).unwrap();
    assert_eq!(keys.len(), 2);
    assert_eq!(st.voice(id).unwrap().tts_last_disabled_revision, 8);
}

#[test]
fn orion_lost_frame_then_cut() {
    let (mut q, mut m) = start(5);
    q.admit(ON, batch(2, 2, "B")).unwrap();
    q.admit(ON, batch(3, 3, "C")).unwrap();
    prepare(&mut q, 2, "B");
    let d = send(&mut q, &mut m, ON, play(2, "fb"), 100);
    let (c, a) = wire(&d);
    assert!(!q
        .consume_first_frame(ON, &d, 103, || {
            assert_eq!(m.consume_reserved(&c, a, state(ON, 0), 103), Ok(true));
            false // o quadro saiu, mas a confirmação não chegou à fila
        })
        .unwrap());
    q.lost_response("c2");
    m.lose_response(&c).unwrap();
    q.observe(BACK).unwrap();
    assert_eq!(m.observe_queue(S, state(BACK, 0)).unwrap(), None);
    m.report(&c, proof(&c, M::Completed)).unwrap();
    assert_eq!(m.starts(&c), 1);
    assert_eq!(settle(&mut q, &m, &c), Q::Completed);
    assert_eq!(q.queue().discarded(), &[3]);
    assert!(q.admit(BACK, batch(4, 4, "D")).unwrap().accepted);
    next(&mut q, &mut m, BACK);
}

#[test]
fn orion_current_ids() {
    let (mut q, _) = start(3);
    q.admit(ON, batch(2, 2, "B")).unwrap();
    prepare(&mut q, 2, "B");
    let mut p = play(2, "1111111122224333b444555555555555");
    p.command_id = "1234567812344678a123456789abcdef".into();
    let d = q.dispatch(ON, p, 100, 90000).unwrap().unwrap();
    let (mut c, a) = wire(&d);
    for worker in ["phone-x-01234567", "phone-core-phone-worker-01234567"] {
        c.origin.worker_id = worker.into();
        let mut m = Playback::default();
        assert!(m.claim(S, c.origin.clone()));
        m.observe_queue(S, state(ON, 0)).unwrap();
        assert_eq!(
            m.submit_via(&c, Wire::Current, Some(a), 100),
            Ok(Decision::Accepted)
        );
    }
}

#[test]
fn orion_executor_stale_after_invalid() {
    let (mut q, mut m) = start(4);
    q.admit(ON, batch(2, 2, "B")).unwrap();
    prepare(&mut q, 2, "B");
    let d = send(&mut q, &mut m, ON, play(2, "fb"), 100);
    let (c, a) = wire(&d);
    let bad = QueueState {
        last_disabled: 0,
        ..state(OFF, 0)
    };
    assert!(m.observe_queue(S, bad).is_err());
    let _ = m.consume_reserved(&c, a, state(ON, 0), 103);
    assert_eq!(m.starts(&c), 0);
}

// Atlas, #26. A fila e o executor devem concordar antes de alterar a sessão.
#[test]
fn atlas_invalid_cancel_leaves_play_and_next_cancel_intact() {
    let (mut q, mut m) = start(3);
    assert!(q.admit(ON, batch(2, 2, "B")).unwrap().accepted);
    prepare(&mut q, 2, "B");
    let d = send(&mut q, &mut m, ON, play(2, "fb"), 100);
    frame(&mut q, &mut m, ON, &d, 103);
    let generation = q.queue().generation();
    for invalid in ["stop me", "bad\tcommand", "stop\u{a0}me"] {
        assert!(q.clear(invalid).is_err());
        assert_eq!(q.queue().generation(), generation);
        assert_eq!(q.queue().current(), Some(2));
        assert_eq!(q.cancel_outcome(invalid), None);
    }
    let intent = q.clear("stop-valid").unwrap().unwrap();
    assert_eq!(intent.tts_request_id, "fb");
    assert_eq!(intent.session, d.origin);
}

#[test]
fn atlas_synthesis_must_match_the_authorized_engine_before_playing() {
    for engine in ["gtts", "edge"] {
        let (mut q, mut m) = start(3);
        assert!(q.admit(ON, batch(2, 2, "B")).unwrap().accepted);
        prepare(&mut q, 2, "B");
        let d = q.dispatch(ON, play(2, "fb"), 100, 90_000).unwrap().unwrap();
        let (cmd, admission) = wire(&d);
        assert_eq!(d.speech.as_ref().unwrap().effective_engine, "gtts");
        assert_eq!(
            m.submit_via(&cmd, Wire::Current, Some(admission), 100),
            Ok(Decision::Accepted)
        );
        let synthesized = m.synthesized(&cmd, engine, 101);
        if engine == "gtts" {
            synthesized.unwrap();
            frame(&mut q, &mut m, ON, &d, 103);
        } else {
            // A recusa pode ocorrer na síntese ou antes do consumo.
            if synthesized.is_ok() {
                let consumed = q.consume_first_frame(ON, &d, 103, || {
                    matches!(
                        m.consume_reserved(&cmd, admission, state(ON, 0), 103),
                        Ok(true)
                    )
                });
                assert!(!matches!(consumed, Ok(true)));
            }
            assert_eq!(m.starts(&cmd), 0);
            assert_eq!(q.queue().current(), None);
        }
    }
}

// A escolha já foi autorizada antes de preparar o áudio. O nome observado
// vem separadamente do executor, inclusive quando houve divergência.
#[test]
fn authorized_engine_and_observed_engine_are_independent() {
    for observed in [Some("gtts"), Some("edge"), None] {
        let (mut q, mut m) = start(3);
        assert!(q.admit(ON, batch(2, 2, "B")).unwrap().accepted);
        assert_eq!(q.reserve(), Some(2));
        let speech = Speech {
            text: "B".into(),
            requested_engine: "edge".into(),
            effective_engine: "gtts".into(),
            voice: "pt".into(),
            format: "mp3".into(),
        };
        assert!(q.prepare_speech(2, speech).unwrap());
        let d = q.dispatch(ON, play(2, "fb"), 100, 90_000).unwrap().unwrap();
        let (cmd, admission) = wire(&d);
        let Action::Play {
            engine,
            voice,
            format,
            ..
        } = &cmd.action
        else {
            panic!("expected a play command");
        };
        assert_eq!(d.speech.as_ref().unwrap().requested_engine, "edge");
        assert_eq!(
            (engine.as_str(), voice.as_str(), format.as_str()),
            ("gtts", "pt", "mp3")
        );
        assert_eq!(
            m.submit_via(&cmd, Wire::Current, Some(admission), 100),
            Ok(Decision::Accepted)
        );
        if let Some(actual) = observed {
            assert_eq!(m.synthesized(&cmd, actual, 101).is_ok(), actual == "gtts");
        }
        let result = m.progress(&cmd).unwrap().effective_engine.clone();
        let mut called = false;
        let started = q
            .consume_synthesized(ON, &d, 102, result.as_deref().unwrap_or(""), || {
                called = true;
                m.consume_reserved(&cmd, admission, state(ON, 0), 102)
                    .unwrap()
            })
            .unwrap();
        let authorized = observed == Some("gtts");
        assert_eq!((called, started), (authorized, authorized));
        assert_eq!(m.starts(&cmd), u32::from(authorized));
        if authorized {
            finish(&mut q, &mut m, &d, M::Completed);
        } else {
            assert_eq!(q.revocation(), Some(&d));
            assert!(!q.resolve_dispatch(&d, Q::Completed));
        }
    }
}
