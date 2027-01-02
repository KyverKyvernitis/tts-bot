//! Laboratório de controle #57 × #58. As dependências da saída PCM ficam no worker.
#![forbid(unsafe_code)]

#[rustfmt::skip]
#[path = "../../../../src/replay.rs"]
pub mod replay;
#[rustfmt::skip]
#[path = "../../../../src/source.rs"]
pub mod source;
#[rustfmt::skip]
#[path = "../pcm/native.rs"]
pub mod native;
#[rustfmt::skip]
#[path = "../../../osaka-music/tests/mixer/support.rs"]
pub mod support;

#[path = "../../control/mod.rs"]
pub mod control;

mod disconnect;
#[cfg(with_worker)]
mod process;
mod session;
mod wire;

use osaka_music::protocol::Command;
use osaka_voice::{Play, Playback, Session};

type Link = control::Pipe<std::io::BufReader<std::process::ChildStdout>, std::process::ChildStdin>;

// O EOF encerra a sessão de laboratório. Aguardar o filho também se uma
// asserção interromper o roteiro.
fn with_child(command: &mut std::process::Command, run: impl FnOnce(&mut Link)) {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
    };
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let input = BufReader::with_capacity(3, child.stdout.take().unwrap());
    let output = child.stdin.take().unwrap();
    let check = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
        let mut pipe = Link::new(input, output);
        run(&mut pipe);
        let (mut input, output) = pipe.into_inner();
        drop(output);
        assert!(input.fill_buf().unwrap().is_empty());
    }));
    let status = child.wait().unwrap();
    if let Err(panic) = check {
        std::panic::resume_unwind(panic);
    }
    assert!(status.success());
}

fn playback(c: &Command, token: u64) -> Playback {
    Playback {
        guild_id: c.scope.guild_id.to_string().parse().unwrap(),
        session: Session {
            bot_id: c.scope.bot_id,
            worker_id: c.origin.worker_id.clone(),
            generation: c.origin.generation,
        },
        play: Play {
            token,
            command_id: c.command_id.clone(),
            tts_request_id: c.tts_request_id.clone(),
        },
    }
}
