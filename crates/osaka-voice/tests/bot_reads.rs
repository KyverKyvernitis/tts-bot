//! #31. A ordem da consulta determina se a resposta ainda pode chegar ao Store.
use osaka_store::{Error, GuildDocument};
use osaka_voice::VoiceConsumer;
use serde_json::json;
use tts_policy::pending::Entry;

fn image(id: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":id, "dashboard_revision":12,
        "dashboard_section_revisions":{"tts":12},"dashboard_changed_sections":["tts"],
        "tts_enabled":true,"tts_last_disabled_revision":9,
        "bot_prefix":"_","tts_voice_channel_id":411,"tts_voice_session_id":"X",
        "music_volume":0.5
    })])
    .unwrap()
}

fn changed(original: &GuildDocument) -> GuildDocument {
    let mut doc = original.clone();
    doc.extra.insert("bot_prefix".into(), json!("!"));
    doc.extra.insert("tts_voice_channel_id".into(), json!(422));
    doc.extra.insert("tts_voice_session_id".into(), json!("Y"));
    doc
}

fn seeded() -> (VoiceConsumer, GuildDocument) {
    let mut consumer = VoiceConsumer::new(3).unwrap();
    let doc = image(1);
    assert!(consumer
        .observe_records(doc.guild_id, [json!(doc)])
        .unwrap()
        .is_empty());
    (consumer, doc)
}

fn entry(token: u64) -> Entry {
    Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    }
}

#[test]
fn the_request_precedes_even_a_failed_source_query() {
    let (mut consumer, first) = seeded();
    let id = first.guild_id;
    let other = image(2);
    let second = other.guild_id;
    let mut called = false;
    let missing = consumer.read_bot(second, |_| {
        called = true;
        Ok(other.clone())
    });
    assert!(matches!(missing, Err(Error::Unavailable)));
    assert!(!called);
    consumer.observe_records(second, [json!(other)]).unwrap();
    let delayed = consumer.read_bot(id, |_| Ok(changed(&first))).unwrap();
    let independent = consumer.read_bot(second, |_| Ok(changed(&other))).unwrap();
    let failure = consumer.read_bot(id, |requested| {
        called = true;
        assert_eq!(requested, id);
        Err(Error::Unavailable)
    });
    assert!(called);
    assert!(matches!(failure, Err(Error::Unavailable)));
    assert_eq!(consumer.finish_bot_read(delayed), Err(Error::Conflict));
    consumer.finish_bot_read(independent).unwrap();
    assert_eq!(consumer.store().voice(id), Ok(&first));
    assert_eq!(consumer.store().voice(second), Ok(&changed(&other)));
}

#[test]
fn an_obsolete_response_above_the_cache_cannot_become_a_panel_observation() {
    for suspended in [false, true] {
        let (mut consumer, old) = seeded();
        let id = old.guild_id;
        if suspended {
            let mut off = old.clone();
            off.tts_enabled = false;
            off.tts_last_disabled_revision = 12;
            assert!(consumer.observe_records(id, [json!(off)]).is_err());
        }
        let delayed = consumer
            .read_bot(id, |_| old.advance(12, "tts", Some(false)))
            .unwrap();
        let current = consumer.read_bot(id, |_| Ok(changed(&old))).unwrap();
        assert_eq!(consumer.finish_bot_read(delayed), Err(Error::Conflict));
        assert_eq!(consumer.store().get(id), Some(&old));
        assert!(consumer.store().pending(id).is_empty());
        let outcome = consumer.finish_bot_read(current);
        assert_eq!(consumer.store().get(id), Some(&changed(&old)));
        if suspended {
            assert_eq!(consumer.store().voice(id), Err(Error::Suspended));
            // Uma falsa revisão 13 teria impedido esta confirmação da 12.
            assert!(consumer
                .reconfirm_voice(id, |_| Ok(changed(&old)))
                .unwrap()
                .is_empty());
        } else {
            outcome.unwrap();
        }
        assert_eq!(consumer.store().voice(id), Ok(&changed(&old)));
    }
}

