use osaka_store::{Error, GuildDocument, GuildId, Store};
use serde_json::json;
#[test]
fn a_processed_copy_cannot_unlock_voice_without_confirmation() {
    let g: GuildId = "123456789012345678".parse().unwrap();
    let doc = |n: u64| {
        GuildDocument::from_records([json!({
            "type":"guild", "guild_id":g, "dashboard_revision":n,
            "dashboard_section_revisions":{"tts":n, "birthday":10},
            "dashboard_changed_sections":["tts"],"tts_enabled":true,
            "tts_last_disabled_revision":9
        })])
        .unwrap()
    };
    let mut old = Store::default();
    old.observe(doc(12)).unwrap();
    let mut restored = Store::from_rewritten_snapshot(&serde_json::to_vec(&old).unwrap()).unwrap();
    let early = restored.voice(g).is_ok();
    let stale = restored.reconfirm_voice(g, doc(11)).is_ok();
    let unlocked = restored.voice(g).is_ok();
    assert_eq!((early, stale, unlocked), (false, false, false));
    assert_eq!(restored.voice(g), Err(Error::Suspended));
    restored.reconfirm_voice(g, doc(12)).unwrap();
    assert_eq!(restored.voice(g), Ok(&doc(12)));
}
