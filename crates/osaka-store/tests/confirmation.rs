//! #44 · Uma referência histórica pode carregar preferências antes de autorizar voz.
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey, Store};
use serde_json::{from_slice, from_value, json, to_value, to_vec, Value};

const CUT: &str = "tts_last_disabled_revision";

fn id() -> GuildId {
    "411".parse().unwrap()
}

fn references() -> [Value; 4] {
    [
        Some(json!("guild")),
        None,
        Some(Value::Null),
        Some(json!("")),
    ]
    .map(|kind| {
        let mut raw = json!({
            "guild_id":411, "dashboard_revision":7, "dashboard_section_revisions":{"tts":7},
            "tts_enabled":true, "bot_prefix":"!", "gtts_prefix":null, "tts_prefix":"?",
            "tts_defaults":{"voice":"herdada","pitch":"+7Hz"}
        });
        if let Some(kind) = kind {
            raw["type"] = kind;
        }
        raw
    })
}

fn document(raw: &Value) -> GuildDocument {
    from_value(raw.clone()).unwrap()
}

fn restart(store: &Store) -> Store {
    from_slice(&to_vec(store).unwrap()).unwrap()
}

#[derive(Clone, Copy, Debug)]
enum Read {
    Typed,
    Records,
    Source,
}

const READS: [Read; 3] = [Read::Typed, Read::Records, Read::Source];

fn read(store: &mut Store, via: Read, raw: &Value) -> Result<Vec<ReceiptKey>, Error> {
    match via {
        Read::Typed => store.observe(document(raw)),
        Read::Records => store.observe_records(id(), [raw.clone()]),
        Read::Source => store.reconfirm_voice(id(), document(raw)),
    }
}

fn load(raw: &Value, via: Read) -> Store {
    let mut store = Store::default();
    assert!(read(&mut store, via, raw).unwrap().is_empty());
    assert_eq!(store.get(id()), Some(&document(raw)));
    store
}

#[test]
fn preferences_survive_but_only_positive_tts_needs_a_cut() {
    for raw in references() {
        for via in [Read::Typed, Read::Records] {
            for (stamps, needs_cut) in [
                (json!({"tts":7}), true),
                (json!({"tts":6,"birthday":7}), true),
                (json!({"tts":0,"birthday":7}), false),
                (json!({"birthday":7}), false),
            ] {
                let mut base = raw.clone();
                base["dashboard_section_revisions"] = stamps;
                let store = load(&base, via);
                for state in [&store, &restart(&store)] {
                    let saved = state.get(id()).unwrap();
                    assert_eq!(saved, &document(&base));
                    assert!(to_value(saved).unwrap().get(CUT).is_none());
                    if needs_cut {
                        assert_eq!(state.voice(id()), Err(Error::Suspended));
                    } else {
                        assert_eq!(state.voice(id()), Ok(saved));
                    }
                    assert!(state.pending(id()).is_empty());
                }
            }
        }
    }
}

#[test]
fn same_revision_persists_zero_or_a_historical_cut_without_receipts() {
    for raw in references() {
        for first in [Read::Typed, Read::Records] {
            let base = load(&raw, first);
            for cut in [0, 3] {
                let mut full = raw.clone();
                full[CUT] = json!(cut);
                let expected = document(&full);
                for via in READS {
                    for mut store in [base.clone(), restart(&base)] {
                        assert_eq!(read(&mut store, via, &full), Ok(vec![]), "{via:?} {full}");
                        assert_eq!(store.voice(id()), Ok(&expected));
                        let mut restored = restart(&store);
                        assert_eq!(restored.voice(id()), Ok(&expected));
                        assert_eq!(
                            to_value(restored.get(id()).unwrap()).unwrap().get(CUT),
                            Some(&json!(cut))
                        );
                        assert!(read(&mut restored, via, &full).unwrap().is_empty());
                        assert!(restored.pending(id()).is_empty());
                    }
                }
            }
        }
    }
}

