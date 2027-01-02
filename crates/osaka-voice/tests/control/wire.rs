//! #57 × #58. A primeira troca é a de #57, comentário 8291454019.
//! As linhas seguintes fixam a consulta, o cancelamento e as duas provas
//! do mesmo worker. O LF pertence ao pipe, nunca ao JSON de Worker::serve.
use crate::{
    control::{ControlError, Pipe, VoiceControl},
    playback,
    support::{command, RESERVATION},
};
use osaka_music::{
    mixer::Mixer,
    protocol::{Action, Command, Outcome},
    worker::{
        control::{Error, Operation, Request, Transport, MAX_CONTROL_BYTES},
        Worker,
    },
};
use serde_json::Value;
use std::io::{self, BufRead, BufReader, Write};

const REQUESTS: &[u8] = include_bytes!("fixtures/requests.jsonl");
const REPLIES: &[u8] = include_bytes!("fixtures/replies.jsonl");

fn worker(play: &Command) -> Worker {
    Worker::open(play.scope, play.origin.clone(), Mixer::new(1.0, 1.0), 4).unwrap()
}

fn request(play: &Command) -> Request {
    Request {
        scope: play.scope,
        origin: play.origin.clone(),
        command_id: play.command_id.clone(),
        deadline_ms: play.deadline_ms,
        action: Operation::Tts(play.clone()),
    }
}

fn exchange_five(pipe: &mut impl Transport) {
    let play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let pending = core.intent(&p, &play, 0, pipe).unwrap();
    // A resposta traz o cursor musical 0. A reserva de fala permanece 2.
    assert_eq!(pending.playback, p);
    assert_eq!(pending.frames, 0);
    assert!(!pending.is_terminal());
    let deadline = play.deadline_ms;
    let observed = core.query(&p, "query", deadline, 20, pipe).unwrap();
    assert_eq!(observed.playback, p);
    assert!(!observed.is_terminal());
    let ack = core.cancel(&p, "cut", deadline, 40, pipe).unwrap();
    assert!(ack.cancel_acknowledged && !ack.is_terminal());
    let unknown = core.query(&p, "query", deadline, 60, pipe).unwrap();
    assert_eq!(unknown.outcome, Some(Outcome::Unknown));
    assert!(!unknown.is_terminal());
    let done = core.query(&p, "query", deadline, 80, pipe).unwrap();
    assert_eq!(done.playback, p);
    assert_eq!(done.frames, 0);
    assert_eq!(done.outcome, Some(Outcome::Cancelled));
    assert!(done.is_terminal());
}

#[test]
fn wire_worker_serves_the_five_published_pairs_byte_for_byte() {
    use std::process::{Command, Stdio};
    let peer = std::env::current_exe()
        .unwrap()
        .with_file_name("voice-control-peer");
    let mut child = Command::new(peer)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let input = BufReader::with_capacity(3, child.stdout.take().unwrap());
    let output = child.stdin.take().unwrap();
    let check = std::panic::catch_unwind(move || {
        let mut pipe = Pipe::new(input, output);
        exchange_five(&mut pipe);
        let (mut input, output) = pipe.into_inner();
        drop(output);
        assert!(input.fill_buf().unwrap().is_empty());
    });
    let status = child.wait().unwrap();
    if let Err(panic) = check {
        std::panic::resume_unwind(panic);
    }
    assert!(status.success());
}

// Força escritas curtas. Uma leitura só pode começar depois do flush da linha.
#[derive(Default)]
struct ShortWriter {
    bytes: Vec<u8>,
    flushed: Vec<usize>,
}

impl Write for ShortWriter {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        let n = bytes.len().min(3);
        self.bytes.extend_from_slice(&bytes[..n]);
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.flushed.push(self.bytes.len());
        Ok(())
    }
}

