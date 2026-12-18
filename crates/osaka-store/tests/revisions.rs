//! Lote 03A da #31, contrato v1 da #26, casos P17–P19, X01 e X04.
//! O consumidor simulado responde com a contagem do efeito. A fila e o áudio
//! são exercitados pelas outras frentes.

use osaka_store::{Error, GuildDocument, ReceiptKey, Store};
use serde_json::json;
use std::slice::from_ref;

const GUILD: &str = "123456789012345678";
const CONTROL: &str = "123456789012345679";

fn initial(id: &str) -> GuildDocument {
    serde_json::from_value(json!({
        "guild_id": id,
        "dashboard_revision": 7,
        "tts_enabled": true,
        "future": {"labels": ["a", "b"], "option": null}
    }))
    .unwrap()
}

fn receipt(doc: &GuildDocument, section: &str, revision: u64) -> ReceiptKey {
    ReceiptKey {
        guild_id: doc.guild_id,
        section: section.into(),
        revision,
    }
}

fn restart(store: &Store) -> Store {
    let snapshot = serde_json::to_vec(store).unwrap();
    serde_json::from_slice(&snapshot).unwrap()
}

#[test]
fn skip_8_keeps_the_cut_after_reenable_and_ignores_delayed_reads() {
    let mut store = Store::default();
    let seven = initial(GUILD);
    let control = initial(CONTROL);
    assert!(store.observe(seven.clone()).unwrap().is_empty());
    assert!(store.observe(control.clone()).unwrap().is_empty());

    // As duas escritas são confirmadas entre consultas. O bot só vê 7 e 9.
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(true)).unwrap();
    assert_eq!(
        nine.guild_id.to_bson_long().unwrap(),
        123_456_789_012_345_678
    );
    let panel = serde_json::to_value(&nine).unwrap();
    assert_eq!(panel["guild_id"], GUILD);
    assert_eq!(
        panel["future"],
        json!({"labels": ["a", "b"], "option": null})
    );
    assert_eq!(panel["dashboard_section_revisions"], json!({"tts": 9}));

    let key = receipt(&nine, "tts", 9);
    assert_eq!(store.observe(nine.clone()).unwrap(), from_ref(&key));
    let count = store
        .apply(&key, |doc| {
            assert_eq!(doc.guild_id, seven.guild_id);
            assert_eq!(doc.dashboard_revision, 9);
            assert!(doc.tts_enabled);
            assert_eq!(doc.tts_last_disabled_revision, 8);
            2
        })
        .unwrap();
    assert_eq!(count, 2);
    store.confirm(&key).unwrap();

    for replay in [nine.clone(), seven, eight] {
        assert!(store.observe(replay).unwrap().is_empty());
        assert_eq!(store.get(nine.guild_id), Some(&nine));
        assert!(store.pending(nine.guild_id).is_empty());
    }
    assert_eq!(store.get(control.guild_id), Some(&control));
    assert!(store.pending(control.guild_id).is_empty());
}

#[test]
fn birthday_after_cut_recovers_the_lost_receipt_without_repeating_either_effect() {
    let mut store = Store::default();
    let seven = initial(GUILD);
    let control = initial(CONTROL);
    store.observe(seven.clone()).unwrap();
    store.observe(control.clone()).unwrap();
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "birthday", None).unwrap();
    assert_eq!(nine.dashboard_changed_sections, ["birthday"]);
    let cut = receipt(&nine, "tts", 8);
    let calendar = receipt(&nine, "birthday", 9);
    let changes = store.observe(nine.clone()).unwrap();
    assert_eq!(changes.len(), 2);
    assert!(changes.contains(&cut));
    assert!(changes.contains(&calendar));

    // O consumidor cortou B e C, mas o emissor não recebeu a confirmação.
    let mut effects = Vec::new();
    store
        .apply(&cut, |doc| {
            assert!(!doc.tts_enabled);
            assert_eq!(doc.tts_last_disabled_revision, 8);
            effects.push("tts");
            2
        })
        .unwrap();
    store
        .apply(&calendar, |_| {
            effects.push("birthday");
            1
        })
        .unwrap();
    store.confirm(&calendar).unwrap();

    let mut recovered = restart(&store);
    assert!(recovered.observe(nine.clone()).unwrap().is_empty());
    assert!(recovered.observe(seven).unwrap().is_empty());
    assert_eq!(recovered.get(nine.guild_id), Some(&nine));
    assert_eq!(recovered.pending(nine.guild_id), from_ref(&cut));
    for (key, expected) in [(&cut, 2), (&calendar, 1)] {
        let result = recovered.apply(key, |_| panic!("efeito repetido: {key:?}"));
        assert_eq!(result.unwrap(), expected);
    }
    recovered.confirm(&cut).unwrap();
    assert_eq!(effects, ["tts", "birthday"]);
    assert!(recovered.pending(nine.guild_id).is_empty());
    assert_eq!(recovered.get(control.guild_id), Some(&control));
    assert!(recovered.pending(control.guild_id).is_empty());
}

