//! Integração de recuperação de 03A e 03B. O Store é restaurado enquanto
//! a fila continua viva, inclusive quando a resposta se perde após o efeito.

use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey, Store};
use osaka_tts::queue::{GuildQueue, Snapshot};
use serde_json::{json, Value};
use tts_policy::pending::Entry;

const GUILD: &str = "123456789012345678";
const CONTROL: &str = "123456789012345679";
const B: u64 = 2;
const C: u64 = 3;
const D: u64 = 4;

#[derive(Clone, Copy, Debug)]
enum Input {
    Raw,
    Typed,
}

fn observe(
    store: &mut Store,
    id: GuildId,
    via: Input,
    image: Value,
) -> Result<Vec<ReceiptKey>, Error> {
    match via {
        Input::Raw => store.observe_records(id, [image]),
        Input::Typed => {
            let doc: GuildDocument = serde_json::from_value(image).unwrap();
            assert_eq!(doc.guild_id, id);
            store.observe(doc)
        }
    }
}

fn restart(store: &mut Store) {
    *store = serde_json::from_slice(&serde_json::to_vec(store).unwrap()).unwrap();
}

fn snap(doc: &GuildDocument) -> Snapshot {
    Snapshot {
        revision: doc.dashboard_revision,
        tts_revision: doc.tts_revision(),
        enabled: doc.tts_enabled,
        last_disabled: doc.tts_last_disabled_revision,
    }
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: if token == D { B } else { token }.to_string(),
    }
}

fn seed(store: &mut Store, guild: &str) -> (GuildId, GuildQueue) {
    let seven = GuildDocument::from_records([json!({
        "type":"guild", "guild_id":guild, "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7},
        "tts_enabled":true, "tts_last_disabled_revision":0
    })])
    .unwrap();
    let id = seven.guild_id;
    assert!(store.observe(seven).unwrap().is_empty());
    let mut q = GuildQueue::new(3).unwrap();
    let initial = snap(store.voice(id).unwrap());
    assert!(q.admit(initial, vec![entry(B), entry(C)]).unwrap().accepted);
    assert_eq!(q.reserve(), Some(B));
    assert!(q.prepared(B));
    assert_eq!(q.pending(), [C]);
    (id, q)
}

fn partial(id: GuildId, revision: u64, cut: u64) -> Value {
    json!({
        "type":"guild", "guild_id":id, "dashboard_revision":revision,
        "dashboard_changed_sections":["tts"],
        "dashboard_section_revisions":{"tts":revision},
        "tts_last_disabled_revision":cut
    })
}

fn ten(id: GuildId, cut: u64) -> Value {
    json!({
        "type":"guild", "guild_id":id, "dashboard_revision":10,
        "dashboard_changed_sections":["birthday"],
        "dashboard_section_revisions":{"tts":9, "birthday":10},
        "tts_enabled":true, "tts_last_disabled_revision":cut
    })
}

fn blocked(store: &Store, id: GuildId, q: &mut GuildQueue, revision: u64) {
    // A última leitura válida fica no cache para inspeção. Só voice autoriza.
    assert_eq!(store.voice(id), Err(Error::Suspended));
    q.invalidate(revision);
    let cached = snap(store.get(id).unwrap());
    assert_eq!(cached.revision, 7);
    assert_eq!(q.snapshot(), Some(cached));
    assert!(q.try_start(cached, B).is_err());
    assert!(q.admit(cached, vec![entry(D)]).is_err());
    assert!(q.suspended());
    assert_eq!(q.current(), None);
    assert_eq!(q.reserved(), Some(B));
    assert_eq!(q.pending(), [C]);
    assert!(q.discarded().is_empty());
    assert!(store.pending(id).is_empty());
    for tts in [8, 9] {
        assert!(q.receipt(tts).is_none());
    }
}

