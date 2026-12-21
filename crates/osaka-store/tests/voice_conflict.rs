//! #31. Uma contradição de voz na revisão confirmada exige nova consulta à fonte.
use osaka_store::{Error, GuildDocument, Store};
use serde_json::{from_slice, from_value, json, to_vec, Value};

fn image(enabled: bool, cut: u64) -> Value {
    json!({"type":"guild","guild_id":"123456789012345678","dashboard_revision":12,
        "dashboard_changed_sections":["birthday"],
        "dashboard_section_revisions":{"birthday":12,"tts":12},
        "tts_enabled":enabled,"tts_last_disabled_revision":cut})
}

fn check(current: Value, records: &[Value], conflict: bool) {
    let source = GuildDocument::from_records([current.clone()]).unwrap();
    let id = source.guild_id;
    let mut store = Store::default();
    store.reconfirm_voice(id, source.clone()).unwrap();
    let replay = |store: Store| {
        assert_eq!(store.voice(id), Err(Error::Suspended));
        let mut restored: Store = from_slice(&to_vec(&store).unwrap()).unwrap();
        let cached = restored.observe(source.clone());
        if conflict {
            assert_eq!(cached, Err(Error::Suspended), "{records:?}");
            assert_eq!(restored.voice(id), Err(Error::Suspended));
            assert!(restored
                .reconfirm_voice(id, source.clone())
                .unwrap()
                .is_empty());
        } else {
            assert_eq!(cached, Ok(vec![]), "{records:?}");
        }
        assert_eq!(restored.voice(id), Ok(&source));
        assert!(restored.pending(id).is_empty());
    };
    // Algumas entradas falham antes de produzir um documento tipado.
    if let [raw] = records {
        if let Ok(doc) = from_value::<GuildDocument>(raw.clone()) {
            if doc.guild_id == id {
                let mut typed = store.clone();
                assert!(typed.observe(doc).is_err());
                replay(typed);
            }
        }
    }
    assert!(store.observe_records(id, records.iter().cloned()).is_err());
    replay(store);
}

#[test]
fn every_explicit_voice_field_can_contradict_the_confirmed_revision() {
    let mut other_stamp = image(true, 9);
    other_stamp["dashboard_section_revisions"]["tts"] = json!(11);
    for contradictory in [
        image(false, 9),
        image(true, 10),
        other_stamp,
        image(false, 12),
    ] {
        GuildDocument::from_records([contradictory.clone()]).unwrap();
        check(image(true, 9), &[contradictory], true);
    }
}

#[test]
fn invalid_documents_can_still_contain_a_conflicting_value_or_cut() {
    for field in ["tts_enabled", "tts_last_disabled_revision"] {
        let mut partial = image(false, 12);
        partial["dashboard_changed_sections"] = json!(["tts", "birthday"]);
        partial.as_object_mut().unwrap().remove(field);
        check(image(true, 9), &[partial.clone()], true);
        partial[field] = Value::Null;
        check(image(true, 9), &[partial], true);
    }
    let mut unreadable = image(false, 12);
    unreadable["dashboard_changed_sections"] = json!(["tts", "birthday"]);
    unreadable["dashboard_section_revisions"]["tts"] = json!("12");
    check(image(true, 9), &[unreadable], true);
}

#[test]
fn missing_or_unreadable_fields_alone_do_not_contradict_the_cache() {
    let current = image(false, 9);
    for field in [
        "tts_enabled",
        "tts_last_disabled_revision",
        "dashboard_section_revisions",
    ] {
        let mut partial = current.clone();
        partial.as_object_mut().unwrap().remove(field);
        check(current.clone(), &[partial.clone()], false);
        partial[field] = Value::Null;
        check(current.clone(), &[partial], false);
    }
}

