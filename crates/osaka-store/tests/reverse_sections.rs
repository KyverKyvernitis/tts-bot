//! #31, rodada 3. A seção ausente é o calendário, antes da atualização de TTS.
//! As imagens chegam pelo leitor público, sem reconstruí-las pelas escritas.

use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey, Store};
use serde_json::{json, Value};

fn image(id: GuildId, revision: u64, changed: &[&str], stamps: Value) -> Value {
    json!({
        "type": "guild", "guild_id": id, "dashboard_revision": revision,
        "dashboard_changed_sections": changed, "dashboard_section_revisions": stamps,
        "tts_enabled": true, "tts_last_disabled_revision": 0
    })
}

fn baseline() -> (Store, GuildDocument, GuildDocument) {
    let mut store = Store::default();
    let [seven, control] = ["123456789012345678", "123456789012345679"].map(|raw| {
        let id = raw.parse().unwrap();
        let doc = GuildDocument::from_records([image(id, 7, &["tts"], json!({"tts": 7}))]).unwrap();
        assert!(store.observe(doc.clone()).unwrap().is_empty());
        doc
    });
    (store, seven, control)
}

fn incomplete_eight(id: GuildId) -> Value {
    image(id, 8, &["general", "birthday"], json!({"general": 8}))
}

fn nine(id: GuildId) -> Value {
    image(id, 9, &["tts"], json!({"general": 8, "tts": 9}))
}

fn incomplete_tts(id: GuildId, revision: u64) -> Value {
    let mut raw = image(id, revision, &["tts"], json!({"tts": revision}));
    raw.as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    raw
}

fn repaired_nine(id: GuildId) -> Value {
    let mut doc = nine(id);
    doc["dashboard_section_revisions"]["birthday"] = json!(8);
    doc
}

fn restart(store: &Store) -> Store {
    serde_json::from_slice(&serde_json::to_vec(store).unwrap()).unwrap()
}

fn blocked(store: &Store, seven: &GuildDocument) {
    assert_eq!(store.voice(seven.guild_id), Err(Error::Suspended));
    assert_eq!(store.get(seven.guild_id), Some(seven));
    assert!(store.pending(seven.guild_id).is_empty());
}

fn reject_and_restart(store: &mut Store, seven: &GuildDocument, raw: Value) {
    assert_eq!(
        store.observe_records(seven.guild_id, [raw]),
        Err(Error::InvalidRevision)
    );
    blocked(store, seven);
    *store = restart(store);
    blocked(store, seven);
}

fn assert_keys(keys: &[ReceiptKey], id: GuildId, expected: &[(&str, u64)]) {
    assert_eq!(keys.len(), expected.len(), "{keys:?}");
    for &(section, revision) in expected {
        assert!(
            keys.contains(&ReceiptKey {
                guild_id: id,
                section: section.into(),
                revision
            }),
            "{keys:?}"
        );
    }
}

const REPAIRED: &[(&str, u64)] = &[("general", 8), ("birthday", 8), ("tts", 9)];

#[test]
fn tts_nine_cannot_erase_the_calendar_announced_in_eight() {
    let (mut store, seven, control) = baseline();
    let id = seven.guild_id;
    assert_eq!(
        store.observe_records(id, [incomplete_eight(id)]),
        Err(Error::InvalidRevision)
    );
    let mut store = restart(&store);
    for _ in 0..2 {
        assert_eq!(
            store.observe_records(id, [nine(id)]),
            Err(Error::InvalidRevision)
        );
        blocked(&store, &seven);
        assert_eq!(store.voice(control.guild_id), Ok(&control));
    }
    let mut store = restart(&store);
    let keys = store.observe_records(id, [repaired_nine(id)]).unwrap();
    assert_keys(&keys, id, REPAIRED);
    let doc = store.voice(id).unwrap();
    assert_eq!((doc.dashboard_revision, doc.tts_revision()), (9, 9));
    assert!(doc.tts_enabled);
    assert_eq!(doc.tts_last_disabled_revision, 0);

    // Resposta perdida após aplicar os três efeitos. O TTS continuou ligado.
    let mut effects = 0;
    for key in &keys {
        store
            .apply(key, |_| {
                effects += 1;
                usize::from(key.section != "tts")
            })
            .unwrap();
    }
    assert_eq!(effects, 3);
    let mut store = restart(&store);
    assert!(store
        .observe_records(id, [repaired_nine(id)])
        .unwrap()
        .is_empty());
    assert_keys(&store.pending(id), id, REPAIRED);
    for key in &keys {
        let replay = store.apply(key, |_| panic!("efeito repetido: {key:?}"));
        assert_eq!(replay, Ok(usize::from(key.section != "tts")));
        store.confirm(key).unwrap();
    }
    assert!(store.pending(id).is_empty());
    assert_eq!(store.voice(control.guild_id), Ok(&control));
    assert!(store.pending(control.guild_id).is_empty());
}