fn resume_d(store: &Store, id: GuildId, q: &mut GuildQueue) {
    let fresh = snap(store.voice(id).unwrap());
    assert_eq!(entry(B).signature, entry(D).signature);
    assert!(q.admit(fresh, vec![entry(D)]).unwrap().accepted);
    assert_eq!(q.reserve(), Some(D));
    assert!(q.prepared(D));
    assert!(!q.prepared(B));
    assert!(!q.try_start(fresh, B).unwrap());
    assert!(q.try_start(fresh, D).unwrap());
    assert!(!q.finish(B));
    assert_eq!(q.current(), Some(D));
}

// A revisão global 10 é de aniversário. A notificação que aplica o corte
// é TTS 9. Uma segunda leitura não pode substituir nenhuma das duas.
fn recover_ten(store: &mut Store, id: GuildId, via: Input, cut: u64) -> [ReceiptKey; 2] {
    let image = ten(id, cut);
    let keys = observe(store, id, via, image.clone()).unwrap();
    let [tts, birthday]: [ReceiptKey; 2] = keys.try_into().unwrap();
    assert_eq!(
        (tts.guild_id, tts.section.as_str(), tts.revision),
        (id, "tts", 9)
    );
    assert_eq!(
        (
            birthday.guild_id,
            birthday.section.as_str(),
            birthday.revision
        ),
        (id, "birthday", 10)
    );
    assert!(observe(store, id, via, image).unwrap().is_empty());
    let both = [tts, birthday];
    assert_eq!(store.pending(id), both);
    assert_eq!(
        snap(store.voice(id).unwrap()),
        Snapshot {
            revision: 10,
            tts_revision: 9,
            enabled: true,
            last_disabled: cut,
        }
    );
    both
}

fn replay(store: &mut Store, q: &mut GuildQueue, key: &ReceiptKey, expected: &[u64]) {
    assert_eq!(key.section, "tts");
    let mut pending = store.pending(key.guild_id);
    assert!(pending.contains(key));
    assert_eq!(store.confirm(key), Err(Error::NotApplied));
    let before = q.discarded().len();
    let mut calls = 0;
    let applied = store
        .apply(key, |doc| {
            calls += 1;
            assert_eq!(doc.guild_id, key.guild_id);
            assert_eq!(doc.tts_revision(), key.revision);
            let receipt = q.observe(snap(doc)).unwrap();
            assert_eq!(receipt.tts_revision, key.revision);
            assert_eq!(receipt.discarded, expected);
            receipt.discarded.len()
        })
        .unwrap();
    assert_eq!(calls, 1);
    assert_eq!(&q.discarded()[before..], expected);

    // Perda da resposta após o efeito. A fila continua viva, só o Store reinicia.
    restart(store);
    assert_eq!(store.pending(key.guild_id), pending);
    let redelivered = store
        .apply(key, |_| panic!("efeito repetido na reentrega"))
        .unwrap();
    assert_eq!([applied, redelivered], [expected.len(); 2]);
    assert_eq!(store.pending(key.guild_id), pending);

    store.confirm(key).unwrap();
    pending.retain(|other| other != key);
    assert_eq!(store.pending(key.guild_id), pending);
}

