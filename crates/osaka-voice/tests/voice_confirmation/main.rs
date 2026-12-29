//! #32 / #44. Uma fila nova não herda reservas nem o áudio de outra instância.
use osaka_store::{GuildDocument, GuildId, Store};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::json;
use tts_policy::pending::Entry;

mod cache_first_frame;
mod first_frame;
mod recovery;
mod stale_reservations;

const A: u64 = 1;
const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;

fn cache_twelve(guild: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":guild, "dashboard_revision":12,
        "dashboard_section_revisions":{"tts":12}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":9
    })])
    .unwrap()
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    }
}

fn ready(voice: &mut VoiceConsumer, id: GuildId, token: u64) -> Reservation {
    let item = voice.reserve(id).unwrap();
    assert_eq!(item.token(), token);
    assert!(voice.prepared(&item));
    item
}

fn restart(store: &Store) -> VoiceConsumer {
    let bytes = serde_json::to_vec(store).unwrap();
    VoiceConsumer::from_store(3, serde_json::from_slice(&bytes).unwrap()).unwrap()
}