#[test]
fn wire_core_recovers_the_original_playback_through_fragmented_io() {
    let mut pipe = Pipe::new(BufReader::with_capacity(7, REPLIES), ShortWriter::default());
    exchange_five(&mut pipe);
    let (mut reader, writer) = pipe.into_inner();
    assert!(reader.fill_buf().unwrap().is_empty());
    assert_eq!(writer.bytes, REQUESTS);
    assert_eq!(writer.flushed, [383, 709, 1009, 1335, 1661]);
}

#[test]
fn wire_maximum_is_measured_in_utf8_bytes_without_the_lf() {
    fn text(play: &mut Command) -> &mut String {
        let Action::Play { text, .. } = &mut play.action else {
            unreachable!()
        };
        text
    }

    assert_eq!(MAX_CONTROL_BYTES, 65_536);
    let mut play = command();
    *text(&mut play) = "Voz 🗣\r\nlinha \"2\"".into();
    let room = MAX_CONTROL_BYTES - request(&play).encode_at(0).unwrap().len();
    text(&mut play).push_str(&"á".repeat(room / 2));
    if room % 2 == 1 {
        text(&mut play).push('x');
    }
    let packet = request(&play).encode_at(0).unwrap();
    assert_eq!(packet.len(), MAX_CONTROL_BYTES);
    assert!(!packet.contains(&b'\n'));
    let mut reply = worker(&play).serve(&packet, 0).unwrap();
    reply.resize(MAX_CONTROL_BYTES, b' '); // Espaço permitido após o objeto.
    reply.push(b'\n');
    let mut pipe = Pipe::new(BufReader::with_capacity(17, reply.as_slice()), Vec::new());
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let got = core.intent(&p, &play, 0, &mut pipe).unwrap();
    assert_eq!(got.playback, p);
    let (_, sent) = pipe.into_inner();
    assert_eq!(sent.len(), MAX_CONTROL_BYTES + 1);
    assert!(sent.strip_suffix(b"\n") == Some(packet.as_slice()));

    // Um único byte excedente já impede o envio.
    text(&mut play).push('x');
    assert_eq!(request(&play).encode_at(0), Err(Error::TooLarge));
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let mut pipe = Pipe::new(REPLIES, Vec::new());
    assert!(core.intent(&p, &play, 0, &mut pipe).is_err());
    assert!(pipe.into_inner().1.is_empty());
}

#[test]
fn wire_broken_or_oversized_line_invalidates_the_link_before_another_write() {
    let packet = request(&command()).encode_at(0).unwrap();
    let mut too_large = REPLIES[..474].to_vec();
    too_large.resize(MAX_CONTROL_BYTES + 1, b' ');
    too_large.push(b'\n');
    too_large.extend_from_slice(REPLIES);
    for (bytes, error) in [
        (&[][..], Error::LostReply),
        (&b"\n"[..], Error::Invalid),
        (&REPLIES[..73], Error::LostReply),
        (&REPLIES[..474], Error::LostReply), // JSON completo sem LF
        (&too_large[..], Error::TooLarge),
    ] {
        let mut pipe = Pipe::new(BufReader::with_capacity(13, bytes), Vec::new());
        assert_eq!(pipe.exchange(&packet), Err(error));
        assert_eq!(pipe.exchange(&packet), Err(Error::Offline));
        assert_eq!(pipe.into_inner().1, REQUESTS[..383]);
    }
}

#[test]
fn wire_rejects_extra_lines_and_never_resends_a_partial_write() {
    let packet = request(&command()).encode_at(0).unwrap();
    let mut pipe = Pipe::new(REPLIES, Vec::new());
    assert_eq!(pipe.exchange(b""), Err(Error::Invalid));
    assert_eq!(pipe.exchange(b"{}\n{}"), Err(Error::Invalid));
    assert_eq!(
        pipe.exchange(&vec![b'x'; MAX_CONTROL_BYTES + 1]),
        Err(Error::TooLarge)
    );
    assert!(pipe.into_inner().1.is_empty());

    for limit in [0, 1, packet.len()] {
        let mut sink = vec![0; limit];
        let mut pipe = Pipe::new(REPLIES, sink.as_mut_slice());
        assert_eq!(pipe.exchange(&packet), Err(Error::LostReply));
        assert_eq!(pipe.exchange(&packet), Err(Error::Offline));
        assert_eq!(sink, REQUESTS[..limit]);
    }
}

