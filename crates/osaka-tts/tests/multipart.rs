//! Exercise the admission -> dispatch -> consumption boundary for 03B/03C.
use osaka_tts::{queue::Snapshot, Comparator, Dispatch, Outcome, Play, Session, Speech};
use serde_json::json;
use tts_policy::{pending::Entry, split_text};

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

fn batch(tokens: std::ops::RangeInclusive<u64>, group: &str) -> Vec<Entry> {
    tokens
        .map(|token| Entry {
            token,
            group: group.into(),
            signature: format!("key-{token}"),
        })
        .collect()
}
fn queue(capacity: usize) -> Comparator {
    let origin = Session {
        bot_id: 18,
        worker_id: "w1".into(),
        generation: 7,
    };
    let mut q = Comparator::new(17, origin, capacity).unwrap();
    assert!(q.admit(ON, batch(1..=3, "group")).unwrap().accepted);
    q
}
fn play(token: u64) -> Play {
    Play {
        token,
        command_id: format!("c{token}"),
        tts_request_id: if token <= 3 { "f1" } else { "f2" }.into(),
    }
}
fn speech(text: &str) -> Speech {
    Speech {
        text: text.into(),
        requested_engine: "gtts".into(),
        effective_engine: "gtts".into(),
        voice: "pt".into(),
        format: "mp3".into(),
    }
}
fn send(q: &mut Comparator, token: u64, text: &str) -> Dispatch {
    assert_eq!(q.reserve(), Some(token));
    assert!(q.prepare_speech(token, speech(text)).unwrap());
    q.dispatch(ON, play(token), 100, 90_000).unwrap().unwrap()
}
fn complete(q: &mut Comparator, d: &Dispatch) {
    assert!(q.resolve_for(
        d.guild_id,
        &d.origin,
        &d.play.command_id,
        &d.play.tts_request_id,
        Outcome::Completed
    ));
}

#[test]
fn three_distinct_parts_reconstruct_the_message_once_and_release_the_queue() {
    let original = (0..=240)
        .map(|n| format!("t{n:03}"))
        .collect::<Vec<_>>()
        .join(" ");
    let pieces = split_text(&original, false, 420, 3);
    assert_eq!(original.len(), 1204);
    // TTSAudioMixin._cache_key for the dot prefix, language pt and TLD com.
    let legacy_keys = [
        "524101d177b7c0ed68fe2130b6eafa7c579865c24c6efbb77477c9c0ea46b488",
        "d97bc0c1874486330dfce0118a73a1e288585f81998d70cc48156cb14aeb3372",
        "0ec18e270047649e57ab603e0cd5e34c549bc5d212b39c1664789da1dd579f52",
    ];
    assert_eq!(
        pieces.iter().map(String::len).collect::<Vec<_>>(),
        [419, 419, 364]
    );
    let mut q = queue(4);
    assert!(q.admit(ON, batch(4..=4, "group")).unwrap().accepted);
    let mut heard = Vec::new();
    for (i, text) in pieces.iter().enumerate() {
        let token = i as u64 + 1;
        let d = send(&mut q, token, text);
        assert_eq!(
            (d.part.group.as_str(), d.part.index, d.part.total, d.attempt),
            ("group", i as u32 + 1, 3, 1)
        );
        assert_eq!(d.speech, Some(speech(text)));
        let audio = d.speech.as_ref().unwrap();
        let body =
            json!({"engine":audio.requested_engine, "language":audio.voice, "text":audio.text});
        assert_eq!(
            tts_policy::standard_cache_key(&body, &audio.effective_engine, "", "", 1.0, None)
                .unwrap(),
            legacy_keys[i]
        );
        assert_eq!(d.play.tts_request_id, "f1");
        assert!(q.dispatch(ON, play(token), 101, 90_000).unwrap().is_none());
        assert!(q
            .consume_first_frame(ON, &d, 103, || {
                heard.push(d.speech.as_ref().unwrap().text.clone());
                true
            })
            .unwrap());
        assert!(!q
            .consume_first_frame(ON, &d, 104, || panic!("duplicate audio"))
            .unwrap());
        complete(&mut q, &d);
        assert!(q.dispatch(ON, play(token), 105, 90_000).unwrap().is_none());
        assert!(!q.resolve(&d.origin, &d.play.command_id, "f1", Outcome::Completed));
    }
    assert_eq!(heard.join(" "), original);
    let next = send(&mut q, 4, "following message");
    assert_eq!(next.part.total, 1);
    assert!(q.consume_first_frame(ON, &next, 106, || true).unwrap());
    complete(&mut q, &next);
    assert_eq!(q.queue().next(), None);
}

