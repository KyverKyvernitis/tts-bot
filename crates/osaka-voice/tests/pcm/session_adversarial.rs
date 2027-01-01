//! #57. Uma reentrega consulta o recibo original sem produzir outro quadro.
use crate::{
    native::{sample, source, SourceHandle},
    playback, PCM_FRAME_BYTES,
};
use osaka_voice::{pcm::PcmEvent, session::VoiceSession, Playback, Session, Terminal};
use serde_json::json;
use std::{sync::Arc, time::Duration};
use tts_policy::pending::Entry;

const LIMIT: Duration = Duration::from_secs(5);

fn open() -> (VoiceSession, Playback) {
    let a = playback("1".parse().unwrap(), 1);
    let mut voice = VoiceSession::new(a.guild_id, a.session.clone(), 4).unwrap();
    voice
        .observe_records(
            &a.session,
            [json!({
                "type":"guild","guild_id":a.guild_id,"dashboard_revision":7,
                "dashboard_section_revisions":{"tts":7},"dashboard_changed_sections":["tts"],
                "tts_enabled":true,"tts_last_disabled_revision":0
            })],
        )
        .unwrap();
    (voice, a)
}

fn prepare(voice: &mut VoiceSession, p: &Playback, count: usize) -> Arc<SourceHandle> {
    let item = Entry {
        token: p.play.token,
        group: p.play.tts_request_id.clone(),
        signature: "same".into(),
    };
    assert!(voice.admit(&p.session, vec![item]).unwrap().accepted);
    let reader = source(count);
    let (r, changed) = voice
        .prepare(p.clone(), Some(count), || reader.clone())
        .unwrap();
    assert!(changed && r.frames == 0 && r.terminal.is_none());
    assert_eq!(&r.playback, p);
    reader
}

fn repeat_prepare(voice: &mut VoiceSession, p: &Playback, count: usize) {
    let before = voice.receipt(p).unwrap().clone();
    let (receipt, changed) = voice
        .prepare(p.clone(), Some(count), || panic!("reabriu a fonte"))
        .unwrap();
    assert!(!changed);
    assert_eq!(receipt, before);
}

fn frame(voice: &mut VoiceSession, p: &Playback, index: usize) {
    assert!(voice.wait_ready(p, LIMIT).unwrap());
    let mut bytes = 0;
    let event = voice
        .consume(p, |pcm| {
            assert!(pcm == &sample(index), "quadro divergente em {index}");
            bytes += pcm.len();
        })
        .unwrap();
    assert_eq!(event, PcmEvent::Frame(index));
    assert_eq!(bytes, PCM_FRAME_BYTES);
    let receipt = voice.receipt(p).unwrap();
    assert_eq!(receipt.frames, index + 1);
    assert_eq!(receipt.terminal, None);
}

fn end(voice: &mut VoiceSession, p: &Playback, terminal: Terminal, frames: usize) {
    assert!(voice.wait_ready(p, LIMIT).unwrap());
    let event = voice
        .consume(p, |_| panic!("saída após corte ou EOF"))
        .unwrap();
    assert_eq!(event, PcmEvent::Ended(terminal));
    let receipt = voice.receipt(p).unwrap();
    assert_eq!(receipt.terminal, Some(terminal));
    assert_eq!(receipt.frames, frames);
}

#[test]
fn lost_confirmation_at_thirty_seconds_cannot_replay_audio_or_cut_the_next_speech() {
    let (mut voice, a) = open();
    let reader = prepare(&mut voice, &a, 1800);
    repeat_prepare(&mut voice, &a, 1800);
    for i in 0..1500 {
        frame(&mut voice, &a, i);
    }
    assert!(voice.wait_ready(&a, LIMIT).unwrap());
    assert_eq!(reader.snapshot().frames, 1501);
    repeat_prepare(&mut voice, &a, 1800);
    let (cut, changed) = voice.clear(&a.session, "stop-a").unwrap();
    assert!(changed && !cut.confirmed);
    assert_eq!(cut.target.as_ref(), Some(&a));
    assert_eq!(voice.clear(&a.session, "stop-a").unwrap(), (cut, false));
    let (ack, changed) = voice.ack_cancel("stop-a", &a).unwrap();
    assert!(changed && ack.acknowledged && !ack.confirmed);
    assert!(voice.confirm_cancel("stop-a", &a).is_err());
    end(&mut voice, &a, Terminal::Cancelled, 1500);
    assert!(reader.snapshot().reaped);
    drop(voice.confirm_cancel("stop-a", &a).unwrap());
    assert_eq!(Arc::strong_count(&reader), 1);
    let saved = voice.cancellation(&a.session, "stop-a").unwrap().clone();
    assert!(saved.confirmed && saved.outcome == Some(Terminal::Cancelled));
    assert_eq!(
        voice.confirm_cancel("stop-a", &a).unwrap(),
        (saved.clone(), false)
    );
    repeat_prepare(&mut voice, &a, 1800);
    assert_eq!(reader.snapshot().frames, 1501);

    let b = playback(a.guild_id, 2);
    prepare(&mut voice, &b, 2);
    frame(&mut voice, &b, 0);
    assert_eq!(
        voice.clear(&a.session, "stop-a").unwrap(),
        (saved.clone(), false)
    );
    assert_eq!(voice.confirm_cancel("stop-a", &a).unwrap(), (saved, false));
    assert_eq!(voice.queue().unwrap().current(), Some(2));
    frame(&mut voice, &b, 1);
    end(&mut voice, &b, Terminal::Completed, 2);
    repeat_prepare(&mut voice, &b, 2);
}

