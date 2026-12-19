//! Regressão de #31. Uma leitura incompleta limita a retomada, mas não
//! autoriza efeitos. A confirmação precisa caber na mesma revisão.
use osaka_store::{Error, GuildDocument, Store};
use serde_json::{from_value, json, to_value};

fn recover(typed: bool, revision: u64, cut: Option<u64>) {
    let seven = GuildDocument::from_records([json!({
        "type":"guild", "guild_id":"123456789012345678",
        "dashboard_revision":7, "dashboard_section_revisions":{"tts":7},
        "tts_enabled":true, "tts_last_disabled_revision":0
    })])
    .unwrap();
    let id = seven.guild_id;
    let mut store = Store::default();
    store.observe(seven.clone()).unwrap();
    let mut partial = json!({
        "type":"guild", "guild_id":id, "dashboard_revision":revision,
        "dashboard_changed_sections":["tts"],
        "dashboard_section_revisions":{"tts":revision}
    });
    if let Some(value) = cut {
        partial["tts_last_disabled_revision"] = json!(value);
    }
    let result = if typed {
        store.observe(from_value(partial).unwrap())
    } else {
        store.observe_records(id, [partial])
    };
    assert_eq!(result, Err(Error::InvalidRevision));
    assert_eq!(store.voice(id), Err(Error::Suspended));
    store = from_value(to_value(&store).unwrap()).unwrap();
    let mut ten = json!({
        "type":"guild", "guild_id":id, "dashboard_revision":10,
        "dashboard_changed_sections":["birthday"],
        "dashboard_section_revisions":{"tts":9,"birthday":10},
        "tts_enabled":true, "tts_last_disabled_revision":0
    });
    if cut == Some(8) {
        assert_eq!(
            store.observe_records(id, [ten.clone()]),
            Err(Error::InvalidRevision)
        );
        assert_eq!(store.voice(id), Err(Error::Suspended));
        assert_eq!(store.get(id), Some(&seven));
        assert!(store.pending(id).is_empty());
        store = from_value(to_value(&store).unwrap()).unwrap();
        ten["tts_last_disabled_revision"] = json!(8);
    }
    let keys = store.observe_records(id, [ten.clone()]).unwrap();
    assert_eq!(keys.len(), 2);
    assert_eq!((keys[0].section.as_str(), keys[0].revision), ("tts", 9));
    assert_eq!(
        (keys[1].section.as_str(), keys[1].revision),
        ("birthday", 10)
    );
    let value = store.voice(id).unwrap();
    assert_eq!(
        value.tts_last_disabled_revision,
        if cut == Some(8) { 8 } else { 0 }
    );
    assert!(store.observe_records(id, [ten]).unwrap().is_empty());
    assert_eq!(store.pending(id), keys);
}

#[test]
fn missing_enabled_with_cut_in_raw_records() {
    for revision in [8, 9] {
        recover(false, revision, Some(8));
    }
}

#[test]
fn missing_enabled_with_cut_in_typed_document() {
    for revision in [8, 9] {
        recover(true, revision, Some(8));
    }
}

#[test]
fn omitted_zero_or_impossible_cut_cannot_force_a_disable() {
    for typed in [false, true] {
        for revision in [8, 9] {
            for cut in [None, Some(0), Some(revision + 1)] {
                recover(typed, revision, cut);
            }
        }
    }
}
