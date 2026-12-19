//! #42 · Retomada da voz quando duas transições e dois recibos se sobrepõem.
//! A fila continua viva durante a restauração do Store. Nenhum áudio é enviado.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use osaka_tts::{queue::Snapshot, Comparator, Outcome, Play, Session};
use serde_json::{from_slice, from_value, json, to_vec, Value};
use tts_policy::pending::Entry;

fn restart(store: &mut Store) {
    *store = from_slice(&to_vec(store).unwrap()).unwrap();
}

fn snapshot(doc: &GuildDocument) -> Snapshot {
    Snapshot {
        revision: doc.dashboard_revision,
        tts_revision: doc.tts_revision(),
        last_disabled: doc.tts_last_disabled_revision,
        enabled: doc.tts_enabled,
    }
}

fn record(id: GuildId, revision: u64, tts: u64, cut: u64) -> Value {
    let mut value = json!({
        "guild_id":id, "type":"guild", "dashboard_revision":revision,
        "dashboard_section_revisions":{"tts":tts}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":cut
    });
    if revision != tts {
        value["dashboard_changed_sections"] = json!(["birthday"]);
        value["dashboard_section_revisions"]["birthday"] = json!(revision);
    }
    value
}

fn pair(token: u64) -> Vec<Entry> {
    [token, token + 1]
        .map(|token| Entry {
            token,
            group: token.to_string(),
            signature: format!("phrase-{}", token % 2),
        })
        .to_vec()
}

fn play(token: u64) -> Play {
    Play {
        token,
        command_id: format!("c{token}"),
        tts_request_id: format!("f{token}"),
    }
}

fn start() -> (Store, GuildId, Comparator) {
    let id: GuildId = "123456789012345678".parse().unwrap();
    let mut store = Store::default();
    assert!(store
        .observe_records(id, [record(id, 7, 7, 0)])
        .unwrap()
        .is_empty());
    let mut q = Comparator::new(
        id.get(),
        Session {
            bot_id: 123456789012345680,
            worker_id: "worker".into(),
            generation: 1,
        },
        4,
    )
    .unwrap();
    assert!(
        q.admit(snapshot(store.voice(id).unwrap()), pair(2))
            .unwrap()
            .accepted
    );
    assert_eq!(q.reserve(), Some(2));
    assert!(q.prepared(2));
    (store, id, q)
}

fn partial(store: &mut Store, id: GuildId, revision: u64, cut: u64, typed: bool) {
    let mut doc = record(id, revision, revision, cut);
    doc.as_object_mut().unwrap().remove("tts_enabled");
    let result = if typed {
        store.observe(from_value(doc).unwrap())
    } else {
        store.observe_records(id, [doc])
    };
    assert_eq!(result, Err(Error::InvalidRevision));
    restart(store);
    assert_eq!(store.voice(id), Err(Error::Suspended));
}

#[test]
fn latest_of_two_explicit_cuts_survives_interleaved_readers() {
    // Desligar em 8, religar em 9, desligar em 10 e religar em 11.
    // A revisão 12 atualiza só o aniversário. Uma marca 8 ainda é insuficiente.
    for order in [[8, 10], [10, 8]] {
        for typed_first in [false, true] {
            let (mut store, id, mut q) = start();
            for (i, r) in order.into_iter().enumerate() {
                partial(&mut store, id, r, r, typed_first == (i == 0));
                q.invalidate(r);
                assert!(store.pending(id).is_empty());
            }
            let stale = record(id, 12, 11, 8);
            assert_eq!(
                store.observe_records(id, [stale]),
                Err(Error::InvalidRevision)
            );
            restart(&mut store);
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert!(store.pending(id).is_empty());
            assert_eq!(q.queue().reserved(), Some(2));
            assert_eq!(q.queue().pending(), [3]);
            assert!(q.queue().discarded().is_empty());

            let keys = store.observe_records(id, [record(id, 12, 11, 10)]).unwrap();
            let [tts, calendar] = keys.as_slice() else {
                panic!("recibos {keys:?}")
            };
            assert_eq!((tts.section.as_str(), tts.revision), ("tts", 11));
            assert_eq!(
                (calendar.section.as_str(), calendar.revision),
                ("birthday", 12)
            );
            assert_eq!(
                store.apply(tts, |d| q.observe(snapshot(d)).unwrap().discarded.len()),
                Ok(2)
            );
            restart(&mut store);
            assert_eq!(store.apply(tts, |_| panic!("corte duplicado")), Ok(2));
            assert_eq!(q.queue().discarded(), [2, 3]);
            assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 10);
        }
    }
}