#[test]
fn a_bad_cursor_preserves_only_evidence_from_the_requested_guild() {
    let (_, seven, control) = baseline();
    let id = seven.guild_id;
    let mut profile = image(id, 99, &["forms"], json!({"forms": 99}));
    profile["type"] = json!("user");
    let mut legacy_profile = profile.clone();
    legacy_profile.as_object_mut().unwrap().remove("type");
    legacy_profile["user_id"] = json!(42);
    let mut invalid_type = profile.clone();
    invalid_type["type"] = Value::Null;
    let foreign = image(control.guild_id, 99, &["forms"], json!({"forms": 99}));

    for invalid in [profile, legacy_profile, invalid_type, foreign] {
        for invalid_first in [true, false] {
            let (mut store, _, _) = baseline();
            let mut records = [invalid.clone(), incomplete_eight(id)];
            if !invalid_first {
                records.reverse();
            }
            assert!(store.observe_records(id, records).is_err());
            let mut store = restart(&store);
            assert!(store.observe_records(id, [nine(id)]).is_err());
            blocked(&store, &seven);
            let repaired = store.observe_records(id, [repaired_nine(id)]).unwrap();
            assert_keys(&repaired, id, REPAIRED);
            assert_eq!(store.voice(control.guild_id), Ok(&control));
            assert!(store.pending(control.guild_id).is_empty());
        }
    }
}

#[test]
fn a_typed_profile_cannot_raise_the_required_revision_of_a_guild() {
    let (mut store, seven, _) = baseline();
    let id = seven.guild_id;
    let mut profile = image(id, 99, &["forms"], json!({"forms": 99}));
    profile["type"] = json!("user");
    let user = serde_json::from_value(profile).unwrap();
    assert_eq!(store.observe(user), Err(Error::NotGuild));
    let mut store = restart(&store);
    blocked(&store, &seven);
    let keys = store.observe_records(id, [nine(id)]).unwrap();
    assert_keys(&keys, id, &[("general", 8), ("tts", 9)]);
    assert_eq!(store.voice(id).unwrap().dashboard_revision, 9);
}

#[test]
fn a_second_guild_can_accept_the_same_nine_without_a_calendar_update() {
    let (mut store, seven, control) = baseline();
    let (a, b) = (seven.guild_id, control.guild_id);
    let partial = serde_json::from_value(incomplete_eight(a)).unwrap();
    assert!(store.observe(partial).is_err());
    let mut store = restart(&store);
    let other_keys = store.observe_records(b, [nine(b)]).unwrap();
    assert_keys(&other_keys, b, &[("general", 8), ("tts", 9)]);
    assert!(store
        .observe(serde_json::from_value(nine(a)).unwrap())
        .is_err());
    blocked(&store, &seven);
    assert_keys(
        &store.observe_records(a, [repaired_nine(a)]).unwrap(),
        a,
        REPAIRED,
    );
    assert_eq!(store.pending(b), other_keys);
    assert_eq!(store.voice(b).unwrap().dashboard_revision, 9);
}

#[test]
fn distinct_sections_remain_required_in_both_orders() {
    for reverse in [false, true] {
        let (mut store, seven, control) = baseline();
        let id = seven.guild_id;
        let mut pair = [incomplete_eight(id), incomplete_tts(id, 9)];
        if reverse {
            pair.reverse();
        }
        for partial in pair {
            reject_and_restart(&mut store, &seven, partial);
        }

        // Omitir cada seção isoladamente também deve bloquear a 10. Cada
        // tentativa parte do mesmo estado para não fornecer pistas às demais.
        let complete = image(
            id,
            10,
            &["forms"],
            json!({"general":8, "birthday":8, "tts":9, "forms":10}),
        );
        for stamps in [
            json!({"forms":10, "tts":7}),
            json!({"forms":10, "birthday":8, "tts":9}),
            json!({"forms":10, "general":8, "tts":9}),
            json!({"forms":10, "general":8, "birthday":8, "tts":7}),
        ] {
            let mut branch = restart(&store);
            reject_and_restart(&mut branch, &seven, image(id, 10, &["forms"], stamps));
            let keys = branch.observe_records(id, [complete.clone()]).unwrap();
            assert_keys(
                &keys,
                id,
                &[("general", 8), ("birthday", 8), ("tts", 9), ("forms", 10)],
            );
            assert_eq!(branch.voice(id).unwrap().dashboard_revision, 10);
            assert_eq!(branch.voice(control.guild_id), Ok(&control));
        }
    }
}