#[test]
fn completion_cannot_rewrite_preferences_state_or_stamps() {
    let old = &references()[0];
    for via in READS {
        for cut in [0, 3] {
            let mut full = old.clone();
            full[CUT] = json!(cut);
            for (key, value) in [
                ("bot_prefix", Some(json!("?"))),
                ("gtts_prefix", None),
                (
                    "tts_defaults",
                    Some(json!({"voice":"outra","pitch":"+7Hz"})),
                ),
                ("tts_enabled", Some(json!(false))),
                ("tts_enabled", None),
                ("dashboard_changed_sections", Some(json!(["tts"]))),
                (
                    "dashboard_section_revisions",
                    Some(json!({"tts":7,"birthday":7})),
                ),
            ] {
                let mut store = load(old, Read::Records);
                let mut wrong = full.clone();
                if let Some(value) = value {
                    wrong[key] = value;
                } else {
                    wrong.as_object_mut().unwrap().remove(key).unwrap();
                }
                assert_eq!(
                    read(&mut store, via, &wrong),
                    Err(Error::InvalidRevision),
                    "{via:?} {key}"
                );
                let mut restored = restart(&store);
                assert_eq!(restored.get(id()), Some(&document(old)));
                assert_eq!(restored.voice(id()), Err(Error::Suspended));
                assert!(read(&mut restored, Read::Source, &full).unwrap().is_empty());
                assert_eq!(restored.voice(id()), Ok(&document(&full)));
                assert!(restored.pending(id()).is_empty());
            }
        }
    }
}

#[test]
fn a_partial_confirmation_or_bot_refresh_cannot_unlock_voice() {
    for mut raw in references() {
        let mut store = load(&raw, Read::Records);
        let request = store.begin_bot_read(id()).unwrap();
        raw["bot_prefix"] = json!("#");
        store.finish_bot_read(request, document(&raw)).unwrap();
        assert_eq!(store.get(id()), Some(&document(&raw)));
        assert_eq!(store.voice(id()), Err(Error::Suspended));
        assert_eq!(
            read(&mut store, Read::Source, &raw),
            Err(Error::InvalidRevision)
        );
        let mut restored = restart(&store);
        raw[CUT] = json!(3);
        assert_eq!(
            read(&mut restored, Read::Records, &raw),
            Err(Error::Suspended)
        );
        assert!(read(&mut restored, Read::Source, &raw).unwrap().is_empty());
        assert_eq!(restored.voice(id()), Ok(&document(&raw)));
    }
}

#[test]
fn a_confirmed_mark_can_neither_change_nor_disappear() {
    let missing = &references()[0];
    for cut in [0, 3] {
        let mut full = missing.clone();
        full[CUT] = json!(cut);
        let mut changed = full.clone();
        changed[CUT] = json!(3 - cut);
        for via in READS {
            for wrong in [&changed, missing] {
                let mut store = load(&full, Read::Typed);
                assert_eq!(read(&mut store, via, wrong), Err(Error::InvalidRevision));
                let mut restored = restart(&store);
                assert_eq!(restored.get(id()), Some(&document(&full)));
                assert_eq!(restored.voice(id()), Err(Error::Suspended));
                assert!(read(&mut restored, Read::Source, &full).unwrap().is_empty());
                assert_eq!(restored.voice(id()), Ok(&document(&full)));
            }
        }
    }
}

#[test]
fn reenable_after_a_real_disable_preserves_the_lost_receipt() {
    let unknown = &references()[0];
    let mut store = load(unknown, Read::Records);
    let eight = document(unknown).advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let off = store.observe(eight).unwrap();
    assert_eq!(off.len(), 1);
    assert_eq!((off[0].section.as_str(), off[0].revision), ("tts", 8));
    assert_eq!(store.apply(&off[0], |_| 2), Ok(2));
    let mut restored = restart(&store);
    let on = restored.reconfirm_voice(id(), nine.clone()).unwrap();
    assert_eq!(on.len(), 1);
    assert_eq!((on[0].section.as_str(), on[0].revision), ("tts", 9));
    assert_eq!(restored.voice(id()), Ok(&nine));
    assert!(nine.tts_enabled);
    assert_eq!(nine.tts_last_disabled_revision, 8);
    assert!(restored.observe(nine).unwrap().is_empty());
    assert_eq!(restored.pending(id()), [off[0].clone(), on[0].clone()]);
    assert_eq!(restored.apply(&off[0], |_| panic!("corte repetido")), Ok(2));
    restored.confirm(&off[0]).unwrap();
    assert_eq!(restored.apply(&on[0], |_| 0), Ok(0));
    restored.confirm(&on[0]).unwrap();
    assert!(restored.pending(id()).is_empty());
}