// A reserva e a fala pendente continuam na fila durante a restauração do Store.
fn recover_queue(via: Input, revisions: &[u64]) {
    let mut store = Store::default();
    let (id, mut q) = seed(&mut store, GUILD);
    for &revision in revisions {
        assert_eq!(
            observe(&mut store, id, via, partial(id, revision, 8)),
            Err(Error::InvalidRevision),
            "{via:?}, revisão {revision}"
        );
        blocked(&store, id, &mut q, revision);
        restart(&mut store);
        blocked(&store, id, &mut q, revision);
    }

    // A revisão de aniversário não pode apagar o corte retido no Store.
    let result = observe(&mut store, id, via, ten(id, 0));
    // Reproduz a decisão de promoção pelo documento efetivamente liberado
    // pelo Store, antes de conferir o erro da leitura.
    let started = store
        .voice(id)
        .is_ok_and(|doc| q.try_start(snap(doc), B).unwrap());
    assert!(
        !started,
        "{via:?}, após {revisions:?}: B iniciou com corte zero"
    );
    assert_eq!(result, Err(Error::InvalidRevision));
    blocked(&store, id, &mut q, 10);
    restart(&mut store);
    blocked(&store, id, &mut q, 10);

    let [tts, birthday] = recover_ten(&mut store, id, via, 8);
    let repaired = snap(store.voice(id).unwrap());
    // Ler a imagem corrigida não equivale a aplicar o efeito na fila suspensa.
    assert!(q.try_start(repaired, B).is_err());
    assert!(q.admit(repaired, vec![entry(D)]).is_err());
    assert!(q.receipt(9).is_none());
    replay(&mut store, &mut q, &tts, &[B, C]);
    assert_eq!(store.pending(id), [birthday]);
    assert_eq!(q.snapshot(), Some(repaired));
    assert!(q.receipt(8).is_none());
    assert_eq!(q.receipt(9).unwrap().discarded, [B, C]);
    assert!(q.receipt(10).is_none());
    assert!(!q.try_start(repaired, B).unwrap());
    resume_d(&store, id, &mut q);
}

#[test]
fn raw_eight_missing_enabled_blocks_the_queue_until_ten_is_repaired() {
    recover_queue(Input::Raw, &[8]);
}

#[test]
fn raw_nine_missing_enabled_blocks_the_queue_until_ten_is_repaired() {
    recover_queue(Input::Raw, &[9]);
}

#[test]
fn typed_eight_missing_enabled_blocks_the_queue_until_ten_is_repaired() {
    recover_queue(Input::Typed, &[8]);
}

#[test]
fn typed_nine_missing_enabled_blocks_the_queue_until_ten_is_repaired() {
    recover_queue(Input::Typed, &[9]);
}

#[test]
fn successive_incomplete_reads_preserve_the_same_cut() {
    for via in [Input::Raw, Input::Typed] {
        recover_queue(via, &[8, 9]);
        recover_queue(via, &[9, 8]);
    }
}

#[test]
fn stale_tts_stamp_cannot_release_b_after_an_announced_disable() {
    for via in [Input::Raw, Input::Typed] {
        for stamp in [0, 7] {
            let mut store = Store::default();
            let (id, mut q) = seed(&mut store, GUILD);
            let mut eight = partial(id, 8, 8);
            eight["tts_enabled"] = json!(false);
            eight["dashboard_changed_sections"] = json!(["birthday", "tts"]);
            eight["dashboard_section_revisions"] = json!({"birthday":8, "tts":stamp});
            assert_eq!(
                observe(&mut store, id, via, eight),
                Err(Error::InvalidRevision)
            );
            restart(&mut store);
            blocked(&store, id, &mut q, 8);
            assert_eq!(
                observe(&mut store, id, via, ten(id, 0)),
                Err(Error::InvalidRevision)
            );
            restart(&mut store);
            blocked(&store, id, &mut q, 10);
            let [tts, _] = recover_ten(&mut store, id, via, 8);
            replay(&mut store, &mut q, &tts, &[B, C]);
            assert!(!q.try_start(snap(store.voice(id).unwrap()), B).unwrap());
            resume_d(&store, id, &mut q);
        }
    }
}

