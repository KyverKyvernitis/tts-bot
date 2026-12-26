//! #44. A origem dos carimbos é indivisível, mesmo com preferências em dois documentos.
use osaka_store::{Error, GuildDocument, Store};
use serde_json::{from_value, json, to_value, Value};

const GUILD: u64 = 123_456_789_012_345_678;

fn legacies() -> impl Iterator<Item = Value> {
    [None, Some(Value::Null), Some(json!(""))]
        .into_iter()
        .flat_map(|kind| {
            let mut doc = json!({"guild_id": GUILD.to_string()});
            if let Some(kind) = kind {
                doc["type"] = kind;
            }
            let mut with_null = doc.clone();
            with_null["user_id"] = Value::Null;
            [doc, with_null]
        })
}

fn both(a: Value, b: Value) -> [[Value; 2]; 2] {
    [[a.clone(), b.clone()], [b, a]]
}

fn stamp(doc: &mut Value) {
    doc["dashboard_revision"] = json!(8);
    doc["dashboard_changed_sections"] = json!(["tts"]);
    doc["dashboard_section_revisions"] = json!({"tts": 8});
    doc["tts_enabled"] = json!(false);
    doc["tts_last_disabled_revision"] = json!(8);
}

#[test]
fn top_level_precedence_preserves_unknown_values_and_missing_cut() {
    let typed = json!({"type":"guild", "guild_id": GUILD, "replace":{"b":2}, "nullable":null});
    for mut legacy in legacies() {
        legacy["replace"] = json!({"a":1});
        legacy["nullable"] = json!("old");
        legacy["future"] = json!([null, {"exact": u64::MAX, "nested":[true, false]}]);
        legacy["tts_enabled"] = json!(false);
        for records in both(legacy.clone(), typed.clone()) {
            let doc = GuildDocument::from_records(records).unwrap();
            assert!(!doc.tts_enabled);
            let wire = to_value(&doc).unwrap();
            assert_eq!(wire["guild_id"], GUILD);
            assert_eq!(wire["replace"], typed["replace"]);
            assert_eq!(wire.get("nullable"), Some(&Value::Null));
            assert_eq!(wire["future"], legacy["future"]);
            assert_eq!(wire.get("user_id"), legacy.get("user_id"));
            assert!(wire.get("tts_last_disabled_revision").is_none());
            assert_eq!(from_value::<GuildDocument>(wire).unwrap(), doc);
        }
    }
}

#[test]
fn versioned_source_owns_tts_even_when_a_different_record_supplies_preferences() {
    for legacy in legacies() {
        for typed_owner in [false, true] {
            let mut old = legacy.clone();
            let mut typed = json!({"type":"guild", "guild_id": GUILD, "bot_prefix":"!"});
            let (source, other) = if typed_owner {
                (&mut typed, &mut old)
            } else {
                (&mut old, &mut typed)
            };
            stamp(source);
            if typed_owner {
                other["dashboard_revision"] = json!(99);
            }
            other["dashboard_changed_sections"] = json!(["birthday"]);
            other["dashboard_section_revisions"] = json!({"birthday":99});
            other["tts_enabled"] = json!(true);
            other["tts_last_disabled_revision"] = json!(0);
            old["tts_prefix"] = json!("?");
            for records in both(old, typed) {
                let doc = GuildDocument::from_records(records).unwrap();
                assert_eq!((doc.dashboard_revision, doc.tts_revision()), (8, 8));
                assert_eq!(doc.dashboard_changed_sections, ["tts"]);
                assert_eq!(doc.dashboard_section_revisions.len(), 1);
                assert_eq!(
                    (doc.tts_enabled, doc.tts_last_disabled_revision),
                    (false, 8)
                );
                assert_eq!(doc.bot_prefix(), "!");
                assert_eq!(doc.extra["tts_prefix"], "?");
            }
        }
    }
}

#[test]
fn preference_only_record_cannot_fill_a_missing_or_null_voice_field() {
    for legacy in legacies() {
        for typed_owner in [false, true] {
            for field in ["tts_enabled", "tts_last_disabled_revision"] {
                let mut old = legacy.clone();
                let mut typed = json!({"type":"guild", "guild_id":GUILD});
                let (source, other) = if typed_owner {
                    (&mut typed, &mut old)
                } else {
                    (&mut old, &mut typed)
                };
                stamp(source);
                other[field] = source.as_object_mut().unwrap().remove(field).unwrap();
                for records in both(source.clone(), other.clone()) {
                    assert_eq!(
                        GuildDocument::from_records(records),
                        Err(Error::InvalidRevision)
                    );
                }
                source[field] = Value::Null;
                for records in both(source.clone(), other.clone()) {
                    assert_eq!(
                        GuildDocument::from_records(records),
                        Err(Error::InvalidDocument)
                    );
                }
            }
        }
    }
}

