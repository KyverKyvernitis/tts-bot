//! Três consultas do bot iniciadas em ordem e uma leitura tardia do painel.
use osaka_store::{Error, GuildDocument, GuildId};
use osaka_voice::VoiceConsumer;
use serde_json::json;
use tts_policy::pending::Entry;

fn image(id: GuildId, edit: usize) -> GuildDocument {
    // A terceira sessão volta ao mesmo canal e prefixo da primeira.
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":id, "dashboard_revision":12,
        "dashboard_section_revisions":{"tts":12}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":0,
        "bot_prefix":(["_", "!", "?", "!"][edit]),
        "tts_voice_channel_id":([401, 402, 403, 402][edit]),
        "tts_voice_session_id":format!("b2be4436-8539-491c-a0fe-9fd763b4a12{edit}")
    })])
    .unwrap()
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    }
}

fn setup() -> (VoiceConsumer, GuildId) {
    let id = "123456789012345678".parse().unwrap();
    let mut voice = VoiceConsumer::new(3).unwrap();
    voice.observe_records(id, [json!(image(id, 0))]).unwrap();
    (voice, id)
}

#[derive(Clone, Copy, Debug, PartialEq)]
enum Event {
    Read(usize),
    Reply(usize),
    Late,
}

fn orders(trace: &mut Vec<Event>, check: &mut impl FnMut(&[Event])) {
    if trace.len() == 7 {
        return check(trace);
    }
    let reads = trace.iter().filter(|e| matches!(e, Event::Read(_))).count();
    let next = (0..reads)
        .map(Event::Reply)
        .chain((reads < 3).then_some(Event::Read(reads)))
        .chain([Event::Late]);
    for event in next {
        if !trace.contains(&event) {
            trace.push(event);
            orders(trace, check);
            trace.pop();
        }
    }
}

#[test]
fn malformed_11_cancels_only_the_outstanding_read_in_all_105_orders() {
    let (mut total, mut accepted, mut stale) = (0, 0, 0);
    orders(&mut vec![], &mut |trace| {
        total += 1;
        let (mut voice, id) = setup();
        let mut late = json!(image(id, 0));
        late["dashboard_revision"] = json!(11);
        late["dashboard_section_revisions"]["tts"] = json!(11);
        late["tts_enabled"] = json!(null);
        voice.admit(id, vec![entry(2), entry(3)]).unwrap();
        let b = voice.reserve(id).unwrap();
        assert!(voice.prepared(&b));
        let mut replies = [None, None, None];
        let mut live = None;
        let mut current = 0;
        for &event in trace {
            match event {
                Event::Read(i) => {
                    replies[i] = Some(voice.read_bot(id, |g| Ok(image(g, i + 1))).unwrap());
                    live = Some(i);
                }
                Event::Reply(i) => {
                    let result = voice.finish_bot_read(replies[i].take().unwrap());
                    if live == Some(i) {
                        assert_eq!(result, Ok(()), "{trace:?}");
                        accepted += 1;
                        current = i + 1;
                        live = None;
                    } else {
                        assert_eq!(result, Err(Error::Conflict), "{trace:?}");
                        stale += 1;
                    }
                }
                Event::Late => {
                    assert!(voice.observe_records(id, [late.clone()]).is_err());
                    live = None;
                }
            }
            assert_eq!(
                voice.store().voice(id),
                Ok(&image(id, current)),
                "{trace:?}"
            );
            assert!(voice.store().pending(id).is_empty());
            let q = voice.queue(id).unwrap();
            assert!(!q.suspended());
            assert_eq!(q.reserved(), Some(2));
            assert_eq!(q.pending(), [3]);
            assert!(q.discarded().is_empty());
        }
        assert_eq!(voice.try_start(&b), Ok(true));
        assert!(voice.finish(&b));
    });
    assert_eq!((total, accepted, stale), (105, 128, 187));
}

#[test]
fn same_token_after_idle_release_cannot_reuse_the_old_reservation() {
    let (mut voice, id) = setup();
    voice.admit(id, vec![entry(2), entry(3)]).unwrap();
    let old = voice.reserve(id).unwrap();
    assert!(voice.prepared(&old));
    let off = image(id, 0).advance(12, "tts", Some(false)).unwrap();
    let cut = voice.observe_records(id, [json!(off)]).unwrap().remove(0);
    assert!(!voice.release_idle(id));
    assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);
    assert_eq!(voice.deliver(&cut), Ok(2));
    voice.confirm(&cut).unwrap();
    assert!(voice.release_idle(id));
    assert!(voice.queue(id).is_none());
    let on = off.advance(13, "tts", Some(true)).unwrap();
    voice.observe_records(id, [json!(on)]).unwrap();
    voice.admit(id, vec![entry(2)]).unwrap();
    let fresh = voice.reserve(id).unwrap();
    assert_eq!(fresh.token(), old.token());
    assert!(!voice.prepared(&old));
    assert!(voice.prepared(&fresh));
    assert!(!voice.abort(&old));
    assert_eq!(voice.try_start(&old), Ok(false));
    assert_eq!(voice.try_start(&fresh), Ok(true));
    assert!(!voice.finish(&old));
    assert_eq!(voice.deliver(&cut), Ok(2));
    assert!(voice.queue(id).unwrap().discarded().is_empty());
    assert!(voice.finish(&fresh));
}