#[test]
fn clear_after_prefetch_before_first_frame_has_no_playback_to_confirm() {
    let (mut voice, a) = open();
    let reader = prepare(&mut voice, &a, 2);
    assert!(voice.wait_ready(&a, LIMIT).unwrap());
    assert_eq!(reader.snapshot().frames, 1);
    assert_eq!(voice.queue().unwrap().current(), None);
    let (cut, changed) = voice.clear(&a.session, "before").unwrap();
    assert!(changed && cut.confirmed && cut.target.is_none());
    assert_eq!(cut.discarded, [1]);
    end(&mut voice, &a, Terminal::Cancelled, 0);
    assert!(reader.snapshot().reaped);
    assert!(voice.confirm_cancel("before", &a).is_err());
    repeat_prepare(&mut voice, &a, 2);
    let b = playback(a.guild_id, 2);
    prepare(&mut voice, &b, 1);
    assert_eq!(voice.clear(&a.session, "before").unwrap(), (cut, false));
    frame(&mut voice, &b, 0);
    end(&mut voice, &b, Terminal::Completed, 1);
}

#[test]
fn a_receipt_survives_rebinding_but_cannot_confirm_the_next_generation() {
    let (mut voice, a) = open();
    let replacement = Session {
        generation: a.session.generation + 1,
        ..a.session.clone()
    };
    prepare(&mut voice, &a, 2);
    assert!(voice.rebind(replacement.clone()).is_err());
    frame(&mut voice, &a, 0);
    assert!(voice.rebind(replacement.clone()).is_err());
    voice.clear(&a.session, "old").unwrap();
    end(&mut voice, &a, Terminal::Cancelled, 1);
    assert!(voice.rebind(replacement.clone()).is_err());
    let (old, changed) = voice.confirm_cancel("old", &a).unwrap();
    assert!(changed && old.confirmed);
    let old_speech = voice.receipt(&a).unwrap().clone();
    assert!(voice
        .rebind(Session {
            worker_id: "w2".into(),
            ..a.session.clone()
        })
        .is_err());
    assert!(voice
        .rebind(Session {
            bot_id: 11,
            ..replacement.clone()
        })
        .is_err());
    voice.rebind(replacement.clone()).unwrap();
    assert!(voice.rebind(a.session.clone()).is_err());
    assert!(voice
        .prepare(a.clone(), Some(2), || panic!("reabriu a sessão anterior"))
        .is_err());
    assert_eq!(voice.receipt(&a), Some(&old_speech));
    assert_eq!(voice.cancellation(&a.session, "old"), Some(&old));
    assert!(voice.cancellation(&replacement, "old").is_none());

    let mut b = playback(a.guild_id, 2);
    let stale = b.clone();
    b.session = replacement;
    prepare(&mut voice, &b, 2);
    assert!(voice.wait_ready(&b, LIMIT).unwrap());
    assert!(voice
        .consume(&stale, |_| panic!("geração antiga recebeu PCM"))
        .is_err());
    assert_eq!(voice.receipt(&b).unwrap().frames, 0);
    frame(&mut voice, &b, 0);
    assert!(voice.receipt(&stale).is_none());
    assert!(voice.clear(&a.session, "new").is_err());
    let (cut, changed) = voice.clear(&b.session, "new").unwrap();
    assert!(changed && !cut.confirmed);
    assert_eq!(cut.target.as_ref(), Some(&b));
    assert!(voice.ack_cancel("new", &stale).is_err());
    end(&mut voice, &b, Terminal::Cancelled, 1);
    assert_eq!(voice.confirm_cancel("old", &a).unwrap(), (old, false));
    for wrong in [&a, &stale] {
        assert!(voice.confirm_cancel("new", wrong).is_err());
    }
    assert_eq!(voice.queue().unwrap().current(), Some(2));
    assert_eq!(voice.cancellation(&b.session, "new"), Some(&cut));
    let (done, changed) = voice.confirm_cancel("new", &b).unwrap();
    assert!(changed && done.confirmed);
    assert_eq!(done.target, Some(b));
}