#[test]
fn scoped_cancel_between_parts_or_during_part_two_keeps_the_next_request() {
    for phase in ["reserved", "sent", "playing"] {
        let mut q = queue(4);
        assert!(q.admit(ON, batch(4..=4, "group")).unwrap().accepted);
        let a = send(&mut q, 1, "first");
        assert!(q.consume_first_frame(ON, &a, 101, || true).unwrap());
        complete(&mut q, &a);
        assert_eq!(q.reserve(), Some(2));
        assert!(q.prepare_speech(2, speech("second")).unwrap());
        if phase == "reserved" {
            let barrier = q.cancel_request("f1", "stop").unwrap().unwrap();
            assert_eq!(barrier.session, a.origin);
            assert_eq!(barrier.tts_request_id, "f1");
            assert_eq!(q.cancel_outcome("stop"), Some(Outcome::Unknown));
        } else {
            let b = q.dispatch(ON, play(2), 105, 90_000).unwrap().unwrap();
            if phase == "playing" {
                assert!(q.consume_first_frame(ON, &b, 106, || true).unwrap());
            }
            let cancel = q.cancel_request("f1", "stop").unwrap().unwrap();
            assert!(q.ack_cancel(&cancel));
            assert!(!q
                .consume_first_frame(ON, &b, 107, || panic!("cancelled part"))
                .unwrap());
            assert_eq!(q.outcome("c2"), Some(Outcome::Unknown));
            assert!(q.confirm_cancel(&cancel));
            assert_eq!(q.outcome("c2"), Some(Outcome::Cancelled));
            assert!(!q.confirm_cancel(&cancel));
        }
        let dropped: &[u64] = if phase == "playing" { &[3] } else { &[2, 3] };
        assert_eq!(q.queue().discarded(), dropped);
        assert_eq!(q.outcome("c1"), Some(Outcome::Completed));
        assert!(!q.prepared(3));
        assert_eq!(q.reserve(), Some(4));
        assert!(q.prepared(4));
        let mislabeled = Play {
            tts_request_id: "f1".into(),
            ..play(4)
        };
        assert!(q.try_start(ON, mislabeled).is_err());
        assert!(q.try_start(ON, play(4)).unwrap());
        let same = q.cancel_request("f1", "stop").unwrap().unwrap();
        assert_eq!(q.confirm_cancel(&same), phase == "reserved");
        assert_eq!(q.cancel_outcome("stop"), Some(Outcome::Completed));
        assert_eq!(q.outcome("c1"), Some(Outcome::Completed));
        assert_eq!(q.queue().current(), Some(4));
        assert_eq!(q.queue().discarded(), dropped);
    }
}

#[test]
fn prepared_audio_cannot_change_at_consumption_or_switch_voice_between_parts() {
    let mut q = queue(4);
    assert!(q.admit(ON, batch(4..=4, "other")).unwrap().accepted);
    assert_eq!(q.reserve(), Some(1));
    let mut wrong = speech("first");
    wrong.requested_engine = " gTTS ".into();
    wrong.effective_engine = "edge".into();
    assert!(q.prepare_speech(1, wrong).is_err());
    assert!(q.prepare_speech(1, speech("first")).unwrap());
    let d = q.dispatch(ON, play(1), 100, 90_000).unwrap().unwrap();
    let mut changed = d.clone();
    changed.speech.as_mut().unwrap().text = "other".into();
    assert!(!q
        .consume_first_frame(ON, &changed, 101, || panic!("substituted payload"))
        .unwrap());
    assert!(q.consume_first_frame(ON, &d, 102, || true).unwrap());
    complete(&mut q, &d);
    assert_eq!(q.reserve(), Some(2));
    let mut changed = speech("second");
    changed.voice = "other".into();
    assert!(q.prepare_speech(2, changed).is_err());
    assert!(q.prepared(2));
    assert!(q.dispatch(ON, play(2), 103, 90_000).is_err());
    assert!(q.abort_reservation(2));
    assert!(!q.abort_reservation(2));
    assert_eq!(q.queue().discarded(), &[2, 3]);
    assert_eq!(q.reserve(), Some(4));
}

