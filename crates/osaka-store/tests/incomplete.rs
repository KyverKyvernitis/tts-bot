//! As falhas de leitura são injetadas nas imagens entregues ao leitor.

use osaka_store::{Error, GuildDocument, Store};
use serde_json::{json, to_value, Value};

const GUILD: &str = "123456789012345678";
const CONTROL: &str = "123456789012345679";

fn baseline(sections: Value) -> (Store, GuildDocument, GuildDocument) {
    let seven = GuildDocument::from_records([json!({
        "guild_id": GUILD, "dashboard_revision": 7, "tts_enabled": true,
        "dashboard_section_revisions": sections
    })])
    .unwrap();
    let control = GuildDocument::from_records([json!({
        "guild_id": CONTROL, "dashboard_revision": 7, "bot_prefix": "?"
    })])
    .unwrap();
    let mut store = Store::default();
    for doc in [&seven, &control] {
        assert!(store.observe(doc.clone()).unwrap().is_empty());
    }
    (store, seven, control)
}

fn restart(store: &Store) -> Store {
    serde_json::from_slice(&serde_json::to_vec(store).unwrap()).unwrap()
}

fn assert_control(store: &Store, control: &GuildDocument) {
    assert_eq!(store.voice(control.guild_id), Ok(control));
    assert!(store.pending(control.guild_id).is_empty());
}

fn assert_suspended(store: &Store, seven: &GuildDocument, control: &GuildDocument) {
    assert_eq!(store.get(seven.guild_id), Some(seven));
    assert_eq!(store.voice(seven.guild_id), Err(Error::Suspended));
    assert!(store.pending(seven.guild_id).is_empty());
    assert_control(store, control);
}

#[test]
fn a_partial_batch_cannot_consume_the_calendar_revision() {
    for with_tts in [false, true] {
        let (mut store, seven, control) = baseline(json!({}));
        let id = seven.guild_id;
        let mut eight = seven.advance(7, "general", None).unwrap();
        eight.dashboard_changed_sections.push("birthday".into());
        if with_tts {
            eight.dashboard_changed_sections.push("tts".into());
            eight.dashboard_section_revisions.insert("tts".into(), 8);
            eight.tts_enabled = false;
            eight.tts_last_disabled_revision = 8;
        }
        // A seção foi anunciada, mas só as demais têm a revisão nova.
        let partial = to_value(&eight).unwrap();
        assert!(store.observe_records(id, [partial.clone()]).is_err());
        assert_suspended(&store, &seven, &control);
        let mut stale = partial.clone();
        stale["dashboard_section_revisions"]["birthday"] = json!(7);
        assert!(store.observe_records(id, [stale]).is_err());
        assert_suspended(&store, &seven, &control);

        let mut fixed = partial;
        fixed["dashboard_section_revisions"]["birthday"] = json!(8);
        let keys = store.observe_records(id, [fixed.clone()]).unwrap();
        let mut effects = Vec::new();
        for key in &keys {
            assert_eq!((key.guild_id, key.revision), (id, 8));
            store
                .apply(key, |_| {
                    effects.push(key.section.as_str());
                    1
                })
                .unwrap();
            store.confirm(key).unwrap();
        }
        effects.sort_unstable();
        let expected = if with_tts {
            vec!["birthday", "general", "tts"]
        } else {
            vec!["birthday", "general"]
        };
        assert_eq!(effects, expected);
        assert!(store.observe_records(id, [fixed]).unwrap().is_empty());
        for key in &keys {
            assert_eq!(store.apply(key, |_| panic!("efeito repetido")), Ok(1));
        }
        assert_eq!(store.voice(id).unwrap().dashboard_revision, 8);
        assert!(store.pending(id).is_empty());
        assert_control(&store, &control);
    }
}

#[test]
fn a_cut_seen_in_an_incomplete_batch_must_be_reconciled_before_resuming() {
    for raw in [true, false] {
        let (mut store, seven, control) = baseline(json!({"tts": 7}));
        let id = seven.guild_id;
        let partial = json!({
            "type": "guild", "guild_id": id, "dashboard_revision": 8,
            "dashboard_changed_sections": ["tts", "general", "birthday"],
            "dashboard_section_revisions": {"tts": 8, "general": 8},
            "tts_enabled": false, "tts_last_disabled_revision": 8
        });
        let read = if raw {
            store.observe_records(id, [partial])
        } else {
            store.observe(serde_json::from_value(partial).unwrap())
        };
        assert_eq!(read, Err(Error::InvalidRevision));
        assert_suspended(&store, &seven, &control);

        let mut nine = json!({
            "type": "guild", "guild_id": id, "dashboard_revision": 9,
            "dashboard_changed_sections": ["tts"],
            "dashboard_section_revisions": {"tts": 9, "general": 8, "birthday": 8},
            "tts_enabled": true, "tts_last_disabled_revision": 0
        });
        for _ in 0..2 {
            store = restart(&store);
            assert_eq!(
                store.observe_records(id, [nine.clone()]),
                Err(Error::InvalidRevision)
            );
            assert_suspended(&store, &seven, &control);
        }
        nine["tts_last_disabled_revision"] = json!(8);
        let keys = store.observe_records(id, [nine.clone()]).unwrap();
        assert_eq!(keys.len(), 3);
        assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 8);
        assert!(store.observe_records(id, [nine]).unwrap().is_empty());
        assert_eq!(store.pending(id), keys);
        assert_control(&store, &control);
    }
}

