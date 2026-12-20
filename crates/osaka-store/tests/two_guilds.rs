//! #31. O leitor antigo pode ter processado leituras e removido as suspensões.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use serde_json::{from_slice, json, to_vec};

fn image(id: GuildId, revision: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "guild_id": id, "type":"guild", "dashboard_revision":revision,
        "dashboard_changed_sections":["tts"],
        "dashboard_section_revisions":{"tts":revision,"birthday":10},
        "tts_enabled":true, "tts_last_disabled_revision":9
    })])
    .unwrap()
}

fn processed_copy() -> (Store, GuildId, GuildId) {
    let a = "912345678901234567".parse().unwrap();
    let b = "912345678901234568".parse().unwrap();
    let mut store = Store::default();
    for id in [a, b] {
        store.observe(image(id, 11)).unwrap();
        assert_eq!(store.observe(image(id, 12)).unwrap().len(), 1);
    }
    let copy = Store::from_rewritten_snapshot(&to_vec(&store).unwrap()).unwrap();
    (copy, a, b)
}

#[test]
fn confirming_one_guild_preserves_both_receipts_and_keeps_the_other_suspended() {
    let (mut store, a, b) = processed_copy();
    let first = store.pending(a).remove(0);
    let second = store.pending(b).remove(0);
    assert_eq!(store.reconfirm_voice(a, image(b, 12)), Err(Error::NotGuild));
    assert_eq!(store.voice(a), Err(Error::Suspended));
    assert_eq!(store.reconfirm_voice(a, image(a, 12)), Ok(vec![]));
    assert_eq!(store.voice(a), Ok(&image(a, 12)));
    assert_eq!(store.apply(&first, |_| 2), Ok(2));
    store = from_slice(&to_vec(&store).unwrap()).unwrap();

    assert_eq!(store.voice(b), Err(Error::Suspended));
    assert_eq!(
        store.apply(&second, |_| panic!("efeito antecipado")),
        Err(Error::Suspended)
    );
    assert_eq!(store.reconfirm_voice(a, image(a, 12)), Ok(vec![]));
    assert_eq!(store.apply(&first, |_| panic!("efeito repetido")), Ok(2));
    store.confirm(&first).unwrap();
    assert!(store.pending(a).is_empty());
    assert_eq!(store.pending(b), std::slice::from_ref(&second));
    assert_eq!(store.reconfirm_voice(b, image(b, 12)), Ok(vec![]));
    assert_eq!(store.apply(&second, |_| 1), Ok(1));
}

#[test]
fn stale_source_and_conflict_cannot_be_cleared_by_a_cache_replay() {
    let (mut store, a, b) = processed_copy();
    let pending = store.pending(a);
    assert!(store.reconfirm_voice(a, image(a, 11)).is_err());
    let mut conflict = image(a, 12);
    conflict.tts_enabled = false;
    conflict.tts_last_disabled_revision = 10;
    assert_eq!(
        store.reconfirm_voice(a, conflict),
        Err(Error::InvalidRevision)
    );
    store = from_slice(&to_vec(&store).unwrap()).unwrap();
    assert_eq!(store.observe(image(a, 12)), Err(Error::Suspended));
    assert_eq!(store.voice(a), Err(Error::Suspended));
    assert_eq!(store.get(a), Some(&image(a, 12)));
    assert_eq!(store.pending(a), pending);
    assert_eq!(store.reconfirm_voice(b, image(b, 12)), Ok(vec![]));
    assert_eq!(store.voice(b), Ok(&image(b, 12)));
    assert_eq!(store.voice(a), Err(Error::Suspended));
}