#[test]
fn capacity_eviction_revokes_an_already_submitted_first_part() {
    let mut q = queue(3);
    let d = send(&mut q, 1, "first");
    let eviction = q.admit(ON, batch(4..=5, "other")).unwrap();
    assert_eq!(eviction.evicted, [1, 2, 3]);
    assert_eq!(q.revocation(), Some(&d));
    assert!(!q
        .consume_first_frame(ON, &d, 103, || panic!("orphaned first part"))
        .unwrap());
    assert_eq!(q.reserve(), Some(4));
    assert!(q.prepared(4));
    assert!(!q.try_start(ON, play(4)).unwrap());
    assert!(!q.resolve(&d.origin, "c1", "f1", Outcome::Completed));
    assert!(q.resolve(&d.origin, "c1", "f1", Outcome::FailedBeforeStart));
    assert!(!q.retry_allowed("c1"));
    assert!(q.try_start(ON, play(4)).unwrap());
}

#[test]
fn cut_and_frame_are_ordered_even_when_the_off_document_was_skipped() {
    for separate in [false, true] {
        for frame_first in [false, true] {
            let mut q = queue(3);
            let d = send(&mut q, 1, "submitted");
            if frame_first {
                assert!(q.consume_first_frame(ON, &d, 103, || true).unwrap());
            }
            if separate {
                q.observe(OFF).unwrap();
            }
            q.observe(BACK).unwrap();
            assert!(!q
                .consume_first_frame(BACK, &d, 103, || panic!("late frame"))
                .unwrap());
            if frame_first {
                assert_eq!(q.queue().discarded(), &[2, 3]);
                complete(&mut q, &d);
            } else {
                assert_eq!(q.queue().discarded(), &[1, 2, 3]);
                assert_eq!(q.revocation(), Some(&d));
                assert!(!q.resolve(&d.origin, "c1", "f1", Outcome::Completed));
                assert!(q.resolve(&d.origin, "c1", "f1", Outcome::Cancelled));
            }
            assert!(q.admit(BACK, batch(4..=4, "other")).unwrap().accepted);
            assert_eq!(q.reserve(), Some(4));
            assert!(q.prepared(4));
            assert!(q.try_start(BACK, play(4)).unwrap());
        }
    }
}

#[test]
fn a_missing_consumption_result_requires_proof_before_a_new_attempt() {
    for lost_before_callback in [false, true] {
        let mut q = queue(3);
        let d = send(&mut q, 1, "first");
        if lost_before_callback {
            assert_eq!(q.lost_response("c1"), Some(d.origin.clone()));
        } else {
            assert!(!q.consume_first_frame(ON, &d, 103, || false).unwrap());
        }
        assert!(!q
            .consume_first_frame(ON, &d, 104, || panic!("duplicate consumption"))
            .unwrap());
        assert_eq!(q.outcome("c1"), Some(Outcome::Unknown));
        assert!(!q.retry_allowed_at("c1", 105));
        assert!(q.resolve(&d.origin, "c1", "f1", Outcome::FailedBeforeStart));
        assert!(q.retry_allowed_at("c1", 105));
        let retry = Play {
            command_id: "retry".into(),
            ..play(1)
        };
        let next = q.dispatch(ON, retry, 106, d.deadline_ms).unwrap().unwrap();
        assert_eq!(next.attempt, 2);
        assert!(q.consume_first_frame(ON, &next, 107, || true).unwrap());
        complete(&mut q, &next);
        assert_eq!(q.reserve(), Some(2));
    }
}

#[test]
fn selected_voices_and_an_initial_fallback_keep_their_effective_identity() {
    for (requested, effective, voice, format) in [
        ("edge", "edge", "pt-BR-FranciscaNeural", "mp3"),
        ("edge", "gtts", "pt", "mp3"),
        ("piper", "piper", "pt_BR-faber-medium", "wav"),
        ("teto", "teto", "pururu-purpura", "wav"),
        ("teto", "teto", "kasane-teto", "wav"),
        ("teto", "teto", "hatsune-miku", "wav"),
        ("teto", "teto", "anna-nyui", "wav"),
    ] {
        let mut q = queue(3);
        for token in 1..=3 {
            let speech = Speech {
                text: format!("parte {token}"),
                requested_engine: requested.into(),
                effective_engine: effective.into(),
                voice: voice.into(),
                format: format.into(),
            };
            assert_eq!(q.reserve(), Some(token));
            assert!(q.prepare_speech(token, speech.clone()).unwrap());
            let d = q.dispatch(ON, play(token), 100, 90_000).unwrap().unwrap();
            assert_eq!(d.speech, Some(speech));
            assert!(q.consume_first_frame(ON, &d, 101, || true).unwrap());
            complete(&mut q, &d);
        }
    }
}
