//! Descartar a resposta depois do efeito é diferente de perder o pedido.
//! O enlace pode cair. A autorização e o cursor ficam no mesmo worker.
use crate::{
    control::{accept_cancel, authorization, prove_cancel, ControlError, VoiceControl},
    native, playback,
    session::{session, stage},
    support::{command, overlay, FRAMES, ON, RESERVATION},
};
use osaka_music::{
    mixer::{Mixer, FRAME_MS},
    protocol::{Action, Command, Outcome},
    worker::{control::Error, Worker},
    worker_mixer::Audio,
};
use osaka_voice::{pcm::PcmEvent, session::VoiceSession, Playback, Terminal};
use std::{sync::Arc, time::Duration};

const WAIT: Duration = Duration::from_secs(10);

fn no_send(_: &[u8]) -> Result<Vec<u8>, Error> {
    panic!("o núcleo reenviou uma operação já registrada")
}

// Mesmo que o núcleo perca o histórico e o worker continue vivo, a carga
// recusada nunca pode herdar o resultado de outro texto com os mesmos IDs.
fn conflict_after_restart(w: &mut Worker, p: &Playback, conflict: &Command, now: u64) {
    let mut fresh = VoiceControl::new(conflict.scope, conflict.origin.clone());
    let refused = fresh.intent(p, conflict, now, &mut |b: &[u8]| w.serve(b, now));
    assert_eq!(refused, Err(ControlError::Refused("conflict".into())));
    let result = fresh.query(p, "q", conflict.deadline_ms, now + 1, &mut |b: &[u8]| {
        w.serve(b, now + 1)
    });
    assert_eq!(result, Err(ControlError::Stale));
    assert!(!fresh.blocked() && fresh.state(p).is_none());
}

fn render_until(
    voice: &mut VoiceSession,
    w: &mut Worker,
    p: &Playback,
    c: &Command,
    stop: u64,
) -> Arc<native::SourceHandle> {
    let reader = native::source(FRAMES as usize);
    let count = Some(FRAMES as usize);
    stage(voice, p, reader.clone(), count);
    let (admission, panel) = authorization(voice, p, c).unwrap();
    assert!(w.prepare(c, admission, panel, "test", 0).unwrap());
    for i in 0..stop {
        assert!(voice.wait_ready(p, WAIT).unwrap());
        let event = voice
            .consume(p, |pcm| {
                let frame = w
                    .render(None, Some(overlay(c, ON, i, pcm)), i * FRAME_MS)
                    .unwrap();
                assert_eq!(frame.speech, Ok(true));
                assert!(
                    frame.audio == Audio::Pcm(&native::sample(i as usize)),
                    "quadro {i}"
                );
            })
            .unwrap();
        assert_eq!(event, PcmEvent::Frame(i as usize));
    }
    // O próximo quadro (ou EOF) já foi lido, ainda sem consumo.
    assert!(voice.wait_ready(p, WAIT).unwrap());
    reader
}

fn stop_once(
    core: &mut VoiceControl,
    voice: &mut VoiceSession,
    w: &mut Worker,
    p: &Playback,
    c: &Command,
    stop: u64,
) {
    let deadline = c.deadline_ms;
    let now = stop * FRAME_MS;
    let cut = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..c.clone()
    };
    let ack = core.cancel(p, "cut", deadline, now + 2, &mut |b: &[u8]| {
        let reply = w.serve(b, now + 2)?;
        if stop == 1500 {
            Err(Error::LostReply)
        } else {
            Ok(reply)
        }
    });
    if stop == 1500 {
        assert_eq!(ack, Err(ControlError::Transport(Error::LostReply)));
    } else {
        assert!(ack.unwrap().cancel_acknowledged);
    }
    let repeat = core
        .cancel(p, "cut", deadline, now + 3, &mut no_send)
        .unwrap();
    assert!(core.blocked() && !repeat.is_terminal());
    assert_eq!(repeat.cancel_acknowledged, stop != 1500);
    let barrier = accept_cancel(voice, p, "cut").unwrap();
    assert!(barrier.acknowledged && !barrier.confirmed);
    assert_eq!(barrier.generation, 1);
    w.acknowledge_cancel(&cut).unwrap();
    if stop != 0 {
        assert!(prove_cancel(voice, p, "cut").is_err());
    }
    assert_eq!(
        voice.consume(p, |_| panic!("PCM após corte")).unwrap(),
        PcmEvent::Ended(Terminal::Cancelled)
    );
    let proof = prove_cancel(voice, p, "cut").unwrap();
    assert!(proof.confirmed);
    assert_eq!(prove_cancel(voice, p, "cut").unwrap(), proof);
    assert_eq!(voice.queue().unwrap().generation(), 1);
    w.confirm_cancel(&cut).unwrap();
}

