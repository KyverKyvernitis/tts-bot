//! Laboratório #49. Os mesmos módulos que alimentam o worker, sem uma
//! segunda implementação de leitura nem alterações no lock do workspace.
#![forbid(unsafe_code)]

#[rustfmt::skip]
#[path = "../../../../src/replay.rs"]
pub mod replay;
#[rustfmt::skip]
#[path = "../../../../src/source.rs"]
pub mod source;

mod cancel;
mod frames;
mod lifecycle;
mod native;
mod session;
mod session_adversarial;

use native::sample;
use osaka_store::GuildId;
use osaka_voice::pcm::{PcmEvent, PcmExecutor};
use osaka_voice::{Play, Playback, Reservation, Session, Terminal, VoiceConsumer};
use serde_json::json;
use source::PCM_FRAME_BYTES;
use tts_policy::pending::Entry;

fn setup() -> (VoiceConsumer, GuildId) {
    let id = "1".parse().unwrap();
    let mut voice = VoiceConsumer::new(4).unwrap();
    voice
        .observe_records(
            id,
            [json!({
                "guild_id":id, "type":"guild", "dashboard_revision":7,
                "dashboard_section_revisions":{"tts":7}, "dashboard_changed_sections":["tts"],
                "tts_enabled":true, "tts_last_disabled_revision":0
            })],
        )
        .unwrap();
    (voice, id)
}

fn reserve(voice: &mut VoiceConsumer, id: GuildId, token: u64) -> Reservation {
    let entry = Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    };
    assert!(voice.admit(id, vec![entry]).unwrap().accepted);
    let r = voice.reserve(id).unwrap();
    assert_eq!(r.token(), token);
    r
}

fn playback(id: GuildId, token: u64) -> Playback {
    Playback {
        guild_id: id,
        session: Session {
            bot_id: 10,
            worker_id: "w1".into(),
            generation: 7,
        },
        play: Play {
            token,
            tts_request_id: format!("f{token}"),
            command_id: format!("c{token}"),
        },
    }
}

const FULL: usize = 36 * 50;

fn consume_frames(exec: &mut PcmExecutor, voice: &mut VoiceConsumer, count: usize) {
    let first = exec.frames();
    let mut bytes = 0;
    for index in first..first + count {
        exec.read();
        let event = exec.consume(voice, |pcm| {
            assert_eq!(bytes, (index - first) * PCM_FRAME_BYTES);
            assert!(pcm == &sample(index), "PCM divergente no quadro {index}");
            if count > 1 && (index == first || index + 1 == first + count) {
                let offset = index * PCM_FRAME_BYTES;
                eprintln!(
                    "{} ms de PCM, quadro {index}, bytes {offset}..={} ({:02x} a {:02x})",
                    count * 20,
                    offset + pcm.len() - 1,
                    pcm[0],
                    pcm[pcm.len() - 1]
                );
            }
            bytes += pcm.len();
        });
        assert_eq!(event, PcmEvent::Frame(index));
    }
    assert_eq!(bytes, count * PCM_FRAME_BYTES);
    assert_eq!(exec.frames(), first + count);
}

fn ended(exec: &mut PcmExecutor, voice: &mut VoiceConsumer, outcome: Terminal) {
    assert_eq!(
        exec.consume(voice, |_| panic!("quadro entregue após o corte ou EOF")),
        PcmEvent::Ended(outcome)
    );
}
