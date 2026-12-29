//! #49. Contar só os bytes entregues à saída, não os lidos no pipe.
use crate::native::{buffer, sample, source, spawn};
use crate::source::PCM_FRAME_BYTES;
use crate::{consume_frames, ended, playback, reserve, setup, FULL};
use osaka_voice::Terminal;
use std::sync::Arc;
use tts_policy::pending::Entry;

fn cancel_after(count: usize, lose_reply: bool) {
    let (mut voice, id) = setup();
    let origin = playback(id, 1);
    let input = source(FULL);
    let a = reserve(&mut voice, id, 1);
    let mut playing = voice
        .prepare_pcm(a, origin.clone(), input.clone(), Some(FULL))
        .unwrap();
    consume_frames(&mut playing, &mut voice, count);
    let b = reserve(&mut voice, id, 2);
    let waiting = source(1);
    let mut next = voice
        .prepare_pcm(b, playback(id, 2), waiting.clone(), Some(1))
        .unwrap();
    let c = Entry {
        token: 3,
        group: "3".into(),
        signature: "3".into(),
    };
    assert!(voice.admit(id, vec![c]).unwrap().accepted);

    // A e B já leram um quadro cada. Nenhum dos dois pode ser emitido.
    next.read();
    playing.read();
    playing.read();
    assert_eq!(waiting.snapshot().frames, 1);
    assert_eq!(input.snapshot().frames, count as u64 + 1);
    let (cut, changed) = voice.clear(id, "c2").unwrap();
    assert!(changed && !cut.confirmed && !cut.acknowledged);
    assert_eq!(cut.generation, 1);
    assert_eq!(cut.discarded, [2, 3]);
    assert_eq!(cut.target.as_ref(), Some(&origin));
    assert_eq!(voice.clear(id, "c2"), Ok((cut, false)));
    ended(&mut next, &mut voice, Terminal::Cancelled);
    assert_eq!(next.frames(), 0);
    assert!(waiting.snapshot().reaped);
    assert!(next.confirm(&mut voice, "c2").is_err());

    let mut other = origin.clone();
    other.session.worker_id = "w2".into();
    assert!(voice.ack_cancel(id, "c2", &other).is_err());
    let (ack, changed) = voice.ack_cancel(id, "c2", &origin).unwrap();
    assert!(changed && ack.acknowledged && !ack.confirmed);
    assert!(!voice.finish(playing.reservation()));
    assert!(playing.confirm(&mut voice, "c2").is_err());
    for forged in [Terminal::Cancelled, Terminal::Partial, Terminal::Completed] {
        assert!(voice.confirm_cancel(id, "c2", &origin, forged).is_err());
    }
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    assert!(voice.queue(id).unwrap().suspended());

    ended(&mut playing, &mut voice, Terminal::Cancelled);
    let snapshot = input.snapshot();
    assert!(snapshot.cancelled && snapshot.reaped);
    assert_eq!(snapshot.frames, count as u64 + 1);
    assert_eq!(playing.frames(), count);
    assert!(voice
        .confirm_cancel(id, "c2", &other, Terminal::Cancelled)
        .is_err());
    assert!(voice
        .confirm_cancel(id, "c2", &origin, Terminal::Completed)
        .is_err());
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    if lose_reply {
        // O efeito ocorreu. Quem aguarda a confirmação perdeu a resposta.
        drop(playing.confirm(&mut voice, "c2").unwrap());
        assert_eq!(voice.queue(id).unwrap().current(), None);
    }
    let (done, changed) = playing.confirm(&mut voice, "c2").unwrap();
    assert_eq!(changed, !lose_reply);
    assert!(done.confirmed && done.acknowledged);
    assert_eq!(done.outcome, Some(Terminal::Cancelled));
    assert_eq!(done.discarded, [2, 3]);
    assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);

    // A outra sessão começa uma fala nova. A confirmação antiga não a encerra.
    let d = reserve(&mut voice, id, 4);
    let mut fresh = playback(id, 4);
    fresh.session.worker_id = "w2".into();
    fresh.session.generation += 1;
    let output = source(2);
    let mut resumed = voice
        .prepare_pcm(d, fresh, output.clone(), Some(2))
        .unwrap();
    consume_frames(&mut resumed, &mut voice, 1);
    assert_eq!(voice.clear(id, "c2"), Ok((done.clone(), false)));
    assert_eq!(playing.confirm(&mut voice, "c2"), Ok((done, false)));
    ended(&mut playing, &mut voice, Terminal::Cancelled);
    assert_eq!(voice.queue(id).unwrap().generation(), 1);
    assert_eq!(voice.queue(id).unwrap().current(), Some(4));
    consume_frames(&mut resumed, &mut voice, 1);
    resumed.read();
    ended(&mut resumed, &mut voice, Terminal::Completed);
    assert!(output.snapshot().reaped);
    assert!(voice.release_idle(id));
    drop((playing, next, resumed));
    for reader in [input, waiting, output] {
        assert_eq!(Arc::strong_count(&reader), 1);
    }
}