fn check_replay(via: Input, cut: u64, missing: &str) {
    let mut store = Store::default();
    let (id, mut q) = seed(&mut store, GUILD);
    let mut nine = partial(id, 9, 0);
    nine["tts_enabled"] = json!(true);
    nine.as_object_mut().unwrap().remove(missing).unwrap();
    assert_eq!(
        observe(&mut store, id, via, nine),
        Err(Error::InvalidRevision)
    );
    blocked(&store, id, &mut q, 9);
    restart(&mut store);
    blocked(&store, id, &mut q, 9);

    let [tts, birthday] = recover_ten(&mut store, id, via, cut);
    let expected: &[u64] = if cut == 0 { &[] } else { &[B, C] };
    replay(&mut store, &mut q, &tts, expected);
    assert_eq!(store.pending(id), [birthday]);
    let fresh = snap(store.voice(id).unwrap());
    assert_eq!(fresh.last_disabled, cut);
    assert_eq!(q.snapshot(), Some(fresh));
    if cut == 0 {
        assert_eq!(q.reserved(), Some(B));
        assert_eq!(q.pending(), [C]);
        assert!(q.try_start(fresh, B).unwrap());
        assert_eq!(q.current(), Some(B));
        assert!(q.finish(B));
        assert_eq!(q.reserve(), Some(C));
    } else {
        assert!(!q.try_start(fresh, B).unwrap());
        resume_d(&store, id, &mut q);
        assert!(q.finish(D));
        assert!(!q.prepared(B));
        assert!(!q.try_start(fresh, B).unwrap());
        assert_eq!(q.reserve(), None);
    }
    assert_eq!(q.discarded(), expected);
}

#[test]
fn zero_discard_replay_keeps_b_then_c() {
    for via in [Input::Raw, Input::Typed] {
        check_replay(via, 0, "tts_last_disabled_revision");
        check_replay(via, 0, "tts_enabled");
    }
}

#[test]
fn confirmed_cut_replay_discards_b_and_c_once_and_allows_d() {
    for via in [Input::Raw, Input::Typed] {
        check_replay(via, 8, "tts_last_disabled_revision");
    }
}

#[test]
fn already_started_b_finishes_once_while_only_c_is_discarded() {
    for via in [Input::Raw, Input::Typed] {
        for prefetch_c in [false, true] {
            let mut store = Store::default();
            let (id, mut q) = seed(&mut store, GUILD);
            let old = snap(store.voice(id).unwrap());
            assert!(q.try_start(old, B).unwrap());
            if prefetch_c {
                assert_eq!(q.reserve(), Some(C));
                assert!(q.prepared(C));
            }
            assert_eq!(
                observe(&mut store, id, via, partial(id, 9, 8)),
                Err(Error::InvalidRevision)
            );
            assert_eq!(store.voice(id), Err(Error::Suspended));
            q.invalidate(9);
            restart(&mut store);
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert!(store.pending(id).is_empty());
            assert_eq!(q.current(), Some(B));
            assert_eq!(q.next(), Some(C));
            assert!(q.discarded().is_empty());

            let [tts, birthday] = recover_ten(&mut store, id, via, 8);
            replay(&mut store, &mut q, &tts, &[C]);
            assert_eq!(store.pending(id), [birthday]);
            assert_eq!(q.current(), Some(B));
            assert_eq!(q.next(), None);
            assert!(q.finish(B));
            assert!(!q.finish(B));
            assert!(!q.prepared(C));
            resume_d(&store, id, &mut q);
            assert_eq!(q.discarded(), [C]);
        }
    }
}