#[test]
fn a_current_response_above_the_cache_requires_the_panel_before_delivery() {
    let (mut consumer, old) = seeded();
    let id = old.guild_id;
    assert!(
        consumer
            .admit(id, vec![entry(2), entry(3)])
            .unwrap()
            .accepted
    );
    let b = consumer.reserve(id).unwrap();
    assert!(consumer.prepared(&b));
    let fresh = changed(&old)
        .advance(12, "tts", Some(false))
        .unwrap()
        .advance(13, "tts", Some(true))
        .unwrap()
        .advance(14, "birthday", None)
        .unwrap();
    let response = consumer.read_bot(id, |_| Ok(fresh.clone())).unwrap();
    assert_eq!(consumer.finish_bot_read(response), Err(Error::Conflict));
    assert_eq!(consumer.store().voice(id), Err(Error::Suspended));
    assert_eq!(consumer.store().get(id), Some(&old));
    assert!(consumer.store().pending(id).is_empty());
    assert!(consumer.queue(id).unwrap().suspended());
    assert!(consumer.queue(id).unwrap().discarded().is_empty());
    assert_eq!(consumer.try_start(&b), Err(Error::Suspended));
    let crossed = consumer.read_bot(id, |_| Ok(changed(&old))).unwrap();
    assert_eq!(consumer.finish_bot_read(crossed), Err(Error::Conflict));
    assert_eq!(consumer.store().get(id), Some(&old));

    let keys = consumer.observe_records(id, [json!(fresh)]).unwrap();
    let [tts, birthday] = keys.as_slice() else {
        panic!("duas seções esperadas")
    };
    assert_eq!((tts.section.as_str(), tts.revision), ("tts", 14));
    assert_eq!(
        (birthday.section.as_str(), birthday.revision),
        ("birthday", 15)
    );
    assert_eq!(consumer.store().voice(id), Ok(&fresh));
    assert_eq!(consumer.queue(id).unwrap().discarded(), [2, 3]);
    assert_eq!(consumer.deliver(tts), Ok(2));
    assert!(consumer.deliver(birthday).is_err());
    consumer.confirm(tts).unwrap();
    assert_eq!(consumer.deliver(tts), Ok(2));
    assert_eq!(consumer.queue(id).unwrap().discarded(), [2, 3]);
    assert_eq!(consumer.store().pending(id), std::slice::from_ref(birthday));
}

#[test]
fn a_reply_belongs_to_the_consumer_that_started_the_read() {
    let (mut first, old) = seeded();
    let (mut second, _) = seeded();
    let id = old.guild_id;
    let foreign = first.read_bot(id, |_| Ok(changed(&old))).unwrap();
    let own = second.read_bot(id, |_| Ok(changed(&old))).unwrap();
    assert_eq!(second.finish_bot_read(foreign), Err(Error::Conflict));
    assert_eq!(second.store().voice(id), Ok(&old));
    second.finish_bot_read(own).unwrap();
    assert_eq!(second.store().voice(id), Ok(&changed(&old)));
    assert_eq!(first.store().voice(id), Ok(&old));
}

#[test]
fn the_source_may_change_only_a_complete_set_of_bot_fields_at_the_same_revision() {
    let (mut consumer, old) = seeded();
    let id = old.guild_id;
    let mut invalid = changed(&old);
    invalid
        .extra
        .insert("tts_voice_channel_id".into(), json!(0));
    let reply = consumer.read_bot(id, |_| Ok(invalid)).unwrap();
    assert_eq!(consumer.finish_bot_read(reply), Err(Error::InvalidDocument));
    assert_eq!(consumer.store().voice(id), Ok(&old));
    let mut edited = changed(&old);
    edited.extra.insert("music_volume".into(), json!(0.8));
    let reply = consumer.read_bot(id, |_| Ok(edited)).unwrap();
    consumer.finish_bot_read(reply).unwrap();
    assert_eq!(consumer.store().voice(id), Ok(&changed(&old)));
    let mut removed = old;
    for key in ["bot_prefix", "tts_voice_channel_id", "tts_voice_session_id"] {
        removed.extra.remove(key);
    }
    let reply = consumer.read_bot(id, |_| Ok(removed.clone())).unwrap();
    consumer.finish_bot_read(reply).unwrap();
    assert_eq!(consumer.store().voice(id), Ok(&removed));
    assert!(consumer.store().pending(id).is_empty());
}

#[test]
fn a_user_profile_with_a_newer_revision_cannot_fence_the_queue() {
    let (mut consumer, original) = seeded();
    let id = original.guild_id;
    consumer.admit(id, vec![entry(2)]).unwrap();
    let b = consumer.reserve(id).unwrap();
    assert!(consumer.prepared(&b));
    let mut profile = json!(original);
    profile["type"] = json!("user");
    profile["dashboard_revision"] = json!(u64::MAX);
    let response = consumer
        .read_bot(id, |_| Ok(serde_json::from_value(profile).unwrap()))
        .unwrap();
    assert_eq!(consumer.finish_bot_read(response), Err(Error::NotGuild));
    assert_eq!(consumer.try_start(&b), Ok(true));
    assert!(consumer.store().pending(id).is_empty());
}

#[test]
fn a_conversion_failure_without_the_raw_records_requires_a_fresh_source() {
    for bot in [true, false] {
        let (mut consumer, old) = seeded();
        let id = old.guild_id;
        consumer.admit(id, vec![entry(2)]).unwrap();
        let b = consumer.reserve(id).unwrap();
        assert!(consumer.prepared(&b));
        let mut bad = json!(old.advance(12, "tts", Some(false)).unwrap());
        bad.as_object_mut().unwrap().remove("tts_enabled");
        let fetch = |_| GuildDocument::from_records([bad]);
        let error = if bot {
            consumer.read_bot(id, fetch).unwrap_err()
        } else {
            consumer.reconfirm_voice(id, fetch).unwrap_err()
        };
        assert_eq!(error, Error::InvalidRevision);
        assert_eq!(consumer.try_start(&b), Err(Error::Suspended));
        assert_eq!(
            consumer.observe_records(id, [json!(old)]),
            Err(Error::Suspended)
        );
        consumer.reconfirm_voice(id, |_| Ok(old)).unwrap();
        assert_eq!(consumer.try_start(&b), Ok(true));
    }
}

