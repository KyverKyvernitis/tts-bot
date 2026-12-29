//! #32. O Store conserva confirmações e recibos. Cada reinício cria filas novas.
use super::{entry, ready, restart, B, C};
use osaka_store::{Error, GuildDocument, GuildId, ReceiptKey, Store};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{json, Value};
use std::slice;

fn guilds() -> [GuildId; 2] {
    ["411", "422"].map(|id| id.parse().unwrap())
}

fn seven(id: GuildId, cut: Option<u64>) -> Value {
    let mut image = json!({
        "type":"guild", "guild_id":id, "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7}, "tts_enabled":true,
        "bot_prefix":"!", "tts_defaults":{"voice":"pt-BR-FranciscaNeural"}
    });
    if let Some(revision) = cut {
        image["tts_last_disabled_revision"] = json!(revision);
    }
    image
}

fn receipt(guild_id: GuildId, section: &str, revision: u64) -> ReceiptKey {
    ReceiptKey {
        guild_id,
        section: section.into(),
        revision,
    }
}

fn prepare(api: &mut VoiceConsumer, id: GuildId) -> Reservation {
    assert!(api.admit(id, vec![entry(B), entry(C)]).unwrap().accepted);
    let b = ready(api, id, B);
    assert_eq!(api.queue(id).unwrap().pending(), [C]);
    b
}

fn checkpoint(id: GuildId, cut: Option<u64>) -> Store {
    let mut store = Store::default();
    let read = store.observe_records(id, [seven(id, cut)]);
    assert_eq!(json!(store.get(id).unwrap()), seven(id, cut), "{read:?}");
    assert!(store.pending(id).is_empty());
    if cut.is_some() {
        assert_eq!(read, Ok(vec![]));
    }
    store
}

#[test]
fn unknown_cut_survives_restart_without_suspending_the_other_guild() {
    let [id, other] = guilds();
    let mut store = checkpoint(id, None);
    assert_eq!(
        store.observe_records(other, [seven(other, Some(0))]),
        Ok(vec![])
    );
    let mut api = restart(&store);
    for _ in 0..2 {
        assert_eq!(json!(api.store().get(id).unwrap()), seven(id, None));
        assert_eq!(api.store().voice(id), Err(Error::Suspended));
        assert_eq!(api.admit(id, vec![entry(B)]), Err(Error::Suspended));
        assert!(api.reserve(id).is_none() && api.queue(id).is_none());
        assert!(api.store().pending(id).is_empty());

        let control = prepare(&mut api, other);
        assert_eq!(api.try_start(&control), Ok(true));
        assert!(api.finish(&control));
        assert_eq!(api.store().voice(id), Err(Error::Suspended));
        api = restart(api.store());
    }
}

fn repair_seven(cut: u64, from_source: bool) {
    let id = guilds()[0];
    let mut api = restart(&checkpoint(id, None));
    assert_eq!(json!(api.store().get(id).unwrap()), seven(id, None));
    let complete = seven(id, Some(cut));
    let result = if from_source {
        api.reconfirm_voice(id, |requested| {
            assert_eq!(requested, id);
            GuildDocument::from_records([complete.clone()])
        })
    } else {
        api.observe_records(id, [complete.clone()])
    };
    assert_eq!(result, Ok(vec![]));
    assert_eq!(json!(api.store().voice(id).unwrap()), complete);
    assert!(api.store().pending(id).is_empty());

    // A presença do zero e o corte histórico são dados da base, não eventos.
    let mut restored = restart(api.store());
    assert_eq!(json!(restored.store().voice(id).unwrap()), complete);
    for revision in [3, 7] {
        assert_eq!(
            restored.deliver(&receipt(id, "tts", revision)),
            Err(Error::UnknownReceipt)
        );
    }
    let b = prepare(&mut restored, id);
    assert_eq!(restored.observe_records(id, [complete.clone()]), Ok(vec![]));
    assert_eq!(
        restored.reconfirm_voice(id, |_| GuildDocument::from_records([complete])),
        Ok(vec![])
    );
    assert!(restored.store().pending(id).is_empty());
    let queue = restored.queue(id).unwrap();
    assert_eq!(queue.snapshot().unwrap().last_disabled, cut);
    assert!(queue.discarded().is_empty());
    assert_eq!(queue.pending(), [C]);
    assert_eq!(restored.try_start(&b), Ok(true));
    assert_eq!(restored.try_start(&b), Ok(false));
    assert!(restored.finish(&b));
}

#[test]
fn reread_after_restart_fills_explicit_zero_at_seven() {
    repair_seven(0, false);
}

#[test]
fn reread_after_restart_fills_historical_cut_at_seven() {
    repair_seven(3, false);
}

#[test]
fn source_after_restart_fills_explicit_zero_at_seven() {
    repair_seven(0, true);
}

#[test]
fn source_after_restart_fills_historical_cut_at_seven() {
    repair_seven(3, true);
}

