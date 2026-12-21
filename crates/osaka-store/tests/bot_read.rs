//! Releituras explícitas do bot na mesma revisão do painel.
use osaka_store::{Error, GuildDocument, GuildId, Store};
use serde_json::{from_slice, json, to_vec};

fn initial(id: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":id, "dashboard_revision":7,
        "dashboard_section_revisions":{"tts":7}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":0, "music_volume":0.5,
        "bot_prefix":"_", "tts_voice_channel_id":411, "tts_voice_session_id":"old"
    })])
    .unwrap()
}

fn setup() -> (Store, GuildId, GuildDocument) {
    let doc = initial(1);
    let mut store = Store::default();
    store.observe(doc.clone()).unwrap();
    (store, doc.guild_id, doc)
}

#[test]
fn only_fresh_reads_replace_the_prefix_channel_and_session_together() {
    let (mut store, id, original) = setup();
    for channel in [None, Some(0), Some(422), Some(411)] {
        let mut source = original.clone();
        source.extra.insert("bot_prefix".into(), json!("!"));
        source.extra.insert("music_volume".into(), json!(0.7));
        source.extra.remove("tts_voice_channel_id");
        source.extra.remove("tts_voice_session_id");
        if let Some(c) = channel {
            source.extra.insert("tts_voice_channel_id".into(), json!(c));
            if c != 0 {
                source
                    .extra
                    .insert("tts_voice_session_id".into(), json!(format!("new-{c}")));
            }
        }
        let before = store.get(id).unwrap().clone();
        assert!(store.observe(source.clone()).unwrap().is_empty());
        assert_eq!(store.get(id), Some(&before));
        let request = store.begin_bot_read(id).unwrap();
        store.finish_bot_read(request, source.clone()).unwrap();
        assert!(store.observe(original.clone()).unwrap().is_empty());
        source.extra.insert("music_volume".into(), json!(0.5));
        assert_eq!(store.voice(id), Ok(&source));
        assert!(store.pending(id).is_empty());
    }
}

#[test]
fn lost_responses_and_out_of_order_reads_cannot_replace_a_new_session() {
    let (mut store, id, old) = setup();
    let delayed = store.begin_bot_read(id).unwrap();
    let mut new = old.clone();
    new.extra
        .insert("tts_voice_session_id".into(), json!("reconnected"));
    let current = store.begin_bot_read(id).unwrap();
    assert_eq!(
        store.finish_bot_read(delayed, old.clone()),
        Err(Error::Conflict)
    );
    store.finish_bot_read(current, new.clone()).unwrap();
    let delayed = store.begin_bot_read(id).unwrap();
    drop(store.begin_bot_read(id).unwrap());
    assert_eq!(
        store.finish_bot_read(delayed, old.clone()),
        Err(Error::Conflict)
    );
    let pre_restart = store.begin_bot_read(id).unwrap();
    let mut restored: Store = from_slice(&to_vec(&store).unwrap()).unwrap();
    assert_eq!(
        restored.finish_bot_read(pre_restart, old.clone()),
        Err(Error::Conflict)
    );
    let in_flight = store.begin_bot_read(id).unwrap();
    assert_eq!(
        store.clone().finish_bot_read(in_flight, old),
        Err(Error::Conflict)
    );
    assert_eq!(restored.voice(id), Ok(&new));
}

#[test]
fn guilds_are_independent_and_invalid_pairs_never_apply_a_partial_update() {
    let (mut store, id, first) = setup();
    let mut second = initial(2);
    let other = second.guild_id;
    assert!(matches!(
        store.begin_bot_read(other),
        Err(Error::Unavailable)
    ));
    store.observe(second.clone()).unwrap();
    let a = store.begin_bot_read(id).unwrap();
    let b = store.begin_bot_read(other).unwrap();
    assert_eq!(
        store.finish_bot_read(a, second.clone()),
        Err(Error::NotGuild)
    );
    second.extra.insert("bot_prefix".into(), json!("?"));
    store.finish_bot_read(b, second.clone()).unwrap();
    for (channel, session) in [
        (json!(0), json!("x")),
        (json!(-1), json!("x")),
        (json!(4.5), json!("x")),
        (json!("411"), json!(" ")),
        (json!(411), json!(5)),
    ] {
        let mut bad = first.clone();
        bad.extra.insert("bot_prefix".into(), json!("!"));
        bad.extra.insert("tts_voice_channel_id".into(), channel);
        bad.extra.insert("tts_voice_session_id".into(), session);
        let a = store.begin_bot_read(id).unwrap();
        assert_eq!(store.finish_bot_read(a, bad), Err(Error::InvalidDocument));
        assert_eq!(store.get(id), Some(&first));
        assert_eq!(store.get(other), Some(&second));
    }
}

#[test]
fn an_intervening_observation_or_a_partial_image_invalidates_the_read() {
    let (mut store, id, old) = setup();
    let delayed = store.begin_bot_read(id).unwrap();
    store.observe(old.clone()).unwrap();
    assert_eq!(
        store.finish_bot_read(delayed, old.clone()),
        Err(Error::Conflict)
    );
    let delayed = store.begin_bot_read(id).unwrap();
    let partial = json!({"guild_id":id,"dashboard_revision":8,"tts_enabled":"bad"});
    assert!(store.observe_records(id, [partial]).is_err());
    assert_eq!(store.finish_bot_read(delayed, old), Err(Error::Conflict));
    assert_eq!(store.voice(id), Err(Error::Suspended));
}

#[test]
fn refreshing_a_rewritten_copy_does_not_reconfirm_voice_or_repeat_a_receipt() {
    let (mut store, id, doc) = setup();
    let mut off = doc.advance(7, "tts", Some(false)).unwrap();
    let keys = store.observe(off.clone()).unwrap();
    assert_eq!(keys.len(), 1);
    assert_eq!(store.apply(&keys[0], |_| 2), Ok(2));
    let mut copy = Store::from_rewritten_snapshot(&to_vec(&store).unwrap()).unwrap();
    let fresh = copy.begin_bot_read(id).unwrap();
    off.extra.insert("bot_prefix".into(), json!("!"));
    copy.finish_bot_read(fresh, off.clone()).unwrap();
    assert_eq!(copy.voice(id), Err(Error::Suspended));
    assert_eq!(copy.pending(id), keys);
    assert!(copy.reconfirm_voice(id, off.clone()).unwrap().is_empty());
    assert_eq!(copy.voice(id), Ok(&off));
    assert_eq!(copy.apply(&keys[0], |_| panic!("efeito repetido")), Ok(2));
    copy.confirm(&keys[0]).unwrap();
    assert!(copy.pending(id).is_empty());
}

#[test]
fn a_conflicting_tts_value_cannot_be_accepted_as_a_local_edit() {
    let (mut store, id, old) = setup();
    let mut conflicting = old.clone();
    conflicting.tts_enabled = false;
    conflicting.tts_last_disabled_revision = 7;
    conflicting.extra.insert("bot_prefix".into(), json!("!"));
    let read = store.begin_bot_read(id).unwrap();
    assert_eq!(
        store.finish_bot_read(read, conflicting),
        Err(Error::InvalidRevision)
    );
    let mut restored: Store = from_slice(&to_vec(&store).unwrap()).unwrap();
    assert_eq!(restored.observe(old.clone()), Err(Error::Suspended));
    assert_eq!(restored.get(id), Some(&old));
    assert_eq!(restored.voice(id), Err(Error::Suspended));
    assert!(restored.reconfirm_voice(id, old).unwrap().is_empty());
}
