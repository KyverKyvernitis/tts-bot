//! Reservas em trânsito durante a suspensão e a confirmação do primeiro quadro.
use super::{cache_twelve, entry, ready, A, B, C, D};
use osaka_store::{Error, GuildDocument};
use osaka_voice::VoiceConsumer;
use serde_json::json;

fn active(tokens: &[u64]) -> (VoiceConsumer, GuildDocument) {
    let doc = cache_twelve(1);
    let mut voice = VoiceConsumer::new(3).unwrap();
    let id = doc.guild_id;
    voice.observe_records(id, [json!(doc)]).unwrap();
    let entries = tokens.iter().copied().map(entry).collect();
    assert!(voice.admit(id, entries).unwrap().accepted);
    (voice, doc)
}

#[test]
fn two_replies_in_reverse_order_cannot_resolve_a_cut_hint() {
    let (mut voice, doc) = active(&[B, C]);
    let id = doc.guild_id;
    let first = voice.read_bot(id, |_| Ok(doc.clone())).unwrap();
    let b = ready(&mut voice, id, B);
    let second = voice
        .read_bot_records(id, |_| Ok(vec![json!(doc)]))
        .unwrap();

    let off = doc.advance(12, "tts", Some(false)).unwrap();
    let mut hint = json!(off);
    hint["dashboard_revision"] = json!("13");
    assert!(voice.observe_records(id, [hint]).is_err());
    assert_eq!(voice.finish_bot_read(second), Err(Error::Conflict));
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert_eq!(voice.finish_bot_read(first), Err(Error::Conflict));
    assert_eq!(voice.store().get(id), Some(&doc));
    assert!(voice.store().pending(id).is_empty());

    let replay = voice.observe_records(id, [json!(doc)]);
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert_eq!(replay, Err(Error::Suspended));
    assert_eq!(voice.store().voice(id), Err(Error::Suspended));
    let queue = voice.queue(id).unwrap();
    assert_eq!(queue.reserved(), Some(B));
    assert_eq!(queue.pending(), [C]);
    assert!(queue.discarded().is_empty());

    let keys = voice.reconfirm_voice(id, |_| Ok(off)).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!(keys[0].revision, 13);
    assert_eq!(voice.deliver(&keys[0]), Ok(2));
    assert_eq!(voice.queue(id).unwrap().discarded(), [B, C]);
    assert_eq!(voice.try_start(&b), Ok(false));
}

#[test]
fn playing_audio_can_finish_while_the_next_frame_waits_for_confirmation() {
    let (mut voice, doc) = active(&[A, B, C]);
    let id = doc.guild_id;
    let a = ready(&mut voice, id, A);
    assert_eq!(voice.try_start(&a), Ok(true));
    let b = ready(&mut voice, id, B);
    let late = voice.read_bot(id, |_| Ok(doc.clone())).unwrap();
    let mut conflict = json!(doc);
    conflict["tts_enabled"] = json!(false);
    conflict["tts_last_disabled_revision"] = json!(12);
    let newer = voice.read_bot_records(id, |_| Ok(vec![conflict])).unwrap();
    assert_eq!(voice.finish_bot_read(newer), Err(Error::InvalidRevision));
    assert_eq!(voice.queue(id).unwrap().current(), Some(A));
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert!(voice.finish(&a));
    assert!(!voice.finish(&a));
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert_eq!(
        voice.reconfirm_voice(id, |_| Err(Error::Unavailable)),
        Err(Error::Unavailable)
    );
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    assert!(!voice.release_idle(id));

    // A fonte confirmou a mesma imagem. Não há novo efeito para acordar a fila.
    assert!(voice
        .reconfirm_voice(id, |_| Ok(doc.clone()))
        .unwrap()
        .is_empty());
    assert_eq!(voice.finish_bot_read(late), Err(Error::Conflict));
    assert_eq!(voice.store().voice(id), Ok(&doc));
    assert!(voice.store().pending(id).is_empty());
    assert_eq!(voice.try_start(&b), Ok(true));
    assert_eq!(voice.try_start(&b), Ok(false));
    assert!(voice.finish(&b));
    assert!(voice.queue(id).unwrap().discarded().is_empty());
    assert_eq!(voice.reserve(id).unwrap().token(), C);
}