#[test]
fn identical_tokens_and_section_revisions_are_isolated_by_guild() {
    for via in [Input::Raw, Input::Typed] {
        for reverse in [false, true] {
            let mut store = Store::default();
            let (id, mut queue) = seed(&mut store, GUILD);
            let (other, mut control) = seed(&mut store, CONTROL);
            let original = store.voice(other).unwrap().clone();

            // A 9 chega antes da 8. O corte 10 é impossível. Só a resposta
            // atrasada do servidor consultado traz um corte aproveitável.
            assert_eq!(
                observe(&mut store, id, via, partial(id, 9, 10)),
                Err(Error::InvalidRevision)
            );
            blocked(&store, id, &mut queue, 9);
            let mut profile = partial(id, 99, 99);
            profile["type"] = json!("user");
            profile["user_id"] = json!(42);
            let mut foreign = partial(other, 98, 98);
            foreign["tts_enabled"] = json!(false);
            let mut batch = [profile, partial(id, 8, 8), foreign];
            if reverse {
                batch.reverse();
            }
            assert_eq!(store.observe_records(id, batch), Err(Error::NotGuild));
            restart(&mut store);
            blocked(&store, id, &mut queue, 9);
            assert_eq!(store.voice(other), Ok(&original));
            assert!(store.pending(other).is_empty());
            assert_eq!(control.snapshot(), Some(snap(&original)));
            assert_eq!(control.reserved(), Some(B));
            assert_eq!(control.pending(), [C]);
            assert!(!control.suspended());

            // O controle também recebe a 9 impossível, mas não o corte 8.
            assert_eq!(
                observe(&mut store, other, via, partial(other, 9, 10)),
                Err(Error::InvalidRevision)
            );
            blocked(&store, other, &mut control, 9);
            restart(&mut store);
            let intact = recover_ten(&mut store, other, via, 0);

            assert_eq!(
                observe(&mut store, id, via, ten(id, 0)),
                Err(Error::InvalidRevision)
            );
            blocked(&store, id, &mut queue, 10);
            assert_eq!(store.pending(other), intact);
            let missing = ReceiptKey {
                guild_id: id,
                ..intact[0].clone()
            };
            assert_eq!(
                store.apply(&missing, |_| panic!("recibo de outro servidor")),
                Err(Error::UnknownReceipt)
            );
            replay(&mut store, &mut control, &intact[0], &[]);
            let saved = store.voice(other).unwrap().clone();
            assert_eq!(saved.tts_last_disabled_revision, 0);
            assert_eq!(control.snapshot(), Some(snap(&saved)));

            // Nem a 9 agora completa substitui a imagem exigida na 10.
            let mut late = partial(id, 9, 8);
            late["tts_enabled"] = json!(true);
            assert!(observe(&mut store, id, via, late).unwrap().is_empty());
            blocked(&store, id, &mut queue, 10);
            assert_eq!(store.pending(other), intact[1..]);
            let repaired = recover_ten(&mut store, id, via, 8);

            assert_eq!(repaired[0], missing);
            replay(&mut store, &mut queue, &repaired[0], &[B, C]);
            assert_eq!(store.pending(other), intact[1..]);
            resume_d(&store, id, &mut queue);

            // As duas chaves TTS 9 retêm resultados distintos, inclusive
            // após confirmar o outro servidor e restaurar o mesmo Store.
            restart(&mut store);
            for (keys, expected) in [(&intact, 0), (&repaired, 2)] {
                assert_eq!(
                    store.apply(&keys[0], |_| panic!("TTS repetido")),
                    Ok(expected)
                );
                assert_eq!(store.pending(keys[0].guild_id), keys[1..]);
                assert_eq!(keys[1].section, "birthday");
                assert_eq!(
                    store.apply(&keys[1], |doc| {
                        assert_eq!(doc.guild_id, keys[0].guild_id);
                        1
                    }),
                    Ok(1)
                );
                store.confirm(&keys[1]).unwrap();
                assert!(store.pending(keys[0].guild_id).is_empty());
            }
            assert_eq!(store.voice(other), Ok(&saved));
            assert_eq!(store.get(other), Some(&saved));
            assert!(control
                .try_start(snap(store.voice(other).unwrap()), B)
                .unwrap());
            assert_eq!(control.current(), Some(B));
            assert_eq!(control.pending(), [C]);
            assert!(control.discarded().is_empty());
            assert_eq!(queue.current(), Some(D));
            assert_eq!(queue.discarded(), [B, C]);
        }
    }
}