#[test]
fn a_deserialized_legacy_document_is_valid_for_store_write_and_bot_refresh() {
    for mut record in legacies() {
        stamp(&mut record);
        record["future"] = json!({"voice":null});
        let old: GuildDocument = from_value(record.clone()).unwrap();
        let id = old.guild_id;
        let mut store = Store::default();
        store.observe(old.clone()).unwrap();
        let mut fresh = old.advance(8, "tts", Some(true)).unwrap();
        assert_eq!(store.observe(fresh.clone()).unwrap().len(), 1);
        let read = store.begin_bot_read(id).unwrap();
        fresh.extra.insert("bot_prefix".into(), json!("!"));
        store.finish_bot_read(read, fresh.clone()).unwrap();
        assert_eq!(store.voice(id), Ok(&fresh));
        assert_eq!(to_value(&fresh).unwrap()["future"], record["future"]);
        assert_eq!(fresh.tts_last_disabled_revision, 8);
    }
}

#[test]
fn conflicting_untyped_preferences_never_depend_on_cursor_order() {
    for mut first in legacies() {
        first["atts_prefix"] = json!("?");
        for mut second in legacies() {
            second["atts_prefix"] = json!("!");
            for records in both(first.clone(), second) {
                assert_eq!(
                    GuildDocument::from_records(records),
                    Err(Error::InvalidDocument)
                );
            }
        }
    }
}

#[test]
fn a_rejected_batch_retains_only_the_versioned_sources_cut_after_restart() {
    for legacy in legacies() {
        for typed_owner in [false, true] {
            let mut old = legacy.clone();
            let mut typed = json!({"type":"guild", "guild_id":GUILD, "bot_prefix":"!"});
            let (source, other) = if typed_owner {
                (&mut typed, &mut old)
            } else {
                (&mut old, &mut typed)
            };
            stamp(source);
            source["dashboard_changed_sections"] = json!(["tts", "birthday"]);
            if typed_owner {
                other["dashboard_revision"] = json!(99);
            }
            other["tts_last_disabled_revision"] = json!(0);
            other["tts_enabled"] = json!(true);
            for records in both(old, typed) {
                let mut store = Store::default();
                let id = GUILD.to_string().parse().unwrap();
                let seven = json!({"type":"guild", "guild_id":id, "dashboard_revision":7,
                    "dashboard_section_revisions":{"tts":7}, "tts_enabled":true,
                    "tts_last_disabled_revision":0});
                store.observe_records(id, [seven]).unwrap();
                assert!(store.observe_records(id, records).is_err());
                let mut store: Store = from_value(to_value(store).unwrap()).unwrap();
                let mut nine = json!({"type":"guild", "guild_id":id, "dashboard_revision":9,
                    "dashboard_section_revisions":{"tts":9,"birthday":8}, "tts_enabled":true,
                    "tts_last_disabled_revision":0});
                assert_eq!(
                    store.observe_records(id, [nine.clone()]),
                    Err(Error::InvalidRevision)
                );
                assert_eq!(store.voice(id), Err(Error::Suspended));
                assert!(store.pending(id).is_empty());
                nine["tts_last_disabled_revision"] = json!(8);
                assert_eq!(store.observe_records(id, [nine]).unwrap().len(), 2);
                assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 8);
            }
        }
    }
}

#[test]
fn malformed_identities_cannot_supply_a_guild_or_its_stamps() {
    for (key, invalid) in [
        (
            "type",
            vec![
                json!(" "),
                json!("user"),
                json!(0),
                json!(false),
                json!([null]),
                json!(["guild"]),
                json!([""]),
            ],
        ),
        (
            "user_id",
            vec![json!(0), json!(false), json!(""), json!(7), json!([null])],
        ),
        (
            "guild_id",
            vec![json!([GUILD]), json!(0), json!(null), json!("01")],
        ),
    ] {
        for value in invalid {
            let mut invalid = json!({"guild_id":GUILD,"type":null,"user_id":null});
            stamp(&mut invalid);
            invalid[key] = value;
            assert!(GuildDocument::from_records([invalid.clone()]).is_err());
            let seven = json!({"guild_id":GUILD,"type":"guild","dashboard_revision":7});
            let doc = GuildDocument::from_records([seven.clone()]).unwrap();
            let id = doc.guild_id;
            for records in both(seven, invalid) {
                let mut store = Store::default();
                store.observe(doc.clone()).unwrap();
                assert!(store.observe_records(id, records).is_err());
                assert!(store.observe(doc.clone()).unwrap().is_empty());
                assert_eq!(store.voice(id), Ok(&doc));
                assert!(store.pending(id).is_empty());
            }
        }
    }
}