#[test]
fn clear_at_12_seconds_stops_before_frame_600() {
    cancel_after(600, false);
}

#[test]
fn clear_at_34_seconds_stops_before_frame_1700() {
    cancel_after(1700, false);
}

#[test]
fn a_lost_terminal_reply_at_30_seconds_does_not_repeat_the_effect() {
    cancel_after(1500, true);
}

#[test]
fn a_previous_reader_cannot_confirm_a_new_cut_on_the_same_token() {
    let (mut voice, id) = setup();
    let original = reserve(&mut voice, id, 1);
    let mut old = voice
        .prepare_pcm(original, playback(id, 1), source(2), Some(2))
        .unwrap();
    consume_frames(&mut old, &mut voice, 1);
    voice.clear(id, "c2").unwrap();
    ended(&mut old, &mut voice, Terminal::Cancelled);
    let (done, changed) = old.confirm(&mut voice, "c2").unwrap();
    assert!(changed && voice.release_idle(id));

    // A nova fila reutiliza o token e a geração, mas a sessão é outra.
    let new = reserve(&mut voice, id, 1);
    let mut target = playback(id, 3);
    target.play.token = 1;
    target.session.generation += 1;
    let mut current = voice
        .prepare_pcm(new, target.clone(), source(2), Some(2))
        .unwrap();
    consume_frames(&mut current, &mut voice, 1);
    let (cut, _) = voice.clear(id, "c4").unwrap();
    assert_eq!(cut.generation, done.generation);
    assert_eq!(cut.target, Some(target));
    assert_eq!(old.confirm(&mut voice, "c2"), Ok((done, false)));
    assert!(old.confirm(&mut voice, "c4").is_err());
    ended(&mut current, &mut voice, Terminal::Cancelled);
    assert!(old.confirm(&mut voice, "c4").is_err());
    assert_eq!(voice.queue(id).unwrap().current(), Some(1));
    let (receipt, changed) = current.confirm(&mut voice, "c4").unwrap();
    assert!(changed && receipt.confirmed && voice.release_idle(id));
}

#[test]
fn receiving_the_expected_byte_count_cannot_hide_a_producer_failure() {
    let (mut voice, id) = setup();
    let replay = buffer();
    replay.append(&sample(0)).unwrap();
    replay.finish(Some("falha após a última amostra".into()));
    let input = spawn(replay);
    let a = reserve(&mut voice, id, 1);
    let mut playing = voice
        .prepare_pcm(a, playback(id, 1), input.clone(), Some(1))
        .unwrap();
    consume_frames(&mut playing, &mut voice, 1);
    playing.read();
    ended(&mut playing, &mut voice, Terminal::Partial);
    let snapshot = input.snapshot();
    assert!(snapshot.reaped && snapshot.error.is_some());
    assert_eq!(snapshot.frames, 1);
    assert_eq!(snapshot.input_bytes, PCM_FRAME_BYTES as u64);
    assert_eq!(voice.queue(id).unwrap().current(), None);
    assert!(voice.release_idle(id));
}
