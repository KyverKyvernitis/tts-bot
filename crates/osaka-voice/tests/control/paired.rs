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
mod session;
mod wire;

use osaka_music::protocol::Command;
use osaka_voice::{Play, Playback, Session};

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
