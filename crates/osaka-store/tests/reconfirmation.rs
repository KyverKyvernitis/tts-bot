//! #31. Uma leitura da fonte precisa confirmar o estado de cada cópia regravada.
use osaka_store::{
    DashboardBatch, DashboardDocuments, DashboardUpdate, Error, GuildDocument, Store,
};
use serde_json::{from_slice, from_value, json, to_value, to_vec};

fn seven() -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":"123456789012345678", "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":0
    })])
    .unwrap()
}

fn rewritten(store: &Store) -> Store {
    Store::from_rewritten_snapshot(&to_vec(store).unwrap()).unwrap()
}

#[test]
fn suspension_without_a_cut_still_requires_the_current_source() {
    let seven = seven();
    let id = seven.guild_id;
    let eight = seven.advance(7, "birthday", None).unwrap();
    let nine = eight.advance(8, "general", None).unwrap();
    let mut partial = nine.clone();
    partial.dashboard_section_revisions.remove("general");
    for cached in [false, true] {
        let mut old = Store::default();
        if cached {
            old.observe(seven.clone()).unwrap();
        }
        assert_eq!(old.observe(partial.clone()), Err(Error::InvalidRevision));
        let mut copy = rewritten(&old);
        assert!(copy.reconfirm_voice(id, eight.clone()).is_err());
        assert_eq!(copy.voice(id), Err(Error::Suspended));
        assert_eq!(
            copy.observe_records(id, [to_value(&nine).unwrap()]),
            Err(Error::Suspended)
        );
        copy = from_slice(&to_vec(&copy).unwrap()).unwrap();
        assert_eq!(copy.voice(id), Err(Error::Suspended));
        assert!(copy.pending(id).is_empty());
        // Sem referência anterior, a primeira leitura íntegra estabelece a base.
        let keys = copy.reconfirm_voice(id, nine.clone()).unwrap();
        assert_eq!(keys.len(), if cached { 2 } else { 0 });
        assert_eq!(copy.voice(id), Ok(&nine));
    }
}

#[test]
fn an_incomplete_source_read_keeps_its_revision_until_repaired() {
    let seven = seven();
    let id = seven.guild_id;
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let mut old = Store::default();
    old.observe(seven.clone()).unwrap();
    for field in [
        "tts_enabled",
        "tts_last_disabled_revision",
        "dashboard_section_revisions",
    ] {
        let mut copy = rewritten(&old);
        let mut raw = to_value(&nine).unwrap();
        raw.as_object_mut().unwrap().remove(field).unwrap();
        assert!(copy.reconfirm_voice(id, from_value(raw).unwrap()).is_err());
        copy = from_slice(&to_vec(&copy).unwrap()).unwrap();
        assert!(copy.reconfirm_voice(id, eight.clone()).is_err(), "{field}");
        assert_eq!(copy.voice(id), Err(Error::Suspended));
        assert_eq!(copy.get(id), Some(&seven));
        assert!(copy.pending(id).is_empty());
        let keys = copy.reconfirm_voice(id, nine.clone()).unwrap();
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, 9);
        assert_eq!(copy.voice(id), Ok(&nine));
    }
}

#[test]
fn stale_confirmation_still_fails_after_the_suspension_was_resolved() {
    let seven = seven();
    let id = seven.guild_id;
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "birthday", None).unwrap();
    let mut old = Store::default();
    old.observe(seven).unwrap();
    let mut copy = rewritten(&old);
    let keys = copy.reconfirm_voice(id, nine.clone()).unwrap();
    assert_eq!(keys.len(), 2);
    assert_eq!(copy.voice(id), Ok(&nine));
    // A observação comum ignora uma leitura atrasada. A confirmação precisa recusá-la.
    assert!(copy.observe(eight.clone()).unwrap().is_empty());
    assert!(copy.reconfirm_voice(id, eight).is_err());
    assert_eq!(copy.get(id), Some(&nine));
    assert_eq!(copy.pending(id), keys);
    assert!(copy.reconfirm_voice(id, nine.clone()).unwrap().is_empty());
    assert_eq!(copy.voice(id), Ok(&nine));
}