#[test]
fn a_confirmed_pause_drops_only_unstarted_audio_and_a_late_reply_cannot_block_d() {
    let (mut voice, doc) = active(&[A, B, C]);
    let id = doc.guild_id;
    let a = ready(&mut voice, id, A);
    assert_eq!(voice.try_start(&a), Ok(true));
    let b = ready(&mut voice, id, B);
    let off = doc.advance(12, "tts", Some(false)).unwrap();
    let mut hint = json!(off);
    hint["dashboard_revision"] = json!([13]);
    assert!(voice.read_bot_records(id, |_| Ok(vec![hint])).is_err());
    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
    let late = voice.read_bot(id, |_| Ok(doc.clone())).unwrap();
    let cut = voice
        .reconfirm_voice(id, |_| Ok(off.clone()))
        .unwrap()
        .remove(0);
    assert_eq!(voice.deliver(&cut), Ok(2));
    let queue = voice.queue(id).unwrap();
    assert_eq!(queue.current(), Some(A));
    assert_eq!(queue.discarded(), [B, C]);
    assert!(voice.finish(&a));
    assert!(!voice.admit(id, vec![entry(D)]).unwrap().accepted);
    assert!(voice.reserve(id).is_none());

    let on = off.advance(13, "tts", Some(true)).unwrap();
    let resume = voice.reconfirm_voice(id, |_| Ok(on)).unwrap().remove(0);
    assert_eq!(voice.deliver(&resume), Ok(0));
    assert!(voice.admit(id, vec![entry(D)]).unwrap().accepted);
    let d = ready(&mut voice, id, D);
    assert_eq!(voice.finish_bot_read(late), Err(Error::Conflict));
    assert_eq!(voice.deliver(&cut), Ok(2));
    assert!(!voice.abort(&b));
    assert_eq!(voice.try_start(&b), Ok(false));
    assert_eq!(voice.try_start(&d), Ok(true));
    assert_eq!(voice.queue(id).unwrap().discarded(), [B, C]);
    assert!(voice.finish(&d));
}

#[test]
fn a_revoked_reservation_cannot_operate_on_a_live_peer_with_the_same_token() {
    let (mut original, doc) = active(&[B, C]);
    let id = doc.guild_id;
    let old = ready(&mut original, id, B);
    let off = doc.advance(12, "tts", Some(false)).unwrap();
    original.observe_records(id, [json!(off)]).unwrap();
    assert_eq!(original.try_start(&old), Ok(false));

    // As duas instâncias continuam vivas, com o mesmo servidor e os mesmos tokens.
    let (mut peer, _) = active(&[B, C]);
    let fresh = peer.reserve(id).unwrap();
    assert_eq!(old.token(), fresh.token());
    assert!(!peer.prepared(&old));
    assert_eq!(peer.try_start(&fresh), Ok(false));
    assert!(peer.prepared(&fresh));
    assert_eq!(
        peer.read_bot(id, |_| Err(Error::InvalidDocument))
            .unwrap_err(),
        Error::InvalidDocument
    );
    assert!(!peer.abort(&old));
    assert_eq!(peer.try_start(&fresh), Err(Error::Suspended));
    assert!(peer.reconfirm_voice(id, |_| Ok(doc)).unwrap().is_empty());
    assert!(!peer.abort(&old));
    assert_eq!(peer.try_start(&old), Ok(false));
    assert_eq!(peer.queue(id).unwrap().reserved(), Some(B));
    assert_eq!(peer.try_start(&fresh), Ok(true));
    assert!(!peer.finish(&old));
    assert_eq!(peer.queue(id).unwrap().current(), Some(B));
    assert!(peer.finish(&fresh));
    assert_eq!(peer.queue(id).unwrap().pending(), [C]);
    assert!(peer.queue(id).unwrap().discarded().is_empty());
}
