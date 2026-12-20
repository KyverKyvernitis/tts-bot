//! #31. A versão antiga só pode regravar uma cópia isolada do estado novo.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use serde_json::{from_slice, from_value, json, to_value, to_vec, Value};

fn partial(id: GuildId, revision: u64) -> Value {
    json!({
        "type":"guild", "guild_id":id, "dashboard_revision":revision,
        "dashboard_changed_sections":["tts","birthday"],
        "dashboard_section_revisions":{"tts":revision},
        "tts_enabled":false, "tts_last_disabled_revision":revision
    })
}

fn snapshots() -> (GuildId, Value, Value) {
    let id: GuildId = "912345678901234567".parse().unwrap();
    let seven = json!({
        "type":"guild", "guild_id":id, "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},
        "tts_enabled":true, "tts_last_disabled_revision":0
    });
    let mut store = Store::default();
    assert!(store.observe_records(id, [seven]).unwrap().is_empty());
    for revision in [9, 10] {
        assert_eq!(
            store.observe_records(id, [partial(id, revision)]),
            Err(Error::InvalidRevision)
        );
    }

    let original = to_value(&store).unwrap();
    let mut copy = original.clone();
    // df02a07a mantém só o corte efetivo ao regravar a suspensão.
    let old = copy["suspended"][id.to_string()].as_object_mut().unwrap();
    assert_eq!(old["cut"], 9);
    assert_eq!(old.remove("other_cuts"), Some(json!([10])));
    (id, original, copy)
}

#[test]
fn rollback_preserves_the_original_and_requires_a_fresh_source_for_the_copy() {
    let (id, original, copy) = snapshots();
    let mut intact: Store = from_value(original).unwrap();
    let mut rewritten: Store = from_value(copy).unwrap();
    for restored in [&mut intact, &mut rewritten] {
        assert_eq!(
            restored.observe_records(id, [partial(id, 8)]),
            Err(Error::InvalidRevision)
        );
        assert_eq!(restored.voice(id), Err(Error::Suspended));
        assert!(restored.pending(id).is_empty());
    }

    let mut confirmed = partial(id, 10);
    confirmed["dashboard_section_revisions"]["birthday"] = json!(10);
    let mut stale = confirmed.clone();
    stale["tts_last_disabled_revision"] = json!(8);
    assert_eq!(
        intact.observe_records(id, [stale.clone()]),
        Err(Error::InvalidRevision)
    );
    // Controle negativo descartável. O JSON regravado também poderia ser
    // de um estado antigo legítimo. Aceitar a 8 aqui perderia o corte da 10.
    assert_eq!(
        rewritten
            .clone()
            .observe_records(id, [stale])
            .unwrap()
            .len(),
        2
    );

    // A confirmação vem de nova leitura da fonte íntegra antes de usar a voz.
    for mut restored in [intact, rewritten] {
        assert_eq!(restored.voice(id), Err(Error::Suspended));
        assert!(restored.pending(id).is_empty());
        let keys = restored.observe_records(id, [confirmed.clone()]).unwrap();
        assert_eq!(keys.len(), 2);
        assert_eq!(restored.voice(id).unwrap().tts_last_disabled_revision, 10);
        assert!(restored
            .observe_records(id, [confirmed.clone()])
            .unwrap()
            .is_empty());
        assert_eq!(restored.pending(id), keys);
    }
}

#[test]
fn rewritten_copy_stays_blocked_until_explicit_confirmation_for_the_right_guild() {
    let (id, _, copy) = snapshots();
    let other = "912345678901234568".parse().unwrap();
    let mut store = Store::from_rewritten_snapshot(&to_vec(&copy).unwrap()).unwrap();
    let other_doc = json!({"type":"guild", "guild_id":other, "dashboard_revision":7});
    store.observe_records(other, [other_doc]).unwrap();
    assert_eq!(
        store.observe_records(id, [partial(id, 8)]),
        Err(Error::InvalidRevision)
    );
    let mut confirmed = partial(id, 10);
    confirmed["dashboard_section_revisions"]["birthday"] = json!(10);
    let mut stale = confirmed.clone();
    stale["tts_last_disabled_revision"] = json!(8);
    assert_eq!(
        store.observe_records(id, [stale.clone()]),
        Err(Error::Suspended)
    );
    store = from_slice(&to_vec(&store).unwrap()).unwrap();
    assert_eq!(
        store.observe(from_value(stale).unwrap()),
        Err(Error::Suspended)
    );
    let fresh = GuildDocument::from_records([confirmed.clone()]).unwrap();
    assert_eq!(
        store.reconfirm_voice(other, fresh.clone()),
        Err(Error::NotGuild)
    );
    let mut missing = confirmed.clone();
    missing
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    assert_eq!(
        store.reconfirm_voice(id, from_value(missing).unwrap()),
        Err(Error::InvalidRevision)
    );
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert_eq!(store.get(id).unwrap().dashboard_revision, 7);
    assert!(store.pending(id).is_empty());
    assert_eq!(store.voice(other).unwrap().dashboard_revision, 7);

    let keys = store.reconfirm_voice(id, fresh.clone()).unwrap();
    assert_eq!(keys.len(), 2);
    assert_eq!(store.voice(id), Ok(&fresh));
    let key = keys.iter().find(|key| key.section == "tts").unwrap();
    assert_eq!(store.apply(key, |_| 2), Ok(2));
    store = from_slice(&to_vec(&store).unwrap()).unwrap();
    assert!(store.reconfirm_voice(id, fresh).unwrap().is_empty());
    assert_eq!(store.apply(key, |_| panic!("segundo corte")), Ok(2));
    assert_eq!(store.pending(id), keys);
}
