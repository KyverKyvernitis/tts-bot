//! #32 / #44. O cache 12 não confirma a fonte após indício de desligamento 13.
//! Depois do reinício, tentar uma fala nova. Testar só a reserva da instância
//! antiga esconderia uma liberação indevida da voz.
use super::{cache_twelve, entry, ready, restart, A, B, C, D};
use osaka_store::{Error, GuildDocument};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{json, Value};

#[derive(Clone, Copy, Debug, PartialEq)]
enum Case {
    Legacy,
    Typed,
    BothInvalid,
    LegibleCut,
    ForeignProfile,
}

fn records(case: Case, off: &GuildDocument, bad: Value) -> Vec<Vec<Value>> {
    let mut raw = json!(off);
    if case != Case::LegibleCut {
        raw["dashboard_revision"] = bad.clone();
    }
    if case == Case::Typed {
        return vec![vec![raw]];
    }
    if case == Case::ForeignProfile {
        raw["user_id"] = json!(42);
        raw["guild_id"] = json!(3 - off.guild_id.get());
    }
    raw.as_object_mut().unwrap().remove("type");
    let mut null = raw.clone();
    null["type"] = Value::Null;
    let mut empty = raw.clone();
    empty["type"] = json!("");

    let mut batches = Vec::new();
    for legacy in [raw, null, empty] {
        if matches!(case, Case::BothInvalid | Case::LegibleCut) {
            let typed = json!({"type":"guild","guild_id":off.guild_id,"dashboard_revision":bad});
            batches.push(vec![legacy.clone(), typed.clone()]);
            batches.push(vec![typed, legacy]);
        } else {
            batches.push(vec![legacy]);
        }
    }
    batches
}

fn confirm_and_resume(voice: &mut VoiceConsumer, off: &GuildDocument, b: &Reservation) {
    let id = off.guild_id;
    let had_queue = voice.queue(id).is_some();
    let keys = voice
        .reconfirm_voice(id, |requested| {
            assert_eq!(requested, id);
            Ok(off.clone())
        })
        .unwrap();
    assert_eq!(voice.store().voice(id), Ok(off));
    assert_eq!(keys.len(), 1);
    assert_eq!(keys[0].revision, 13);
    assert_eq!(voice.deliver(&keys[0]), Ok(if had_queue { 2 } else { 0 }));
    voice.confirm(&keys[0]).unwrap();
    assert!(voice.store().pending(id).is_empty());
    assert_eq!(voice.try_start(b), Ok(false));
    if let Some(q) = voice.queue(id) {
        assert_eq!(q.discarded(), [B, C]);
        assert!(q.pending().is_empty() && q.reserved().is_none());
    }

    // O corte confirmado descarta B e C. Após reinício, o número de B pode
    // ser usado de novo, mas a reserva antiga não pode operar a nova fila.
    let on = off.advance(13, "tts", Some(true)).unwrap();
    let resumed = voice.observe_records(id, [json!(on)]).unwrap();
    assert_eq!(resumed.len(), 1);
    assert_eq!(resumed[0].revision, 14);
    assert_eq!(voice.deliver(&resumed[0]), Ok(0));
    let token = if had_queue { D } else { B };
    assert!(voice.admit(id, vec![entry(token)]).unwrap().accepted);
    let fresh = ready(voice, id, token);
    assert!(!voice.abort(b));
    assert_eq!(voice.try_start(b), Ok(false));
    assert_eq!(voice.try_start(&fresh), Ok(true));
    assert!(!voice.finish(b));
    assert!(voice.finish(&fresh));
}

fn replay_cache(voice: &mut VoiceConsumer, cache: &GuildDocument, profile: bool) {
    let id = cache.guild_id;
    if !profile {
        assert_eq!(voice.store().voice(id), Err(Error::Suspended));
    }
    // O veredito da matriz depende da tentativa de partida após a releitura.
    match voice.observe_records(id, [json!(cache)]) {
        Ok(keys) => assert!(keys.is_empty()),
        Err(error) => assert_eq!(error, Error::Suspended),
    }
    assert_eq!(voice.store().get(id), Some(cache));
    assert!(voice.store().pending(id).is_empty());
}

