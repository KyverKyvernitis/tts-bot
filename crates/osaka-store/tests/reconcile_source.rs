//! Regressões de #31 e #42. Uma leitura pendente nunca executa o corte.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use serde_json::{from_slice, from_value, json, to_vec, Value};

fn setup() -> (Store, GuildId) {
    let id = "123456789012345678".parse().unwrap();
    let mut store = Store::default();
    let seven = json!({"type":"guild","guild_id":id,"dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},"tts_enabled":true,
        "tts_last_disabled_revision":0});
    assert!(store.observe_records(id, [seven]).unwrap().is_empty());
    (store, id)
}

fn reject(store: &mut Store, id: GuildId, raw: Value, typed: bool) {
    let result = if typed {
        store.observe(from_value(raw).unwrap())
    } else {
        store.observe_records(id, [raw])
    };
    assert_eq!(result, Err(Error::InvalidRevision));
    *store = from_slice(&to_vec(store).unwrap()).unwrap();
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert_eq!(store.get(id).unwrap().dashboard_revision, 7);
    assert!(store.pending(id).is_empty());
}

fn ten(id: GuildId, enabled: bool, cut: u64) -> Value {
    json!({"type":"guild","guild_id":id,"dashboard_revision":10,
        "dashboard_section_revisions":{"tts":9,"birthday":10},
        "dashboard_changed_sections":["birthday"],
        "tts_enabled":enabled,"tts_last_disabled_revision":cut})
}

#[test]
fn announced_disable_without_map_requires_confirmation_after_restart() {
    for (typed, partial_map) in [(false, false), (true, false), (false, true), (true, true)] {
        let (mut store, id) = setup();
        let mut partial = json!({"type":"guild","guild_id":id,"dashboard_revision":8,
            "dashboard_changed_sections":["tts"],"tts_enabled":false,
            "tts_last_disabled_revision":8});
        if partial_map {
            partial["dashboard_section_revisions"] = json!({"birthday":8});
        }
        reject(&mut store, id, partial, typed);
        reject(&mut store, id, ten(id, true, 0), !typed);
        let keys = store.observe_records(id, [ten(id, true, 8)]).unwrap();
        assert_eq!(keys.len(), 2);
        assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 8);
    }
}

#[test]
fn two_versioned_legacy_fragments_cannot_form_a_snapshot() {
    let (mut store, id) = setup();
    let mut image = ten(id, false, 8);
    image.as_object_mut().unwrap().remove("type");
    image.as_object_mut().unwrap().remove("tts_enabled");
    let fragment = json!({"guild_id":id,"dashboard_revision":10,"tts_enabled":true});
    assert_eq!(
        store.observe_records(id, [image, fragment]),
        Err(Error::InvalidDocument)
    );
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert!(store.pending(id).is_empty());
    assert_eq!(
        store.observe_records(id, [ten(id, true, 8)]).unwrap().len(),
        2
    );
}

#[test]
fn absent_map_cannot_invent_a_cut_from_a_gap_or_a_contradiction() {
    for (enabled, cut) in [(true, 8), (false, 0), (false, 9)] {
        let (mut store, id) = setup();
        let partial = json!({"type":"guild","guild_id":id,"dashboard_revision":8,
            "dashboard_changed_sections":["tts"],"tts_enabled":enabled,
            "tts_last_disabled_revision":cut});
        reject(&mut store, id, partial, false);
        assert_eq!(
            store.observe_records(id, [ten(id, true, 0)]).unwrap().len(),
            2
        );
    }
}

#[test]
fn invalid_second_cut_must_not_replace_a_pending_one() {
    for typed in [false, true] {
        let (mut store, id) = setup();
        let partial = json!({"type":"guild","guild_id":id,"dashboard_revision":8,
            "dashboard_section_revisions":{"tts":8},"tts_last_disabled_revision":8});
        reject(&mut store, id, partial, typed);
        let mut invalid = ten(id, false, 9);
        invalid["dashboard_changed_sections"] = json!(["birthday", "general"]);
        reject(&mut store, id, invalid, !typed);
        let mut fixed = ten(id, false, 8);
        fixed["dashboard_section_revisions"]["general"] = json!(10);
        assert_eq!(store.observe_records(id, [fixed]).unwrap().len(), 3);
        assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 8);
    }
}

#[test]
fn stamped_legacy_owns_tts_but_not_unrelated_preferences() {
    for reverse in [false, true] {
        let (_, id) = setup();
        let mut image = ten(id, false, 8);
        image.as_object_mut().unwrap().remove("type");
        image["bot_prefix"] = json!("?");
        let prefs = json!({"type":"guild","guild_id":id,"tts_enabled":true,
            "tts_last_disabled_revision":0,"dashboard_section_revisions":{"tts":0},
            "dashboard_changed_sections":[],"bot_prefix":"!"});
        let mut records = [image, prefs];
        if reverse {
            records.reverse();
        }
        let doc = GuildDocument::from_records(records).unwrap();
        assert_eq!(
            (
                doc.tts_revision(),
                doc.tts_enabled,
                doc.tts_last_disabled_revision
            ),
            (9, false, 8)
        );
        assert_eq!(doc.bot_prefix(), "!");
    }
}

#[test]
fn unversioned_legacy_fragment_cannot_complete_another_legacy_document() {
    for reverse in [false, true] {
        let (mut store, id) = setup();
        let mut image = ten(id, false, 8);
        image.as_object_mut().unwrap().remove("type");
        image.as_object_mut().unwrap().remove("tts_enabled");
        let mut records = [image, json!({"guild_id":id,"tts_enabled":true})];
        if reverse {
            records.reverse();
        }
        assert!(store.observe_records(id, records).is_err());
        assert_eq!(store.voice(id), Err(Error::Suspended));
        assert!(store.pending(id).is_empty());
        assert_eq!(
            store
                .observe_records(id, [ten(id, false, 8)])
                .unwrap()
                .len(),
            2
        );
    }
}