#[test]
fn a_complete_eight_cannot_unlock_a_partial_nine_or_spend_another_guilds_receipts() {
    for via in [Input::Raw, Input::Typed] {
        let mut store = Store::default();
        let (id, mut queue) = seed(&mut store, GUILD);
        let (other, mut control) = seed(&mut store, CONTROL);
        let keys = recover_ten(&mut store, other, via, 0);
        let saved = store.voice(other).unwrap().clone();

        assert_eq!(
            observe(&mut store, id, via, partial(id, 9, 8)),
            Err(Error::InvalidRevision)
        );
        blocked(&store, id, &mut queue, 9);
        restart(&mut store);

        let mut eight = partial(id, 8, 8);
        eight["tts_enabled"] = json!(false);
        assert!(observe(&mut store, id, via, eight).unwrap().is_empty());
        restart(&mut store);
        blocked(&store, id, &mut queue, 9);
        assert_eq!(store.voice(other), Ok(&saved));
        assert_eq!(store.pending(other), keys);

        let repaired = recover_ten(&mut store, id, via, 8);
        replay(&mut store, &mut queue, &repaired[0], &[B, C]);
        assert_eq!(store.pending(other), keys);
        assert_eq!(control.reserved(), Some(B));
        assert_eq!(control.pending(), [C]);
        replay(&mut store, &mut control, &keys[0], &[]);
        assert_eq!(store.pending(other), keys[1..]);
        assert_eq!(store.pending(id), repaired[1..]);
    }
}

// Um carimbo ilegível exige uma leitura íntegra. Sem evidência do
// desligamento nessa guilda, a releitura pode preservar a reserva de B.
fn invalid_maps() -> impl Iterator<Item = Value> {
    [
        json!(null),
        json!("7"),
        json!(true),
        json!([]),
        json!(-1),
        json!(9),
    ]
    .into_iter()
    .flat_map(|bad| [bad.clone(), json!({"tts":bad})])
}

#[test]
fn invalid_stamp_alone_preserves_the_reserved_speech_after_repair() {
    for map in invalid_maps() {
        for (field, value) in [
            ("dashboard_changed_sections", None),
            ("tts_enabled", None),
            ("tts_enabled", Some(json!(true))),
            ("tts_last_disabled_revision", None),
            ("tts_last_disabled_revision", Some(json!(0))),
            ("tts_last_disabled_revision", Some(json!(9))),
            ("guild_id", Some(json!(CONTROL))),
        ] {
            let mut store = Store::default();
            let (id, mut q) = seed(&mut store, GUILD);
            let mut eight = partial(id, 8, 8);
            eight["tts_enabled"] = json!(false);
            eight["dashboard_section_revisions"] = map.clone();
            if let Some(replacement) = value {
                eight[field] = replacement;
            } else {
                eight.as_object_mut().unwrap().remove(field).unwrap();
            }
            assert!(store.observe_records(id, [eight]).is_err());
            restart(&mut store);
            blocked(&store, id, &mut q, 8);
            let [tts, _] = recover_ten(&mut store, id, Input::Raw, 0);
            replay(&mut store, &mut q, &tts, &[]);
            let state = snap(store.voice(id).unwrap());
            assert!(q.try_start(state, B).unwrap(), "{field}, {map}");
            assert_eq!(q.current(), Some(B));
            assert_eq!(q.pending(), [C]);
            assert!(q.discarded().is_empty());
        }
    }
}

