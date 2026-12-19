//! A revisão global de aniversário não resolve uma leitura incompleta de TTS.
use osaka_store::{Error, GuildId, ReceiptKey, Store};
use serde_json::{json, Value};
use std::slice::from_ref;

const GUILD: &str = "123456789012345678";

#[derive(Clone, Copy, Debug)]
enum Input {
    Records,
    Document,
}

impl Input {
    fn send(self, store: &mut Store, image: Value) -> Result<Vec<ReceiptKey>, Error> {
        match self {
            Self::Records => store.observe_records(GUILD.parse().unwrap(), [image]),
            Self::Document => store.observe(serde_json::from_value(image).unwrap()),
        }
    }
}

fn initial() -> (Store, GuildId) {
    let id = GUILD.parse().unwrap();
    let seven = json!({
        "type": "guild", "guild_id": GUILD, "dashboard_revision": 7,
        "dashboard_section_revisions": {"tts": 7},
        "tts_enabled": true, "tts_last_disabled_revision": 0
    });
    let mut store = Store::default();
    assert!(store.observe_records(id, [seven]).unwrap().is_empty());
    assert_eq!(store.voice(id).unwrap().tts_revision(), 7);
    (store, id)
}

fn restart(store: &Store) -> Store {
    serde_json::from_slice(&serde_json::to_vec(store).unwrap()).unwrap()
}

fn incomplete_nine() -> Value {
    json!({
        "type": "guild", "guild_id": GUILD, "dashboard_revision": 9,
        "dashboard_changed_sections": ["tts"],
        "dashboard_section_revisions": {"tts": 9}, "tts_enabled": true
    })
}

fn ten(tts: u64, cut: u64) -> Value {
    json!({
        "type": "guild", "guild_id": GUILD, "dashboard_revision": 10,
        "dashboard_changed_sections": ["birthday"],
        "dashboard_section_revisions": {"birthday": 10, "tts": tts},
        "tts_enabled": true, "tts_last_disabled_revision": cut
    })
}

fn assert_blocked(store: &Store, id: GuildId) {
    assert_eq!(store.voice(id), Err(Error::Suspended));
    let cached = store.get(id).unwrap();
    assert_eq!((cached.dashboard_revision, cached.tts_revision()), (7, 7));
    assert!(store.pending(id).is_empty());
}

fn reconcile_ten(mut store: Store, id: GuildId, input: Input) {
    let keys = input.send(&mut store, ten(9, 8)).unwrap();
    let [cut, calendar] = keys.as_slice() else {
        panic!("faltaram seções na reconciliação: {keys:?}");
    };
    assert_eq!(
        (cut.guild_id, cut.section.as_str(), cut.revision),
        (id, "tts", 9)
    );
    assert_eq!(
        (
            calendar.guild_id,
            calendar.section.as_str(),
            calendar.revision
        ),
        (id, "birthday", 10)
    );
    let active = store.voice(id).unwrap();
    assert_eq!((active.dashboard_revision, active.tts_revision()), (10, 9));
    assert!(active.tts_enabled);
    assert_eq!(active.tts_last_disabled_revision, 8);

    // A fila simulada identifica os itens pela revisão de admissão.
    let mut items = vec![("B", 7), ("C", 7), ("D", 9)];
    let first = store.apply(cut, |doc| {
        let before = items.len();
        items.retain(|&(_, admitted)| admitted >= doc.tts_last_disabled_revision);
        before - items.len()
    });
    assert_eq!(first, Ok(2));
    assert_eq!(items, [("D", 9)]);
    assert_eq!(store.apply(calendar, |_| 1), Ok(1));
    store.confirm(calendar).unwrap();

    // Apenas a confirmação do corte se perdeu.
    let mut recovered = restart(&store);
    assert_eq!(recovered.pending(id), from_ref(cut));
    assert!(input.send(&mut recovered, ten(9, 8)).unwrap().is_empty());
    assert_eq!(recovered.apply(cut, |_| panic!("corte repetido")), Ok(2));
    assert_eq!(
        recovered.apply(calendar, |_| panic!("calendário repetido")),
        Ok(1)
    );
    recovered.confirm(cut).unwrap();
    assert!(recovered.pending(id).is_empty());
}