#[test]
fn only_evidence_from_the_selected_guild_record_counts_in_a_rejected_batch() {
    let current = image(true, 9);
    let mut partial = current.clone();
    partial["tts_enabled"] = Value::Null;
    let mut legacy = image(false, 12);
    legacy.as_object_mut().unwrap().remove("type");
    for (field, value) in [
        ("type", json!("user")),
        ("user_id", json!(42)),
        ("guild_id", json!("123456789012345679")),
    ] {
        let mut unrelated = image(false, 12);
        unrelated[field] = value;
        check(current.clone(), &[unrelated.clone()], false);
        let mut mixed = [unrelated, legacy.clone()];
        for _ in 0..2 {
            check(current.clone(), &mixed, true);
            mixed.reverse();
        }
    }
    // O registro tipado com revisão própria exclui a contradição do legado.
    check(current, &[legacy, partial], false);
}

#[test]
fn a_preference_without_a_revision_is_not_an_explicit_contradiction() {
    let current = image(true, 0);
    let id = &current["guild_id"];
    let local = json!({"guild_id":id, "tts_enabled":false});
    let partial = json!({"type":"guild", "guild_id":id, "dashboard_revision":12,
        "dashboard_section_revisions":{"birthday":12}});
    let mut batch = [local, partial];
    for _ in 0..2 {
        // A conversão aplica uma preferência antiga. O registro da 12 não a declarou.
        assert!(
            !GuildDocument::from_records(batch.clone())
                .unwrap()
                .tts_enabled
        );
        check(current.clone(), &batch, false);
        batch.reverse();
    }
    let explicit = json!({"type":"guild", "guild_id":id,"dashboard_revision":12,
        "dashboard_section_revisions":{"birthday":12}, "tts_enabled":false});
    check(current, &[explicit], true);
}

#[test]
fn a_newer_partial_does_not_erase_an_earlier_conflict_or_require_one_by_itself() {
    let current = GuildDocument::from_records([image(true, 9)]).unwrap();
    let id = current.guild_id;
    let fresh = current.advance(12, "tts", Some(false)).unwrap();
    let mut partial = json!(fresh);
    partial.as_object_mut().unwrap().remove("tts_enabled");
    for position in [None, Some(0), Some(1)] {
        let mut store = Store::default();
        store.reconfirm_voice(id, current.clone()).unwrap();
        for step in 0..2 {
            if position == Some(step) {
                assert!(store.observe_records(id, [image(false, 12)]).is_err());
            }
            if step == 0 {
                assert!(store.observe_records(id, [partial.clone()]).is_err());
            }
            store = from_slice(&to_vec(&store).unwrap()).unwrap();
            assert_eq!(store.voice(id), Err(Error::Suspended));
        }
        let ordinary = store.observe(fresh.clone());
        let keys = if position.is_some() {
            assert_eq!(ordinary, Err(Error::Suspended));
            assert!(store.reconfirm_voice(id, current.clone()).is_err());
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert!(store.pending(id).is_empty());
            store.reconfirm_voice(id, fresh.clone()).unwrap()
        } else {
            ordinary.unwrap()
        };
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, 13);
        assert_eq!(store.voice(id), Ok(&fresh));
        assert!(store.observe(fresh.clone()).unwrap().is_empty());
        assert_eq!(store.pending(id), keys);
    }
}

#[test]
fn replaying_only_bot_changes_does_not_resolve_a_voice_conflict() {
    let current = GuildDocument::from_records([image(true, 9)]).unwrap();
    let id = current.guild_id;
    let mut store = Store::default();
    store.reconfirm_voice(id, current.clone()).unwrap();
    let mut local = current.clone();
    local.extra.insert("bot_prefix".into(), json!("!"));
    local
        .extra
        .insert("tts_voice_channel_id".into(), json!("411"));
    local
        .extra
        .insert("tts_voice_session_id".into(), json!("Y"));
    assert!(store.observe(local.clone()).unwrap().is_empty());
    assert_eq!(store.voice(id), Ok(&current));
    assert!(store.observe_records(id, [image(false, 12)]).is_err());
    assert_eq!(store.observe(local.clone()), Err(Error::Suspended));
    assert!(store.reconfirm_voice(id, local).is_err());
    assert!(store.pending(id).is_empty());
    assert!(store
        .reconfirm_voice(id, current.clone())
        .unwrap()
        .is_empty());
    assert_eq!(store.voice(id), Ok(&current));
}