fn next_generation(
    core: &mut VoiceControl,
    voice: &mut VoiceSession,
    new: Command,
    delayed: &[u8],
    now: u64,
) {
    let deadline = new.deadline_ms;
    let mut worker = Worker::open(new.scope, new.origin.clone(), Mixer::new(1.0, 1.0), 4).unwrap();
    let target = playback(&new, RESERVATION + 1);
    voice.rebind(target.session.clone()).unwrap();
    core.intent(&target, &new, now, &mut |b: &[u8]| worker.serve(b, now))
        .unwrap();
    let late = core.query(
        &target,
        "q",
        deadline + 2_000,
        deadline,
        &mut |_: &[u8]| Ok(delayed.to_vec()),
    );
    assert_eq!(late, Err(ControlError::Transport(Error::Uncorrelated)));
    assert!(core.blocked());
    let expired = core
        .query(
            &target,
            "q",
            deadline + 2_000,
            deadline + 1,
            &mut |b: &[u8]| worker.serve(b, deadline + 1),
        )
        .unwrap();
    assert_eq!(
        (expired.frames, expired.outcome),
        (0, Some(Outcome::FailedBeforeStart))
    );
    assert!(!core.blocked());
}

fn disconnect(stop: u64) {
    let c = command();
    let p = playback(&c, RESERVATION);
    let deadline = c.deadline_ms;
    let mut core = VoiceControl::new(c.scope, c.origin.clone());
    let mut w = Worker::open(c.scope, c.origin.clone(), Mixer::new(1.0, 1.0), 4).unwrap();
    let mut voice = session(&p);
    let intent = core.intent(&p, &c, 0, &mut |bytes: &[u8]| {
        let reply = w.serve(bytes, 0)?;
        if stop == 0 {
            Err(Error::LostReply)
        } else {
            Ok(reply)
        }
    });
    if stop == 0 {
        assert_eq!(intent, Err(ControlError::Transport(Error::LostReply)));
        assert!(core.blocked());
        let repeat = core.intent(&p, &c, 0, &mut no_send).unwrap();
        assert_eq!(repeat.outcome, Some(Outcome::Unknown));
    } else {
        assert!(!intent.unwrap().is_terminal());
    }
    let reader = render_until(&mut voice, &mut w, &p, &c, stop);
    let now = stop * FRAME_MS;
    w.lose_response(&c).unwrap();
    w.set_available(false);
    assert_eq!(
        core.query(&p, "q", deadline, now, &mut |b: &[u8]| w.serve(b, now)),
        Err(ControlError::Transport(Error::Offline))
    );
    assert!(core.blocked());
    w.set_available(true);
    voice.rebind(p.session.clone()).unwrap();
    assert!(
        !voice
            .prepare(p.clone(), Some(FRAMES as usize), || panic!(
                "segundo leitor"
            ))
            .unwrap()
            .1
    );
    let unknown = core
        .query(&p, "q", deadline, now + 1, &mut |b: &[u8]| {
            w.serve(b, now + 1)
        })
        .unwrap();
    assert_eq!(
        (unknown.frames, unknown.outcome),
        (stop, Some(Outcome::Unknown))
    );
    assert!(core.blocked() && !unknown.is_terminal());

    let outcome = if stop == FRAMES {
        assert_eq!(
            voice.consume(&p, |_| panic!("PCM após EOF")).unwrap(),
            PcmEvent::Ended(Terminal::Completed)
        );
        let eof = w
            .render(None, Some(overlay(&c, ON, stop, &[])), now + 2)
            .unwrap();
        assert_eq!((eof.speech, eof.audio), (Ok(false), Audio::Idle));
        Outcome::Completed
    } else {
        stop_once(&mut core, &mut voice, &mut w, &p, &c, stop);
        Outcome::Cancelled
    };
    assert!(reader.snapshot().reaped);
    assert_eq!(voice.receipt(&p).unwrap().frames as u64, stop);
    assert_eq!(w.playback().starts(&c), u32::from(stop > 0));

    // A prova é autêntica, mas responde à consulta anterior. Mesmo ID,
    // mesmo alvo e mesmo prazo, com hash diferente pelo instante de envio.
    let mut delayed = Vec::new();
    let lost = core.query(&p, "q", deadline, now + 4, &mut |b: &[u8]| {
        delayed = w.serve(b, now + 4)?;
        Err(Error::LostReply)
    });
    assert_eq!(lost, Err(ControlError::Transport(Error::LostReply)));
    assert!(!delayed.is_empty());
    let stale = core.query(&p, "q", deadline, now + 5, &mut |_: &[u8]| {
        Ok(delayed.clone())
    });
    assert_eq!(stale, Err(ControlError::Transport(Error::Uncorrelated)));
    assert_eq!(
        core.query(&p, "q", deadline, now + 4, &mut no_send),
        Err(ControlError::Stale)
    );
    let mut next = c.origin.clone();
    next.generation += 1;
    let mut conflict = c.clone();
    if let Action::Play { text, .. } = &mut conflict.action {
        text.push('!');
    }
    assert_eq!(
        core.intent(&p, &conflict, now + 5, &mut no_send),
        Err(ControlError::Conflict)
    );
    let later = Command {
        command_id: "later".into(),
        tts_request_id: "later-request".into(),
        ..c.clone()
    };
    let queued = playback(&later, RESERVATION + 1);
    assert_eq!(
        core.intent(&queued, &later, now + 5, &mut no_send),
        Err(ControlError::Busy)
    );
    assert_eq!(core.rebind(next.clone()), Err(ControlError::Busy));
    let replay = core.intent(&p, &c, now + 5, &mut no_send).unwrap();
    assert_eq!(
        (replay.frames, replay.outcome),
        (stop, Some(Outcome::Unknown))
    );
    assert!(core.blocked());

    let proof = core
        .query(&p, "q", deadline, now + 6, &mut |b: &[u8]| {
            w.serve(b, now + 6)
        })
        .unwrap();
    assert_eq!(proof.playback, p);
    assert_eq!((proof.frames, proof.outcome), (stop, Some(outcome)));
    assert!(proof.is_terminal() && !core.blocked());
    if stop < FRAMES {
        let repeat = core
            .cancel(&p, "cut", deadline, now + 7, &mut no_send)
            .unwrap();
        assert_eq!(repeat.outcome, Some(Outcome::Cancelled));
    } else {
        conflict_after_restart(&mut w, &p, &conflict, now + 7);
    }
    core.rebind(next.clone()).unwrap();
    assert!(core.intent(&p, &c, now + 8, &mut no_send).is_err());
    // O próximo executor pode aceitar uma intenção nova. Reapresentar o
    // terminal anterior não resolve a nova tentativa, nem após o prazo dela.
    drop(w);
    let successor = Command {
        origin: next,
        ..later
    };
    next_generation(&mut core, &mut voice, successor, &delayed, now + 9);
    assert_eq!(core.state(&p), Some(&proof));
}

#[test]
fn lost_intent_before_the_first_frame() {
    disconnect(0);
}

#[test]
fn disconnected_after_twelve_seconds() {
    disconnect(600);
}

#[test]
fn lost_cancel_after_thirty_seconds() {
    disconnect(1500);
}

#[test]
fn disconnected_at_eof() {
    disconnect(FRAMES);
}