#[test]
fn an_older_partial_cannot_overwrite_a_more_recent_explicit_cut() {
    let (mut store, seven, control) = baseline(json!({"tts": 7}));
    let id = seven.guild_id;
    // As duas parciais indicam que houve desligamento e religamento.
    for revision in [11, 9] {
        let partial = json!({
            "type": "guild", "guild_id": id, "dashboard_revision": revision,
            "dashboard_changed_sections": ["tts", "birthday"],
            "dashboard_section_revisions": {"tts": revision},
            "tts_enabled": true, "tts_last_disabled_revision": revision - 1
        });
        assert_eq!(
            store.observe_records(id, [partial]),
            Err(Error::InvalidRevision)
        );
        store = restart(&store);
    }
    let mut repaired = json!({
        "type": "guild", "guild_id": id, "dashboard_revision": 11,
        "dashboard_changed_sections": ["tts", "birthday"],
        "dashboard_section_revisions": {"tts": 11, "birthday": 11},
        "tts_enabled": true, "tts_last_disabled_revision": 8
    });
    assert_eq!(
        store.observe_records(id, [repaired.clone()]),
        Err(Error::InvalidRevision)
    );
    assert_suspended(&store, &seven, &control);
    repaired["tts_last_disabled_revision"] = json!(10);
    assert_eq!(store.observe_records(id, [repaired]).unwrap().len(), 2);
    assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 10);
}

#[test]
fn first_coherent_snapshot_after_a_failed_load_creates_no_old_effects() {
    let id = GUILD.parse().unwrap();
    let mut store = Store::default();
    let mut first = json!({
        "type": "guild", "guild_id": id, "dashboard_revision": 9,
        "dashboard_changed_sections": ["tts"],
        "dashboard_section_revisions": {"tts": 9}, "tts_enabled": true
    });
    assert_eq!(
        store.observe_records(id, [first.clone()]),
        Err(Error::InvalidRevision)
    );
    let mut store = restart(&store);
    first["dashboard_revision"] = json!(10);
    first["dashboard_section_revisions"]["birthday"] = json!(10);
    first["dashboard_changed_sections"] = json!(["birthday"]);
    assert_eq!(
        store.observe_records(id, [first.clone()]),
        Err(Error::InvalidRevision)
    );
    assert_eq!(store.voice(id), Err(Error::Suspended));
    assert!(store.get(id).is_none());
    first["tts_last_disabled_revision"] = json!(8);
    assert!(store.observe_records(id, [first]).unwrap().is_empty());
    assert_eq!(store.voice(id).unwrap().tts_revision(), 9);
    assert!(store.pending(id).is_empty());
}

#[test]
fn impossible_or_foreign_marks_do_not_force_a_cut_on_a_clean_repair() {
    // Sem marca plausível, nem o carimbo futuro nem a outra guilda exigem corte.
    for (enabled, stamp, cut) in [(true, 8, 8), (false, 8, 9), (false, 99, 0)] {
        let (mut store, seven, control) = baseline(json!({"tts": 7}));
        let id = seven.guild_id;
        let partial = json!({
            "type": "guild", "guild_id": id, "dashboard_revision": 8,
            "dashboard_changed_sections": ["tts", "birthday"],
            "dashboard_section_revisions": {"tts": stamp},
            "tts_enabled": enabled, "tts_last_disabled_revision": cut
        });
        let mut foreign = partial.clone();
        foreign["guild_id"] = json!(control.guild_id);
        foreign["dashboard_section_revisions"]["tts"] = json!(8);
        foreign["tts_enabled"] = json!(false);
        foreign["tts_last_disabled_revision"] = json!(8);
        assert!(store.observe_records(id, [foreign, partial]).is_err());
        let mut store = restart(&store);
        assert_suspended(&store, &seven, &control);
        let clean = json!({
            "type": "guild", "guild_id": id, "dashboard_revision": 8,
            "dashboard_changed_sections": ["tts", "birthday"],
            "dashboard_section_revisions": {"tts": 8, "birthday": 8},
            "tts_enabled": true, "tts_last_disabled_revision": 0
        });
        assert_eq!(store.observe_records(id, [clean]).unwrap().len(), 2);
        assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 0);
        assert_control(&store, &control);
    }
}