#[test]
fn a_failed_raw_read_preserves_the_cut_and_cannot_be_repaired_by_a_stale_image() {
    let (mut consumer, old) = seeded();
    let id = old.guild_id;
    consumer.admit(id, vec![entry(2), entry(3)]).unwrap();
    let b = consumer.reserve(id).unwrap();
    assert!(consumer.prepared(&b));
    let before = consumer.read_bot(id, |_| Ok(old.clone())).unwrap();
    let off = old.advance(12, "tts", Some(false)).unwrap();
    let mut broken = json!(off);
    broken["tts_enabled"] = json!(null);
    assert!(consumer.read_bot_records(id, |_| Ok(vec![broken])).is_err());
    assert_eq!(consumer.finish_bot_read(before), Err(Error::Conflict));
    assert!(consumer.reconfirm_voice(id, |_| Ok(old)).is_err());
    assert!(consumer.store().pending(id).is_empty());
    assert_eq!(consumer.try_start(&b), Err(Error::Suspended));
    let on = off.advance(13, "tts", Some(true)).unwrap();
    let mut missing_cut = on.clone();
    missing_cut.tts_last_disabled_revision = 9;
    assert!(consumer.reconfirm_voice(id, |_| Ok(missing_cut)).is_err());
    assert!(consumer.queue(id).unwrap().discarded().is_empty());
    let keys = consumer.reconfirm_voice(id, |_| Ok(on)).unwrap();
    assert_eq!(consumer.deliver(&keys[0]), Ok(2));
    assert_eq!(consumer.queue(id).unwrap().discarded(), [2, 3]);
}

#[test]
fn a_lost_write_reply_is_resolved_by_a_new_query_and_not_by_replaying_the_write() {
    let (mut consumer, old) = seeded();
    let id = old.guild_id;
    let stale = consumer
        .read_bot_records(id, |_| Ok(vec![json!(old)]))
        .unwrap();
    let actual = changed(&old);
    let lost = consumer
        .read_bot_records(id, |_| Ok(vec![json!(actual)]))
        .unwrap();
    drop(lost);
    assert_eq!(consumer.finish_bot_read(stale), Err(Error::Conflict));
    let fresh = consumer
        .read_bot_records(id, |_| Ok(vec![json!(actual)]))
        .unwrap();
    consumer.finish_bot_read(fresh).unwrap();
    assert!(consumer
        .observe_records(id, [json!(old)])
        .unwrap()
        .is_empty());
    assert_eq!(consumer.store().voice(id), Ok(&actual));
    assert!(consumer.store().pending(id).is_empty());
    assert!(consumer.queue(id).is_none());
}

#[test]
fn a_raw_profile_is_not_a_panel_failure_for_the_requested_guild() {
    let (mut consumer, old) = seeded();
    let id = old.guild_id;
    let mut profile = json!(old);
    profile["user_id"] = json!(42);
    profile["dashboard_revision"] = json!(u64::MAX);
    let mut foreign = json!(old);
    foreign["guild_id"] = json!("2");
    foreign["dashboard_revision"] = json!(u64::MAX);
    for batch in [
        vec![profile.clone()],
        vec![foreign.clone()],
        vec![profile, foreign],
    ] {
        let stale = consumer.read_bot(id, |_| Ok(old.clone())).unwrap();
        let result = consumer.read_bot_records(id, |_| Ok(batch));
        assert!(matches!(result, Err(Error::NotGuild)));
        assert_eq!(consumer.finish_bot_read(stale), Err(Error::Conflict));
        assert_eq!(consumer.store().voice(id), Ok(&old));
    }
}

#[test]
fn a_profile_in_a_mixed_bot_read_cannot_hide_a_guild_cut() {
    for reverse in [false, true] {
        let (mut consumer, old) = seeded();
        let id = old.guild_id;
        consumer.admit(id, vec![entry(2), entry(3)]).unwrap();
        let b = consumer.reserve(id).unwrap();
        assert!(consumer.prepared(&b));
        let off = old.advance(12, "tts", Some(false)).unwrap();
        let profile =
            json!({"type":"user","user_id":42,"guild_id":id,"dashboard_revision":u64::MAX});
        let mut mixed = vec![profile, json!(off)];
        if reverse {
            mixed.reverse();
        }
        assert!(consumer.read_bot_records(id, |_| Ok(mixed)).is_err());
        assert_eq!(consumer.try_start(&b), Err(Error::Suspended));
        assert!(consumer.reconfirm_voice(id, |_| Ok(old)).is_err());
        let keys = consumer.reconfirm_voice(id, |_| Ok(off)).unwrap();
        assert_eq!(consumer.deliver(&keys[0]), Ok(2));
    }
}