#[test]
fn both_orders_of_incomplete_disables_accept_the_first_valid_repair() {
    for via in [Input::Raw, Input::Typed] {
        for reverse in [false, true] {
            let mut store = Store::default();
            let (id, mut q) = seed(&mut store, GUILD);
            let eight = json!({
                "type":"guild", "guild_id":id, "dashboard_revision":8,
                "dashboard_changed_sections":["tts"],
                "tts_enabled":false, "tts_last_disabled_revision":8
            });
            let mut repair = ten(id, 9);
            repair["dashboard_changed_sections"] = json!(["general", "birthday"]);
            repair["tts_enabled"] = json!(false);
            let mut reads = [eight, repair.clone()];
            if reverse {
                reads.reverse();
            }
            for image in reads {
                assert_eq!(
                    observe(&mut store, id, via, image),
                    Err(Error::InvalidRevision)
                );
                restart(&mut store);
                assert_eq!(store.voice(id), Err(Error::Suspended));
                assert!(store.pending(id).is_empty());
            }
            blocked(&store, id, &mut q, 10);
            repair["dashboard_section_revisions"]["general"] = json!(10);
            repair["tts_last_disabled_revision"] = json!(8);
            let keys = store.observe_records(id, [repair.clone()]).unwrap();
            assert_eq!(keys.len(), 3);
            assert_eq!((keys[0].section.as_str(), keys[0].revision), ("tts", 9));
            assert!(store.observe_records(id, [repair]).unwrap().is_empty());
            assert_eq!(store.pending(id), keys);
            assert_eq!(store.voice(id).unwrap().tts_last_disabled_revision, 8);
        }
    }
}

#[test]
fn legacy_and_versioned_queues_require_the_announced_cut_before_first_frame() {
    for via in [Input::Raw, Input::Typed] {
        for versioned in [false, true] {
            for stamp in [None, Some(0), Some(7), Some(8)] {
                let mut store = Store::default();
                let id: GuildId = GUILD.parse().unwrap();
                let mut seven = json!({
                    "type":"guild", "guild_id":id, "dashboard_revision":7, "tts_enabled":true
                });
                if versioned {
                    seven["dashboard_section_revisions"] = json!({"tts":7});
                    seven["tts_last_disabled_revision"] = json!(0);
                }
                store.observe_records(id, [seven]).unwrap();
                let mut q = GuildQueue::new(3).unwrap();
                let state = snap(store.voice(id).unwrap());
                assert!(q.admit(state, vec![entry(B), entry(C)]).unwrap().accepted);
                assert_eq!(q.reserve(), Some(B));
                assert!(q.prepared(B));
                let mut eight = partial(id, 8, 8);
                eight["tts_enabled"] = json!(false);
                eight["dashboard_changed_sections"] = json!(["birthday", "tts"]);
                eight["dashboard_section_revisions"] = json!({"birthday":8});
                if let Some(n) = stamp {
                    eight["dashboard_section_revisions"]["tts"] = json!(n);
                }
                let result = observe(&mut store, id, via, eight);
                if stamp == Some(8) {
                    assert_eq!(result.unwrap().len(), 2);
                } else {
                    assert_eq!(result, Err(Error::InvalidRevision));
                    blocked(&store, id, &mut q, 8);
                }
                restart(&mut store);
                assert_eq!(
                    store.observe_records(id, [ten(id, 0)]),
                    Err(Error::InvalidRevision)
                );
                assert_eq!(store.voice(id), Err(Error::Suspended));
                q.invalidate(10);
                assert!(q.try_start(state, B).is_err());
                let keys = store.observe_records(id, [ten(id, 8)]).unwrap();
                assert_eq!(keys.len(), 2);
                let repaired = snap(store.voice(id).unwrap());
                q.observe(repaired).unwrap();
                assert!(!q.try_start(repaired, B).unwrap());
                assert_eq!(q.discarded(), [B, C]);
                resume_d(&store, id, &mut q);
            }
        }
    }
}

#[test]
fn explicit_disable_must_block_b_even_with_invalid_stamp() {
    for map in invalid_maps() {
        let mut store = Store::default();
        let (id, mut q) = seed(&mut store, GUILD);
        let mut eight = partial(id, 8, 8);
        eight["tts_enabled"] = json!(false);
        eight["dashboard_section_revisions"] = map.clone();
        assert!(store.observe_records(id, [eight]).is_err());
        restart(&mut store);
        blocked(&store, id, &mut q, 8);
        assert_eq!(
            store.observe_records(id, [ten(id, 0)]),
            Err(Error::InvalidRevision),
            "{map}"
        );
        blocked(&store, id, &mut q, 10);
        let [tts, _] = recover_ten(&mut store, id, Input::Raw, 8);
        replay(&mut store, &mut q, &tts, &[B, C]);
        resume_d(&store, id, &mut q);
    }
}