#[test]
fn a_complete_ten_can_be_the_first_update_after_seven() {
    for input in [Input::Records, Input::Document] {
        let (store, id) = initial();
        reconcile_ten(store, id, input);
    }
}

#[test]
fn a_global_gap_alone_does_not_imply_a_missing_tts_update() {
    let (mut store, id) = initial();
    let keys = store.observe_records(id, [ten(7, 0)]).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!(
        (keys[0].section.as_str(), keys[0].revision),
        ("birthday", 10)
    );
    let current = store.voice(id).unwrap();
    assert_eq!(
        (current.tts_revision(), current.tts_last_disabled_revision),
        (7, 0)
    );
}

#[test]
fn an_unresolved_tts_revision_survives_a_restart_and_a_newer_calendar_read() {
    for first in [Input::Records, Input::Document] {
        for next in [Input::Records, Input::Document] {
            let (mut store, id) = initial();
            assert_eq!(
                first.send(&mut store, incomplete_nine()),
                Err(Error::InvalidRevision)
            );
            let mut store = restart(&store);
            assert_blocked(&store, id);

            assert_eq!(
                next.send(&mut store, ten(7, 0)),
                Err(Error::InvalidRevision),
                "9 via {first:?}, 10 via {next:?}"
            );
            let mut store = restart(&store);
            assert_blocked(&store, id);
            // A 9 agora completa ainda não confirma o calendário da 10.
            let mut nine = incomplete_nine();
            nine["tts_last_disabled_revision"] = json!(8);
            assert!(first.send(&mut store, nine).unwrap().is_empty());
            assert_blocked(&store, id);
            reconcile_ten(store, id, next);
        }
    }
}

fn verify_stamp(input: Input, incomplete: Value, error: Error) {
    let (mut store, id) = initial();
    assert_eq!(input.send(&mut store, incomplete), Err(error));
    let mut restored = restart(&store);
    // Mesmo um corte válido em 8 não explica o carimbo de TTS já visto em 9.
    let mut earlier_cut = ten(8, 8);
    earlier_cut["tts_enabled"] = json!(false);
    for stale in [ten(7, 0), earlier_cut] {
        assert_eq!(
            input.send(&mut restored, stale),
            Err(Error::InvalidRevision)
        );
        assert_blocked(&restored, id);
    }
    reconcile_ten(restored, id, input);
}

#[test]
fn a_section_stamp_alone_preserves_the_requirement_even_without_a_change_list() {
    let mut incomplete = incomplete_nine();
    incomplete
        .as_object_mut()
        .unwrap()
        .remove("dashboard_changed_sections");
    for input in [Input::Records, Input::Document] {
        verify_stamp(input, incomplete.clone(), Error::InvalidRevision);
    }
    // A leitura bruta também preserva o carimbo se a conversão nem terminar.
    incomplete["tts_last_disabled_revision"] = Value::Null;
    verify_stamp(Input::Records, incomplete, Error::InvalidDocument);
}

#[test]
fn an_intermediate_tts_stamp_survives_even_if_only_the_calendar_is_announced() {
    let mut incomplete = ten(9, 8);
    incomplete
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    for input in [Input::Records, Input::Document] {
        verify_stamp(input, incomplete.clone(), Error::InvalidRevision);
    }
}

#[test]
fn preferences_without_a_revision_cannot_mask_a_separate_tts_stamp() {
    for preferences_first in [false, true] {
        let (mut store, id) = initial();
        let mut legacy = incomplete_nine();
        legacy.as_object_mut().unwrap().remove("type");
        let preferences = json!({"type": "guild", "guild_id": id, "bot_prefix": "!"});
        let mut records = [legacy, preferences];
        if preferences_first {
            records.reverse();
        }
        assert_eq!(
            store.observe_records(id, records),
            Err(Error::InvalidRevision)
        );
        let mut restored = restart(&store);
        assert_blocked(&restored, id);
        assert_eq!(
            restored.observe_records(id, [ten(7, 0)]),
            Err(Error::InvalidRevision)
        );
        assert_blocked(&restored, id);
        reconcile_ten(restored, id, Input::Records);
    }
}