fn attempt(
    cache: &GuildDocument,
    off: &GuildDocument,
    batch: Vec<Value>,
    bot: bool,
    profile: bool,
) -> (bool, bool) {
    let id = cache.guild_id;
    let other = cache_twelve(3 - id.get());
    let ctrl = other.guild_id;
    let mut live = VoiceConsumer::new(3).unwrap();
    for doc in [cache, &other] {
        assert_eq!(live.observe_records(doc.guild_id, [json!(doc)]), Ok(vec![]));
    }
    assert!(
        live.admit(id, [A, B, C].map(entry).into())
            .unwrap()
            .accepted
    );
    let a = ready(&mut live, id, A);
    assert_eq!(live.try_start(&a), Ok(true));
    let b = ready(&mut live, id, B);
    assert!(live.admit(ctrl, vec![entry(B)]).unwrap().accepted);
    let control = ready(&mut live, ctrl, B);

    if bot {
        assert!(live.read_bot_records(id, |_| Ok(batch)).is_err());
    } else {
        assert!(live.observe_records(id, batch).is_err());
    }
    assert_eq!(live.store().get(id), Some(cache));
    assert!(live.store().pending(id).is_empty());
    let queue = live.queue(id).unwrap();
    assert_eq!(queue.current(), Some(A));
    assert_eq!(queue.reserved(), Some(B));
    assert_eq!(queue.pending(), [C]);
    assert!(queue.discarded().is_empty());
    assert_eq!(queue.suspended(), !profile);
    assert!(live.finish(&a));
    if !profile {
        assert_eq!(live.try_start(&b), Err(Error::Suspended));
    }
    let mut restored = restart(live.store());
    assert!(restored.queue(id).is_none());
    for voice in [&mut live, &mut restored] {
        replay_cache(voice, cache, profile);
        assert_eq!(voice.store().voice(ctrl), Ok(&other));
    }
    assert_eq!(live.try_start(&control), Ok(true));
    assert!(restored.admit(ctrl, vec![entry(B)]).unwrap().accepted);
    let fresh_control = ready(&mut restored, ctrl, B);
    assert_eq!(restored.try_start(&fresh_control), Ok(true));

    let started = match live.try_start(&b) {
        Ok(true) => {
            assert_eq!(live.queue(id).unwrap().current(), Some(B));
            true
        }
        Err(Error::Suspended) => {
            assert_eq!(live.store().voice(id), Err(Error::Suspended));
            assert_eq!(live.admit(id, vec![entry(D)]), Err(Error::Suspended));
            let q = live.queue(id).unwrap();
            assert!(q.suspended() && q.current().is_none());
            assert_eq!(q.reserved(), Some(B));
            assert_eq!(q.pending(), [C]);
            confirm_and_resume(&mut live, off, &b);
            false
        }
        result => panic!("partida de B inesperada: {result:?}"),
    };
    let restarted = match restored.admit(id, vec![entry(B)]) {
        Ok(admission) => {
            assert!(admission.accepted);
            let fresh = ready(&mut restored, id, B);
            assert_eq!(restored.try_start(&b), Ok(false));
            assert!(!restored.abort(&b));
            assert_eq!(restored.try_start(&fresh), Ok(true));
            true
        }
        Err(Error::Suspended) => {
            assert_eq!(restored.store().voice(id), Err(Error::Suspended));
            assert!(restored.reserve(id).is_none());
            assert_eq!(restored.try_start(&b), Err(Error::Suspended));
            assert!(restored.queue(id).is_none());
            confirm_and_resume(&mut restored, off, &b);
            false
        }
        result => panic!("admissão inesperada após reinício: {result:?}"),
    };
    assert!(live.finish(&control) && restored.finish(&fresh_control));
    (started, restarted)
}

fn matrix(case: Case, expected: usize) {
    let mut total = 0;
    let mut live = 0;
    let mut restored = 0;
    let profile = case == Case::ForeignProfile;
    for guild in [1, 2] {
        let cache = cache_twelve(guild);
        let off = cache.advance(12, "tts", Some(false)).unwrap();
        for bot in [false, true] {
            for bad in [Value::Null, json!("13"), json!([13])] {
                for batch in records(case, &off, bad) {
                    let (before, after) = attempt(&cache, &off, batch, bot, profile);
                    total += 1;
                    live += usize::from(before);
                    restored += usize::from(after);
                }
            }
        }
    }
    let allowed = if profile { expected } else { 0 };
    assert_eq!(
        (total, live, restored),
        (expected, allowed, allowed),
        "{case:?} (casos, partidas com cache 12, partidas após reinício)"
    );
}

#[test]
fn legacy_cut_requires_the_source() {
    matrix(Case::Legacy, 36);
}

#[test]
fn typed_cut_requires_the_source() {
    matrix(Case::Typed, 12);
}

#[test]
fn two_invalid_records_require_the_source_in_both_orders() {
    matrix(Case::BothInvalid, 72);
}

#[test]
fn a_legible_cut_in_either_position_still_blocks_the_cache() {
    matrix(Case::LegibleCut, 72);
}

#[test]
fn a_foreign_profile_cannot_suspend_either_guild() {
    matrix(Case::ForeignProfile, 36);
}