#[test]
fn a_profile_from_another_guild_cannot_suspend_or_advance_either_guild() {
    let a = GuildDocument::from_records([json!({"guild_id":1,"dashboard_revision":7})]).unwrap();
    let b =
        GuildDocument::from_records([json!({"guild_id":GUILD,"dashboard_revision":7})]).unwrap();
    let mut store = Store::default();
    for doc in [&a, &b] {
        store.observe(doc.clone()).unwrap();
    }
    for mut profile in legacies().chain([json!({"type":"guild","guild_id":GUILD})]) {
        stamp(&mut profile);
        profile["user_id"] = json!(7);
        let mut typed = profile.clone();
        typed["type"] = json!("user");
        typed.as_object_mut().unwrap().remove("user_id");
        for records in [
            vec![profile.clone()],
            vec![typed.clone()],
            vec![typed, profile],
        ] {
            assert_eq!(
                store.observe_records(a.guild_id, records),
                Err(Error::NotGuild)
            );
            for doc in [&a, &b] {
                assert_eq!(store.voice(doc.guild_id), Ok(doc));
                assert!(store.pending(doc.guild_id).is_empty());
            }
        }
    }
}

#[test]
fn unannounced_legacy_baseline_never_borrows_an_explicit_zero() {
    for mut legacy in legacies() {
        stamp(&mut legacy);
        legacy
            .as_object_mut()
            .unwrap()
            .remove("tts_last_disabled_revision");
        legacy
            .as_object_mut()
            .unwrap()
            .remove("dashboard_changed_sections");
        let preferences = json!({"guild_id":GUILD,"type":"guild","tts_last_disabled_revision":0});
        for records in both(legacy, preferences) {
            // Uma primeira referência antiga pode não ter a marca. Não serve
            // como confirmação de voz nem para avançar uma imagem anterior.
            let doc = GuildDocument::from_records(records.clone()).unwrap();
            let id = doc.guild_id;
            assert!(to_value(&doc)
                .unwrap()
                .get("tts_last_disabled_revision")
                .is_none());
            let mut store = Store::default();
            assert_eq!(store.reconfirm_voice(id, doc), Err(Error::InvalidRevision));
            let mut store = Store::default();
            store
                .observe_records(id, [json!({"guild_id":id,"dashboard_revision":7})])
                .unwrap();
            assert_eq!(
                store.observe_records(id, records),
                Err(Error::InvalidRevision)
            );
            assert_eq!(store.voice(id), Err(Error::Suspended));
        }
    }
}

#[test]
fn a_tts_write_cannot_turn_unknown_history_into_a_zero_cut() {
    for mut legacy in legacies() {
        stamp(&mut legacy);
        legacy
            .as_object_mut()
            .unwrap()
            .remove("tts_last_disabled_revision");
        legacy
            .as_object_mut()
            .unwrap()
            .remove("dashboard_changed_sections");
        for enabled in [true, false] {
            legacy["tts_enabled"] = json!(enabled);
            let doc = GuildDocument::from_records([legacy.clone()]).unwrap();
            for next in [None, Some(true), Some(false)] {
                let written = doc.advance(8, "tts", next);
                if enabled && next == Some(false) {
                    assert_eq!(written.unwrap().tts_last_disabled_revision, 9);
                } else {
                    assert_eq!(written, Err(Error::InvalidRevision));
                }
            }
        }
    }
}

#[test]
fn an_unrelated_calendar_record_cannot_make_an_explicit_zero_look_missing() {
    let base = json!({"type":"guild","guild_id":1,"dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},"tts_enabled":true,"tts_last_disabled_revision":0});
    let old = GuildDocument::from_records([base]).unwrap();
    let id = old.guild_id;
    let owner = json!({"type":"guild","guild_id":id,"dashboard_revision":null});
    let voice = json!({"type":"","guild_id":id,"dashboard_revision":8,
        "dashboard_section_revisions":{"tts":8},"tts_enabled":true,"tts_last_disabled_revision":0});
    let calendar = json!({"type":null,"guild_id":id,"dashboard_revision":9,
        "dashboard_section_revisions":{"birthday":9}});
    for [first, second] in both(voice, calendar) {
        let mut batch = [owner.clone(), first, second];
        for _ in 0..3 {
            let mut store = Store::default();
            store.observe(old.clone()).unwrap();
            assert!(store.observe_records(id, batch.clone()).is_err());
            assert!(store.observe(old.clone()).unwrap().is_empty());
            assert_eq!(store.voice(id), Ok(&old));
            assert!(store.pending(id).is_empty());
            batch.rotate_left(1);
        }
    }
}
