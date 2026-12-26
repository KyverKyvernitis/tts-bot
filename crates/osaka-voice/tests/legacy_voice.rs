//! #44. Uma consulta com perfil não empresta a revisão do usuário à guilda.
//! Uma origem de TTS legível no mesmo lote continua exigindo reconciliação.
use osaka_store::{
    DashboardBatch, DashboardDocuments, DashboardUpdate, Error, GuildDocument, GuildId,
};
use osaka_voice::{Reservation, VoiceConsumer};
use serde_json::{json, Value};
use tts_policy::pending::Entry;

fn image(id: u64) -> GuildDocument {
    GuildDocument::from_records([json!({
        "type":"guild", "guild_id":id, "dashboard_revision":12,
        "dashboard_changed_sections":["tts"], "dashboard_section_revisions":{"tts":12},
        "tts_enabled":true, "tts_last_disabled_revision":9, "bot_prefix":"_"
    })])
    .unwrap()
}

fn ready() -> (VoiceConsumer, GuildId, Reservation) {
    let mut voice = VoiceConsumer::new(3).unwrap();
    for doc in [image(1), image(2)] {
        voice.observe_records(doc.guild_id, [json!(doc)]).unwrap();
    }
    let id = image(1).guild_id;
    let entries = [2, 3].map(|token| Entry {
        token,
        group: token.to_string(),
        signature: token.to_string(),
    });
    voice.admit(id, entries.into()).unwrap();
    let b = voice.reserve(id).unwrap();
    assert!(voice.prepared(&b));
    (voice, id, b)
}

fn legacy(doc: &GuildDocument) -> [Value; 3] {
    let mut raw = json!(doc);
    raw.as_object_mut().unwrap().remove("type");
    let mut null = raw.clone();
    null["type"] = Value::Null;
    let mut empty = raw.clone();
    empty["type"] = json!("");
    [raw, null, empty]
}

fn orders(a: Value, b: Value) -> [Vec<Value>; 2] {
    [vec![a.clone(), b.clone()], vec![b, a]]
}

#[test]
fn profiles_and_foreign_guilds_cannot_interrupt_either_voice_during_bot_reads() {
    let (mut voice, id, b) = ready();
    let other = image(2);
    for records in orders(
        json!({"guild_id":id,"type":null,"user_id":[null],"dashboard_revision":99}),
        json!({"guild_id":other.guild_id,"type":"","dashboard_revision":99}),
    ) {
        let delayed = voice.read_bot(id, |_| Ok(image(1))).unwrap();
        assert!(matches!(
            voice.read_bot_records(id, |_| Ok(records)),
            Err(Error::NotGuild)
        ));
        assert_eq!(voice.finish_bot_read(delayed), Err(Error::Conflict));
        assert_eq!(voice.store().voice(id), Ok(&image(1)));
        assert_eq!(voice.store().voice(other.guild_id), Ok(&other));
    }
    assert_eq!(voice.try_start(&b), Ok(true));
}

#[test]
fn a_legacy_cut_in_a_rejected_batch_survives_replay_until_the_same_revision_is_repaired() {
    let mut docs = DashboardDocuments {
        guild: image(1),
        birthday: None,
    };
    docs.apply_batch(
        DashboardBatch {
            guild_id: docs.guild.guild_id,
            expected_revision: 12,
            updates: &[DashboardUpdate::TtsEnabled(false)],
        },
        |g| g == image(1).guild_id,
        |_| panic!("sem alteração de aniversário"),
    )
    .unwrap();
    let profile = json!({"guild_id":2,"type":"","user_id":7,"dashboard_revision":99});
    for source in legacy(&docs.guild) {
        for records in orders(profile.clone(), source.clone()) {
            let (mut voice, id, b) = ready();
            assert!(voice.read_bot_records(id, |_| Ok(records)).is_err());
            assert_eq!(
                voice.observe_records(id, [json!(image(1))]),
                Err(Error::Suspended)
            );
            let mut bad = source.clone();
            bad["tts_last_disabled_revision"] = json!([13]);
            assert!(voice.observe_records(id, [bad]).is_err());
            assert_eq!(voice.try_start(&b), Err(Error::Suspended));
            assert!(voice.queue(id).unwrap().discarded().is_empty());
            assert!(voice.store().pending(id).is_empty());
            let keys = voice.observe_records(id, [source.clone()]).unwrap();
            assert_eq!(keys.len(), 1);
            assert_eq!(keys[0].revision, 13);
            assert_eq!(voice.deliver(&keys[0]), Ok(2));
            assert!(voice
                .observe_records(id, [source.clone()])
                .unwrap()
                .is_empty());
            assert_eq!(voice.deliver(&keys[0]), Ok(2));
            assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);
            assert_eq!(voice.store().voice(image(2).guild_id), Ok(&image(2)));
        }
    }
}