#[test]
fn conflict_at_the_confirmed_revision_blocks_cache_replay_and_preserves_receipts() {
    let seven = seven();
    let id = seven.guild_id;
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let mut old = Store::default();
    old.observe(seven).unwrap();
    let applied = old.observe(eight.clone()).unwrap().remove(0);
    assert_eq!(old.apply(&applied, |_| 2), Ok(2));
    let pending = old.observe(nine.clone()).unwrap().remove(0);
    let keys = old.pending(id);
    let mut copy = rewritten(&old);
    assert!(copy.reconfirm_voice(id, nine.clone()).unwrap().is_empty());

    let conflict = eight.advance(8, "tts", Some(false)).unwrap();
    assert!(copy.reconfirm_voice(id, conflict).is_err());
    assert_eq!(copy.voice(id), Err(Error::Suspended));
    copy = from_slice(&to_vec(&copy).unwrap()).unwrap();
    assert_eq!(copy.observe(nine.clone()), Err(Error::Suspended));
    assert_eq!(copy.get(id), Some(&nine));
    assert_eq!(copy.pending(id), keys);
    assert_eq!(
        copy.apply(&pending, |_| panic!("efeito prematuro")),
        Err(Error::Suspended)
    );
    assert_eq!(copy.apply(&applied, |_| panic!("segundo corte")), Ok(2));

    assert!(copy.reconfirm_voice(id, nine.clone()).unwrap().is_empty());
    assert_eq!(copy.voice(id), Ok(&nine));
    assert_eq!(copy.pending(id), keys);
    assert_eq!(copy.apply(&pending, |_| 0), Ok(0));
    assert_eq!(copy.apply(&pending, |_| panic!("segunda aplicação")), Ok(0));
}

#[test]
fn a_locally_projected_write_is_not_source_confirmation() {
    let seven = seven();
    let id = seven.guild_id;
    let mut old = Store::default();
    old.observe(seven.clone()).unwrap();
    let mut copy = rewritten(&old);
    let mut docs = DashboardDocuments {
        guild: copy.get(id).unwrap().clone(),
        birthday: None,
    };
    let batch = DashboardBatch {
        guild_id: id,
        expected_revision: 7,
        updates: &[DashboardUpdate::TtsEnabled(false)],
    };
    docs.apply_batch(batch, |_| true, |_| Ok(())).unwrap();
    assert_eq!(copy.observe(docs.guild), Err(Error::Suspended));
    assert!(copy.reconfirm_voice(id, seven.clone()).is_err());
    assert_eq!(copy.voice(id), Err(Error::Suspended));
    assert_eq!(copy.get(id), Some(&seven));
    assert!(copy.pending(id).is_empty());
    let fresh = seven.advance(7, "tts", Some(false)).unwrap();
    assert_eq!(copy.reconfirm_voice(id, fresh.clone()).unwrap().len(), 1);
    assert_eq!(copy.voice(id), Ok(&fresh));
}

#[test]
fn a_rewritten_legacy_guild_without_stamps_must_also_wait_for_the_source() {
    let id = seven().guild_id;
    let legacy = GuildDocument::from_records([json!({
        "guild_id":id, "dashboard_revision":7, "tts_enabled":true
    })])
    .unwrap();
    let mut old = Store::default();
    old.observe(legacy.clone()).unwrap();
    let original: Store = from_slice(&to_vec(&old).unwrap()).unwrap();
    assert_eq!(original.voice(id), Ok(&legacy));

    let mut copy = rewritten(&old);
    assert!(copy.reconfirm_voice(id, legacy.clone()).is_err());
    assert_eq!(copy.observe(legacy.clone()), Err(Error::Suspended));
    assert_eq!(copy.voice(id), Err(Error::Suspended));
    let fresh = legacy.advance(7, "tts", Some(true)).unwrap();
    assert_eq!(copy.reconfirm_voice(id, fresh.clone()).unwrap().len(), 1);
    assert_eq!(copy.voice(id), Ok(&fresh));
    assert!(copy.reconfirm_voice(id, fresh).unwrap().is_empty());
}

#[test]
fn same_revision_cannot_confirm_different_guild_settings() {
    let mut source = seven();
    let id = source.guild_id;
    source
        .extra
        .insert("voice_channel_id".into(), json!("123456789012345679"));
    let mut old = Store::default();
    old.observe(source.clone()).unwrap();

    let mut copy = rewritten(&old);
    let mut conflict = source.clone();
    conflict.extra.remove("voice_channel_id");
    assert_eq!(
        copy.reconfirm_voice(id, conflict),
        Err(Error::InvalidRevision)
    );
    assert_eq!(copy.voice(id), Err(Error::Suspended));
    assert_eq!(copy.get(id), Some(&source));
    assert!(copy.reconfirm_voice(id, source.clone()).unwrap().is_empty());
    assert_eq!(copy.voice(id), Ok(&source));
}