#[test]
fn a_contradiction_holds_the_prepared_item_until_confirmation_in_its_own_guild() {
    let [id, other] = guilds();
    let known = seven(id, Some(3));
    let mut api = restart(&checkpoint(id, Some(3)));
    assert_eq!(
        api.observe_records(other, [seven(other, Some(3))]),
        Ok(vec![])
    );
    let b = prepare(&mut api, id);
    let control = prepare(&mut api, other);
    assert_eq!(
        api.observe_records(id, [seven(id, Some(0))]),
        Err(Error::InvalidRevision)
    );
    assert_eq!(api.try_start(&b), Err(Error::Suspended));
    assert_eq!(
        api.observe_records(id, [known.clone()]),
        Err(Error::Suspended)
    );
    let q = api.queue(id).unwrap();
    assert!(q.suspended() && q.discarded().is_empty());
    assert_eq!(q.reserved(), Some(B));
    assert_eq!(q.pending(), [C]);
    assert_eq!(api.try_start(&control), Ok(true));

    let mut restored = restart(api.store());
    assert!(restored.queue(id).is_none());
    assert_eq!(restored.try_start(&b), Err(Error::Suspended));
    for consumer in [&mut api, &mut restored] {
        assert_eq!(json!(consumer.store().get(id).unwrap()), known);
        assert_eq!(
            consumer.reconfirm_voice(id, |_| GuildDocument::from_records([known.clone()])),
            Ok(vec![])
        );
        assert!(consumer.store().pending(id).is_empty());
    }
    assert_eq!(api.try_start(&b), Ok(true));
    assert_eq!(api.queue(id).unwrap().pending(), [C]);
    assert!(api.finish(&control));
    let fresh = prepare(&mut restored, id);
    assert_eq!(restored.try_start(&b), Ok(false));
    assert!(!restored.abort(&b));
    assert_eq!(restored.try_start(&fresh), Ok(true));
}

#[test]
fn an_unapplied_receipt_cannot_be_acknowledged_or_run_during_suspension() {
    let id = guilds()[0];
    let mut store = checkpoint(id, Some(0));
    let off = store
        .get(id)
        .unwrap()
        .advance(7, "tts", Some(false))
        .unwrap();
    let cut = receipt(id, "tts", 8);
    assert_eq!(store.observe(off.clone()), Ok(vec![cut.clone()]));
    store.require_voice_confirmation(id);
    let mut api = restart(&store);
    assert_eq!(api.deliver(&cut), Err(Error::Suspended));
    assert_eq!(api.confirm(&cut), Err(Error::NotApplied));
    assert_eq!(api.store().pending(id), slice::from_ref(&cut));
    assert_eq!(api.reconfirm_voice(id, |_| Ok(off)), Ok(vec![]));
    assert_eq!(api.deliver(&cut), Ok(0));
    let mut restored = restart(api.store());
    assert_eq!(restored.deliver(&cut), Ok(0));
    assert_eq!(restored.confirm(&cut), Ok(()));
    assert!(restored.store().pending(id).is_empty());
}

#[test]
fn lost_receipts_keep_their_original_counts_across_restarts_and_guilds() {
    let [id, other] = guilds();
    let mut api = restart(&checkpoint(id, Some(3)));
    assert_eq!(
        api.observe_records(other, [seven(other, Some(3))]),
        Ok(vec![])
    );
    let old = prepare(&mut api, id);
    let cut = receipt(id, "tts", 8);
    let control = receipt(other, "tts", 8);
    for key in [&cut, &control] {
        let guild = key.guild_id;
        let off = api
            .store()
            .get(guild)
            .unwrap()
            .advance(7, "tts", Some(false))
            .unwrap();
        assert_eq!(
            api.observe_records(guild, [json!(off)]),
            Ok(vec![key.clone()])
        );
    }
    assert_eq!(api.queue(id).unwrap().discarded(), [B, C]);
    assert_eq!(api.try_start(&old), Ok(false));
    assert_eq!(api.deliver(&cut), Ok(2));
    assert_eq!(api.deliver(&control), Ok(0));
    let on = api
        .store()
        .get(id)
        .unwrap()
        .advance(8, "tts", Some(true))
        .unwrap();
    let birthday = on.advance(9, "birthday", None).unwrap();
    let enabled = receipt(id, "tts", 9);
    let calendar = receipt(id, "birthday", 10);
    assert_eq!(
        api.observe_records(id, [json!(on)]),
        Ok(vec![enabled.clone()])
    );
    assert_eq!(
        api.observe_records(id, [json!(birthday)]),
        Ok(vec![calendar.clone()])
    );

    // Resposta perdida antes da confirmação. A fila nova usa os mesmos tokens.
    let mut restored = restart(api.store());
    assert_eq!(
        restored.store().pending(id),
        [cut.clone(), enabled.clone(), calendar.clone()]
    );
    let fresh = prepare(&mut restored, id);
    for _ in 0..2 {
        assert_eq!(restored.deliver(&cut), Ok(2));
        assert_eq!(restored.deliver(&enabled), Ok(0));
        assert_eq!(restored.deliver(&control), Ok(0));
        restored.confirm(&cut).unwrap();
        restored.confirm(&enabled).unwrap();
    }
    assert_eq!(restored.confirm(&calendar), Err(Error::InvalidUpdate));
    assert_eq!(restored.store().pending(id), slice::from_ref(&calendar));
    assert_eq!(restored.store().pending(other), slice::from_ref(&control));
    assert_eq!(restored.try_start(&old), Ok(false));
    assert_eq!(restored.try_start(&fresh), Ok(true));
    assert_eq!(restored.queue(id).unwrap().pending(), [C]);
    assert!(restored.queue(id).unwrap().discarded().is_empty());

    let mut confirmed = restart(restored.store());
    assert_eq!(confirmed.deliver(&cut), Ok(2));
    assert_eq!(confirmed.deliver(&enabled), Ok(0));
    assert_eq!(confirmed.deliver(&control), Ok(0));
    confirmed.confirm(&control).unwrap();
    assert!(confirmed.store().pending(other).is_empty());
    assert_eq!(confirmed.store().pending(id), [calendar]);
}