#[test]
fn a_late_active_legacy_stamp_requires_the_source_even_after_a_birthday_edit() {
    let old = image(1);
    let calendar = old.advance(12, "birthday", None).unwrap();
    let mut opposite = old.clone();
    opposite.tts_enabled = false;
    opposite.tts_last_disabled_revision = 12;
    let profile = json!({"type":"user","guild_id":1,"user_id":7,"dashboard_revision":99});
    for source in legacy(&opposite) {
        for records in orders(profile.clone(), source) {
            let (mut voice, id, b) = ready();
            let keys = voice.observe_records(id, [json!(calendar)]).unwrap();
            assert!(voice.observe_records(id, records).is_err());
            assert_eq!(
                voice.observe_records(id, [json!(calendar)]),
                Err(Error::Suspended)
            );
            assert_eq!(voice.try_start(&b), Err(Error::Suspended));
            assert!(voice
                .reconfirm_voice(id, |_| Ok(calendar.clone()))
                .unwrap()
                .is_empty());
            assert_eq!(voice.store().pending(id), keys);
            assert!(voice.queue(id).unwrap().discarded().is_empty());
            assert_eq!(voice.try_start(&b), Ok(true));
        }
    }
}

#[test]
fn an_unreadable_typed_revision_cannot_hide_a_possible_legacy_cut() {
    let old = image(1);
    let off = old.advance(12, "tts", Some(false)).unwrap();
    for revision in [Value::Null, json!([13]), json!("13")] {
        let typed = json!({"type":"guild","guild_id":1,"dashboard_revision":revision});
        for marker in [json!(13), Value::Null, json!([13]), json!("13")] {
            for mut source in legacy(&off) {
                source["tts_last_disabled_revision"] = marker.clone();
                for records in orders(typed.clone(), source) {
                    let (mut voice, id, b) = ready();
                    assert!(voice.read_bot_records(id, |_| Ok(records)).is_err());
                    assert_eq!(
                        voice.observe_records(id, [json!(old)]),
                        Err(Error::Suspended)
                    );
                    assert_eq!(voice.try_start(&b), Err(Error::Suspended));
                    assert!(voice.store().pending(id).is_empty());
                    let keys = voice.reconfirm_voice(id, |_| Ok(off.clone())).unwrap();
                    assert_eq!(keys.len(), 1);
                    assert_eq!(voice.deliver(&keys[0]), Ok(2));
                    assert_eq!(voice.queue(id).unwrap().discarded(), [2, 3]);
                }
            }
        }
    }
}

#[test]
fn an_unreadable_owner_does_not_promote_an_untrusted_legacy_revision() {
    let old = image(1);
    let typed = json!({"type":"guild","guild_id":1,"dashboard_revision":null});
    let far = json!({"guild_id":1,"type":"","dashboard_revision":u64::MAX,
        "dashboard_section_revisions":{"tts":u64::MAX},"tts_enabled":false,
        "tts_last_disabled_revision":u64::MAX});
    for valid_owner in [false, true] {
        let owner = if valid_owner {
            json!(old)
        } else {
            typed.clone()
        };
        for records in orders(owner, far.clone()) {
            let (mut voice, id, b) = ready();
            if valid_owner {
                assert!(voice.observe_records(id, records).unwrap().is_empty());
            } else {
                assert!(voice.observe_records(id, records).is_err());
                assert_eq!(voice.try_start(&b), Err(Error::Suspended));
                assert!(voice
                    .reconfirm_voice(id, |_| Ok(old.clone()))
                    .unwrap()
                    .is_empty());
            }
            assert_eq!(voice.store().voice(id), Ok(&old));
            assert_eq!(voice.try_start(&b), Ok(true));
        }
    }
}