#[test]
fn wire_compact_ids_and_absolute_deadline_reach_the_real_worker() {
    let mut play = command();
    play.command_id = "ç".repeat(96);
    play.tts_request_id = "語".repeat(80);
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let now = play.deadline_ms - 1_000;
    let mut w = worker(&play);
    let expected = request(&play).encode_at(now).unwrap();
    let mut calls = 0;
    let observed = core
        .intent(&p, &play, now, &mut |bytes: &[u8]| {
            calls += 1;
            assert_eq!(bytes, expected);
            let packet: Value = serde_json::from_slice(bytes).unwrap();
            assert_eq!(packet["local_command_id"], play.command_id);
            assert_eq!(packet["local_tts_request_id"], play.tts_request_id);
            assert!(packet["command_id"].as_str().unwrap().starts_with("c1-"));
            assert!(packet["tts_request_id"]
                .as_str()
                .unwrap()
                .starts_with("r1-"));
            assert_eq!(packet["timeout_seconds"], 1.0);
            w.serve(bytes, now)
        })
        .unwrap();
    assert_eq!(calls, 1);
    assert_eq!(observed.playback, p);
    assert_eq!(w.serve(&expected, now + 1), Err(Error::Expired));
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    assert!(core
        .intent(&p, &play, now + 1, &mut |_: &[u8]| {
            panic!("o envio renovou o prazo insuficiente")
        })
        .is_err());
}

fn no_send(_: &[u8]) -> Result<Vec<u8>, Error> {
    panic!("divergência local chegou ao transporte")
}

#[test]
fn wire_rejects_identity_changes_before_sending_or_reusing_a_command() {
    let play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let mut other = vec![p.clone(); 7];
    other[0].session.bot_id += 1;
    other[1].guild_id = "43".parse().unwrap();
    other[2].session.worker_id.push('x');
    other[3].session.generation += 1;
    other[4].play.token = 0;
    other[5].play.command_id.push('x');
    other[6].play.tts_request_id.push('x');
    for bad in &other {
        assert_eq!(
            core.intent(bad, &play, 0, &mut no_send),
            Err(ControlError::Conflict)
        );
        assert!(!core.blocked());
    }
    let mut w = worker(&play);
    let pending = core
        .intent(&p, &play, 0, &mut |b: &[u8]| w.serve(b, 0))
        .unwrap();
    // Um token não nulo também não pode substituir o vínculo anterior.
    other[4].play.token = RESERVATION + 1;
    for bad in &other {
        assert_eq!(
            core.intent(bad, &play, 1, &mut no_send),
            Err(ControlError::Conflict)
        );
        assert!(core
            .query(bad, "q", play.deadline_ms, 2, &mut no_send)
            .is_err());
        assert!(core
            .cancel(bad, "cut", play.deadline_ms, 3, &mut no_send)
            .is_err());
        assert_eq!(core.state(&p), Some(&pending));
    }
}

#[test]
fn wire_local_rejections_preserve_the_last_observation() {
    let play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let mut w = worker(&play);
    let observed = core
        .intent(&p, &play, 0, &mut |b: &[u8]| w.serve(b, 0))
        .unwrap();
    for (id, deadline, why) in [
        ("bad id", play.deadline_ms, Error::Invalid),
        ("short", 1_019, Error::Expired),
    ] {
        let failure = Err(ControlError::Transport(why));
        assert_eq!(core.cancel(&p, id, deadline, 20, &mut no_send), failure);
        assert_eq!(core.query(&p, id, deadline, 20, &mut no_send), failure);
        assert_eq!(core.state(&p), Some(&observed));
    }
    let ack = core
        .cancel(&p, "cut", play.deadline_ms, 21, &mut |b: &[u8]| {
            w.serve(b, 21)
        })
        .unwrap();
    assert!(ack.cancel_acknowledged && !ack.is_terminal());
}