#[test]
fn a_rewritten_copy_keeps_the_count_and_waits_for_the_source_across_restarts() {
    use osaka_store::Store;
    let (mut voice, id) = setup();
    voice.admit(id, vec![entry(2), entry(3)]).unwrap();
    let old = voice.reserve(id).unwrap();
    assert!(voice.prepared(&old));
    let off = image(id, 0).advance(12, "tts", Some(false)).unwrap();
    let cut = voice.observe_records(id, [json!(off)]).unwrap().remove(0);
    let on = off.advance(13, "tts", Some(true)).unwrap();
    let enabled = voice.observe_records(id, [json!(on)]).unwrap().remove(0);
    assert_eq!(voice.deliver(&enabled), Ok(0));
    voice.confirm(&enabled).unwrap();
    let cache = voice.queue(id).unwrap().snapshot().unwrap();
    let delayed = voice.read_bot(id, |_| Ok(on.clone())).unwrap();

    // A cópia pode parecer íntegra e já ter perdido a marca de suspensão.
    let bytes = serde_json::to_vec(voice.store()).unwrap();
    let copy = Store::from_rewritten_snapshot(&bytes).unwrap();
    let mut restored = VoiceConsumer::from_store(3, copy).unwrap();
    assert_eq!(restored.finish_bot_read(delayed), Err(Error::Conflict));
    for _ in 0..2 {
        assert_eq!(
            restored.observe_records(id, [json!(on)]),
            Err(Error::Suspended)
        );
        assert_eq!(
            restored.reconfirm_voice(id, |_| Err(Error::Unavailable)),
            Err(Error::Unavailable)
        );
        assert_eq!(restored.store().pending(id), std::slice::from_ref(&cut));
        assert_eq!(restored.deliver(&cut), Ok(2));
        assert!(cache.enabled);
        assert_eq!(restored.try_start(&old), Err(Error::Suspended));
        assert_eq!(restored.admit(id, vec![entry(2)]), Err(Error::Suspended));
        assert!(!restored.release_idle(id));
        let bytes = serde_json::to_vec(restored.store()).unwrap();
        restored = VoiceConsumer::from_store(3, serde_json::from_slice(&bytes).unwrap()).unwrap();
    }
    assert!(restored.reconfirm_voice(id, |_| Ok(on)).unwrap().is_empty());
    assert!(restored.admit(id, vec![entry(2)]).unwrap().accepted);
    let fresh = restored.reserve(id).unwrap();
    assert!(restored.prepared(&fresh));
    assert_eq!(restored.try_start(&old), Ok(false));
    assert_eq!(restored.deliver(&cut), Ok(2));
    restored.confirm(&cut).unwrap();
    assert!(restored.queue(id).unwrap().discarded().is_empty());
    assert_eq!(restored.try_start(&fresh), Ok(true));
    assert!(!restored.release_idle(id));
    assert!(restored.finish(&fresh));
    assert!(restored.release_idle(id));
}

#[test]
fn a_cut_between_frames_only_discards_the_unstarted_item() {
    let (mut voice, id) = setup();
    voice.admit(id, vec![entry(2), entry(3)]).unwrap();
    let current = voice.reserve(id).unwrap();
    assert!(voice.prepared(&current));
    assert_eq!(voice.try_start(&current), Ok(true));
    let next = voice.reserve(id).unwrap();
    assert!(voice.prepared(&next));
    let off = image(id, 0).advance(12, "tts", Some(false)).unwrap();
    let key = voice.observe_records(id, [json!(off)]).unwrap().remove(0);
    assert_eq!(voice.try_start(&next), Ok(false));
    assert_eq!(voice.deliver(&key), Ok(1));
    assert_eq!(voice.queue(id).unwrap().discarded(), [3]);
    assert_eq!(voice.queue(id).unwrap().current(), Some(2));
    assert!(voice.finish(&current));
    assert!(!voice.release_idle(id));
    voice.confirm(&key).unwrap();
    assert!(voice.release_idle(id));
    assert_eq!(voice.deliver(&key), Ok(1));
}