#[test]
fn missing_cut_in_serialized_nine_blocks_voice_until_the_same_nine_is_repaired() {
    let (mut store, seven, control) = baseline(json!({"tts": 7}));
    let id = seven.guild_id;
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let complete = to_value(&nine).unwrap();
    let mut incomplete = complete.clone();
    let removed = incomplete
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    assert_eq!(removed, Some(json!(8)));
    assert!(store.observe_records(id, [incomplete]).is_err());
    assert_suspended(&store, &seven, &control);

    // A cópia local de 7 continua útil para diagnóstico, mas é velha para voz.
    let mut store = restart(&store);
    assert_suspended(&store, &seven, &control);
    assert!(store.observe(seven.clone()).unwrap().is_empty());
    assert_suspended(&store, &seven, &control);
    let keys = store.observe_records(id, [complete.clone()]).unwrap();
    assert_eq!(keys.len(), 1);
    let key = &keys[0];
    assert_eq!(
        (key.guild_id, key.section.as_str(), key.revision),
        (id, "tts", 9)
    );
    assert_eq!(store.voice(id), Ok(&nine));

    // Consumidor de teste. A reserva B e a pendência C são anteriores ao corte.
    let mut tokens = vec![("B", 7), ("C", 7), ("D", 9)];
    let count = store.apply(key, |doc| {
        assert!(doc.tts_enabled);
        assert_eq!(doc.tts_last_disabled_revision, 8);
        let before = tokens.len();
        tokens.retain(|&(_, revision)| revision >= doc.tts_last_disabled_revision);
        before - tokens.len()
    });
    assert_eq!(count, Ok(2));
    assert_eq!(tokens, [("D", 9)]);

    // Reinício depois da aplicação e antes da confirmação da resposta.
    let mut recovered = restart(&store);
    assert_eq!(recovered.pending(id), keys);
    assert!(recovered
        .observe_records(id, [complete])
        .unwrap()
        .is_empty());
    assert_eq!(recovered.apply(key, |_| panic!("segundo corte")), Ok(2));
    recovered.confirm(key).unwrap();
    assert!(recovered.pending(id).is_empty());
    assert_control(&recovered, &control);
}

#[test]
fn direct_deserialization_distinguishes_an_absent_marker_from_an_explicit_zero() {
    let (mut store, seven, control) = baseline(json!({"tts": 7}));
    let id = seven.guild_id;
    assert_suspended(&store, &seven, &control);
    let mut wire = json!({
        "guild_id": GUILD, "dashboard_revision": 9, "tts_enabled": true,
        "dashboard_section_revisions": {"tts": 9}
    });
    let partial: GuildDocument = serde_json::from_value(wire.clone()).unwrap();
    assert!(to_value(&partial)
        .unwrap()
        .get("tts_last_disabled_revision")
        .is_none());
    assert_eq!(store.observe(partial), Err(Error::InvalidRevision));
    assert_suspended(&store, &seven, &control);

    wire["tts_last_disabled_revision"] = json!(0);
    let complete = serde_json::from_value(wire).unwrap();
    let keys = store.observe(complete).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!(store.voice(id).unwrap().tts_revision(), 9);
    assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 0);
}

#[test]
fn a_rejected_record_cannot_hide_the_latest_revision_or_borrow_another_guilds() {
    for invalid in [
        json!({"type": "user", "guild_id": GUILD, "user_id": 42}),
        json!({"type": "user", "guild_id": CONTROL, "user_id": 42, "dashboard_revision": 99}),
    ] {
        for invalid_first in [true, false] {
            let (mut store, seven, control) = baseline(json!({"tts": 7}));
            let id = seven.guild_id;
            let eight = seven.advance(7, "tts", Some(false)).unwrap();
            let nine = eight.advance(8, "tts", Some(true)).unwrap();
            let mut partial = to_value(&nine).unwrap();
            partial
                .as_object_mut()
                .unwrap()
                .remove("tts_last_disabled_revision");
            let mut records = [invalid.clone(), partial];
            if !invalid_first {
                records.reverse();
            }
            assert!(store.observe_records(id, records).is_err());
            assert_suspended(&store, &seven, &control);
            // A revisão de reconciliação é 9, mesmo que o perfil venha primeiro.
            assert!(store.observe(seven.clone()).unwrap().is_empty());
            assert_suspended(&store, &seven, &control);
            assert_eq!(store.observe(nine.clone()).unwrap().len(), 1);
            assert_eq!(store.voice(id), Ok(&nine));
            assert_control(&store, &control);
        }
    }
}