#[test]
fn failure_before_application_survives_restart_and_zero_is_a_valid_receipt() {
    let mut store = Store::default();
    let seven = initial(GUILD);
    let eight = seven.advance(7, "tts", Some(false)).unwrap();
    let key = receipt(&eight, "tts", 8);
    store.observe(seven).unwrap();
    store.observe(eight.clone()).unwrap();
    assert_eq!(
        store.try_apply(&key, |_| Err(Error::Unavailable)),
        Err(Error::Unavailable)
    );
    assert_eq!(store.confirm(&key), Err(Error::NotApplied));

    let mut recovered = restart(&store);
    assert!(recovered.observe(eight.clone()).unwrap().is_empty());
    assert_eq!(recovered.pending(eight.guild_id), from_ref(&key));
    // Não existe fila neste servidor. Nenhuma criação é necessária.
    let mut calls = 0;
    let count = recovered
        .apply(&key, |_| {
            calls += 1;
            0
        })
        .unwrap();
    assert_eq!((calls, count), (1, 0));
    recovered.confirm(&key).unwrap();
    let mut confirmed = restart(&recovered);
    assert!(confirmed.pending(eight.guild_id).is_empty());
    assert_eq!(confirmed.apply(&key, |_| panic!("novo corte")).unwrap(), 0);
}

#[test]
fn cold_start_and_missing_revision_never_replay_old_effects() {
    let mut store = Store::default();
    let legacy: GuildDocument = serde_json::from_value(json!({"guild_id": GUILD})).unwrap();
    assert_eq!(legacy.dashboard_revision, 0);
    assert!(legacy.tts_enabled);
    let mut empty = Store::default();
    assert!(empty.observe(legacy.clone()).unwrap().is_empty());
    assert_eq!(empty.get(legacy.guild_id), Some(&legacy));

    let eight = initial(GUILD).advance(7, "tts", Some(false)).unwrap();
    assert!(store.observe(eight.clone()).unwrap().is_empty());
    assert!(store.observe(legacy).unwrap().is_empty());
    assert_eq!(store.get(eight.guild_id), Some(&eight));
    assert!(store.pending(eight.guild_id).is_empty());
}

#[test]
fn legacy_integer_routes_to_the_same_guild_but_receipts_remain_scoped() {
    let mut store = Store::default();
    let seven = initial(GUILD);
    let control = initial(CONTROL);
    store.observe(seven.clone()).unwrap();
    store.observe(control.clone()).unwrap();

    // Uma gravação altera duas seções na mesma revisão.
    let eight: GuildDocument = serde_json::from_value(json!({
        "guild_id": 123_456_789_012_345_678_u64,
        "dashboard_revision": 8,
        "dashboard_section_revisions": {"tts": 8, "birthday": 8},
        "tts_enabled": false,
        "tts_last_disabled_revision": 8
    }))
    .unwrap();
    assert_eq!(eight.guild_id, seven.guild_id);
    let tts = receipt(&seven, "tts", 8);
    let calendar = receipt(&seven, "birthday", 8);
    let unrelated = receipt(&control, "tts", 8);
    assert_eq!(store.observe(eight).unwrap().len(), 2);
    assert_eq!(
        store.apply(&unrelated, |_| panic!("outro servidor")),
        Err(Error::UnknownReceipt)
    );
    store.apply(&tts, |_| 2).unwrap();
    store.confirm(&tts).unwrap();
    assert_eq!(store.pending(seven.guild_id), [calendar]);
    assert!(store.pending(control.guild_id).is_empty());
    let doc = store.get(seven.guild_id).unwrap();
    assert_eq!(
        serde_json::to_value(doc).unwrap()["guild_id"],
        123_456_789_012_345_678_u64
    );
}

#[test]
fn writing_false_twice_advances_the_section_but_not_the_cut() {
    let eight = initial(GUILD).advance(7, "tts", Some(false)).unwrap();
    let nine = eight.advance(8, "tts", Some(false)).unwrap();
    assert_eq!(nine.dashboard_revision, 9);
    assert_eq!(nine.dashboard_section_revisions["tts"], 9);
    assert_eq!(nine.tts_last_disabled_revision, 8);
    assert!(!nine.tts_enabled);
}
