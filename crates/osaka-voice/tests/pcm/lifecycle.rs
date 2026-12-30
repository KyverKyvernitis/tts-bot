use crate::native::{buffer, sample, source, spawn};
use crate::{consume_frames, ended, playback, reserve, setup, FULL};
use osaka_store::Error;
use osaka_voice::pcm::{PcmEvent, PcmSource};
use osaka_voice::{CancelError, Terminal};
use std::sync::Arc;
use tts_policy::pending::Entry;

#[test]
fn all_36_seconds_require_a_clean_eof_and_release_the_replay() {
    let (mut voice, id) = setup();
    let replay = buffer();
    for index in 0..FULL {
        replay.append(&sample(index)).unwrap();
    }
    replay.finish(None);
    let file = Arc::downgrade(&replay);
    let r = reserve(&mut voice, id, 1);
    let mut exec = voice
        .prepare_pcm(r, playback(id, 1), spawn(replay), Some(FULL))
        .unwrap();
    exec.read();
    assert!(!voice.try_start(exec.reservation()).unwrap());
    assert!(!voice
        .try_start_on(exec.reservation(), playback(id, 1))
        .unwrap());
    assert_eq!(voice.queue(id).unwrap().current(), None);
    consume_frames(&mut exec, &mut voice, FULL);
    assert_eq!(exec.frames() * 3840, 6_912_000);
    assert!(!voice.finish(exec.reservation()));
    assert_eq!(exec.consume(&mut voice, |_| panic!()), PcmEvent::Pending);
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    exec.read();
    ended(&mut exec, &mut voice, Terminal::Completed);
    assert!(file.upgrade().is_none());
    assert!(voice.release_idle(id));
    exec.read();
    ended(&mut exec, &mut voice, Terminal::Completed);
}

#[test]
fn abandoning_the_executor_does_not_strand_its_reader_or_the_next_speech() {
    for started in [false, true] {
        let (mut voice, id) = setup();
        let reader = source(2);
        let r = reserve(&mut voice, id, 1);
        let mut exec = voice
            .prepare_pcm(r, playback(id, 1), reader.clone(), None)
            .unwrap();
        exec.read();
        if started {
            consume_frames(&mut exec, &mut voice, 1);
        }
        drop(exec);
        assert!(reader.cancelled() && reader.reaped());
        assert_eq!(Arc::strong_count(&reader), 1);
        let r = reserve(&mut voice, id, 2);
        let mut next = voice
            .prepare_pcm(r, playback(id, 2), source(1), None)
            .unwrap();
        consume_frames(&mut next, &mut voice, 1);
        next.read();
        ended(&mut next, &mut voice, Terminal::Completed);
        assert!(voice.release_idle(id));
    }
}

#[test]
fn abandoning_the_executor_before_or_after_clear_obeys_the_order_of_the_cut() {
    for clear_first in [false, true] {
        let (mut voice, id) = setup();
        let r = reserve(&mut voice, id, 1);
        let target = playback(id, 1);
        let reader = source(2);
        let mut exec = voice
            .prepare_pcm(r, target.clone(), reader.clone(), None)
            .unwrap();
        consume_frames(&mut exec, &mut voice, 1);
        if clear_first {
            let (cut, changed) = voice.clear(id, "cut").unwrap();
            assert!(changed && !cut.confirmed);
            assert_eq!(cut.target.as_ref(), Some(&target));
            voice.ack_cancel(id, "cut", &target).unwrap();
        }
        drop(exec);
        assert!(reader.reaped());
        let (receipt, changed) = voice.clear(id, "cut").unwrap();
        assert_eq!(changed, !clear_first);
        if clear_first {
            assert!(receipt.acknowledged && !receipt.confirmed);
            assert!(!voice.release_idle(id));
            assert!(voice
                .confirm_cancel(id, "cut", &target, Terminal::Completed)
                .is_err());
            let (proof, changed) = voice
                .confirm_cancel(id, "cut", &target, Terminal::Cancelled)
                .unwrap();
            assert!(changed && proof.confirmed);
        } else {
            assert!(receipt.confirmed && receipt.target.is_none());
        }
        assert!(voice.release_idle(id));
    }
}