#[test]
fn completing_tts_seven_at_eight_preserves_the_calendar_receipt() {
    let seven = &references()[0];
    let eight = document(seven).advance(7, "birthday", None).unwrap();
    for cut in [0, 3] {
        let mut store = load(seven, Read::Records);
        let keys = store.observe(eight.clone()).unwrap();
        assert_eq!(keys.len(), 1);
        let key = &keys[0];
        assert_eq!((key.section.as_str(), key.revision), ("birthday", 8));
        assert_eq!(store.voice(id()), Err(Error::Suspended));

        let mut full = to_value(&eight).unwrap();
        full[CUT] = json!(cut);
        let mut restored = restart(&store);
        assert!(read(&mut restored, Read::Source, &full).unwrap().is_empty());
        assert_eq!(restored.voice(id()), Ok(&document(&full)));
        assert_eq!(restored.pending(id()), keys);
        assert_eq!(restored.apply(key, |_| 1), Ok(1));
        let mut again = restart(&restored);
        assert!(read(&mut again, Read::Records, &full).unwrap().is_empty());
        assert_eq!(again.apply(key, |_| panic!("aniversário repetido")), Ok(1));
        again.confirm(key).unwrap();
        assert!(again.pending(id()).is_empty());
    }
}

#[test]
fn a_newer_snapshot_can_supply_history_but_cannot_invent_a_past_change() {
    let old = &references()[0];
    for next in [json!({"tts":7,"birthday":8}), json!({"tts":8})] {
        for cut in [0, 3, 7] {
            let mut store = load(old, Read::Records);
            let mut full = old.clone();
            full["dashboard_revision"] = json!(8);
            full["dashboard_section_revisions"] = next.clone();
            full[CUT] = json!(cut);
            let result = read(&mut store, Read::Source, &full);
            if cut == 7 {
                // A 7 já era conhecida como ligada.
                assert_eq!(result, Err(Error::InvalidRevision));
                assert_eq!(store.voice(id()), Err(Error::Suspended));
                assert_eq!(store.get(id()), Some(&document(old)));
            } else {
                let keys = result.unwrap();
                assert_eq!(keys.len(), 1);
                assert_eq!(keys[0].revision, 8);
                assert_eq!(store.voice(id()), Ok(&document(&full)));
            }
        }
    }
}

#[test]
fn a_typed_edit_cannot_invent_a_confirmed_mark_after_restart() {
    for shadow in [false, true] {
        let mut doc = document(&references()[0]);
        if shadow {
            doc.extra.insert(CUT.into(), json!(3));
        } else {
            doc.tts_last_disabled_revision = 3;
        }
        let mut store = Store::default();
        assert_eq!(store.observe(doc), Err(Error::InvalidRevision));
        let restored = restart(&store);
        assert_eq!(restored.voice(id()), Err(Error::Suspended));
        assert!(restored.get(id()).is_none());
        assert!(restored.pending(id()).is_empty());
    }
}

#[test]
fn extra_preferences_cannot_replace_fields_of_the_serialized_record() {
    let mut raw = references()[0].clone();
    raw["dashboard_section_revisions"] = json!({"tts":6,"birthday":7});
    for (field, value) in [
        ("dashboard_section_revisions", json!({"birthday":7})),
        ("guild_id", json!(123)),
        ("dashboard_revision", json!(8)),
        ("dashboard_changed_sections", json!(["tts"])),
        ("tts_enabled", json!(false)),
        (CUT, json!(0)),
    ] {
        let mut doc = document(&raw);
        doc.extra.insert(field.into(), value);
        let mut store = Store::default();
        assert_eq!(store.observe(doc), Err(Error::InvalidRevision), "{field}");
        let restored = restart(&store);
        assert_eq!(restored.voice(id()), Err(Error::Suspended));
        assert!(restored.get(id()).is_none());
    }
}