#[test]
fn a_calendar_update_cannot_erase_an_explicit_zero_and_bypass_a_later_conflict() {
    let current = GuildDocument::from_records([image(true, 0)]).unwrap();
    let id = current.guild_id;
    let calendar = current.advance(12, "birthday", None).unwrap();
    let mut partial = json!(calendar);
    partial
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    let mut conflict = image(false, 13);
    conflict["dashboard_revision"] = json!(13);
    conflict["dashboard_changed_sections"] = json!(["birthday", "tts"]);
    conflict["dashboard_section_revisions"] = json!({"tts":13,"birthday":13});
    let conflict = GuildDocument::from_records([conflict]).unwrap();

    for typed in [false, true] {
        let mut store = Store::default();
        store.reconfirm_voice(id, current.clone()).unwrap();
        let first = if typed {
            store.observe(from_value(partial.clone()).unwrap())
        } else {
            store.observe_records(id, [partial.clone()])
        };
        assert_eq!(first, Err(Error::InvalidRevision));
        assert_eq!(store.get(id), Some(&current));
        assert!(store.pending(id).is_empty());
        // A 13 corrigida ainda é uma atualização comum de aniversário.
        assert_eq!(store.observe(calendar.clone()).unwrap().len(), 1);
        assert_eq!(store.observe(conflict.clone()), Err(Error::InvalidRevision));
        store = from_slice(&to_vec(&store).unwrap()).unwrap();
        assert_eq!(store.observe(calendar.clone()), Err(Error::Suspended));
        assert!(store
            .reconfirm_voice(id, calendar.clone())
            .unwrap()
            .is_empty());
    }
}

#[test]
fn late_records_need_an_explicit_current_tts_stamp_and_a_conflicting_value() {
    let current = GuildDocument::from_records([image(true, 9)]).unwrap();
    let id = current.guild_id;
    let calendar = current.advance(12, "birthday", None).unwrap();
    let mut initial = Store::default();
    initial.observe(current).unwrap();
    let keys = initial.observe(calendar.clone()).unwrap();
    let mut other = image(false, 11);
    other["dashboard_section_revisions"]["tts"] = json!(11);
    let mut missing = image(false, 12);
    missing["dashboard_section_revisions"]
        .as_object_mut()
        .unwrap()
        .remove("tts");
    for valid in [image(true, 9), other] {
        assert!(initial.observe_records(id, [valid]).unwrap().is_empty());
        assert_eq!(initial.voice(id), Ok(&calendar));
    }
    assert!(initial.observe_records(id, [missing]).is_err());
    assert_eq!(initial.voice(id), Ok(&calendar));
    let mut partial = image(false, 12);
    partial["tts_enabled"] = Value::Null;
    for duplicate in [image(true, 10), partial] {
        let mut store = initial.clone();
        assert!(store.observe_records(id, [duplicate]).is_err());
        assert_eq!(store.pending(id), keys);
        assert_eq!(store.voice(id), Err(Error::Suspended));
        assert_eq!(store.observe(calendar.clone()), Err(Error::Suspended));
        assert!(store
            .reconfirm_voice(id, calendar.clone())
            .unwrap()
            .is_empty());
        assert_eq!(store.voice(id), Ok(&calendar));
    }
}

#[test]
fn late_user_record_cannot_suspend_the_guild_with_the_same_section_stamp() {
    let current = GuildDocument::from_records([image(true, 9)]).unwrap();
    let id = current.guild_id;
    let calendar = current.advance(12, "birthday", None).unwrap();
    let mut store = Store::default();
    store.observe(calendar.clone()).unwrap();
    let mut profile = image(false, 12);
    profile["user_id"] = json!("123456789012345699");
    let typed = from_value::<GuildDocument>(profile).unwrap();
    assert!(store.observe(typed.clone()).unwrap().is_empty());
    let read = store.begin_bot_read(id).unwrap();
    assert_eq!(
        store.finish_bot_read(read, typed),
        Err(Error::InvalidRevision)
    );
    assert_eq!(store.voice(id), Ok(&calendar));
}