#[test]
fn the_newest_tts_stamp_wins_in_both_orders_even_above_the_cache() {
    for revisions in [[9, 10], [10, 9]] {
        let (mut store, seven, control) = baseline();
        let id = seven.guild_id;
        for revision in revisions {
            reject_and_restart(&mut store, &seven, incomplete_tts(id, revision));
        }
        // TTS 9 seria um avanço em relação ao cache 7, mas já vimos TTS 10.
        let mut eleven = image(id, 11, &["birthday"], json!({"birthday":11, "tts":9}));
        reject_and_restart(&mut store, &seven, eleven.clone());
        eleven["dashboard_section_revisions"]["tts"] = json!(10);
        let keys = store.observe_records(id, [eleven.clone()]).unwrap();
        assert_keys(&keys, id, &[("tts", 10), ("birthday", 11)]);
        let mut store = restart(&store);
        assert!(store.observe_records(id, [eleven]).unwrap().is_empty());
        assert_eq!(store.pending(id), keys);
        let doc = store.voice(id).unwrap();
        assert_eq!((doc.dashboard_revision, doc.tts_revision()), (11, 10));
        assert_eq!(doc.tts_last_disabled_revision, 0);
        assert_eq!(store.voice(control.guild_id), Ok(&control));
    }
}

#[test]
fn rejected_updates_accumulate_per_section_without_regression() {
    let (mut store, seven, _) = baseline();
    let id = seven.guild_id;
    // A imagem de 9 omite o aniversário de 8. Ainda assim, ela informa
    // TTS 9. Repetir 8 não pode apagar essa informação.
    for raw in [incomplete_eight(id), nine(id), incomplete_eight(id)] {
        reject_and_restart(&mut store, &seven, raw);
    }
    let stale_tts = image(
        id,
        10,
        &["general"],
        json!({"general":10, "birthday":8, "tts":7}),
    );
    assert!(store.observe_records(id, [stale_tts]).is_err());
    let mut store = restart(&store);
    // A nova imagem restaura TTS, mas perde o avanço de general em 10.
    let stale_general = image(
        id,
        10,
        &["birthday"],
        json!({"general":8, "birthday":10, "tts":9}),
    );
    assert!(store.observe_records(id, [stale_general]).is_err());
    blocked(&store, &seven);
    let repaired = image(
        id,
        10,
        &["general", "birthday"],
        json!({"general":10, "birthday":10, "tts":9}),
    );
    let keys = store.observe_records(id, [repaired]).unwrap();
    assert_keys(&keys, id, &[("general", 10), ("birthday", 10), ("tts", 9)]);
}

#[test]
fn an_intermediate_valid_read_adds_evidence_while_voice_remains_blocked() {
    let (mut store, seven, _) = baseline();
    let id = seven.guild_id;
    let partial = image(
        id,
        10,
        &["general", "birthday"],
        json!({"general":10, "tts":7}),
    );
    assert!(store.observe_records(id, [partial]).is_err());
    let intermediate = image(id, 9, &["tts"], json!({"tts":9}));
    assert!(store
        .observe_records(id, [intermediate])
        .unwrap()
        .is_empty());
    blocked(&store, &seven);
    let mut store = restart(&store);
    let mut ten = image(
        id,
        10,
        &["general", "birthday"],
        json!({"general":10,"birthday":10,"tts":7}),
    );
    assert!(store.observe_records(id, [ten.clone()]).is_err());
    blocked(&store, &seven);
    ten["dashboard_section_revisions"]["tts"] = json!(9);
    let keys = store.observe_records(id, [ten]).unwrap();
    assert_keys(&keys, id, &[("general", 10), ("birthday", 10), ("tts", 9)]);
}

#[test]
fn direct_repair_in_nine_with_explicit_zero_does_not_infer_a_cut() {
    let (mut store, seven, _) = baseline();
    let id = seven.guild_id;
    let mut nine = incomplete_tts(id, 9);
    assert!(store.observe_records(id, [nine.clone()]).is_err());
    let mut store = restart(&store);
    blocked(&store, &seven);
    nine["tts_last_disabled_revision"] = json!(0);
    let keys = store.observe_records(id, [nine.clone()]).unwrap();
    assert_keys(&keys, id, &[("tts", 9)]);
    assert!(store.observe_records(id, [nine]).unwrap().is_empty());
    let doc = store.voice(id).unwrap();
    assert_eq!((doc.tts_revision(), doc.tts_last_disabled_revision), (9, 0));
    assert!(doc.tts_enabled);
    let key = &keys[0];
    let count = store.apply(key, |doc| usize::from(7 < doc.tts_last_disabled_revision));
    assert_eq!(count, Ok(0));
    let mut store = restart(&store);
    assert_eq!(store.apply(key, |_| panic!("corte repetido")), Ok(0));
    store.confirm(key).unwrap();
    assert!(store.pending(id).is_empty());
}