#[test]
fn replay_of_previous_cut_cannot_settle_a_new_uncertain_frame() {
    for started in [false, true] {
        let (mut store, id, mut q) = start();
        let old = store
            .observe_records(id, [record(id, 9, 9, 8)])
            .unwrap()
            .remove(0);
        assert_eq!(
            store.apply(&old, |d| q.observe(snapshot(d)).unwrap().discarded.len()),
            Ok(2)
        );
        // Perde-se a confirmação do primeiro recibo. D reutiliza a assinatura de B.
        let before = snapshot(store.voice(id).unwrap());
        assert!(q.admit(before, pair(4)).unwrap().accepted);
        assert_eq!(q.reserve(), Some(4));
        assert!(q.prepared(4));
        let d = q.dispatch(before, play(4), 100, 90_000).unwrap().unwrap();
        let mut frames = 0;
        if started {
            assert!(!q
                .consume_first_frame(before, &d, 103, || {
                    frames += 1;
                    false // O primeiro quadro saiu, mas o retorno se perdeu.
                })
                .unwrap());
        }
        q.lost_response("c4").unwrap();
        partial(&mut store, id, 10, 10, true);
        q.invalidate(10);
        assert_eq!(
            store.apply(&old, |_| panic!("recibo anterior reaplicado")),
            Ok(2)
        );
        store.confirm(&old).unwrap();
        assert!(q.queue().suspended());
        assert_eq!(q.outcome("c4"), Some(Outcome::Unknown));
        assert_eq!(
            store.observe_records(id, [record(id, 12, 11, 8)]),
            Err(Error::InvalidRevision)
        );
        restart(&mut store);
        assert!(store.pending(id).is_empty());
        assert_eq!(store.voice(id), Err(Error::Suspended));
        let keys = store.observe_records(id, [record(id, 12, 11, 10)]).unwrap();
        let recent = keys.iter().find(|k| k.section == "tts").unwrap();
        let n = if started { 1 } else { 2 };
        assert_eq!(
            store.apply(recent, |d| q.observe(snapshot(d)).unwrap().discarded.len()),
            Ok(n)
        );
        restart(&mut store);
        assert_eq!(
            store.apply(recent, |_| panic!("segundo corte reaplicado")),
            Ok(n)
        );
        assert_eq!(
            store.apply(&old, |_| panic!("primeiro corte repetido")),
            Ok(2)
        );
        assert_eq!(q.resolve_dispatch(&d, Outcome::Completed), started);
        if !started {
            assert!(!q.resolve_dispatch(&d, Outcome::Partial));
            assert!(q.resolve_dispatch(&d, Outcome::FailedBeforeStart));
        }
        assert!(!q.resolve_dispatch(&d, Outcome::Completed));
        assert_eq!(frames, u32::from(started));
        assert_eq!(
            q.queue().discarded(),
            if started {
                &[2, 3, 5][..]
            } else {
                &[2, 3, 4, 5][..]
            }
        );
        let fresh = snapshot(store.voice(id).unwrap());
        assert!(q.admit(fresh, pair(6)).unwrap().accepted);
        assert_eq!(q.reserve(), Some(6));
        assert!(q.prepared(6));
        assert!(q.try_start(fresh, play(6)).unwrap());
        assert!(!q.resolve_dispatch(&d, Outcome::Completed));
        assert_eq!(q.queue().current(), Some(6));
    }
}
