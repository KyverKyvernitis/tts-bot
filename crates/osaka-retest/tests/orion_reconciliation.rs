//! #42 · Casos adicionais de reconciliação para a revisão de 03A.
//! Somente entradas sintéticas. A leitura parcial não concede autorização de voz.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use osaka_tts::queue::{GuildQueue, Snapshot};
use serde_json::{from_slice, json, to_vec, Value};
use tts_policy::pending::Entry;

fn start() -> (Store, GuildId) {
    let id = "123456789012345678".parse().unwrap();
    let mut s = Store::default();
    let seven = json!({
        "guild_id":id, "type":"guild", "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},
        "tts_enabled":true, "tts_last_disabled_revision":0
    });
    assert!(s.observe_records(id, [seven]).unwrap().is_empty());
    (s, id)
}

fn restored(s: &Store) -> Store {
    from_slice(&to_vec(s).unwrap()).unwrap()
}

fn stamped(id: GuildId, revision: u64) -> Value {
    json!({
        "guild_id":id, "dashboard_revision":revision,
        "dashboard_changed_sections":["tts"],
        "dashboard_section_revisions":{"tts":revision},
        "tts_last_disabled_revision":8
    })
}

fn assert_blocked(s: &Store, id: GuildId) {
    assert_eq!(s.voice(id), Err(Error::Suspended));
    assert_eq!(s.get(id).unwrap().dashboard_revision, 7);
    assert!(s.pending(id).is_empty());
}

fn snapshot(doc: &GuildDocument) -> Snapshot {
    Snapshot {
        revision: doc.dashboard_revision,
        tts_revision: doc.tts_revision(),
        enabled: doc.tts_enabled,
        last_disabled: doc.tts_last_disabled_revision,
    }
}

fn mixed(preference_zero: bool, preference_first: bool) {
    let (mut s, id) = start();
    let mut queue = GuildQueue::new(3).unwrap();
    let pair = [2, 3].map(|token| Entry {
        token,
        group: format!("g{token}"),
        signature: format!("s{token}"),
    });
    assert!(
        queue
            .admit(snapshot(s.voice(id).unwrap()), pair.to_vec())
            .unwrap()
            .accepted
    );
    assert_eq!(queue.reserve(), Some(2));
    assert!(queue.prepared(2));

    let mut legacy = stamped(id, 9);
    let mut prefs = json!({"type":"guild", "guild_id":id, "tts_enabled":true});
    if preference_zero {
        prefs["tts_last_disabled_revision"] = json!(0);
    }
    let mut records = [legacy.clone(), prefs];
    if preference_first {
        records.reverse();
    }
    let result = s.observe_records(id, records);
    let mut s = restored(&s);
    // Se o Store liberar a leitura, conferir também o efeito que chega à fila.
    if let Ok(doc) = s.voice(id) {
        let fresh = snapshot(doc);
        let skipped = queue.observe(fresh).unwrap().discarded;
        let started = queue.try_start(fresh, 2).unwrap();
        panic!("leitura híbrida {fresh:?}, descartes {skipped:?}, B iniciou {started}");
    }
    assert_blocked(&s, id);
    assert!(result.is_err());
    queue.invalidate(9);

    // Somente uma leitura completa pode confirmar a transição em 8.
    // Na 9, tanto religar quanto repetir desligado preservam a marca 8.
    legacy["tts_enabled"] = json!(preference_zero);
    let keys = s.observe_records(id, [legacy]).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!((keys[0].section.as_str(), keys[0].revision), ("tts", 9));
    let doc = s.voice(id).unwrap();
    assert_eq!(
        (doc.tts_enabled, doc.tts_last_disabled_revision),
        (preference_zero, 8)
    );
    assert_eq!(
        s.apply(&keys[0], |doc| queue
            .observe(snapshot(doc))
            .unwrap()
            .discarded
            .len()),
        Ok(2)
    );
    assert_eq!(queue.discarded(), [2, 3]);
    assert_eq!(
        restored(&s).apply(&keys[0], |_| panic!("efeito duplicado")),
        Ok(2)
    );
}

#[test]
fn preferences_cannot_supply_missing_enabled() {
    mixed(false, false);
}

#[test]
fn preferences_first_cannot_supply_missing_enabled() {
    mixed(false, true);
}

#[test]
fn unversioned_zero_cannot_erase_the_cut() {
    mixed(true, false);
}

#[test]
fn unversioned_zero_first_cannot_erase_the_cut() {
    mixed(true, true);
}

#[test]
fn authoritative_typed_record_ignores_unversioned_voice_fields() {
    for reverse in [false, true] {
        let (mut s, id) = start();
        let mut doc = stamped(id, 9);
        doc["type"] = json!("guild");
        doc["tts_enabled"] = json!(true);
        let legacy = json!({"guild_id":id,"tts_enabled":false,"tts_last_disabled_revision":0});
        let mut records = [doc, legacy];
        if reverse {
            records.reverse();
        }
        assert_eq!(s.observe_records(id, records).unwrap().len(), 1);
        let d = s.voice(id).unwrap();
        assert_eq!((d.tts_enabled, d.tts_last_disabled_revision), (true, 8));
    }
}

fn pending_eight() -> (Store, GuildId) {
    let (mut s, id) = start();
    let mut eight = stamped(id, 8);
    eight["type"] = json!("guild");
    assert_eq!(s.observe_records(id, [eight]), Err(Error::InvalidRevision));
    let s = restored(&s);
    assert_blocked(&s, id);
    (s, id)
}

fn off(id: GuildId, tts: u64, cut: u64) -> Value {
    json!({
        "type":"guild", "guild_id":id, "dashboard_revision":tts+1,
        "dashboard_changed_sections":["birthday"],
        "dashboard_section_revisions":{"tts":tts,"birthday":tts+1},
        "tts_enabled":false, "tts_last_disabled_revision":cut
    })
}

#[test]
fn consecutive_disables_need_an_intervening_enable() {
    // Se houve corte em 8, a 9 pode repetir desligado, mas não desligar de novo.
    // A confirmação correta da 10 ainda deve ser aceita depois da contradição.
    let (mut s, id) = pending_eight();
    let result = s.observe_records(id, [off(id, 9, 9)]);
    let mut s = restored(&s);
    assert_blocked(&s, id);
    assert!(result.is_err());
    assert_eq!(s.observe_records(id, [off(id, 9, 8)]).unwrap().len(), 2);
    assert_eq!(s.voice(id).unwrap().tts_last_disabled_revision, 8);
}

#[test]
fn repeated_off_preserves_eight_and_a_new_cut_is_possible_at_ten() {
    for (stamp, cut) in [(9, 8), (10, 10)] {
        let (mut s, id) = pending_eight();
        assert_eq!(
            s.observe_records(id, [off(id, stamp, cut)]).unwrap().len(),
            2
        );
        let doc = s.voice(id).unwrap();
        assert_eq!(
            (doc.tts_enabled, doc.tts_last_disabled_revision),
            (false, cut)
        );
    }
}