#[test]
fn bot_refresh_neither_bypasses_a_new_cut_nor_invents_one() {
    for cut in [false, true] {
        let mut store = Store::default();
        let (id, mut queue) = seed(&mut store, GUILD);
        let old = store.get(id).unwrap().clone();
        let mut current = if cut {
            old.advance(7, "tts", Some(false)).unwrap()
        } else {
            old.clone()
        };
        current.extra.insert("bot_prefix".into(), json!("!"));
        current
            .extra
            .insert("tts_voice_channel_id".into(), json!(411));
        current
            .extra
            .insert("tts_voice_session_id".into(), json!("new"));
        let read = store.begin_bot_read(id).unwrap();
        let outcome = store.finish_bot_read(read, current.clone());
        assert!(store.pending(id).is_empty());
        if cut {
            assert_eq!(outcome, Err(Error::Conflict));
            assert_eq!(store.voice(id), Err(Error::Suspended));
            restart(&mut store);
            store.observe(old).unwrap();
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert_eq!(store.observe(current.clone()).unwrap().len(), 1);
        } else {
            outcome.unwrap();
            store.observe(old).unwrap();
        }
        let doc = store.voice(id).unwrap();
        assert_eq!(doc, &current);
        let view = snap(doc);
        queue.observe(view).unwrap();
        assert_eq!(queue.try_start(view, B).unwrap(), !cut);
        if cut {
            assert_eq!(queue.discarded(), [B, C]);
        } else {
            assert_eq!(queue.pending(), [C]);
        }
    }
}

#[test]
fn birthday_does_not_supersede_contradictory_evidence_for_the_current_tts_revision() {
    for via in [Input::Raw, Input::Typed] {
        for reboot in [false, true] {
            let mut store = Store::default();
            let (id, mut q) = seed(&mut store, GUILD);
            let mut twelve = json!(store.get(id).unwrap());
            twelve["dashboard_revision"] = json!(12);
            twelve["dashboard_section_revisions"] = json!({"tts":12});
            let on = GuildDocument::from_records([twelve.clone()]).unwrap();
            let calendar = on.advance(12, "birthday", None).unwrap();
            store.observe(on.clone()).unwrap();
            store.observe(calendar.clone()).unwrap();
            let pending = store.pending(id);
            q.observe(snap(&calendar)).unwrap();
            // A 12 confirma a mesma seção TTS ainda vigente na 13.
            twelve["tts_enabled"] = json!(false);
            twelve["tts_last_disabled_revision"] = json!(12);
            let result = observe(&mut store, id, via, twelve);
            if reboot {
                restart(&mut store);
            }
            if store.voice(id).is_err() {
                q.invalidate(calendar.dashboard_revision);
            }
            assert!(
                q.try_start(snap(&calendar), B).is_err(),
                "B não pode iniciar antes da fonte"
            );
            assert_eq!(result, Err(Error::InvalidRevision));
            assert_eq!(store.get(id), Some(&calendar));
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert_eq!(store.observe(calendar.clone()), Err(Error::Suspended));
            assert_eq!(store.pending(id), pending);
            assert_eq!(store.reconfirm_voice(id, on), Err(Error::InvalidRevision));
            assert!(store
                .reconfirm_voice(id, calendar.clone())
                .unwrap()
                .is_empty());
            q.observe(snap(store.voice(id).unwrap())).unwrap();
            assert!(q.try_start(snap(&calendar), B).unwrap());
            assert_eq!(q.pending(), [C]);
            assert!(q.discarded().is_empty());
            assert_eq!(store.pending(id), pending);
        }
    }
}
