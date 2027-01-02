//! Roteiro finito para conferir os cinco pares de bytes da #58 em dois
//! processos. Somente o Worker da base atende. Aqui não há fonte ou áudio.
#![forbid(unsafe_code)]

#[rustfmt::skip]
#[path = "../../../osaka-music/tests/mixer/support.rs"]
pub mod support;
use osaka_music::{
    mixer::Mixer,
    protocol::{Action, Command},
    worker::{control::MAX_CONTROL_BYTES, Worker},
};
use std::io::{self, BufRead, Read, Write};
use support::{command, ON, RESERVATION};

fn main() {
    let mut input = io::stdin().lock();
    let mut output = io::stdout().lock();
    let requests = include_bytes!("fixtures/requests.jsonl");
    let replies = include_bytes!("fixtures/replies.jsonl");
    let mut packets = requests.split_inclusive(|&b| b == b'\n');
    let mut expected = replies.split_inclusive(|&b| b == b'\n');
    let play = command();
    let cut = Command {
        command_id: "cut".into(),
        action: Action::Cancel,
        ..play.clone()
    };
    let mut worker =
        Worker::open(play.scope, play.origin.clone(), Mixer::new(1.0, 1.0), 4).unwrap();
    for now in [0, 20, 40, 60, 80] {
        let mut line = Vec::new();
        input
            .by_ref()
            .take(MAX_CONTROL_BYTES as u64 + 1)
            .read_until(b'\n', &mut line)
            .unwrap();
        assert_eq!(line, packets.next().unwrap());
        let mut reply = worker
            .serve(line.strip_suffix(b"\n").unwrap(), now)
            .unwrap();
        reply.push(b'\n');
        assert_eq!(reply, expected.next().unwrap());
        for chunk in reply.chunks(7) {
            output.write_all(chunk).unwrap();
            output.flush().unwrap();
        }
        // O roteiro simula a barreira antes do primeiro quadro, como no
        // vetor publicado. As provas do leitor real estão em disconnect.
        match now {
            0 => assert!(worker
                .prepare(&play, ON.admission(Some(RESERVATION)), ON, "test", 0)
                .unwrap()),
            40 => worker.acknowledge_cancel(&cut).unwrap(),
            60 => worker.confirm_cancel(&cut).unwrap(),
            _ => {}
        }
    }
    assert!(packets.next().is_none() && expected.next().is_none());
    assert!(input.fill_buf().unwrap().is_empty());
}