#[test]
fn legacy_preferences_cannot_fill_a_hole_in_a_new_tts_revision() {
    for missing in ["tts_enabled", "tts_last_disabled_revision"] {
        let (mut store, seven, control) = baseline(json!({"tts": 7}));
        let id = seven.guild_id;
        let eight = seven.advance(7, "tts", Some(false)).unwrap();
        let nine = eight.advance(8, "tts", Some(true)).unwrap();
        let legacy = json!({"guild_id": id, "tts_enabled": false, "tts_last_disabled_revision": 0});
        let mut partial = to_value(&nine).unwrap();
        assert!(partial.as_object_mut().unwrap().remove(missing).is_some());
        assert!(
            store
                .observe_records(id, [legacy.clone(), partial])
                .is_err(),
            "{missing}"
        );
        assert_suspended(&store, &seven, &control);
        let fixed = store
            .observe_records(id, [legacy, to_value(&nine).unwrap()])
            .unwrap();
        assert_eq!(fixed.len(), 1);
        assert_eq!(store.voice(id), Ok(&nine));
    }
}

#[test]
fn contradiction_at_the_current_revision_blocks_voice_but_older_reads_do_not() {
    let (mut store, seven, control) = baseline(json!({"tts": 7}));
    let id = seven.guild_id;
    let mut contradicts_seven = seven.clone();
    contradicts_seven.tts_enabled = false;
    assert!(store.observe(contradicts_seven.clone()).is_err());
    assert_suspended(&store, &seven, &control);
    assert!(store.observe(seven.clone()).unwrap().is_empty());
    // Repetir a referência histórica da 7 ainda não fornece a marca.
    assert_suspended(&store, &seven, &control);

    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    let pending = store.observe(nine.clone()).unwrap();
    for older in [seven, contradicts_seven] {
        assert!(store.observe(older).unwrap().is_empty());
        assert_eq!(store.voice(id), Ok(&nine));
        assert_eq!(store.pending(id), pending);
    }
    assert_control(&store, &control);
}

#[test]
fn birthday_only_after_a_legacy_read_keeps_tts_at_zero() {
    let mut store = Store::default();
    let id = GUILD.parse().unwrap();
    let seven = json!({"guild_id": GUILD, "dashboard_revision": 7, "tts_enabled": true});
    assert!(store.observe_records(id, [seven]).unwrap().is_empty());
    assert_eq!(store.voice(id).unwrap().tts_revision(), 0);
    let eight = json!({
        "guild_id": GUILD, "dashboard_revision": 8, "tts_enabled": true,
        "dashboard_changed_sections": ["birthday"],
        "dashboard_section_revisions": {"birthday": 8}
    });
    let keys = store.observe_records(id, [eight.clone()]).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!(
        (keys[0].section.as_str(), keys[0].revision),
        ("birthday", 8)
    );
    assert!(store.observe_records(id, [eight]).unwrap().is_empty());
    let doc = store.voice(id).unwrap();
    assert_eq!((doc.dashboard_revision, doc.tts_revision()), (8, 0));
    assert!(doc.tts_enabled);
    assert_eq!(doc.tts_last_disabled_revision, 0);
    assert!(!doc.dashboard_section_revisions.contains_key("tts"));
}

#[test]
fn repeated_read_and_write_while_disabled_keep_the_original_cut() {
    let (mut store, seven, control) = baseline(json!({"tts": 7}));
    let id = seven.guild_id;
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(false)).unwrap();
    for doc in [eight, nine] {
        let image = to_value(&doc).unwrap();
        if doc.dashboard_revision == 9 {
            let pending = store.pending(id);
            let mut second_cut = image.clone();
            second_cut["tts_last_disabled_revision"] = json!(9);
            assert_eq!(
                store.observe_records(id, [second_cut]),
                Err(Error::InvalidRevision)
            );
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert_eq!(store.pending(id), pending);
            assert_eq!(
                store.apply(&pending[0], |_| panic!("cache suspenso")),
                Err(Error::Suspended)
            );
        }
        let keys = store.observe_records(id, [image.clone()]).unwrap();
        assert_eq!(keys.len(), 1);
        assert_eq!(keys[0].revision, doc.dashboard_revision);
        assert!(store.observe_records(id, [image]).unwrap().is_empty());
        assert_eq!(store.pending(id), keys);
        let current = store.voice(id).unwrap();
        assert!(!current.tts_enabled);
        assert_eq!(current.tts_last_disabled_revision, 8);
    }
    assert_control(&store, &control);
}