#[test]
fn wire_status_or_inconsistent_proof_cannot_resolve_a_lost_reply() {
    use osaka_music::worker::control::serve;
    use serde_json::json;

    let play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let mut w = worker(&play);
    let deadline = play.deadline_ms;
    core.intent(&p, &play, 0, &mut |b: &[u8]| w.serve(b, 0))
        .unwrap();
    let live = core
        .query(&p, "q", deadline, 1, &mut |b: &[u8]| {
            serve(
                b,
                1,
                |_| json!({"ok":true,"fresh":false,"status":"playing","frames":12}),
            )
        })
        .unwrap();
    assert_eq!(live.frames, 12);
    let proof = json!({
        "bot_id":41, "guild_id":42, "worker_id":"w1", "generation":7,
        "command_id":"play", "tts_request_id":"speech",
        "first_frame_observed":true,"partial_playback":false,
        "ok":true,"outcome":"completed"
    });
    let mut bad = proof.clone();
    bad["first_frame_observed"] = false.into();
    bad["outcome"] = "cancelled".into();
    bad["ok"] = false.into();
    for (now, body) in [
        (
            2,
            json!({"ok":true,"fresh":false,"status":"ended","frames":12}),
        ),
        (
            3,
            json!({"ok":true,"fresh":false,"status":"ended","frames":11,"receipt":proof}),
        ),
        (
            4,
            json!({"ok":true,"fresh":false,"status":"ended","frames":12,"receipt":bad}),
        ),
        (
            5,
            json!({"ok":true,"fresh":true,"status":"ended","frames":12,"receipt":proof}),
        ),
        (
            6,
            json!({"ok":true,"fresh":false,"status":"unknown","frames":12,"receipt":proof}),
        ),
    ] {
        let reply = core.query(&p, "q", deadline, now, &mut |b: &[u8]| {
            serve(b, now, |_| body.clone())
        });
        assert!(reply.is_err());
        let progress = core.state(&p).unwrap();
        assert_eq!(
            (progress.frames, progress.outcome),
            (12, Some(Outcome::Unknown))
        );
        assert!(core.blocked());
    }
    let mut wrong_part = proof.clone();
    wrong_part["command_id"] = "other-part".into();
    let ack = core.cancel(&p, "cut", deadline, 7, &mut |b: &[u8]| {
        serve(
            b,
            7,
            |_| json!({"ok":true,"fresh":true,"status":"idle","receipt":wrong_part}),
        )
    });
    assert_eq!(ack, Err(ControlError::Transport(Error::Uncorrelated)));
    assert!(!core.state(&p).unwrap().cancel_acknowledged);
    let resolved = core
        .query(&p, "q", deadline, 8, &mut |b: &[u8]| {
            serve(
                b,
                8,
                |_| json!({"ok":true,"fresh":false,"status":"ended","frames":12,"receipt":proof}),
            )
        })
        .unwrap();
    assert!(resolved.is_terminal() && !core.blocked());
}

#[test]
fn wire_uncertain_negative_never_invites_a_second_intent() {
    use osaka_music::worker::control::serve;
    let play = command();
    let p = playback(&play, RESERVATION);
    let mut core = VoiceControl::new(play.scope, play.origin.clone());
    let result = core.intent(&p, &play, 0, &mut |b: &[u8]| {
        serve(
            b,
            0,
            |_| serde_json::json!({"ok":false,"fresh":false,"status":"unknown"}),
        )
    });
    assert_eq!(result, Err(ControlError::Transport(Error::Uncorrelated)));
    assert!(core.blocked());
    assert_eq!(
        core.intent(&p, &play, 1, &mut no_send).unwrap().outcome,
        Some(Outcome::Unknown)
    );
}
