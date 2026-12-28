//! #44. Um indício local pode impedir o uso do cache sem virar uma revisão aceita.
use osaka_store::{Error, GuildDocument, Store};
use serde_json::{from_value, json, Value};

fn active(guild: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":guild, "dashboard_revision":12,
        "dashboard_section_revisions":{"tts":12}, "dashboard_changed_sections":["tts"],
        "tts_enabled":true, "tts_last_disabled_revision":9, "bot_prefix":"!"
    })])
    .unwrap()
}

fn restart(store: &Store) -> Store {
    from_value(json!(store)).unwrap()
}

fn damaged(doc: &GuildDocument, revision: Value) -> Value {
    let mut raw = json!(doc);
    raw["dashboard_revision"] = revision;
    raw
}

#[test]
fn a_readable_disable_survives_replay_and_restart_until_the_source_answers() {
    let old = active(1);
    let id = old.guild_id;
    let off = old.advance(12, "tts", Some(false)).unwrap();
    for bad in [Value::Null, json!("13"), json!([13])] {
        let typed = damaged(&off, bad.clone());
        let owner = json!({"type":"guild","guild_id":id,"dashboard_revision":bad});
        let mut legacy = typed.clone();
        legacy["type"] = Value::Null;
        for records in [
            vec![typed],
            vec![legacy.clone()],
            vec![owner.clone(), legacy.clone()],
            vec![legacy, owner],
        ] {
            let mut s = Store::default();
            s.observe(old.clone()).unwrap();
            let delayed = s.begin_bot_read(id).unwrap();
            assert!(s.observe_records(id, records).is_err());
            assert_eq!(
                s.finish_bot_read(delayed, old.clone()),
                Err(Error::Conflict)
            );
            assert_eq!(s.observe_records(id, [json!(old)]), Err(Error::Suspended));
            let mut s = restart(&s);
            assert_eq!(s.observe(old.clone()), Err(Error::Suspended));
            let fresh = s.begin_bot_read(id).unwrap();
            s.finish_bot_read(fresh, old.clone()).unwrap();
            assert_eq!(s.voice(id), Err(Error::Suspended));
            assert_eq!(s.get(id), Some(&old));
            assert!(s.pending(id).is_empty());

            let keys = s.reconfirm_voice(id, off.clone()).unwrap();
            assert_eq!(keys.len(), 1);
            let key = &keys[0];
            assert_eq!((key.section.as_str(), key.revision), ("tts", 13));
            assert_eq!(s.apply(key, |_| 2), Ok(2));
            let mut s = restart(&s);
            assert!(s.observe(off.clone()).unwrap().is_empty());
            assert_eq!(s.apply(key, |_| panic!("segundo corte")), Ok(2));
            assert_eq!(s.voice(id), Ok(&off));
        }
    }
}

#[test]
fn a_profile_cannot_supply_or_hide_a_cut_and_a_broken_revision_sets_no_floor() {
    let old = active(1);
    let other = active(2);
    let id = old.guild_id;
    let hint = json!({"guild_id":id,"type":"","dashboard_revision":null,
        "dashboard_changed_sections":["tts"],"dashboard_section_revisions":{"tts":u64::MAX},
        "tts_enabled":false,"tts_last_disabled_revision":u64::MAX});
    let mut profile = hint.clone();
    profile["guild_id"] = json!(other.guild_id);
    profile["user_id"] = json!(7);
    let mut base = Store::default();
    base.observe(old.clone()).unwrap();
    base.observe(other.clone()).unwrap();
    assert_eq!(
        base.observe_records(id, [profile.clone()]),
        Err(Error::NotGuild)
    );
    assert_eq!(base.voice(id), Ok(&old));
    for records in [[profile.clone(), hint.clone()], [hint, profile]] {
        let mut s = base.clone();
        assert!(s.observe_records(id, records).is_err());
        let mut s = restart(&s);
        assert_eq!(s.observe(old.clone()), Err(Error::Suspended));
        assert_eq!(s.reconfirm_voice(id, other.clone()), Err(Error::NotGuild));
        assert_eq!(s.voice(id), Err(Error::Suspended));
        assert_eq!(s.voice(other.guild_id), Ok(&other));
        // A fonte ainda está na 12. Nenhuma revisão fictícia pode impedir a volta.
        assert!(s.reconfirm_voice(id, old.clone()).unwrap().is_empty());
        assert_eq!(s.voice(id), Ok(&old));
    }
}