#[test]
fn a_receipt_outlives_the_reader_but_cannot_release_an_identical_foreign_queue() {
    let (mut voice, id) = setup();
    let (mut other, _) = setup();
    let target = playback(id, 1);
    let r = reserve(&mut voice, id, 1);
    let second = reserve(&mut other, id, 1);
    let reader = source(2);
    let weak = Arc::downgrade(&reader);
    let mut a = voice.prepare_pcm(r, target.clone(), reader, None).unwrap();
    let mut b = other
        .prepare_pcm(second, target.clone(), source(2), None)
        .unwrap();
    a.read();
    assert_eq!(a.consume(&mut other, |_| panic!()), PcmEvent::Pending);
    consume_frames(&mut a, &mut voice, 1);
    consume_frames(&mut b, &mut other, 1);
    assert_eq!(voice.clear(id, "cut"), other.clear(id, "cut"));
    ended(&mut a, &mut voice, Terminal::Cancelled);
    assert!(weak.upgrade().is_none());
    let (receipt, changed) = a.confirm(&mut voice, "cut").unwrap();
    assert!(changed && voice.release_idle(id));
    ended(&mut b, &mut other, Terminal::Cancelled);
    assert_eq!(
        a.confirm(&mut other, "cut"),
        Err(CancelError::TargetMismatch)
    );
    assert_eq!(other.queue(id).unwrap().current(), Some(1));
    assert_eq!(b.confirm(&mut other, "cut"), Ok((receipt.clone(), true)));
    assert_eq!(a.confirm(&mut voice, "cut"), Ok((receipt, false)));

    let (mut legacy, _) = setup();
    let r = reserve(&mut legacy, id, 1);
    assert!(legacy.prepared(&r) && legacy.try_start_on(&r, target).unwrap());
    legacy.clear(id, "cut").unwrap();
    assert_eq!(
        a.confirm(&mut legacy, "cut"),
        Err(CancelError::TargetMismatch)
    );
    assert_eq!(legacy.queue(id).unwrap().current(), Some(1));
}

#[test]
fn reusing_the_same_reader_cannot_take_audio_from_the_first_speech() {
    let (mut voice, id) = setup();
    let reader = source(2);
    let r = reserve(&mut voice, id, 1);
    let mut a = voice
        .prepare_pcm(r, playback(id, 1), reader.clone(), None)
        .unwrap();
    consume_frames(&mut a, &mut voice, 1);
    let r = reserve(&mut voice, id, 2);
    assert!(matches!(
        voice.prepare_pcm(r, playback(id, 2), reader.clone(), None),
        Err(Error::Conflict)
    ));
    assert_eq!(voice.queue(id).unwrap().discarded(), [2]);
    assert!(!reader.cancelled());
    consume_frames(&mut a, &mut voice, 1);
    a.read();
    ended(&mut a, &mut voice, Terminal::Completed);
}

#[test]
fn a_length_mismatch_stops_the_other_parts_of_this_speech_only() {
    for expected in [1, 3] {
        let (mut voice, id) = setup();
        let parts = (1..=4)
            .map(|token| Entry {
                token,
                group: if token == 4 { "B" } else { "A" }.into(),
                signature: token.to_string(),
            })
            .collect();
        assert!(voice.admit(id, parts).unwrap().accepted);
        let first = voice.reserve(id).unwrap();
        let mut a = voice
            .prepare_pcm(first, playback(id, 1), source(2), Some(expected))
            .unwrap();
        consume_frames(&mut a, &mut voice, expected.min(2));
        let second = voice.reserve(id).unwrap();
        let prefetched = source(1);
        let mut part = playback(id, 2);
        part.play.tts_request_id = "f1".into();
        let mut b = voice
            .prepare_pcm(second, part, prefetched.clone(), None)
            .unwrap();
        b.read();
        assert_eq!(b.consume(&mut voice, |_| panic!()), PcmEvent::Pending);
        a.read();
        ended(&mut a, &mut voice, Terminal::Partial);
        ended(&mut b, &mut voice, Terminal::Cancelled);
        assert_eq!(b.frames(), 0);
        assert!(prefetched.reaped());
        assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);
        assert_eq!(voice.reserve(id).unwrap().token(), 4);
    }
}