#[test]
fn a_calendar_edit_does_not_retire_the_confirmed_tts_stamp() {
    let old = active(1);
    let id = old.guild_id;
    let calendar = old.advance(12, "birthday", None).unwrap();
    let mut s = Store::default();
    s.observe(calendar.clone()).unwrap();
    let mut conflicting = damaged(&old, json!("12"));
    conflicting["tts_enabled"] = json!(false);
    conflicting["tts_last_disabled_revision"] = json!(12);
    assert!(s.observe_records(id, [conflicting]).is_err());
    let mut s = restart(&s);
    assert_eq!(s.observe(calendar.clone()), Err(Error::Suspended));
    for mark in [0, 8, 10] {
        let mut rewritten = calendar.clone();
        rewritten.tts_last_disabled_revision = mark;
        assert_eq!(
            s.reconfirm_voice(id, rewritten),
            Err(Error::InvalidRevision)
        );
        assert_eq!(s.get(id), Some(&calendar));
        assert_eq!(s.voice(id), Err(Error::Suspended));
    }
    assert!(s.reconfirm_voice(id, calendar.clone()).unwrap().is_empty());
    assert_eq!(s.voice(id), Ok(&calendar));
}

#[test]
fn completing_an_unknown_mark_cannot_clear_an_independent_source_requirement() {
    let mut old = active(1);
    old.dashboard_changed_sections.clear();
    let id = old.guild_id;
    let mut partial = json!(old);
    partial
        .as_object_mut()
        .unwrap()
        .remove("tts_last_disabled_revision");
    let off = old.advance(12, "tts", Some(false)).unwrap();
    let back = off.advance(13, "tts", Some(true)).unwrap();
    for newer in [&off, &back] {
        for omit_global in [false, true] {
            let mut store = Store::default();
            store.observe_records(id, [partial.clone()]).unwrap();
            let mut hint = damaged(newer, Value::Null);
            hint.as_object_mut()
                .unwrap()
                .remove("dashboard_changed_sections");
            if omit_global {
                hint.as_object_mut().unwrap().remove("dashboard_revision");
            }
            assert!(store.observe_records(id, [hint]).is_err());
            let mut store = restart(&store);
            assert_eq!(store.observe(old.clone()), Err(Error::Suspended));
            assert_eq!(store.voice(id), Err(Error::Suspended));
            assert!(store.pending(id).is_empty());
            assert!(store.reconfirm_voice(id, old.clone()).unwrap().is_empty());
            assert_eq!(store.voice(id), Ok(&old));
        }
    }
}

#[test]
fn an_obsolete_stamp_or_a_shadowed_record_cannot_demand_source_confirmation() {
    let old = active(1);
    let id = old.guild_id;
    let mut stale = damaged(&old, Value::Null);
    stale["dashboard_section_revisions"]["tts"] = json!(11);
    stale["tts_enabled"] = json!(false);
    stale["tts_last_disabled_revision"] = json!(11);
    let mut legacy = damaged(&old.advance(12, "tts", Some(false)).unwrap(), json!("13"));
    legacy["type"] = json!("");
    let mut store = Store::default();
    store.observe(old.clone()).unwrap();
    assert!(store.observe_records(id, [stale]).is_err());
    assert!(store.observe(old.clone()).unwrap().is_empty());
    for pair in [[legacy.clone(), json!(old)], [json!(old), legacy]] {
        assert!(store.observe_records(id, pair).unwrap().is_empty());
        assert_eq!(store.voice(id), Ok(&old));
        assert!(store.pending(id).is_empty());
    }
}

#[test]
fn a_revision_key_without_a_number_cannot_hide_an_unversioned_disable() {
    let old = active(1);
    let id = old.guild_id;
    let mut hint = json!(old.advance(12, "tts", Some(false)).unwrap());
    hint.as_object_mut().unwrap().remove("dashboard_revision");
    for (kind, other) in [("guild", ""), ("", "guild")] {
        hint["type"] = json!(kind);
        for rev in [Value::Null, json!(12)] {
            let mut owner = damaged(&old, rev.clone());
            owner["type"] = json!(other);
            for records in [[hint.clone(), owner.clone()], [owner, hint.clone()]] {
                let mut s = Store::default();
                s.observe(old.clone()).unwrap();
                let result = s.observe_records(id, records);
                if rev.is_null() {
                    assert!(result.is_err());
                    let mut s = restart(&s);
                    assert_eq!(s.observe(old.clone()), Err(Error::Suspended));
                    assert_eq!(s.reconfirm_voice(id, old.clone()), Ok(vec![]));
                } else {
                    assert_eq!(result, Ok(vec![]));
                    assert_eq!(s.voice(id), Ok(&old));
                }
            }
        }
    }
}
